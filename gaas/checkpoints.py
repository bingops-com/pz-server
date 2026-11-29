"""Rebuild a trusted recovery catalogue using only durable encrypted objects."""
from datetime import datetime
import base64
import hashlib
import hmac
import json
from pathlib import Path
import re
import runpy
from gaas.recovery_storage import restic,repository_exists
from gaas.lobby_secrets import temporary

contract=runpy.run_path(str(Path(__file__).resolve().parents[1]/'docker/scripts/lobby_checkpoint.py'))


def read_secret(kube,name,namespace):
    value=kube.get('secret',name,namespace)
    if not value:raise ValueError('Recovery key is unavailable')
    return {k:base64.b64decode(v).decode() for k,v in value['data'].items()}


def exact_snapshot(repository,password,credentials,identity,protected=False):
    if not re.fullmatch(r'[a-f0-9]{64}',identity or ''):raise ValueError('Complete immutable snapshot required')
    entries=json.loads(restic(repository,password,credentials,['snapshots','--json',identity]))
    if len(entries)!=1 or entries[0].get('id')!=identity or protected and 'lobby-protected' not in entries[0].get('tags',[]):raise ValueError('Required immutable recovery snapshot is unavailable')
    return entries[0]


def load(kube,room,release,namespace,settings,*,require=True):
    identity=room['metadata']['labels']['lobby.bingo/instance-id'];world=room['spec']['world'];repository=world['repository']
    parent=read_secret(kube,settings['parentSecretRef'],namespace)
    if not repository_exists(repository,parent):
        if require:raise ValueError('Recovery repository is unavailable')
        return None
    key=read_secret(kube,'lobby-key-'+identity.replace('-',''),namespace)['RESTIC_PASSWORD'];credentials,_=temporary(parent,repository,write=False)
    entries=json.loads(restic(repository,key,credentials,['snapshots','--json','--tag','lobby-recovery,'+identity]))
    if not entries:
        if require:raise ValueError('No committed recovery point is available')
        # An existing world without a catalogue must never become a new empty one.
        if json.loads(restic(repository,key,credentials,['snapshots','--json'])):raise ValueError('Existing world requires an explicit recovery migration')
        return None
    latest=max(entries,key=lambda e:datetime.fromisoformat(e['time'].replace('Z','+00:00')).timestamp())
    if not {'lobby-recovery','lobby-protected',identity}.issubset(set(latest.get('tags',[]))):raise ValueError('Recovery catalogue is not protected')
    paths=latest.get('paths',[])
    if len(paths)!=1 or not re.fullmatch(r'/data/\.gaas-point-[a-zA-Z0-9_-]+/recovery-point\.json',paths[0]):raise ValueError('Unexpected recovery catalogue path')
    point=json.loads(restic(repository,key,credentials,['dump',latest['id'],paths[0]]));contract['validate'](point,identity,world['id'])
    if point['release']['version']!=room['spec']['version']:raise ValueError('Recovery requires the saved game version')
    exact_snapshot(repository,key,credentials,point['data']['snapshotId'],protected=True)
    profile=json.loads(restic(repository,key,credentials,['dump',point['data']['snapshotId'],'/data/Zomboid/.lobby-profile.json']))
    contract['validate_profile'](profile,identity,world['id'],room['spec']['version'],release)
    if contract['digest'](profile)!=point['configuration']['sha256'] or any(point['release'][a]!=profile['release'][b] for a,b in [('runtimeImage','runtimeImage'),('steamBuild','steamBuildId'),('binarySnapshot','binarySnapshot')]):raise ValueError('Recovery configuration or release mismatch')
    # Release of local data requires all independent recovery dependencies now.
    archive=settings['keyRepositoryBase'].rstrip('/')+'/'+identity
    archive_key=hmac.new(parent['RESTIC_PASSWORD'].encode(),('lobby-key-recovery:'+identity).encode(),hashlib.sha256).hexdigest();archive_credentials,_=temporary(parent,archive,write=False)
    exact_snapshot(archive,archive_key,archive_credentials,point['keys']['archiveVersion'])
    binary=release['binaryRepository'];binary_credentials,_=temporary(parent,binary,write=False)
    exact_snapshot(binary,parent['RESTIC_PASSWORD'],binary_credentials,point['release']['binarySnapshot'])
    return {'point':point,'catalogSnapshot':latest['id'],'catalogPath':paths[0],'profile':profile}
