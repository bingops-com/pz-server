import base64,json,socket,struct,threading,unittest
from unittest.mock import Mock,patch
from gaas.game_health import collect,rcon,query,direct_query
from gaas.runtime import Zomboid,rendered,WORLD_LABEL,UID_LABEL,names
from gaas.lifecycle import decide
from gaas.tests.test_lifecycle import room as lifecycle_room,ready,RELEASES
from gaas.tests.test_controller import room,RELEASE,CHART,FakeKube

class HealthTests(unittest.TestCase):
    def test_uuid_instance_backup_name_fits_kubernetes_and_remains_controllable(self):
        value=room('i-'+'a'*32);value['metadata']['uid']='12345678-1234-1234-1234-123456789abc'
        runtime=Zomboid(FakeKube(),CHART)
        objects=rendered(value,dict(RELEASE,healthProtocol=1),CHART)
        cron=next(o for o in objects if o['kind']=='CronJob')
        self.assertLessEqual(len(cron['metadata']['name']),52)
        self.assertEqual(cron['metadata']['name'],names(value)['backup'])
        self.assertEqual(names(room())['backup'],names(room())['server']+'-backup')
        runtime.kube.create(cron)
        runtime.perform(value,{},Mock(operation='ResumeScheduledBackup'),{})
        self.assertFalse(runtime.kube.get('cronjob',cron['metadata']['name'],value['metadata']['namespace'])['spec']['suspend'])
        runtime.perform(value,{},Mock(operation='SuspendScheduledBackup'),{})
        self.assertTrue(runtime.kube.get('cronjob',cron['metadata']['name'],value['metadata']['namespace'])['spec']['suspend'])
    def test_probe_evidence_has_bound_identity_and_contains_no_game_payload_or_password(self):
        value=room();release=dict(RELEASE,healthProtocol=1)
        pod={'metadata':{'uid':'runtime-uid'},'spec':{'containers':[{'name':'pz-server','image':release['runtimeImage']}]},'status':{'podIP':'10.42.0.8'}}
        kube=Mock();kube.get.return_value={'data':{'RCON_PASSWORD':base64.b64encode(b'TEST_ONLY_PASSWORD').decode()}}
        routes=[]
        evidence=collect(kube,value,release,pod,{'ready':True,'worldReady':True,'version':value['spec']['version']},'192.0.2.1',True,rcon_probe=lambda *a:True,query_probe=lambda host,port:routes.append(('steam',port)) or True,direct_probe=lambda host,port:routes.append(('raknet',port)) or True)
        self.assertTrue(all(c['status']=='pass' for c in evidence['checks'].values()))
        self.assertEqual(routes,[('steam',value['spec']['network']['publicPorts']['game']),('raknet',value['spec']['network']['publicPorts']['direct'])])
        self.assertEqual(evidence['scope']['roomUid'],value['metadata']['uid'])
        self.assertNotIn('TEST_ONLY_PASSWORD',json.dumps(evidence));self.assertNotIn('players',json.dumps(evidence))
        bad=collect(kube,value,release,pod,{'ready':True,'worldReady':True,'version':'old'},'192.0.2.1',True,rcon_probe=lambda *a:False,query_probe=lambda *a:False)
        self.assertEqual(bad['checks']['engine']['status'],'fail');self.assertEqual(bad['checks']['route']['status'],'fail');self.assertEqual(bad['checks']['release']['status'],'fail')
    def test_local_readiness_is_a_game_probe_and_does_not_expose_rcon(self):
        objects=rendered(room(),dict(RELEASE,healthProtocol=1),CHART)
        server=next(o for o in objects if o['kind']=='StatefulSet');game=next(c for c in server['spec']['template']['spec']['containers'] if c['name']=='pz-server')
        self.assertEqual(game['readinessProbe']['exec']['command'],['/usr/local/bin/game-readiness'])
        self.assertEqual(next(e['value'] for e in game['env'] if e['name']=='GAAS_REQUIRE_WORLD_MARKER'),'true')
        for service in [o for o in objects if o['kind']=='Service' and o['spec']['type']=='NodePort']:
            self.assertTrue(all(p['name']!='rcon' for p in service['spec']['ports']))
    def test_unknown_old_world_writer_blocks_start_even_after_the_room_was_recreated(self):
        kube=FakeKube();value=room();runtime=Zomboid(kube,CHART)
        old={'kind':'Pod','metadata':{'name':'old-runtime','namespace':value['metadata']['namespace'],'labels':{WORLD_LABEL:value['spec']['world']['id'],UID_LABEL:'old-room-uid'}},'spec':{'containers':[{'name':'pz-server'}]},'status':{'phase':'Unknown'}}
        kube.create(old);self.assertEqual(len(runtime.world_users(value)),1)
        decision=Mock(operation='Start');self.assertRaises(ValueError,runtime.perform,value,{},decision,{'release-one':RELEASE})
        self.assertEqual(decide(lifecycle_room(),dict(ready(),writerConflict=True),RELEASES).phase,'Blocked')
    def test_rcon_handles_split_frames_without_logging_the_response(self):
        def packet(i,k,text):
            body=struct.pack('<ii',i,k)+text+b'\0\0';return struct.pack('<i',len(body))+body
        listener=socket.socket();listener.bind(('127.0.0.1',0));listener.listen();port=listener.getsockname()[1]
        def serve():
            with listener:
                conn,_=listener.accept()
                with conn:
                    conn.recv(1024)
                    for byte in packet(1,2,b''):conn.sendall(bytes([byte]))
                    conn.recv(1024);conn.sendall(packet(2,0,b'PRIVATE_GAME_REPLY'))
        thread=threading.Thread(target=serve);thread.start()
        try:self.assertTrue(rcon('127.0.0.1',port,'TEST_ONLY_PASSWORD'))
        finally:thread.join(timeout=4)
    def test_query_challenge_is_bounded_and_never_returns_game_metadata(self):
        payload=b'\xff'*4+b'I'+bytes([17])+b'name\0map\0folder\0game\0'+b'\0'*9+b'41.78\0'
        sock=Mock();sock.__enter__=Mock(return_value=sock);sock.__exit__=Mock(return_value=False);sock.recv.side_effect=[b'\xff'*4+b'A'+b'abcd',payload]
        with patch('gaas.game_health.socket.socket',return_value=sock):self.assertIs(query('192.0.2.1',20000),True)
        self.assertEqual(sock.send.call_count,2);self.assertTrue(sock.send.call_args.args[0].endswith(b'abcd'))
    def test_direct_query_validates_real_udp_nonce_magic_and_response_type(self):
        magic=bytes.fromhex('00ffff00fefefefefdfdfdfd12345678')
        for bad in (None,'nonce','magic','type'):
            with self.subTest(bad=bad):
                listener=socket.socket(socket.AF_INET,socket.SOCK_DGRAM);listener.bind(('127.0.0.1',0));listener.settimeout(3);port=listener.getsockname()[1]
                def serve():
                    with listener:
                        request,peer=listener.recvfrom(512)
                        self.assertEqual(len(request),33);self.assertEqual(request[9:25],magic)
                        reply=(b'\x06' if bad=='type' else b'\x1c')+(b'\0'*8 if bad=='nonce' else request[1:9])+b'\0'*8+(b'\0'*16 if bad=='magic' else magic)
                        listener.sendto(reply,peer)
                thread=threading.Thread(target=serve);thread.start()
                try:
                    if bad:
                        with self.assertRaises(ValueError):direct_query('127.0.0.1',port)
                    else:self.assertIs(direct_query('127.0.0.1',port),True)
                finally:thread.join(timeout=4)

class RecoveryBindingTests(unittest.TestCase):
    def test_modern_shutdown_receipt_cannot_be_rebound_to_a_new_world_or_generation(self):
        value=lifecycle_room(state='Suspended',generation=9);value['metadata']['labels']={'lobby.bingo/instance-id':'test-instance'};value['spec']['world']={'id':'test-world'}
        observed=dict(ready(),running=False,podExists=False,scheduledBackupSuspended=True)
        decision=decide(value,observed,RELEASES);observed['backup']={'requestId':decision.request_id,'verified':True,'snapshot':'c'*64}
        self.assertEqual(decide(value,observed,RELEASES).operation,'BackupStoppedWorld')
        observed['backup'].update(worldId='test-world',roomUid=value['metadata']['uid'],generation=9)
        self.assertEqual(decide(value,observed,RELEASES).phase,'Suspended')
        observed['backup']['generation']=8
        self.assertEqual(decide(value,observed,RELEASES).operation,'BackupStoppedWorld')
    def test_modern_restore_never_uses_an_unpinned_latest_snapshot(self):
        value=room();value['metadata']['labels']={'lobby.bingo/instance-id':'test-instance'};kube=FakeKube();runtime=Zomboid(kube,CHART)
        decision=Mock(operation='RestoreWorld',request_id='test-request')
        with self.assertRaisesRegex(ValueError,'Exact verified'):runtime.perform(value,{},decision,{'release-one':RELEASE})
        value['spec']['world']['restoreSnapshot']='d'*64
        runtime.perform(value,{},decision,{'release-one':RELEASE})
        job=next(o for (kind,_,_),o in kube.objects.items() if kind=='job');env={e['name']:e['value'] for e in job['spec']['template']['spec']['containers'][0]['env']}
        self.assertEqual(env['RESTIC_SNAPSHOT'],'d'*64)
