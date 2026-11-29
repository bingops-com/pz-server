import base64
import copy
import json
import time
import unittest
import uuid
from unittest.mock import patch
from gaas.object_store import ObjectStore
from gaas.purge_storage import purge
from gaas.purge import Purge, REQUEST, EXPECTED_UID
from gaas.runtime import UID_LABEL, WORLD_LABEL, names
from gaas.lobby_secrets import temporary

ENDPOINT='s3:https://'+'a'*32+'.r2.cloudflarestorage.com/test-only/instances/'
IMAGE='example.invalid/controller@sha256:'+'b'*64
NS='http://s3.amazonaws.com/doc/2006-03-01/'


class ScopedStore(ObjectStore):
    def __init__(self,repository,keys=(),uploads=()):
        super().__init__(repository,{});self.keys=set(keys);self.uploads=set(uploads);self.calls=[]
    def request(self,method,key=None,query=None,body=b''):
        if key is not None and not key.startswith(self.prefix):raise ValueError('Scope escape')
        self.calls.append((method,key,query))
        if method=='DELETE':
            if query:self.uploads.remove((key,query['uploadId']))
            else:self.keys.discard(key)
            return b''
        if 'uploads' in query:
            items=''.join('<Upload><Key>'+k+'</Key><UploadId>'+v+'</UploadId></Upload>' for k,v in sorted(self.uploads) if k.startswith(query['prefix']))
        else:items=''.join('<Contents><Key>'+k+'</Key></Contents>' for k in sorted(self.keys) if k.startswith(query['prefix']))
        tag='ListMultipartUploadsResult' if 'uploads' in query else 'ListBucketResult'
        return ('<'+tag+' xmlns="'+NS+'"><IsTruncated>false</IsTruncated>'+items+'</'+tag+'>').encode()


class StoreTests(unittest.TestCase):
    def test_purge_removes_entire_exact_prefix_and_incomplete_uploads_only(self):
        identity=str(uuid.uuid4());prefix='instances/'+identity+'/world/';foreign='instances/'+str(uuid.uuid4())+'/world/pack'
        store=ScopedStore(ENDPOINT+identity+'/world',[prefix+'config',prefix+'data/pack',prefix+'keys/key',foreign],[(prefix+'partial','upload-id')])
        self.assertEqual(store.purge(),{'objectsRemoved':3,'uploadsAborted':1,'empty':True})
        self.assertEqual(store.keys,{foreign});self.assertFalse(store.uploads)
        self.assertEqual(store.purge()['objectsRemoved'],0)
    def test_foreign_listing_or_redirect_endpoint_never_authorizes_deletion(self):
        store=ScopedStore(ENDPOINT+str(uuid.uuid4())+'/world')
        store.request=lambda *a,**k: ('<ListBucketResult xmlns="'+NS+'"><Contents><Key>foreign/key</Key></Contents></ListBucketResult>').encode()
        with self.assertRaises(ValueError):store.purge()
        for repo in ['s3:https://example.invalid/bucket/prefix','s3:https://'+'a'*32+'.r2.cloudflarestorage.com/bucket','s3:https://'+'a'*32+'.r2.cloudflarestorage.com/bucket/../x']:
            with self.assertRaises(ValueError):ObjectStore(repo,{})
    def test_worker_rejects_root_and_another_instances_prefix(self):
        env={'LOBBY_INSTANCE_ID':str(uuid.uuid4()),'LOBBY_DELETE_REQUEST':str(uuid.uuid4()),'LOBBY_ROOM_UID':str(uuid.uuid4()),'LOBBY_PURGE_KIND':'world','LOBBY_PURGE_REPOSITORY':ENDPOINT+str(uuid.uuid4())+'/world'}
        with self.assertRaises(ValueError):purge(env)


def norm(kind):return {'pvc':'persistentvolumeclaim','pv':'persistentvolume','nodes':'node','jobs':'job','pods':'pod','cronjobs':'cronjob','statefulsets':'statefulset','services':'service','configmaps':'configmap','gamerooms.gaming.bingops.com':'gameroom'}.get(kind.lower(),kind.lower())

class Memory:
    def __init__(self):self.objects={};self.output={};self.deleted=[]
    def create(self,obj):
        obj=copy.deepcopy(obj);obj['metadata'].setdefault('uid',str(uuid.uuid4()));obj['metadata'].setdefault('resourceVersion','1');self.objects[(norm(obj['kind']),obj['metadata']['name'])]=obj;return obj
    def get(self,kind,name,namespace=None):return copy.deepcopy(self.objects.get((norm(kind),name)))
    def listing(self,kind,namespace=None,labels=None):
        values=[copy.deepcopy(v) for (k,n),v in self.objects.items() if k==norm(kind) and (namespace is None or v['metadata'].get('namespace')==namespace)]
        if labels:
            k,v=labels.split('=',1);values=[o for o in values if o['metadata'].get('labels',{}).get(k)==v]
        return values
    def patch(self,kind,name,namespace,value,status=False):
        obj=self.objects[(norm(kind),name)]
        def merge(a,b):
            for k,v in b.items():
                if isinstance(v,dict):merge(a.setdefault(k,{}),v)
                else:a[k]=copy.deepcopy(v)
        merge(obj,value)
    def replace(self,obj):self.objects[(norm(obj['kind']),obj['metadata']['name'])]=copy.deepcopy(obj)
    def delete_uid(self,obj):
        key=(norm(obj['kind']),obj['metadata']['name']);self.assert_uid(obj,self.objects[key]);self.deleted.append(key);del self.objects[key]
    def assert_uid(self,a,b):
        if a['metadata']['uid']!=b['metadata']['uid']:raise RuntimeError('UID precondition')
    def logs(self,name,namespace):return self.output[name]

class Runtime:
    def __init__(self):self.users=[];self.active=[]
    def world_users(self,room):return self.users
    def active_jobs(self,room):return self.active
    def controller_conflict(self,room):return False

class PurgeTests(unittest.TestCase):
    def setUp(self):
        self.kube=Memory();self.runtime=Runtime();identity=str(uuid.uuid4());uid=str(uuid.uuid4());compact=identity.replace('-','');self.identity=identity
        self.room=self.kube.create({'apiVersion':'gaming.bingops.com/v1alpha1','kind':'GameRoom','metadata':{'name':'i-'+compact,'namespace':'gaming','uid':uid,'generation':2,'labels':{'lobby.bingo/instance-id':identity},'annotations':{REQUEST:str(uuid.uuid4()),EXPECTED_UID:uid}},'spec':{'state':'Suspended','world':{'id':'i-'+compact,'serverName':'i-'+compact,'repository':ENDPOINT+identity+'/world','credentialsSecretRef':'lobby-world-'+compact},'serverCredentialsSecretRef':'lobby-game-'+compact}})
        self.settings={'enabled':True,'deletionEnabled':True,'worldRepositoryBase':ENDPOINT.rstrip('/'),'keyRepositoryBase':ENDPOINT.replace('/instances/','/keys/').rstrip('/'),'parentSecretRef':'parent'}
        self.kube.create({'apiVersion':'v1','kind':'Secret','metadata':{'name':'parent','namespace':'gaming'},'data':{k:base64.b64encode(v.encode()).decode() for k,v in {'AWS_ACCESS_KEY_ID':'fixture-parent','AWS_SECRET_ACCESS_KEY':'fixture-parent-secret','RESTIC_PASSWORD':'fixture-restic'}.items()}})
        self.coordinator=Purge(self.kube,self.runtime,'gaming',self.settings)
    def step(self):return self.coordinator.reconcile(self.kube.get('gameroom',self.room['metadata']['name']),IMAGE)
    def test_complete_only_after_both_prefixes_and_dependencies_are_gone(self):
        owned={'apiVersion':'v1','kind':'Service','metadata':{'name':'owned-game','namespace':'gaming','labels':{UID_LABEL:self.room['metadata']['uid']},'ownerReferences':[{'kind':'GameRoom','uid':self.room['metadata']['uid']}]}}
        self.kube.create(owned);self.kube.create({'apiVersion':'v1','kind':'Service','metadata':{'name':'foreign-game','namespace':'gaming'}})
        for _ in range(35):
            phase=self.step()
            for job in self.kube.listing('jobs','gaming'):
                container=job['spec']['template']['spec']['containers'][0];env={v['name']:v['value'] for v in container['env']};job['status']={'conditions':[{'type':'Complete','status':'True'}]};self.kube.replace(job)
                self.kube.output[job['metadata']['name']]='LOBBY_PURGE_JSON='+json.dumps({'schemaVersion':1,'instanceId':self.identity,'requestId':self.room['metadata']['annotations'][REQUEST],'roomUid':self.room['metadata']['uid'],'kind':env['LOBBY_PURGE_KIND'],'empty':True,'objectsRemoved':3,'uploadsAborted':0})
                self.assertFalse(job['spec']['template']['spec']['automountServiceAccountToken']);self.assertNotIn('parent',json.dumps(job))
            if phase=='Deleted':break
        self.assertEqual(phase,'Deleted');proof=self.kube.get('gameroom',self.room['metadata']['name'])['status']['deletion'];self.assertTrue(proof['complete']);self.assertTrue(proof['storage']['world']['empty']);self.assertTrue(proof['storage']['keys']['empty'])
        self.assertIsNotNone(self.kube.get('service','foreign-game'));self.assertIsNotNone(self.kube.get('secret','parent'));self.assertFalse(self.kube.get('service','owned-game'));self.assertEqual(self.step(),'Deleted')
    def test_live_or_unknown_writer_and_active_operation_block_purge_jobs(self):
        self.runtime.users=[{'status':{'phase':'Unknown'},'spec':{}}];self.assertEqual(self.step(),'Deleting');self.assertEqual(self.step(),'Deleting');self.assertFalse(self.kube.listing('jobs','gaming'))
        self.runtime.users=[];self.runtime.active=[object()];self.assertEqual(self.step(),'Deleting');self.assertFalse(self.kube.listing('jobs','gaming'))
    def test_prior_credentials_must_expire_before_purging(self):
        credentials,expiry=temporary({'AWS_ACCESS_KEY_ID':'fixture','AWS_SECRET_ACCESS_KEY':'fixture-secret'},ENDPOINT+self.identity+'/world')
        self.kube.create({'apiVersion':'v1','kind':'Secret','metadata':{'name':'lobby-world-'+self.identity.replace('-',''),'namespace':'gaming','labels':{'lobby.bingo/credential-owner':self.identity},'annotations':{'lobby.bingo/expires-at':str(int(time.time())-1)}},'data':{k:base64.b64encode(v.encode()).decode() for k,v in credentials.items()}})
        self.step();self.assertEqual(self.step(),'ClosingAccess');proof=self.kube.get('gameroom',self.room['metadata']['name'])['status']['deletion'];self.assertGreaterEqual(proof['accessNotBefore'],expiry+30);self.assertFalse(self.kube.listing('jobs','gaming'))
    def volume(self,policy='Delete'):
        node=self.kube.create({'apiVersion':'v1','kind':'Node','metadata':{'name':'storage-node','labels':{'kubernetes.io/hostname':'storage-node'}},'status':{'conditions':[{'type':'Ready','status':'True'}]}})
        pvc=self.kube.create({'apiVersion':'v1','kind':'PersistentVolumeClaim','metadata':{'name':names(self.room)['volume'],'namespace':'gaming','labels':{WORLD_LABEL:self.room['spec']['world']['id']}},'spec':{'volumeName':'owned-volume'}})
        pv=self.kube.create({'apiVersion':'v1','kind':'PersistentVolume','metadata':{'name':'owned-volume'},'spec':{'claimRef':{'uid':pvc['metadata']['uid']},'persistentVolumeReclaimPolicy':policy,'nodeAffinity':{'required':{'nodeSelectorTerms':[{'matchExpressions':[{'key':'kubernetes.io/hostname','operator':'In','values':['storage-node']}]}]}}}})
        return node,pvc,pv
    def test_retained_or_unhealthy_storage_never_authorizes_local_erasure(self):
        node,pvc,pv=self.volume('Retain')
        with self.assertRaises(ValueError):self.step()
        self.assertFalse(self.kube.deleted)
        pv['spec']['persistentVolumeReclaimPolicy']='Delete';self.kube.replace(pv);self.step()
        node['status']['conditions'][0]['status']='Unknown';self.kube.replace(node)
        with self.assertRaises(ValueError):self.step()
        self.assertFalse(self.kube.deleted);self.assertFalse(self.kube.listing('jobs','gaming'))
    def test_replaced_pvc_and_unreclaimed_pv_cannot_complete_deletion(self):
        node,pvc,pv=self.volume();self.step();room=self.kube.get('gameroom',self.room['metadata']['name'])
        # Valid remote receipts are prerequisites, not permission to delete a new PVC.
        room['status']['deletion']['storage']={'world':{'empty':True},'keys':{'empty':True}};self.kube.replace(room)
        changed=copy.deepcopy(pvc);changed['metadata']['uid']=str(uuid.uuid4());self.kube.replace(changed)
        with self.assertRaises(ValueError):self.step()
        self.assertFalse(self.kube.deleted)
        self.kube.replace(pvc);self.assertEqual(self.step(),'RemovingInstance');self.assertIsNone(self.kube.get('pvc',pvc['metadata']['name']))
        self.assertEqual(self.step(),'RemovingInstance');self.assertFalse(self.kube.get('gameroom',self.room['metadata']['name'])['status']['deletion'].get('complete'))
        del self.kube.objects[('persistentvolume',pv['metadata']['name'])]
        self.assertEqual(self.step(),'Deleted')
    def test_recreated_resource_or_wrong_repository_never_purges(self):
        self.room['metadata']['annotations'][EXPECTED_UID]=str(uuid.uuid4());self.kube.replace(self.room)
        with self.assertRaises(ValueError):self.step()
        self.assertFalse(self.kube.listing('jobs','gaming'))

    def test_changed_physical_binding_or_reclaim_policy_cannot_erase_local_data(self):
        node,pvc,pv=self.volume();self.step();room=self.kube.get('gameroom',self.room['metadata']['name'])
        room['status']['deletion']['storage']={'world':{'empty':True},'keys':{'empty':True}};self.kube.replace(room)
        changed=copy.deepcopy(pvc);changed['spec']['volumeName']='replacement-volume';self.kube.replace(changed)
        with self.assertRaises(ValueError):self.step()
        self.kube.replace(pvc);pv['spec']['persistentVolumeReclaimPolicy']='Retain';self.kube.replace(pv)
        with self.assertRaises(ValueError):self.step()
        self.assertFalse(self.kube.deleted)

if __name__=='__main__':unittest.main()
