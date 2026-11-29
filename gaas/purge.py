"""Explicit owner-requested purge, separate from preservation on normal stop."""
from datetime import datetime, timezone
import base64
import copy
import hashlib
import json
import re
import time
from gaas.kube import job_state, receipt
from gaas.lobby_secrets import LobbySecrets
from gaas.runtime import names, UID_LABEL, WORLD_LABEL

REQUEST='lobby.bingo/delete-request'
EXPECTED_UID='lobby.bingo/delete-room-uid'
UUID=re.compile(r'[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}')


def stamp():return datetime.now(timezone.utc).isoformat().replace('+00:00','Z')


def scope(room,namespace,settings):
    meta=room['metadata'];identity=meta.get('labels',{}).get('lobby.bingo/instance-id');world=room['spec']['world']
    if not isinstance(identity,str) or not UUID.fullmatch(identity):raise ValueError('Invalid deletion instance')
    compact=identity.replace('-','');request=meta.get('annotations',{}).get(REQUEST)
    if not UUID.fullmatch(request or '') or not UUID.fullmatch(meta.get('uid','')) or meta['annotations'].get(EXPECTED_UID)!=meta['uid']:
        raise ValueError('Deletion is not bound to this resource incarnation')
    repositories={'world':settings['worldRepositoryBase'].rstrip('/')+'/'+identity+'/world','keys':settings['keyRepositoryBase'].rstrip('/')+'/'+identity}
    if meta['namespace']!=namespace or meta['name']!='i-'+compact or room['spec']['state']!='Suspended' or world['id']!='i-'+compact or world['serverName']!=world['id'] or world['repository']!=repositories['world'] or world['credentialsSecretRef']!='lobby-world-'+compact or room['spec']['serverCredentialsSecretRef']!='lobby-game-'+compact:
        raise ValueError('Deletion scope does not match the instance')
    return identity,request,repositories


class Purge:
    def __init__(self,kube,runtime,namespace,settings):self.kube,self.runtime,self.namespace,self.settings=kube,runtime,namespace,settings

    def owned(self,obj,room):
        if obj and (obj['metadata'].get('labels',{}).get(UID_LABEL)!=room['metadata']['uid'] or not any(r.get('uid')==room['metadata']['uid'] and r.get('kind')=='GameRoom' for r in obj['metadata'].get('ownerReferences',[]))):
            raise ValueError('Refusing to change a foreign deletion dependency')
        return obj

    def healthy_nodes(self,proof):
        for name,uid in proof.get('nodes',{}).items():
            node=self.kube.get('node',name,self.namespace)
            if not node or node['metadata']['uid']!=uid or not any(c.get('type')=='Ready' and c.get('status')=='True' for c in node.get('status',{}).get('conditions',[])):
                raise ValueError('A previous storage writer is not safely excluded')

    def update(self,room,proof,phase):
        status=dict(room.get('status',{}),deletion=proof,phase=phase,message='',health=None,backup=None,recoveryPoint=None,observedGeneration=room['metadata']['generation'],gatewayRequired=False,worldReady=False,runtimePresent=bool(self.runtime.world_users(room)),volumePresent=self.kube.get('pvc',proof['volume']['name'],self.namespace) is not None)
        if status!=room.get('status',{}):self.kube.patch('gamerooms.gaming.bingops.com',room['metadata']['name'],self.namespace,{'status':status},status=True)
        return phase

    def reconcile(self,room,image):
        identity,request,repositories=scope(room,self.namespace,self.settings);compact=identity.replace('-','');n=names(room)
        broker=LobbySecrets(self.kube,self.namespace,self.settings)
        proof=copy.deepcopy(room.get('status',{}).get('deletion') or {})
        if proof:
            if proof.get('requestId')!=request or proof.get('roomUid')!=room['metadata']['uid']:raise ValueError('Deletion proof identity changed')
            if proof.get('complete') is True:return self.update(room,proof,'Deleted')
            self.healthy_nodes(proof)
        else:
            pvc=self.kube.get('pvc',n['volume'],self.namespace);pv=None;nodes={}
            if pvc:
                if pvc['metadata'].get('labels',{}).get(WORLD_LABEL)!=room['spec']['world']['id']:raise ValueError('Foreign world volume')
                if pvc.get('spec',{}).get('volumeName'):
                    pv=self.kube.get('pv',pvc['spec']['volumeName'],self.namespace)
                    if not pv or pv.get('spec',{}).get('claimRef',{}).get('uid')!=pvc['metadata']['uid'] or pv['spec'].get('persistentVolumeReclaimPolicy')!='Delete':raise ValueError('World volume reclamation is not verifiable')
                    affinity=pv['spec'].get('nodeAffinity',{}).get('required',{}).get('nodeSelectorTerms',[])
                    hosts={h for term in affinity for match in term.get('matchExpressions',[]) if match.get('key')=='kubernetes.io/hostname' and match.get('operator')=='In' for h in match.get('values',[])}
                    if len(hosts)!=1:raise ValueError('Deletion requires a known local-storage node')
                    nodes_found=self.kube.listing('nodes',labels='kubernetes.io/hostname='+next(iter(hosts)))
                    if len(nodes_found)!=1:raise ValueError('Storage node identity is unknown')
                    node=nodes_found[0];nodes[node['metadata']['name']]=node['metadata']['uid']
            for pod in self.runtime.world_users(room):
                name=pod.get('spec',{}).get('nodeName')
                if name:
                    node=self.kube.get('node',name,self.namespace)
                    if not node:raise ValueError('Previous writer node is unknown')
                    nodes[name]=node['metadata']['uid']
            expiry=int(time.time())
            for name in ('lobby-world-'+compact,'lobby-recovery-'+compact):
                credential=broker.existing(name,identity)
                if credential and 'AWS_SESSION_TOKEN' in credential.get('data',{}):
                    value=credential['metadata'].get('annotations',{}).get('lobby.bingo/expires-at')
                    if not value or not str(value).isdigit():raise ValueError('Previous storage access expiry is unknown')
                    token=base64.b64decode(credential['data']['AWS_SESSION_TOKEN']).decode()
                    if not token.startswith('jwt/'):token=base64.b64decode(token).decode()
                    if not token.startswith('jwt/'):raise ValueError('Previous storage credential cannot be expired safely')
                    segment=token[4:].split('.')[1];claims=json.loads(base64.urlsafe_b64decode(segment+'='*(-len(segment)%4)))
                    if not isinstance(claims.get('exp'),int):raise ValueError('Previous access expiry is missing')
                    expiry=max(expiry,int(value)+30,claims['exp']+30)
            proof={'schemaVersion':1,'instanceId':identity,'requestId':request,'roomUid':room['metadata']['uid'],'startedAt':stamp(),'accessNotBefore':expiry,'nodes':nodes,'volume':{'name':n['volume'],'uid':pvc['metadata']['uid'] if pvc else None,'pvName':pv['metadata']['name'] if pv else None,'pvUid':pv['metadata']['uid'] if pv else None},'storage':{}}
            self.healthy_nodes(proof)
            if not self.settings.get('enabled') or not self.settings.get('deletionEnabled'):raise ValueError('Permanent deletion is disabled')
            return self.update(room,proof,'Deleting')

        if not self.settings.get('enabled') or not self.settings.get('deletionEnabled'):raise ValueError('Permanent deletion is disabled')

        # Freeze controllers before observing quiescence; never force-delete a writer.
        for kind,name in [('cronjob',n['backup']),('statefulset',n['server'])]:
            obj=self.owned(self.kube.get(kind,name,self.namespace),room)
            if obj:
                desired={'suspend':True} if kind=='cronjob' else {'replicas':0}
                if any(obj['spec'].get(k)!=v for k,v in desired.items()):
                    self.kube.patch(kind,name,self.namespace,{'metadata':{'uid':obj['metadata']['uid'],'resourceVersion':obj['metadata']['resourceVersion']},'spec':desired})
                    return self.update(room,proof,'Deleting')
                self.kube.delete_uid(obj)
                return self.update(room,proof,'Deleting')
        if self.runtime.world_users(room) or self.runtime.active_jobs(room) or self.runtime.controller_conflict(room):return self.update(room,proof,'Deleting')
        for job in self.kube.listing('jobs',self.namespace,'lobby.bingo/instance-id='+identity):
            if job_state(job)=='Pending':return self.update(room,proof,'Deleting')
        proof['runtimeStopped']=True
        if time.time()<proof['accessNotBefore']:return self.update(room,proof,'ClosingAccess')

        # Expired prior leases cannot recreate a deleted world. New leases are purge-only.
        for kind in ('world','keys'):
            if proof['storage'].get(kind,{}).get('empty') is True:continue
            secret='lobby-purge-'+kind+'-'+compact
            parent_obj=self.kube.get('secret',self.settings['parentSecretRef'],self.namespace)
            if not parent_obj:raise ValueError('Deletion storage access unavailable')
            parent={k:base64.b64decode(v).decode() for k,v in parent_obj['data'].items()}
            broker.lease(secret,parent,repositories[kind],'unused-for-purge',identity,write=True)
            job_name='lobby-purge-'+kind+'-'+hashlib.sha256((identity+request).encode()).hexdigest()[:24]
            job=self.kube.get('job',job_name,self.namespace)
            if job is None:
                self.kube.create(self.job(room,image,identity,request,kind,job_name,secret,repositories[kind]))
                return self.update(room,proof,'Purging')
            self.owned(job,room)
            if job_state(job)=='Failed':raise ValueError('Instance storage purge failed')
            if job_state(job)!='Complete':return self.update(room,proof,'Purging')
            result=receipt(self.kube.logs(job_name,self.namespace),'LOBBY_PURGE_JSON=')
            if any(result.get(k)!=v for k,v in {'schemaVersion':1,'instanceId':identity,'requestId':request,'roomUid':room['metadata']['uid'],'kind':kind,'empty':True}.items()):raise ValueError('Purge receipt does not match this request')
            proof['storage'][kind]=result
            return self.update(room,proof,'Purging')

        volume=proof['volume'];pvc=self.kube.get('pvc',volume['name'],self.namespace)
        if pvc:
            if not volume['uid'] or pvc['metadata']['uid']!=volume['uid']:raise ValueError('World volume was replaced during deletion')
            if pvc.get('spec',{}).get('volumeName')!=volume['pvName']:raise ValueError('World volume binding changed during deletion')
            if volume['pvName']:
                pv=self.kube.get('pv',volume['pvName'],self.namespace)
                if not pv or pv['metadata']['uid']!=volume['pvUid'] or pv.get('spec',{}).get('claimRef',{}).get('uid')!=volume['uid'] or pv['spec'].get('persistentVolumeReclaimPolicy')!='Delete':raise ValueError('Physical world reclamation is no longer verifiable')
            self.kube.delete_uid(pvc);return self.update(room,proof,'RemovingInstance')
        if volume['pvName']:
            pv=self.kube.get('pv',volume['pvName'],self.namespace)
            if pv:
                if pv['metadata']['uid']!=volume['pvUid']:raise ValueError('Storage allocation was replaced during deletion')
                return self.update(room,proof,'RemovingInstance')
        # Remove exact-owned resources and credentials only after storage is empty.
        dependencies=[]
        for kind in ('statefulsets','cronjobs','jobs','services','configmaps'):
            dependencies.extend(self.owned(obj,room) for obj in self.kube.listing(kind,self.namespace,UID_LABEL+'='+room['metadata']['uid']))
        for job in self.kube.listing('jobs',self.namespace,'lobby.bingo/instance-id='+identity):
            if not job['metadata']['name'].startswith('lobby-key-backup-'+compact[:16]+'-'):raise ValueError('Unknown instance archive dependency')
            dependencies.append(job)
        for prefix in ('key','game','connection','world','recovery','purge-world','purge-keys'):
            obj=broker.existing('lobby-'+prefix+'-'+compact,identity)
            if obj:dependencies.append(obj)
        if dependencies:
            self.kube.delete_uid(dependencies[0]);return self.update(room,proof,'RemovingInstance')
        proof.update(complete=True,completedAt=stamp(),runtimeAbsent=True,volumeAbsent=True,dependenciesAbsent=True,accessExpired=True)
        return self.update(room,proof,'Deleted')

    def job(self,room,image,identity,request,kind,name,secret,repository):
        if not re.fullmatch(r'[^\s@]+@sha256:[a-f0-9]{64}',image or ''):raise ValueError('Immutable deletion image required')
        env={'LOBBY_INSTANCE_ID':identity,'LOBBY_DELETE_REQUEST':request,'LOBBY_ROOM_UID':room['metadata']['uid'],'LOBBY_PURGE_KIND':kind,'LOBBY_PURGE_REPOSITORY':repository}
        return {'apiVersion':'batch/v1','kind':'Job','metadata':{'name':name,'namespace':self.namespace,'labels':{UID_LABEL:room['metadata']['uid']},'ownerReferences':[{'apiVersion':room['apiVersion'],'kind':'GameRoom','name':room['metadata']['name'],'uid':room['metadata']['uid'],'controller':True,'blockOwnerDeletion':True}]},'spec':{'backoffLimit':0,'activeDeadlineSeconds':7200,'template':{'metadata':{'labels':{UID_LABEL:room['metadata']['uid']}},'spec':{'restartPolicy':'Never','automountServiceAccountToken':False,'securityContext':{'runAsNonRoot':True,'runAsUser':1000,'runAsGroup':1000,'seccompProfile':{'type':'RuntimeDefault'}},'containers':[{'name':'purge','image':image,'command':['python3','-m','gaas.purge_storage'],'env':[{'name':k,'value':v} for k,v in env.items()],'envFrom':[{'secretRef':{'name':secret}}],'resources':{'requests':{'cpu':'100m','memory':'64Mi'},'limits':{'memory':'256Mi'}},'securityContext':{'allowPrivilegeEscalation':False,'readOnlyRootFilesystem':True,'capabilities':{'drop':['ALL']}}}]}}}}
