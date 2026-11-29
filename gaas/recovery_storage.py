"""Private, read-only recovery metadata access, independent of Kubernetes status."""
import base64
import hashlib
import hmac
import json
import os
import re
import subprocess
import tempfile
from gaas.object_store import ObjectStore
from gaas.lobby_secrets import temporary


def restic(repository,password,credentials,args):
    with tempfile.TemporaryDirectory(prefix='lobby-recovery-') as cache:
        env={k:v for k,v in os.environ.items() if k in ('PATH','LANG','SSL_CERT_FILE','SSL_CERT_DIR')}
        env.update(credentials,RESTIC_REPOSITORY=repository,RESTIC_PASSWORD=password,RESTIC_CACHE_DIR=cache,AWS_DEFAULT_REGION='auto',GOMAXPROCS='2')
        result=subprocess.run(['restic','--no-lock','--no-cache',*args],env=env,capture_output=True,timeout=45)
        if result.returncode or len(result.stdout)>1048576:raise RuntimeError('Private recovery read failed')
        return result.stdout


def repository_exists(repository,parent):
    credentials,_=temporary(parent,repository,write=False)
    store=ObjectStore(repository,credentials)
    return store.exists(store.prefix+'config')


def recover_keys(parent,repository,world_repository,identity,allow_new=False):
    if not repository_exists(repository,parent):
        if allow_new and not repository_exists(world_repository,parent):return None
        raise ValueError('Established instance recovery archive is missing')
    credentials,_=temporary(parent,repository,write=False)
    password=hmac.new(parent['RESTIC_PASSWORD'].encode(),('lobby-key-recovery:'+identity).encode(),hashlib.sha256).hexdigest()
    snapshots=json.loads(restic(repository,password,credentials,['snapshots','--json','--tag',identity]))
    if not isinstance(snapshots,list) or not snapshots:raise ValueError('Recovery archive has no instance snapshot')
    latest=max(snapshots,key=lambda s:s.get('time',''));snapshot=latest.get('id')
    if not re.fullmatch(r'[a-f0-9]{64}',snapshot or ''):raise ValueError('Recovery archive snapshot identity is incomplete')
    payload=json.loads(restic(repository,password,credentials,['dump',snapshot,'/work/recovery.json']))
    if set(payload)!={'instanceId','worldKey','game'} or payload['instanceId']!=identity or set(payload['worldKey'])!={'RESTIC_PASSWORD'} or set(payload['game'])!={'ADMIN_PASSWORD','SERVER_PASSWORD','RCON_PASSWORD'}:
        raise ValueError('Recovery archive does not belong to the instance')
    if any(not isinstance(v,str) or not 24<=len(v)<=256 for section in ('worldKey','game') for v in payload[section].values()):raise ValueError('Invalid recovered key format')
    if repository_exists(world_repository,parent):
        world_credentials,_=temporary(parent,world_repository,write=False)
        # Prove that the recovered key can authenticate the actual world repo.
        json.loads(restic(world_repository,payload['worldKey']['RESTIC_PASSWORD'],world_credentials,['snapshots','--json']))
    return payload
