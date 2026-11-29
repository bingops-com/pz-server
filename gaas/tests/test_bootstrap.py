import copy
import unittest
import uuid
from gaas import bootstrap
from gaas.lifecycle import decide,request_id
from gaas.tests.test_checkpoints import sample


class BootstrapTests(unittest.TestCase):
    def fixture(self):
        room,release,profile,point=sample();room['spec']['state']='Running';room['spec']['world'].update(bootstrap='New',bootstrapProtocol=1)
        room['metadata']['annotations'].update({'lobby.bingo/provision-request':point['provenance']['requestId'],'lobby.bingo/bootstrap-room-uid':room['metadata']['uid']})
        observed={'worldReady':True,'version':room['spec']['version'],'scheduledBackupSuspended':True,'gatewayReady':False}
        return room,release,point,observed

    def test_initial_public_start_waits_for_verified_checkpoint_then_durable_establishment(self):
        room,release,point,observed=self.fixture();identity=request_id(room,'release:'+room['spec']['version'])
        def decision():return bootstrap.before_start(room,observed,decide(room,observed,{room['spec']['version']:release}),identity)
        self.assertEqual(decision().operation,'BackupStoppedWorld')
        observed.update(recoveryPoint=point,backup={'verified':True,'catalogCommitted':True,'requestId':identity,'roomUid':room['metadata']['uid'],'generation':room['metadata']['generation']})
        self.assertEqual(decision().phase,'EstablishingWorld');self.assertIsNone(decision().operation)
        room['metadata']['annotations']['lobby.bingo/world-established']=point['provenance']['requestId']
        self.assertEqual(decision().operation,'EnsureGateway')
        observed['gatewayReady']=True;self.assertEqual(decision().operation,'Start')

    def test_an_established_or_recreated_room_can_never_initialize_an_empty_world(self):
        room,release,point,observed=self.fixture();observed.update(worldReady=False,version=None)
        room['metadata']['annotations']['lobby.bingo/bootstrap-room-uid']=str(uuid.uuid4())
        self.assertTrue(bootstrap.require_catalogue(room));self.assertEqual(decide(room,observed,{room['spec']['version']:release}).phase,'Blocked')
        room['metadata']['annotations']['lobby.bingo/bootstrap-room-uid']=room['metadata']['uid']
        self.assertFalse(bootstrap.require_catalogue(room))
        room['metadata']['annotations']['lobby.bingo/world-established']=point['provenance']['requestId']
        self.assertTrue(bootstrap.require_catalogue(room));self.assertEqual(decide(room,observed,{room['spec']['version']:release}).phase,'Blocked')

    def test_an_old_checkpoint_cannot_authorize_first_start(self):
        room,release,point,observed=self.fixture();identity=request_id(room,'release:'+room['spec']['version'])
        observed.update(recoveryPoint=copy.deepcopy(point),backup={'verified':True,'catalogCommitted':True,'requestId':identity,'roomUid':room['metadata']['uid'],'generation':room['metadata']['generation']})
        observed['recoveryPoint']['provenance']['roomUid']=str(uuid.uuid4())
        self.assertEqual(bootstrap.before_start(room,observed,decide(room,observed,{room['spec']['version']:release}),identity).operation,'BackupStoppedWorld')

    def test_wrong_establishment_or_unexpected_writer_is_rejected(self):
        room,release,point,observed=self.fixture();identity=request_id(room,'release:'+room['spec']['version']);decision=decide(room,observed,{room['spec']['version']:release})
        observed['running']=True
        with self.assertRaises(ValueError):bootstrap.before_start(room,observed,decision,identity)
        room['metadata']['annotations']['lobby.bingo/world-established']=str(uuid.uuid4())
        with self.assertRaises(ValueError):bootstrap.require_catalogue(room)
