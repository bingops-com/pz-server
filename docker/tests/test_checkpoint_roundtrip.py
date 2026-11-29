"""Real Restic roundtrip in an isolated, networkless filesystem; no game/cloud."""
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
import uuid

SOURCE=Path(__file__).resolve().parents[1]/'scripts'

@unittest.skipUnless(shutil.which('restic') and (os.environ.get('LOBBY_TEST_IN_CONTAINER')=='true' or shutil.which('bwrap')),'Requires existing isolated test tools')
class CheckpointRoundtrip(unittest.TestCase):
    def test_publish_erase_local_copy_restore_and_reject_a_wrong_profile(self):
        with tempfile.TemporaryDirectory(prefix='lobby-offline-point-') as directory:
            root=Path(directory);packaged=os.environ.get('LOBBY_TEST_IN_CONTAINER')=='true';data=Path('/data') if packaged else root/'work';repo=data/'local-repository' if packaged else root/'repository';
            if packaged:self.assertEqual(list(data.iterdir()),[],'Packaged test requires a fresh, empty disposable container')
            else:data.mkdir()
            repo.mkdir();repository_path='/data/local-repository' if packaged else '/repository';identity=str(uuid.uuid4());world_id='i-'+identity.replace('-','')
            world=data/'Zomboid';(world/'Saves/Multiplayer'/world_id).mkdir(parents=True);(world/'db').mkdir()
            database=sqlite3.connect(world/'db'/(world_id+'.db'));database.execute('CREATE TABLE marker(value TEXT)');database.execute("INSERT INTO marker VALUES('TEST_ONLY_OFFLINE_WORLD')");database.commit();database.close()
            (world/'.gaas-world.json').write_text(json.dumps({'worldId':world_id,'repository':repository_path,'serverName':world_id}))
            release={'runtimeImage':'ghcr.io/bingops-com/pz-server@sha256:'+'a'*64,'steamBuildId':'26486687','binarySnapshot':'b'*64,'binaryRepository':'s3:https://'+'c'*32+'.r2.cloudflarestorage.com/test-only/releases','operationProtocol':1,'healthProtocol':1,'recoveryProtocol':1,'chartValues':{}}
            env={'PATH':'/usr/bin:/bin','LANG':'C.UTF-8','HOME':'/tmp','RESTIC_REPOSITORY':repository_path,'RESTIC_PASSWORD':'LOCAL_DISPOSABLE_FIXTURE_ONLY','RESTIC_CACHE_DIR':'/tmp/cache','AWS_ACCESS_KEY_ID':'LOCAL_FIXTURE_ONLY','AWS_SECRET_ACCESS_KEY':'LOCAL_FIXTURE_ONLY','PZ_DATA_DIR':'/data','GAAS_ACTION':'BackupStoppedWorld','GAAS_REQUEST_ID':'a'*24,'GAAS_APPLICATION_REQUEST_ID':str(uuid.uuid4()),'GAAS_INSTANCE_ID':identity,'GAAS_WORLD_ID':world_id,'GAAS_SERVER_NAME':world_id,'GAAS_ROOM_UID':str(uuid.uuid4()),'GAAS_RUNTIME_UID':str(uuid.uuid4()),'GAAS_GENERATION':'12','GAAS_VERSION':'pz-test-recovery-r2','GAAS_STEAM_BUILD_ID':'26486687','GAAS_KEY_ARCHIVE_SNAPSHOT':'d'*64,'GAAS_RECOVERY_PROTOCOL':'1','GAAS_RECOVERY_RELEASE_JSON':json.dumps(release)}
            def execute(args,updates=None,ok=True):
                command=['bwrap','--unshare-all','--die-with-parent','--new-session','--clearenv']
                for part in ('/usr','/bin','/lib','/lib64','/etc'):
                    if Path(part).exists():command+=['--ro-bind',part,part]
                command+=['--tmpfs','/usr/local/bin','--tmpfs','/tmp','--dev','/dev','--proc','/proc','--bind',str(data),'/data','--bind',str(repo),'/repository']
                for source,destination in [('gaas-operation.py','gaas-operation'),('backup.sh','backup-server'),('lobby_checkpoint.py','lobby_checkpoint.py')]:command+=['--ro-bind',str(SOURCE/source),'/usr/local/bin/'+destination]
                for key,value in {**env,**(updates or {})}.items():command+=['--setenv',key,value]
                result=subprocess.run(args if packaged else command+args,env=env|updates if packaged and updates else env if packaged else None,capture_output=True,text=True,timeout=120)
                if ok:self.assertEqual(result.returncode,0,result.stderr[-1000:])
                else:self.assertNotEqual(result.returncode,0)
                return result.stdout
            execute(['restic','init'])
            output=execute(['python3','/usr/local/bin/gaas-operation']);receipt=json.loads(next(line.removeprefix('GAAS_RESULT_JSON=') for line in output.splitlines() if line.startswith('GAAS_RESULT_JSON=')))
            self.assertTrue(receipt['catalogCommitted']);self.assertTrue(receipt['verified']);point=receipt['recoveryPoint'];self.assertEqual(point['validation']['level'],'restore_verified')
            self.assertEqual(json.loads(execute(['restic','dump',receipt['catalogSnapshot'],receipt['catalogPath']])),point)
            snapshots=json.loads(execute(['restic','snapshots','--json']));self.assertTrue(all('lobby-protected' in s['tags'] for s in snapshots))
            # This is only the test-created working directory, never a real world.
            shutil.rmtree(world);self.assertFalse(world.exists())
            restore={'GAAS_ACTION':'RestoreWorld','RESTIC_SNAPSHOT':point['data']['snapshotId'],'GAAS_EXPECTED_PROFILE_SHA256':'0'*64}
            execute(['python3','/usr/local/bin/gaas-operation'],restore,ok=False);self.assertFalse(world.exists(),'Failed validation never publishes an empty or partial world')
            restored=json.loads(execute(['python3','/usr/local/bin/gaas-operation'],{**restore,'GAAS_EXPECTED_PROFILE_SHA256':point['configuration']['sha256']}).split('GAAS_RESULT_JSON=')[1]);self.assertTrue(restored['worldReady'])
            database=sqlite3.connect(world/'db'/(world_id+'.db'));self.assertEqual(database.execute('SELECT value FROM marker').fetchone(),('TEST_ONLY_OFFLINE_WORLD',));self.assertEqual(database.execute('PRAGMA integrity_check').fetchone(),('ok',));database.close()
            self.assertEqual(json.loads((world/'.gaas-world.json').read_text())['worldId'],world_id)
            self.assertEqual(json.loads((world/'.lobby-profile.json').read_text())['release'],release)

if __name__=='__main__':unittest.main()
