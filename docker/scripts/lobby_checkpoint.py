"""Shared private checkpoint/profile contract for the runtime and controller."""
from datetime import datetime, timezone
import hashlib
import json
import re
import uuid

HEX=re.compile(r'[a-f0-9]{64}')
ID=re.compile(r'[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}')


def canonical(value):return json.dumps(value,sort_keys=True,separators=(',',':')).encode()
def digest(value):return hashlib.sha256(canonical(value)).hexdigest()
def timestamp():return datetime.now(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00','Z')
def require(value,message):
    if not value:raise ValueError(message)
def identifier(value):return isinstance(value,str) and bool(ID.fullmatch(value))
def full_hash(value):return isinstance(value,str) and bool(HEX.fullmatch(value))


def validate_profile(profile,instance,world,version=None,release=None):
    require(isinstance(profile,dict),'Invalid recovery profile')
    require(set(profile)=={'schemaVersion','instanceId','worldId','serverName','version','release'},'Incomplete recovery profile')
    require(profile['schemaVersion']==1 and profile['instanceId']==instance and profile['worldId']==world and profile['serverName']==world,'Recovery profile identity mismatch')
    entry=profile['release']
    require(isinstance(entry,dict) and entry.get('operationProtocol')==1 and entry.get('healthProtocol')==1 and entry.get('recoveryProtocol')==1,'Unsupported recovery release')
    require(re.fullmatch(r'ghcr\.io/bingops-com/pz-server@sha256:[a-f0-9]{64}',entry.get('runtimeImage','')) and full_hash(entry.get('binarySnapshot')) and re.fullmatch(r'[0-9]{1,20}',entry.get('steamBuildId','')),'Incomplete immutable recovery release')
    require(isinstance(entry.get('binaryRepository'),str) and entry['binaryRepository'].startswith('s3:https://'),'Missing recovery artifact repository')
    values=entry.get('chartValues',{});require(isinstance(values,dict) and isinstance(values.get('server',{}),dict),'Invalid recovery configuration')
    ini=values.get('server',{}).get('ini',{});require(isinstance(ini,dict),'Invalid recovery settings')
    require(not ini.get('Mods') and not ini.get('WorkshopItems'),'Mods require a recoverable dependency catalogue')
    if version is not None:require(profile['version']==version,'Recovery version differs from requested release')
    if release is not None:require(entry==release,'Immutable release configuration differs from its checkpoint')
    return profile


def validate(point,instance,world,now=None):
    require(isinstance(point,dict) and set(point)=={'schemaVersion','id','instanceId','worldId','createdAt','capturedAt','provenance','data','release','configuration','dependencies','keys','validation'},'Incomplete recovery point')
    require(point['schemaVersion']==1 and identifier(point['id']) and point['instanceId']==instance and identifier(instance) and point['worldId']==world=='i-'+instance.replace('-',''),'Recovery identity mismatch')
    require(all(isinstance(point[x],dict) for x in ('provenance','data','release','configuration','keys','validation')),'Invalid recovery structure')
    require(all(isinstance(point[x],str) for x in ('createdAt','capturedAt')) and isinstance(point['validation'].get('checkedAt'),str),'Invalid recovery timestamp')
    p,d,r,c,k,v=(point[x] for x in ('provenance','data','release','configuration','keys','validation'))
    require(set(p)=={'requestId','roomUid','generation','runtimeUid'} and all(identifier(p[x]) for x in ('requestId','roomUid','runtimeUid')) and type(p['generation']) is int and p['generation']>0,'Invalid recovery provenance')
    require(set(d)=={'repositoryRef','snapshotId','path'} and d['repositoryRef']=='world/'+instance and full_hash(d['snapshotId']) and d['path']=='data/Zomboid','Invalid recovery snapshot')
    require(set(r)=={'game','version','steamBuild','runtimeImage','binarySnapshot'} and r['game']=='project-zomboid' and re.fullmatch(r'[a-z0-9][a-z0-9.-]{0,127}',r['version']) and re.fullmatch(r'[0-9]{1,20}',r['steamBuild']) and full_hash(r['binarySnapshot']) and re.fullmatch(r'ghcr\.io/bingops-com/pz-server@sha256:[a-f0-9]{64}',r['runtimeImage']),'Invalid recovery release')
    require(set(c)=={'sha256','serverName'} and full_hash(c['sha256']) and c['serverName']==world,'Invalid recovery configuration')
    require(point['dependencies']==[],'Recoverable mods are not supported by this adapter')
    require(set(k)=={'worldKeyRef','archiveVersion'} and k['worldKeyRef']=='lobby-key-'+instance.replace('-','') and full_hash(k['archiveVersion']),'Invalid recovery keys')
    require(set(v)=={'level','checkedAt','snapshotId','integrity','restored','worldChecks','cleanStop','booted'} and v['level'] in ('restore_verified','boot_verified') and v['snapshotId']==d['snapshotId'] and all(v[x] is True for x in ('integrity','restored','worldChecks','cleanStop')) and type(v['booted']) is bool and (v['level']!='boot_verified' or v['booted']),'Recovery is not verified')
    require(all(isinstance(r[x],str) for x in ('version','steamBuild','runtimeImage','binarySnapshot')),'Invalid recovery release types')
    captured,created,checked=(datetime.fromisoformat(x.replace('Z','+00:00')).timestamp() for x in (point['capturedAt'],point['createdAt'],v['checkedAt']))
    current=datetime.now(timezone.utc).timestamp() if now is None else now
    require(captured<=created<=checked<=current+5,'Recovery timeline mismatch')
    return point


def make(env,profile,snapshot,captured,verified):
    instance=env['GAAS_INSTANCE_ID'];world=env['GAAS_WORLD_ID'];validate_profile(profile,instance,world,env['GAAS_VERSION'])
    release=profile['release'];request=env['GAAS_APPLICATION_REQUEST_ID']
    point={'schemaVersion':1,'id':str(uuid.uuid5(uuid.UUID(request),snapshot)),'instanceId':instance,'worldId':world,'createdAt':verified,'capturedAt':captured,
      'provenance':{'requestId':request,'roomUid':env['GAAS_ROOM_UID'],'generation':int(env['GAAS_GENERATION']),'runtimeUid':env['GAAS_RUNTIME_UID']},
      'data':{'repositoryRef':'world/'+instance,'snapshotId':snapshot,'path':'data/Zomboid'},
      'release':{'game':'project-zomboid','version':profile['version'],'steamBuild':release['steamBuildId'],'runtimeImage':release['runtimeImage'],'binarySnapshot':release['binarySnapshot']},
      'configuration':{'sha256':digest(profile),'serverName':profile['serverName']},'dependencies':[],
      'keys':{'worldKeyRef':'lobby-key-'+instance.replace('-',''),'archiveVersion':env['GAAS_KEY_ARCHIVE_SNAPSHOT']},
      'validation':{'level':'restore_verified','checkedAt':verified,'snapshotId':snapshot,'integrity':True,'restored':True,'worldChecks':True,'cleanStop':True,'booted':False}}
    return validate(point,instance,world)

# Invalid decrypted data is a bounded validation failure, never a controller crash.
_validate_profile=validate_profile
_validate=validate

def validate_profile(*args,**kwargs):
    try:return _validate_profile(*args,**kwargs)
    except (TypeError,KeyError,AttributeError,OverflowError):raise ValueError('Malformed recovery profile') from None

def validate(*args,**kwargs):
    try:
        point=_validate(*args,**kwargs)
        require(all(re.fullmatch(r'\d{4}-\d\d-\d\dT.*Z',x) for x in (point['capturedAt'],point['createdAt'],point['validation']['checkedAt'])),'Recovery timestamps must be UTC')
        return point
    except (TypeError,KeyError,AttributeError,OverflowError):raise ValueError('Malformed recovery point') from None
