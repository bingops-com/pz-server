"""Disposable pod/R2 acceptance for new-world creation, verified backup and restore.

No GameRoom, Service, public DNS, NodePort or cloud gateway is created. All writes
are confined to the generated run namespace and a new Restic prefix.
"""
import base64
import json
import os
import secrets
import subprocess
import time
import uuid
from pathlib import Path
from gaas.kube import Kube,job_state
from gaas.lobby_secrets import temporary

ROOT=Path(__file__).resolve().parents[1]
STATE=ROOT/'.runtime'/os.environ.get('LOBBY_ACCEPTANCE_STATE','lobby-acceptance.json')
if STATE.parent.resolve()!=(ROOT/'.runtime').resolve() or STATE.suffix!='.json':raise ValueError('Private runtime state path required')

RUNNER=r'''
import hashlib,json,os,runpy,shutil,time
from pathlib import Path
config=json.loads(Path('/credentials/config.json').read_text());data=json.loads(Path('/credentials/data.json').read_text());mode=os.environ['MODE'];start=time.monotonic()
def env(which):
 for key in list(os.environ):
  if key.startswith('AWS_') or key=='RESTIC_PASSWORD':os.environ.pop(key,None)
 os.environ.update(data[which]);os.environ['RESTIC_REPOSITORY']=config[which+'Repository']
packaged=config.get('packaged',False)
helpers=runpy.run_path('/usr/local/bin/gaas-operation' if packaged else '/config/new-operation.py',run_name='acceptance')
os.environ.update({'GAAS_WORLD_ID':config['worldId'],'GAAS_SERVER_NAME':config['worldId'],'SERVER_NAME':config['worldId'],'GAAS_VERSION':'acceptance','GAAS_STEAM_BUILD_ID':config['release']['steamBuildId'],'GAAS_BINARY_REPOSITORY':config['release']['binaryRepository'],'GAAS_BINARY_SNAPSHOT':config['release']['binarySnapshot'],'RESTIC_CACHE_DIR':'/tmp/restic-cache','RESTIC_HOST':config['worldId'],'AWS_DEFAULT_REGION':'auto','GOMAXPROCS':'2','STEAM_EXPECTED_BUILD_ID':config['release']['steamBuildId'],'GAAS_START_SCRIPT':'/usr/local/bin/start-server' if packaged else '/config/new-start-server.sh',**data.get('game',{})})
def emit(**values):print('LOBBY_ACCEPTANCE_JSON='+json.dumps(values),flush=True)
try:
 if mode=='install':
  if shutil.disk_usage('/data').free<24*1024**3:raise RuntimeError('Insufficient filesystem headroom')
  env('binary');helpers['operate']('InstallRelease','acceptance-install',config['worldId']);emit(phase='binary-ready',seconds=time.monotonic()-start)
 elif mode=='cycle':
  env('world');helpers['operate']('InitializeWorld','acceptance-create',config['worldId']);emit(phase='new-world-ready',seconds=time.monotonic()-start)
  sentinel=Path('/data/Zomboid/Saves/Multiplayer')/config['worldId']/'lobby-acceptance.txt';sentinel.write_text(config['instanceId']);expected=hashlib.sha256(sentinel.read_bytes()).hexdigest()
  result=helpers['operate']('BackupStoppedWorld','acceptance-backup',config['worldId']);assert result['verified'];emit(phase='backup-restored-and-verified',seconds=time.monotonic()-start)
  shutil.rmtree('/data/Zomboid')
  os.environ['RESTIC_SNAPSHOT']=result['snapshot'];helpers['operate']('RestoreWorld','acceptance-restore',config['worldId']);assert hashlib.sha256(sentinel.read_bytes()).hexdigest()==expected
  if packaged:
   original_ready=helpers['create_world'].__globals__['rcon_ready']
   def checked_ready():
    if not original_ready():return False
    helpers['run'](['/usr/local/bin/game-readiness']);return True
   helpers['create_world'].__globals__['rcon_ready']=checked_ready;os.environ['GAAS_REQUIRE_WORLD_MARKER']='true'
  helpers['create_world'](Path('/data'));helpers['check_world'](Path('/data/Zomboid'));assert sentinel.read_text()==config['instanceId']
  emit(phase='cycle-complete',verified=True,newWorldStarted=True,worldRestored=True,restoredWorldStarted=True,packagedReadinessPassed=packaged,seconds=time.monotonic()-start)
 else:
  if os.environ.get('SKIP_WORLD_CLEANUP')=='true':emit(phase='cleanup-complete',snapshots=0,verified=True,worldNeverStarted=True);raise SystemExit(0)
  env('world');run=helpers['run'];snapshots=json.loads(run(['restic','snapshots','--json']))
  if any(s.get('hostname')!=config['worldId'] for s in snapshots):raise ValueError('Foreign snapshot; cleanup refused')
  if snapshots:run(['restic','forget','--prune',*[s['id'] for s in snapshots]])
  else:run(['restic','prune'])
  assert json.loads(run(['restic','snapshots','--json']))==[]
  emit(phase='cleanup-complete',snapshots=0,verified=True)
except Exception as error:
 emit(phase='failed',type=type(error).__name__);raise SystemExit(1)
'''


def setup(kube):
 if STATE.exists():return json.loads(STATE.read_text())
 identity=str(uuid.uuid4());tag=identity.replace('-','')[:10];namespace='lobby-accept-'+tag
 catalog=json.loads(kube.get('configmap','gaas-release-catalog','gaming')['data']['releases.json']);release=catalog[os.environ.get('LOBBY_ACCEPTANCE_RELEASE','pz-steam-26486687-r1')];packaged=os.environ.get('LOBBY_ACCEPTANCE_PACKAGED')=='true'
 source=kube.get('secret','pz-r2-credentials','gaming')['data'];parent={key:base64.b64decode(source[key]).decode() for key in ('AWS_ACCESS_KEY_ID','AWS_SECRET_ACCESS_KEY','RESTIC_PASSWORD')}
 repo=release['binaryRepository'].rsplit('/',1)[0]+'/lobby-accept-'+tag+'/world'
 world_key=secrets.token_urlsafe(32);world,_=temporary(parent,repo,write=True);binary,_=temporary(parent,release['binaryRepository'],write=False)
 config={'packaged':packaged,'instanceId':identity,'worldId':'i-'+identity.replace('-',''),'release':release,'worldRepository':repo,'binaryRepository':release['binaryRepository']}
 data={'world':{**world,'RESTIC_PASSWORD':world_key},'binary':{**binary,'RESTIC_PASSWORD':parent['RESTIC_PASSWORD']},'game':{key:secrets.token_urlsafe(24) for key in ('ADMIN_PASSWORD','SERVER_PASSWORD','RCON_PASSWORD')}}
 state={'namespace':namespace,'instanceId':identity,'repository':repo,'image':release['runtimeImage'],'packaged':packaged,'volumes':[]}
 STATE.parent.mkdir(parents=True,exist_ok=True);STATE.write_text(json.dumps(state,indent=2)+'\n');STATE.chmod(0o600)
 kube.create({'apiVersion':'v1','kind':'Namespace','metadata':{'name':namespace,'labels':{'app.kubernetes.io/name':'lobby-acceptance','lobby.bingo/run':tag,'pod-security.kubernetes.io/enforce':'restricted'}}})
 kube.create({'apiVersion':'v1','kind':'ResourceQuota','metadata':{'name':'bounded-acceptance','namespace':namespace},'spec':{'hard':{'requests.cpu':'2','limits.cpu':'8','requests.memory':'16Gi','limits.memory':'32Gi','requests.storage':'24Gi','persistentvolumeclaims':'1','count/jobs.batch':'3'}}})
 enc=lambda v:base64.b64encode(json.dumps(v).encode()).decode()
 for name,scoped in [('acceptance-world',{'world':data['world'],'game':data['game']}),('acceptance-binary',{'binary':data['binary']})]:
  kube.create({'apiVersion':'v1','kind':'Secret','metadata':{'name':name,'namespace':namespace},'type':'Opaque','data':{'config.json':enc(config),'data.json':enc(scoped)}})
 rendered=subprocess.run(['helm','template','lobby-private-test',str(ROOT/'charts/pz-server'),'--set','server.secret.existingSecret=acceptance-credentials','--set','server.ini.Public=false'],capture_output=True,text=True)
 if rendered.returncode:raise RuntimeError('Private configuration rendering failed')
 import yaml
 template=next(obj for obj in yaml.safe_load_all(rendered.stdout) if obj and obj['kind']=='ConfigMap')['data']
 template['runner.py']=RUNNER
 if not packaged:template.update({'new-operation.py':(ROOT/'docker/scripts/gaas-operation.py').read_text(),'new-start-server.sh':(ROOT/'docker/scripts/start-server.sh').read_text()})
 kube.create({'apiVersion':'v1','kind':'ConfigMap','metadata':{'name':'acceptance-code','namespace':namespace},'data':template})
 kube.create({'apiVersion':'v1','kind':'PersistentVolumeClaim','metadata':{'name':'world','namespace':namespace},'spec':{'accessModes':['ReadWriteOnce'],'storageClassName':'local-path','resources':{'requests':{'storage':'24Gi'}}}})
 return state


def job(kube,state,mode):
 namespace=state['namespace'];name='acceptance-'+mode
 existing=kube.get('job',name,namespace)
 if not existing:
  kube.create({'apiVersion':'batch/v1','kind':'Job','metadata':{'name':name,'namespace':namespace},'spec':{'backoffLimit':0,'activeDeadlineSeconds':1800,'template':{'spec':{'restartPolicy':'Never','automountServiceAccountToken':False,'securityContext':{'runAsNonRoot':True,'runAsUser':1000,'runAsGroup':1000,'fsGroup':1000,'seccompProfile':{'type':'RuntimeDefault'}},'containers':[{'name':'acceptance','image':state['image'],'command':['python3','/config/runner.py'],'env':[{'name':'MODE','value':mode},{'name':'SKIP_WORLD_CLEANUP','value':str(mode=='cleanup' and kube.get('job','acceptance-cycle',namespace) is None).lower()}],'resources':{'requests':{'cpu':'1','memory':'8Gi'},'limits':{'cpu':'4','memory':'16Gi'}},'securityContext':{'allowPrivilegeEscalation':False,'capabilities':{'drop':['ALL']}},'volumeMounts':[{'name':'world','mountPath':'/data'},{'name':'code','mountPath':'/config','readOnly':True},{'name':'credentials','mountPath':'/credentials','readOnly':True}]}],'volumes':[{'name':'world','persistentVolumeClaim':{'claimName':'world'}},{'name':'code','configMap':{'name':'acceptance-code'}},{'name':'credentials','secret':{'secretName':'acceptance-binary' if mode=='install' else 'acceptance-world','defaultMode':288}}]}}}})
 deadline=time.monotonic()+1900;printed=set()
 while time.monotonic()<deadline:
  obj=kube.get('job',name,namespace);status=job_state(obj)
  try:records=[json.loads(line.split('=',1)[1]) for line in kube.logs(name,namespace).splitlines() if line.startswith('LOBBY_ACCEPTANCE_JSON=')]
  except RuntimeError:records=[]
  for value in records:
   key=json.dumps(value)
   if key not in printed:print(key,flush=True);printed.add(key)
  if status in ('Complete','Failed'):return status,records
  time.sleep(3)
 raise RuntimeError('Acceptance timed out; resume from the saved run state')


def main():
 kube=Kube('labprod');state=setup(kube);namespace=state['namespace'];print(json.dumps({'namespace':namespace,'publicResources':False}),flush=True)
 obj=kube.get('namespace',namespace,'default')
 if not obj or obj['metadata'].get('labels',{}).get('lobby.bingo/run')!=state['instanceId'].replace('-','')[:10]:raise ValueError('Namespace ownership mismatch')
 installed,install_records=job(kube,state,'install')
 cycle,records=job(kube,state,'cycle') if installed=='Complete' else ('Failed',install_records)
 cleanup,cleanup_records=job(kube,state,'cleanup')
 if cleanup!='Complete':raise RuntimeError('Scoped cleanup not complete; preserve namespace and state for recovery')
 pvc=kube.get('pvc','world',namespace);volume=(pvc or {}).get('spec',{}).get('volumeName')
 kube.delete('namespace',namespace,'default')
 deadline=time.monotonic()+180
 while time.monotonic()<deadline:
  if kube.get('namespace',namespace,'default') is None and (not volume or kube.get('pv',volume,'default') is None):break
  time.sleep(2)
 else:raise RuntimeError('Namespace/PV cleanup still pending')
 receipt={'runtimeImage':state['image'],'packagedExecutables':state.get('packaged',False),'cyclePassed':cycle=='Complete','installRecords':install_records,'records':records,'cleanup':cleanup_records,'namespaceDeleted':True,'pvReclaimed':True,'publicResourcesCreated':False,'retiredWorldReadOrChanged':False}
 STATE.with_name(STATE.stem+'-receipt.json').write_text(json.dumps(receipt,indent=2)+'\n');print(json.dumps({'acceptancePassed':receipt['cyclePassed'],'cleanupVerified':True}),flush=True)
 return receipt['cyclePassed']

if __name__=='__main__':
 try:ok=main()
 except (RuntimeError,ValueError,KeyError,OSError):raise SystemExit('Acceptance incomplete; inspect saved state and bounded metric records only')
 raise SystemExit(0 if ok else 1)
