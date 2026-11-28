#!/usr/bin/env python3
"""Archive only this instance's recovery keys; never emit key/object contents."""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile


def run(args):
    result=subprocess.run(args,capture_output=True,text=True)
    if result.returncode:raise RuntimeError('Recovery archive operation failed')
    return result.stdout


def backup():
    os.umask(0o077)
    identity=os.environ['LOBBY_INSTANCE_ID']
    if not re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}',identity):raise ValueError('Invalid instance identity')
    keys=Path(os.environ.get('LOBBY_KEYS_DIR','/run/keys'));work=Path(os.environ.get('LOBBY_WORK_DIR','/work'));work.mkdir(parents=True,exist_ok=True)
    value={'instanceId':identity,'worldKey':{'RESTIC_PASSWORD':(keys/'world/RESTIC_PASSWORD').read_text()},'game':{k:(keys/'game'/k).read_text() for k in ('ADMIN_PASSWORD','SERVER_PASSWORD','RCON_PASSWORD')}}
    payload=json.dumps(value,sort_keys=True,separators=(',',':')).encode();fingerprint=hashlib.sha256(payload).hexdigest()
    if fingerprint!=os.environ['LOBBY_KEYS_FINGERPRINT']:raise ValueError('Recovery key identity changed')
    artifact=work/'recovery.json';artifact.write_bytes(payload);artifact.chmod(0o600)
    try:
        try:run(['restic','init'])
        except RuntimeError:run(['restic','cat','config'])
        output=run(['restic','backup',str(artifact),'--host','lobby-key-recovery','--tag',identity,'--json'])
        summary=next(json.loads(line) for line in output.splitlines() if json.loads(line).get('message_type')=='summary')
        snapshots=json.loads(run(['restic','snapshots','--json',summary['snapshot_id']]))
        if len(snapshots)!=1:raise ValueError('Ambiguous recovery archive')
        snapshot=snapshots[0]['id']
        with tempfile.TemporaryDirectory(prefix='verify-',dir=work) as target:
            run(['restic','restore',snapshot,'--target',target,'--include',str(artifact),'--quiet'])
            restored=Path(target)/str(artifact).lstrip('/')
            if restored.read_bytes()!=payload:raise ValueError('Recovery archive verification failed')
        return {'instanceId':identity,'fingerprint':fingerprint,'snapshot':snapshot,'verified':True}
    finally:artifact.unlink(missing_ok=True)

if __name__=='__main__':
    try:value=backup()
    except Exception:raise SystemExit('Recovery-key archive failed; private diagnostics withheld')
    print('LOBBY_KEYS_JSON='+json.dumps(value))
