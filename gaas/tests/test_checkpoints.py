import base64
import copy
from datetime import datetime,timezone
import json
import unittest
import uuid
from unittest.mock import patch
from gaas import checkpoints
from gaas.recovery_storage import recover_keys
from gaas.volumes import release
from gaas.runtime import names,WORLD_LABEL,UID_LABEL
from gaas.kube import Kube
from gaas.tests.test_purge import Memory,Runtime
from gaas.tests import test_lobby_secrets as credential_fixtures

BASE='s3:https://'+'a'*32+'.r2.cloudflarestorage.com/test-only'
PARENT={'AWS_ACCESS_KEY_ID':'TEST_PARENT','AWS_SECRET_ACCESS_KEY':'TEST_PARENT_SECRET','RESTIC_PASSWORD':'TEST_MASTER'}


def sample():
    identity=str(uuid.uuid4());world='i-'+identity.replace('-','');request=str(uuid.uuid4());uid=str(uuid.uuid4());stamp=datetime.now(timezone.utc).isoformat().replace('+00:00','Z')
    entry={'runtimeImage':'ghcr.io/bingops-com/pz-server@sha256:'+'a'*64,'steamBuildId':'26486687','binarySnapshot':'b'*64,'binaryRepository':BASE+'/releases','operationProtocol':1,'healthProtocol':1,'recoveryProtocol':1,'chartValues':{}}
    profile={'schemaVersion':1,'instanceId':identity,'worldId':world,'serverName':world,'version':'test-release','release':entry}
    env={'GAAS_INSTANCE_ID':identity,'GAAS_WORLD_ID':world,'GAAS_VERSION':'test-release','GAAS_APPLICATION_REQUEST_ID':request,'GAAS_ROOM_UID':uid,'GAAS_GENERATION':'4','GAAS_RUNTIME_UID':str(uuid.uuid4()),'GAAS_KEY_ARCHIVE_SNAPSHOT':'d'*64}
    point=checkpoints.contract['make'](env,profile,'c'*64,stamp,stamp)
    room={'apiVersion':'gaming.bingops.com/v1alpha1','kind':'GameRoom','metadata':{'name':world,'namespace':'gaming','uid':uid,'generation':4,'labels':{'lobby.bingo/instance-id':identity},'annotations':{'lobby.bingo/last-request':request}},'spec':{'game':'project-zomboid','gatewayRef':'shared','state':'Suspended','version':'test-release','world':{'id':world,'serverName':world,'repository':BASE+'/worlds/'+identity+'/world','workloadPolicy':'Ephemeral'}},'status':{'backup':{'verified':True,'recoveryPoint':point,'catalogCommitted':True,'catalogSnapshot':'e'*64}}}
    return room,entry,profile,point

class CatalogueTests(unittest.TestCase):
    def test_catalogue_loads_without_any_old_volume_or_status_and_checks_all_dependencies(self):
        room,entry,profile,point=sample();room['status']={};identity=room['metadata']['labels']['lobby.bingo/instance-id'];calls=[]
        def read(repository,password,credentials,args):
            calls.append((repository,args))
            if '--tag' in args:return json.dumps([{'id':'e'*64,'paths':['/data/.gaas-point-fixture/recovery-point.json'],'tags':['lobby-recovery','lobby-protected',identity],'time':point['createdAt']}]).encode()
            if args[0]=='dump':return json.dumps(point if args[1]=='e'*64 else profile).encode()
            return json.dumps([{'id':args[-1],'tags':['lobby-protected']}]).encode()
        with patch.object(checkpoints,'read_secret',side_effect=lambda k,name,ns:PARENT if name=='parent' else {'RESTIC_PASSWORD':'TEST_WORLD_KEY'}),patch.object(checkpoints,'repository_exists',return_value=True),patch.object(checkpoints,'restic',side_effect=read):
            loaded=checkpoints.load(Memory(),room,entry,'gaming',{'parentSecretRef':'parent','keyRepositoryBase':BASE+'/keys'})
        self.assertEqual(loaded['point'],point);self.assertEqual(loaded['profile'],profile);self.assertTrue(any(repo==entry['binaryRepository'] for repo,args in calls));self.assertTrue(any('/keys/'+identity in repo for repo,args in calls))
    def test_profile_version_corruption_or_absent_protected_data_refuses_reassembly(self):
        room,entry,profile,point=sample()
        for mutate in [lambda p:p.update(instanceId=str(uuid.uuid4())),lambda p:p['configuration'].update(sha256='0'*64),lambda p:p['release'].update(version='different')]:
            candidate=copy.deepcopy(point);mutate(candidate)
            identity=room['metadata']['labels']['lobby.bingo/instance-id']
            def read(repo,password,credentials,args):
                if '--tag' in args:return json.dumps([{'id':'e'*64,'paths':['/data/.gaas-point-fixture/recovery-point.json'],'tags':['lobby-recovery','lobby-protected',identity],'time':point['createdAt']}]).encode()
                if args[0]=='dump':return json.dumps(candidate if args[1]=='e'*64 else profile).encode()
                return json.dumps([{'id':args[-1],'tags':['lobby-protected']}]).encode()
            with patch.object(checkpoints,'read_secret',return_value=PARENT|{'RESTIC_PASSWORD':'TEST_WORLD_KEY'}),patch.object(checkpoints,'repository_exists',return_value=True),patch.object(checkpoints,'restic',side_effect=read),self.assertRaises(ValueError):checkpoints.load(Memory(),room,entry,'gaming',{'parentSecretRef':'parent','keyRepositoryBase':BASE+'/keys'})
    def test_failed_or_missing_recovery_never_authorizes_new_world_keys(self):
        identity=str(uuid.uuid4());archive=BASE+'/keys/'+identity;world=BASE+'/worlds/'+identity+'/world'
        with patch('gaas.recovery_storage.repository_exists',side_effect=[False,True]),self.assertRaises(ValueError):recover_keys(PARENT,archive,world,identity,allow_new=True)
        with patch('gaas.recovery_storage.repository_exists',side_effect=RuntimeError('PRIVATE_NETWORK_ERROR')),self.assertRaises(RuntimeError):recover_keys(PARENT,archive,world,identity,allow_new=True)
        with patch('gaas.recovery_storage.repository_exists',side_effect=[False,False]):self.assertIsNone(recover_keys(PARENT,archive,world,identity,allow_new=True))
    def test_broker_recovers_stable_keys_instead_of_generating_when_status_is_lost(self):
        k,room,entry,broker=credential_fixtures.LobbyCredentialTests().fixture();broker.settings['recoveryEnabled']=True;room['spec']['world']['bootstrap']='Restore'
        payload={'instanceId':room['metadata']['labels']['lobby.bingo/instance-id'],'worldKey':{'RESTIC_PASSWORD':'RESTORED_WORLD_FIXTURE_'+'x'*20},'game':{name:'RESTORED_GAME_FIXTURE_'+name+'x'*20 for name in ('ADMIN_PASSWORD','SERVER_PASSWORD','RCON_PASSWORD')}}
        with patch('gaas.recovery_storage.recover_keys',return_value=payload) as recovery:broker.ensure(room,entry)
        self.assertFalse(recovery.call_args.kwargs['allow_new']);compact=payload['instanceId'].replace('-','');restored=k.get('secret','lobby-key-'+compact,'gaming');self.assertEqual(base64.b64decode(restored['data']['RESTIC_PASSWORD']).decode(),payload['worldKey']['RESTIC_PASSWORD'])
    def test_malformed_metadata_is_a_validation_failure(self):
        room,entry,profile,point=sample()
        for change in [lambda p:p.update(release=None),lambda p:p['release'].update(steamBuild=23),lambda p:p.update(capturedAt=None),lambda p:p['validation'].update(checkedAt='invalid')]:
            bad=copy.deepcopy(point);change(bad)
            with self.assertRaises(ValueError):checkpoints.contract['validate'](bad,point['instanceId'],point['worldId'])

class WorkingVolumeTests(unittest.TestCase):
    def setUp(self):
        self.kube=Memory();self.runtime=Runtime();self.room,self.entry,self.profile,self.point=sample();self.kube.create(self.room)
        node=self.kube.create({'apiVersion':'v1','kind':'Node','metadata':{'name':'node','labels':{'kubernetes.io/hostname':'node'}},'status':{'conditions':[{'type':'Ready','status':'True'}]}})
        self.pvc=self.kube.create({'apiVersion':'v1','kind':'PersistentVolumeClaim','metadata':{'name':names(self.room)['volume'],'namespace':'gaming','labels':{WORLD_LABEL:self.point['worldId']}},'spec':{'volumeName':'pv'}})
        self.pv=self.kube.create({'apiVersion':'v1','kind':'PersistentVolume','metadata':{'name':'pv'},'spec':{'persistentVolumeReclaimPolicy':'Delete','claimRef':{'uid':self.pvc['metadata']['uid']},'nodeAffinity':{'required':{'nodeSelectorTerms':[{'matchExpressions':[{'key':'kubernetes.io/hostname','operator':'In','values':['node']}]}]}}}})
        self.context={'point':self.point,'catalogSnapshot':'e'*64}
    def step(self):
        room=self.kube.get('gameroom',self.room['metadata']['name']);result=release(self.kube,self.runtime,room,self.context,'gaming');room.setdefault('status',{})['workloadRelease']=result;self.kube.replace(room);return result
    def test_local_removal_waits_for_verified_current_point_and_physical_reclamation(self):
        self.assertFalse(self.step()['complete']);self.assertFalse(self.step()['complete']);self.assertIsNone(self.kube.get('pvc',self.pvc['metadata']['name']));self.assertFalse(self.step()['complete'])
        del self.kube.objects[('persistentvolume','pv')];self.assertTrue(self.step()['complete'])
        del self.kube.objects[('node','node')];self.assertTrue(self.step()['complete'],'Completed independent storage does not require the old node to remain')
    def test_changed_intent_or_remaining_writer_retains_the_volume(self):
        self.step();self.runtime.users=[object()]
        with self.assertRaises(ValueError):self.step()
        self.runtime.users=[];room=self.kube.get('gameroom',self.room['metadata']['name']);room['spec']['state']='Running';self.kube.replace(room)
        with self.assertRaises(ValueError):self.step()
        self.assertIsNotNone(self.kube.get('pvc',self.pvc['metadata']['name']));self.assertFalse(self.kube.deleted)
    def test_unknown_archive_or_foreign_generation_retains_data(self):
        room=self.kube.get('gameroom',self.room['metadata']['name']);room['status']['backup']['catalogCommitted']=False;self.kube.replace(room)
        with self.assertRaises(ValueError):self.step()
        self.assertFalse(self.kube.deleted)

class MutationFenceTests(unittest.TestCase):
    def test_lost_controller_cannot_mutate_after_a_slow_read(self):
        kube=Kube();kube.mutation_guard=lambda:False
        with patch.object(kube,'call') as call:
            for action in [lambda:kube.create({'kind':'Secret'}),lambda:kube.patch('statefulset','name','ns',{}),lambda:kube.delete('pvc','name','ns')]:
                with self.assertRaises(RuntimeError):action()
            call.assert_not_called()
            call.return_value='{}';kube.create({'kind':'Lease'});self.assertEqual(call.call_count,1,'Lease renewal itself must not recurse through the guard')

class RuntimeRestoreTests(unittest.TestCase):
    def observation(self,actual_restore=True):
        from gaas.runtime import Zomboid
        room,entry,profile,point=sample();room['spec']['state']='Running';room['status'].update(worldReady=False,version=None,recoveryPoint=point,everStarted=True)
        kube=Memory();pvc=kube.create({'apiVersion':'v1','kind':'PersistentVolumeClaim','metadata':{'name':names(room)['volume'],'namespace':'gaming','labels':{WORLD_LABEL:point['worldId'],UID_LABEL:room['metadata']['uid']}},'spec':{}});room['status']['worldVolumeUid']=pvc['metadata']['uid'];runtime=Zomboid(kube,'.');identity='1'*24
        job=kube.create({'apiVersion':'batch/v1','kind':'Job','metadata':{'name':runtime.job_name(room,'RestoreWorld',identity),'namespace':'gaming','labels':{UID_LABEL:room['metadata']['uid']}},'spec':{'template':{'spec':{'containers':[{'env':[{'name':'GAAS_ACTION','value':'RestoreWorld'}]}]}}},'status':{'conditions':[{'type':'Complete','status':'True'}]}})
        result={'action':'RestoreWorld','requestId':identity,'worldId':point['worldId'],'worldReady':True,'roomUid':room['metadata']['uid'],'generation':room['metadata']['generation']}
        if actual_restore:result.update(restoredFromSnapshot=point['data']['snapshotId'],verifiedAt=point['validation']['checkedAt'])
        kube.output[job['metadata']['name']]='GAAS_RESULT_JSON='+json.dumps(result)
        return kube,runtime,room,entry,identity,point
    def test_a_new_restored_volume_does_not_trigger_another_full_world_backup(self):
        from gaas.lifecycle import decide
        kube,runtime,room,entry,identity,point=self.observation();observed=runtime.observe(room,{'test-release':entry},identity,True)
        self.assertTrue(observed['worldReady']);self.assertEqual(observed['backup']['requestId'],identity)
        # Use the real lifecycle request identity for the pure decision.
        from gaas.lifecycle import request_id
        observed['backup']['requestId']=request_id(room,'release:test-release')
        decision=decide(room,observed,{'test-release':entry});self.assertEqual(decision.operation,'InstallRelease')
    def test_existing_local_data_cannot_masquerade_as_the_selected_snapshot(self):
        from gaas.lifecycle import decide
        kube,runtime,room,entry,identity,point=self.observation(actual_restore=False);observed=runtime.observe(room,{'test-release':entry},identity,True)
        self.assertEqual(decide(room,observed,{'test-release':entry}).operation,'BackupStoppedWorld')
    def test_an_old_controller_cannot_schedule_a_second_writer_after_rebinding(self):
        kube,runtime,room,entry,identity,point=self.observation();room['status']['recoveryRebound']=True
        kube.create({'apiVersion':'apps/v1','kind':'StatefulSet','metadata':{'name':'previous-incarnation','namespace':'gaming','labels':{UID_LABEL:str(uuid.uuid4())}},'spec':{'replicas':1,'template':{'metadata':{'labels':{WORLD_LABEL:point['worldId']}},'spec':{'volumes':[{'persistentVolumeClaim':{'claimName':names(room)['volume']}}]}}}})
        self.assertTrue(runtime.observe(room,{'test-release':entry},identity,True)['writerConflict'])
