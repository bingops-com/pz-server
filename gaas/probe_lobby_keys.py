"""Disposable R2 recovery-key roundtrip. No GameRoom, pod or real user keys."""
import base64
import hashlib
import hmac
import importlib.util
import json
import os
from pathlib import Path
import secrets
import subprocess
import tempfile
import uuid
from gaas.kube import Kube
from gaas.lobby_secrets import temporary


def probe():
    identity=str(uuid.uuid4());tag=identity.replace('-','')[:12]
    kube=Kube('labprod');source=kube.get('secret','pz-r2-credentials','gaming')['data'];parent={key:base64.b64decode(source[key]).decode() for key in ('AWS_ACCESS_KEY_ID','AWS_SECRET_ACCESS_KEY','RESTIC_PASSWORD')}
    releases=json.loads(kube.get('configmap','gaas-release-catalog','gaming')['data']['releases.json']);repository=releases['pz-steam-26486687-r1']['binaryRepository'].rsplit('/',1)[0]+'/lobby-key-probe-'+tag+'/recovery'
    if '/lobby-key-probe-'+tag+'/recovery' not in repository:raise ValueError('Unsafe probe repository')
    credential,_=temporary(parent,repository,write=True);password=hmac.new(parent['RESTIC_PASSWORD'].encode(),('lobby-key-recovery:'+identity).encode(),hashlib.sha256).hexdigest()
    script=Path(__file__).resolve().parents[1]/'docker/scripts/lobby-key-backup.py';spec=importlib.util.spec_from_file_location('probe_keys',script);module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
    with tempfile.TemporaryDirectory(prefix='lobby-key-probe-') as directory:
        root=Path(directory);root.chmod(0o700);keys=root/'keys';work=root/'work'
        value={'instanceId':identity,'worldKey':{'RESTIC_PASSWORD':secrets.token_urlsafe(32)},'game':{key:secrets.token_urlsafe(24) for key in ('ADMIN_PASSWORD','SERVER_PASSWORD','RCON_PASSWORD')}}
        for section,data in [('world',value['worldKey']),('game',value['game'])]:
            (keys/section).mkdir(parents=True)
            for key,text in data.items():(keys/section/key).write_text(text);(keys/section/key).chmod(0o600)
        fingerprint=hashlib.sha256(json.dumps(value,sort_keys=True,separators=(',',':')).encode()).hexdigest()
        updates={**credential,'RESTIC_REPOSITORY':repository,'RESTIC_PASSWORD':password,'RESTIC_CACHE_DIR':str(root/'cache'),'AWS_DEFAULT_REGION':'auto','LOBBY_INSTANCE_ID':identity,'LOBBY_KEYS_FINGERPRINT':fingerprint,'LOBBY_KEYS_DIR':str(keys),'LOBBY_WORK_DIR':str(work),'GOMAXPROCS':'2'}
        previous={key:os.environ.get(key) for key in updates};os.environ.update(updates)
        restored=False;cleaned=False
        try:
            result=module.backup();restored=result['verified'] is True
        finally:
            try:
                snapshots=json.loads(module.run(['restic','snapshots','--json']))
                if any(s.get('hostname')!='lobby-key-recovery' or identity not in s.get('tags',[]) for s in snapshots):raise ValueError('Foreign probe snapshots; cleanup refused')
                if snapshots:module.run(['restic','forget','--prune',*[s['id'] for s in snapshots]])
                else:module.run(['restic','prune'])
                cleaned=json.loads(module.run(['restic','snapshots','--json']))==[]
            finally:
                for key,old in previous.items():
                    if old is None:os.environ.pop(key,None)
                    else:os.environ[key]=old
    receipt={'roundtripVerified':restored,'testOnlyKeys':True,'temporaryScopedCredentials':True,'snapshotsPruned':cleaned,'publicResourcesCreated':False,'gameWorldsReadOrChanged':False,'emptyRepositoryMetadataMayRemain':True}
    print(json.dumps(receipt));return restored and cleaned

if __name__=='__main__':
    try:ok=probe()
    except Exception:raise SystemExit('Recovery-key probe failed; inspect only bounded receipts, never raw diagnostics')
    raise SystemExit(0 if ok else 1)
