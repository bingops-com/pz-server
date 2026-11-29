"""Exact-approved disposable purge rehearsal. No mutation without --apply.

Not a game or cold-recovery acceptance. Never targets an existing namespace,
world repository, shared binary repository or live gateway.
"""
import argparse
import base64
import json
from pathlib import Path
import re
import time
import uuid
from gaas.kube import Kube,job_state
from gaas.object_store import ObjectStore
from gaas.lobby_secrets import temporary
from gaas.purge import Purge,REQUEST,EXPECTED_UID
from gaas.runtime import Zomboid,names,UID_LABEL,WORLD_LABEL


def wait(check,seconds=300):
    deadline=time.monotonic()+seconds
    while time.monotonic()<deadline:
        result=check()
        if result:return result
        time.sleep(3)
    raise RuntimeError('Disposable acceptance timed out; preserve resources for review')


def validate(plan):
    identity=plan['instanceId'];uuid.UUID(identity)
    if str(uuid.UUID(identity))!=identity or plan['namespace']!='lobby-purge-'+identity[:8] or plan['roomName']!='i-'+identity.replace('-',''):raise ValueError('Unexpected disposable identity')
    root=plan['repositoryRoot']
    if not root.endswith('/lobby-lifecycle-acceptance/'+identity) or not re.fullmatch(r'[^\s@]+@sha256:[a-f0-9]{64}',plan['image']):raise ValueError('Disposable scope or immutable image is invalid')
    ObjectStore(root+'/worlds/'+identity+'/world',{})
    if plan['sourceNamespace']!='gaming' or plan['parentSecretRef']!='pz-r2-credentials':raise ValueError('Unexpected operator credential source')


def run(plan):
    validate(plan);kube=Kube('labprod');namespace=plan['namespace'];identity=plan['instanceId'];root=plan['repositoryRoot']
    if kube.get('namespace',namespace,namespace):raise ValueError('Disposable namespace already exists; never adopt or overwrite it')
    for other in kube.listing('gamerooms.gaming.bingops.com'):
        network=other['spec'].get('network',{})
        if set(network.get('nodePorts',{}).values()) & {32766,32767} or set(network.get('publicPorts',{}).values()) & {65000,65001}:raise ValueError('Disposable identities overlap another room allocation')
    secret=kube.get('secret',plan['parentSecretRef'],plan['sourceNamespace'])
    parent={k:base64.b64decode(v).decode() for k,v in secret['data'].items()}
    stores={kind:ObjectStore(repository,temporary(parent,repository,write=True)[0]) for kind,repository in {'world':root+'/worlds/'+identity+'/world','keys':root+'/keys/'+identity,'sentinel':root+'/sentinel'}.items()}
    for store in stores.values():
        if any(batch for batch in store.listing()) or any(batch for batch in store.listing(multipart=True)):raise ValueError('Disposable remote scope is not empty')
    # These trusted-driver fixtures are not game-issued leases. Actual expiry
    # handling is separately tested with signed credentials in the unit suite.
    for name,store in stores.items():
        store.request('PUT',store.prefix+'fixture',body=b'LOBBY_DISPOSABLE_PURGE_FIXTURE')
        if name!='sentinel':
            for key in ('config','keys/test-key','data/test-pack'):store.request('PUT',store.prefix+key,body=b'TEST_ONLY')
    namespace_obj=kube.create({'apiVersion':'v1','kind':'Namespace','metadata':{'name':namespace,'labels':{'lobby.bingo/disposable-acceptance':identity}}})
    room=kube.create({'apiVersion':'gaming.bingops.com/v1alpha1','kind':'GameRoom','metadata':{'name':plan['roomName'],'namespace':namespace,'labels':{'lobby.bingo/instance-id':identity}},'spec':{'game':'project-zomboid','gatewayRef':'isolated-purge-acceptance','state':'Suspended','version':'purge-acceptance-no-game','network':{'targetIP':'192.0.2.250','nodePorts':{'game':32766,'direct':32767},'publicPorts':{'game':65000,'direct':65001}},'serverCredentialsSecretRef':'lobby-game-'+identity.replace('-',''),'world':{'id':plan['roomName'],'serverName':plan['roomName'],'repository':root+'/worlds/'+identity+'/world','credentialsSecretRef':'lobby-world-'+identity.replace('-','')}}})
    uid=room['metadata']['uid'];request=str(uuid.uuid4());owner=[{'apiVersion':room['apiVersion'],'kind':'GameRoom','name':plan['roomName'],'uid':uid,'controller':True,'blockOwnerDeletion':True}]
    pvc=kube.create({'apiVersion':'v1','kind':'PersistentVolumeClaim','metadata':{'name':names(room)['volume'],'namespace':namespace,'labels':{WORLD_LABEL:plan['roomName'],UID_LABEL:uid}},'spec':{'accessModes':['ReadWriteOnce'],'storageClassName':'local-path','resources':{'requests':{'storage':'1Gi'}}}})
    job=kube.create({'apiVersion':'batch/v1','kind':'Job','metadata':{'name':'fixture-writer','namespace':namespace,'labels':{UID_LABEL:uid},'ownerReferences':owner},'spec':{'backoffLimit':0,'activeDeadlineSeconds':180,'template':{'metadata':{'labels':{UID_LABEL:uid,WORLD_LABEL:plan['roomName']}},'spec':{'restartPolicy':'Never','automountServiceAccountToken':False,'securityContext':{'runAsNonRoot':True,'runAsUser':1000,'runAsGroup':1000,'fsGroup':1000},'containers':[{'name':'fixture','image':plan['image'],'command':['python3','-c',"from pathlib import Path; p=Path('/data/TEST_ONLY'); p.write_bytes(b'fixture'*1024); assert p.read_bytes()==b'fixture'*1024"],'volumeMounts':[{'name':'data','mountPath':'/data'}],'securityContext':{'allowPrivilegeEscalation':False,'capabilities':{'drop':['ALL']}},'resources':{'requests':{'cpu':'50m','memory':'32Mi'},'limits':{'memory':'64Mi'}}}],'volumes':[{'name':'data','persistentVolumeClaim':{'claimName':pvc['metadata']['name']}}]}}}})
    def fixture_ready():
        state=job_state(kube.get('job',job['metadata']['name'],namespace))
        if state=='Failed':raise RuntimeError('Disposable fixture failed; preserve resources')
        return state=='Complete'
    wait(fixture_ready)
    # A foreign dependency in the same disposable namespace must survive purge.
    kube.create({'apiVersion':'v1','kind':'ConfigMap','metadata':{'name':'foreign-sentinel','namespace':namespace},'data':{'marker':'TEST_ONLY_KEEP'}})
    kube.patch('gamerooms.gaming.bingops.com',plan['roomName'],namespace,{'metadata':{'annotations':{REQUEST:request,EXPECTED_UID:uid}}})
    class ScopedKube:
        def __getattr__(self,key):return getattr(kube,key)
        def get(self,kind,name,ns):
            return secret if kind=='secret' and name==plan['parentSecretRef'] and ns==namespace else kube.get(kind,name,ns)
    settings={'enabled':True,'deletionEnabled':True,'parentSecretRef':plan['parentSecretRef'],'worldRepositoryBase':root+'/worlds','keyRepositoryBase':root+'/keys'}
    proxy=ScopedKube();coordinator=Purge(proxy,Zomboid(proxy,'.'),namespace,settings);phases=[]
    def completed():
        room=kube.get('gamerooms.gaming.bingops.com',plan['roomName'],namespace);phase=coordinator.reconcile(room,plan['image'])
        if not phases or phases[-1]!=phase:phases.append(phase);print(json.dumps({'phase':phase}),flush=True)
        return phase=='Deleted'
    wait(completed,600)
    if any(any(batch for batch in stores[kind].listing()) or any(batch for batch in stores[kind].listing(multipart=True)) for kind in ('world','keys')):raise ValueError('Disposable remote purge is incomplete')
    if stores['sentinel'].request('GET',stores['sentinel'].prefix+'fixture')!=b'LOBBY_DISPOSABLE_PURGE_FIXTURE' or not kube.get('configmap','foreign-sentinel',namespace):raise ValueError('Foreign sentinel was changed')
    # Cleanup is also part of the exact scope approved for this rehearsal.
    stores['sentinel'].request('DELETE',stores['sentinel'].prefix+'fixture')
    kube.call(['delete','--raw','/api/v1/namespaces/'+namespace,'-f','-'],{'apiVersion':'v1','kind':'DeleteOptions','preconditions':{'uid':namespace_obj['metadata']['uid']}})
    wait(lambda:kube.get('namespace',namespace,namespace) is None)
    return {'schemaVersion':1,'instanceId':identity,'namespace':namespace,'image':plan['image'],'phases':phases,'bothPrefixesEmpty':True,'foreignSentinelsPreserved':True,'workVolumeReclaimed':True,'disposableNamespaceRemoved':True,'liveGameTested':False,'priorGameLeaseExpiryTested':False,'multipartUploadSeeded':False}


def main():
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--plan',required=True,type=Path);parser.add_argument('--apply',action='store_true');parser.add_argument('--confirm-instance');parser.add_argument('--receipt',type=Path)
    args=parser.parse_args();plan=json.loads(args.plan.read_text());validate(plan)
    if not args.apply:print(json.dumps({'prepared':True,'instanceId':plan['instanceId'],'namespace':plan['namespace'],'existingWorldsExcluded':True}));return
    if args.confirm_instance!=plan['instanceId'] or not args.receipt or args.receipt.exists():raise ValueError('Exact confirmation and a fresh receipt path are required')
    value=run(plan)
    with args.receipt.open('x') as output:json.dump(value,output,indent=2);output.write('\n')

if __name__=='__main__':
    try:main()
    except Exception:raise SystemExit('Disposable acceptance interrupted; private diagnostics withheld; do not force cleanup')
