#!/usr/bin/env python3
"""One idempotent, isolated game operation. Never logs credentials/game data."""
from datetime import datetime,timezone
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import signal
import socket
import struct
import time
import tempfile
import runpy

checkpoint=runpy.run_path(str(Path(__file__).with_name('lobby_checkpoint.py')))

DATA = Path(os.environ.get('PZ_DATA_DIR', '/data'))


def run(args, *, repository=None, extra_env=None):
    env = dict(os.environ, **(extra_env or {}))
    if repository:
        env['RESTIC_REPOSITORY'] = repository
    result = subprocess.run(args, env=env, capture_output=True, text=True)
    if result.returncode:
        raise RuntimeError(f'Operation command failed: {Path(args[0]).name} (exit {result.returncode})')
    return result.stdout


def atomic_json(path, value):
    temporary = path.with_suffix('.tmp')
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, 'w') as stream:
        json.dump(value, stream)
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(path)


def check_world(root):
    worlds = root / 'Saves/Multiplayer'
    if not worlds.is_dir() or not any(worlds.iterdir()):
        raise ValueError('Restored multiplayer world is missing')
    expected_name = os.environ.get('GAAS_SERVER_NAME')
    if expected_name and not (worlds / expected_name).is_dir():
        raise ValueError('Restored world does not match the configured game server name')
    expected_profile=os.environ.get('GAAS_EXPECTED_PROFILE_SHA256')
    if expected_profile:
        profile=json.loads((root/'.lobby-profile.json').read_text())
        if checkpoint['digest'](profile)!=expected_profile:raise ValueError('Restored configuration does not match the checkpoint')
        checkpoint['validate_profile'](profile,os.environ['GAAS_INSTANCE_ID'],os.environ['GAAS_WORLD_ID'],os.environ['GAAS_VERSION'],json.loads(os.environ['GAAS_RECOVERY_RELEASE_JSON']))
    databases = list(root.rglob('*.db'))
    if not databases:
        raise ValueError('Restored player/account databases are missing')
    for database in databases:
        connection = sqlite3.connect(database.as_uri() + '?mode=ro', uri=True)
        try:
            if connection.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
                raise ValueError('Restored database integrity failed')
        finally:
            connection.close()


def steam_build(directory):
    manifest = directory / 'steamapps/appmanifest_380870.acf'
    match = re.search(r'"buildid"\s+"([0-9]+)"', manifest.read_text())
    if not match:
        raise ValueError('Steam installation manifest is invalid')
    return match.group(1)


def rcon_ready():
    def packet(identity, kind, body):
        payload=struct.pack('<ii',identity,kind)+body.encode()+b'\0\0'
        return struct.pack('<i',len(payload))+payload
    def receive(sock):
        def exact(size):
            data=b''
            while len(data)<size:
                part=sock.recv(size-len(data))
                if not part:raise ConnectionError('RCON closed')
                data+=part
            return data
        size=struct.unpack('<i',exact(4))[0]
        if not 10<=size<=1048576:raise ValueError('Invalid RCON frame')
        payload=exact(size)
        return (*struct.unpack('<ii',payload[:8]),payload[8:-2])
    with socket.create_connection(('127.0.0.1',27015),timeout=2) as sock:
        sock.sendall(packet(1,3,os.environ['RCON_PASSWORD']))
        for _ in range(2):
            identity,kind,_=receive(sock)
            if identity==-1:raise ValueError('RCON denied')
            if identity==1 and kind==2:break
        else:raise ValueError('RCON not ready')
        sock.sendall(packet(2,2,'players'))
        identity,_,body=receive(sock)
        return identity==2 and bool(body)


def create_world(root):
    # The operation Pod has no game-Service labels. All game output is private.
    log_path=root/'initialization.log'
    with os.fdopen(os.open(log_path,os.O_CREAT|os.O_WRONLY,0o600),'wb') as log:
        env={key:value for key,value in os.environ.items() if not key.startswith(('AWS_','RESTIC_'))}
        env.update(PZ_DATA_DIR=str(root),SERVER_DIR=str(DATA/'server'),SERVER_NAME=os.environ['GAAS_SERVER_NAME'])
        command=['/bin/bash',os.environ.get('GAAS_START_SCRIPT','/usr/local/bin/start-server')]
        process=subprocess.Popen(command,env=env,stdout=log,stderr=subprocess.STDOUT)
        try:
            deadline=time.monotonic()+600
            while time.monotonic()<deadline:
                if process.poll() is not None:raise RuntimeError('Initialization exited before readiness')
                try:
                    if rcon_ready():return
                except (OSError,ValueError):pass
                time.sleep(.5)
            raise RuntimeError('Initialization readiness timeout')
        finally:
            if process.poll() is None:
                process.send_signal(signal.SIGTERM)
                try:process.wait(timeout=120)
                except subprocess.TimeoutExpired:
                    process.kill();process.wait();raise RuntimeError('Initialization did not stop cleanly')


def operate(action, identity, world_id):
    if (DATA / '.server-running').exists():
        raise ValueError('Refusing an offline operation while the server is running')
    DATA.mkdir(exist_ok=True)
    Path(os.environ.get('RESTIC_CACHE_DIR', '/tmp/restic-cache')).mkdir(parents=True, exist_ok=True)
    result = {'requestId': identity, 'action': action, 'worldId': world_id}
    if os.environ.get('GAAS_ROOM_UID'):
        result.update(roomUid=os.environ['GAAS_ROOM_UID'],generation=int(os.environ['GAAS_GENERATION']))
    if action == 'InitializeWorld':
        if os.environ.get('GAAS_RECOVERY_PROTOCOL')=='1' and not checkpoint['identifier'](os.environ.get('GAAS_POD_UID')):raise ValueError('Initialization requires its actual execution identity')
        destination=DATA/'Zomboid'
        marker=destination/'.gaas-world.json'
        expected={'worldId':world_id,'repository':os.environ['RESTIC_REPOSITORY'],'serverName':os.environ['GAAS_SERVER_NAME']}
        if marker.exists():
            if json.loads(marker.read_text())!=expected:raise ValueError('Volume belongs to another world')
            check_world(destination)
        else:
            if destination.exists() and any(destination.iterdir()):raise ValueError('Refusing to replace existing world data')
            # This is an explicit New-world operation, never a Restore fallback.
            # Restic init cannot overwrite an existing repository. A repeat must
            # authenticate successfully and prove that no snapshot already exists.
            try:run(['restic','init'])
            except RuntimeError:pass
            if json.loads(run(['restic','snapshots','--json'])):raise ValueError('An existing repository must be restored explicitly')
            if steam_build(DATA/'server')!=os.environ['GAAS_STEAM_BUILD_ID']:raise ValueError('Initialization requires the pinned installed release')
            with tempfile.TemporaryDirectory(prefix='.gaas-new-',dir=DATA) as staging:
                create_world(Path(staging))
                candidate=Path(staging)/'Zomboid';check_world(candidate)
                atomic_json(candidate/'.gaas-world.json',expected)
                if os.environ.get('GAAS_RECOVERY_PROTOCOL')=='1':atomic_json(candidate/'.lobby-origin.json',{'worldId':world_id,'runtimeUid':os.environ['GAAS_POD_UID']})
                if destination.exists():destination.rmdir()
                candidate.rename(destination)
        result.update(worldReady=True,initialized=True)
        if os.environ.get('GAAS_RECOVERY_PROTOCOL')=='1':
            origin=json.loads((destination/'.lobby-origin.json').read_text())
            if origin.get('worldId')!=world_id or not checkpoint['identifier'](origin.get('runtimeUid')):raise ValueError('Initialization origin is invalid')
            result['initializedRuntimeUid']=origin['runtimeUid']
    elif action == 'RestoreWorld':
        restored_from_snapshot=False
        marker = DATA / 'Zomboid/.gaas-world.json'
        expected = {'worldId': world_id, 'repository': os.environ['RESTIC_REPOSITORY'],
                    'serverName': os.environ['GAAS_SERVER_NAME']}
        if marker.exists():
            if json.loads(marker.read_text()) != expected:
                raise ValueError('Persistent volume belongs to another world/repository')
        else:
            destination = DATA / 'Zomboid'
            if destination.exists() and any(destination.iterdir()):
                raise ValueError('Refusing to overwrite an unrecognized existing world')
            with tempfile.TemporaryDirectory(prefix='.gaas-world-', dir=DATA) as staging:
                run(['restic', 'restore', os.environ.get('RESTIC_SNAPSHOT', 'latest'),
                     '--target', staging, '--include', '/data/Zomboid', '--verify', '--quiet'])
                candidate = Path(staging) / 'data/Zomboid'
                check_world(candidate)
                atomic_json(candidate / '.gaas-world.json', expected)
                if destination.exists():
                    destination.rmdir()
                candidate.rename(destination)
                restored_from_snapshot=True
        check_world(DATA / 'Zomboid')
        result['worldReady'] = True
        if restored_from_snapshot and os.environ.get('GAAS_EXPECTED_PROFILE_SHA256'):
            result.update(restoredFromSnapshot=os.environ['RESTIC_SNAPSHOT'],verifiedAt=checkpoint['timestamp']())
    elif action == 'InstallRelease':
        expected_build = os.environ['GAAS_STEAM_BUILD_ID']
        repository = os.environ['GAAS_BINARY_REPOSITORY']
        snapshot = os.environ['GAAS_BINARY_SNAPSHOT']
        if not re.fullmatch(r'[0-9a-f]{64}', snapshot):
            raise ValueError('Release snapshots must use their complete immutable identifier')
        marker = DATA / '.gaas-release.json'
        artifact = {'worldId': world_id, 'steamBuildId': expected_build,
                    'binaryRepository': repository, 'binarySnapshot': snapshot}
        if marker.exists():
            installed = json.loads(marker.read_text())
            if installed.get('worldId') != world_id:
                raise ValueError('Installed release belongs to another world')
            if all(installed.get(key) == value for key, value in artifact.items()):
                if steam_build(DATA / 'server') != expected_build:
                    raise ValueError('Installed binaries differ from their artifact receipt')
                result.update(artifact, version=os.environ['GAAS_VERSION'], artifactReused=True)
                atomic_json(marker, result)
                return result
        with tempfile.TemporaryDirectory(prefix='.gaas-release-', dir=DATA) as staging:
            run(['restic', '--no-lock', 'restore', snapshot, '--target', staging,
                 '--include', '/data/server', '--quiet'], repository=repository)
            candidate = Path(staging) / 'data/server'
            if steam_build(candidate) != expected_build:
                raise ValueError('Binary artefact does not match the requested Steam build')
            current, previous = DATA / 'server', DATA / '.gaas-previous-server'
            if previous.exists() and current.exists():
                shutil.rmtree(previous)
            if current.exists():
                current.rename(previous)
            candidate.rename(current)
            result.update(artifact, version=os.environ['GAAS_VERSION'], artifactReused=False)
            atomic_json(marker, result)
            if previous.exists():
                shutil.rmtree(previous)
    elif action == 'BackupStoppedWorld':
        profile=None;captured=checkpoint['timestamp']()
        if os.environ.get('GAAS_RECOVERY_PROTOCOL')=='1':
            profile={'schemaVersion':1,'instanceId':os.environ['GAAS_INSTANCE_ID'],'worldId':world_id,'serverName':os.environ['GAAS_SERVER_NAME'],'version':os.environ['GAAS_VERSION'],'release':json.loads(os.environ['GAAS_RECOVERY_RELEASE_JSON'])}
            checkpoint['validate_profile'](profile,profile['instanceId'],world_id,os.environ['GAAS_VERSION'])
            atomic_json(DATA/'Zomboid/.lobby-profile.json',profile)
        output = run(['/usr/local/bin/backup-server'], extra_env={'BACKUP_MODE': 'stopped','LOBBY_PROTECT_BACKUP':'true' if profile else 'false'})
        matches = re.findall(r'snapshot ([0-9a-f]{8,64}) saved', output)
        if len(matches) != 1:
            raise ValueError('Backup did not return a unique snapshot receipt')
        snapshots = json.loads(run(['restic', 'snapshots', '--json', matches[0]]))
        if len(snapshots) != 1:
            raise ValueError('Backup snapshot is ambiguous')
        snapshot = snapshots[0]['id']
        if not re.fullmatch(r'[a-f0-9]{64}',snapshot):raise ValueError('Full snapshot identity required')
        with tempfile.TemporaryDirectory(prefix='.gaas-verify-', dir=DATA) as staging:
            run(['restic', 'restore', snapshot, '--target', staging,
                 '--include', '/data/Zomboid', '--verify', '--quiet'])
            check_world(Path(staging) / 'data/Zomboid')
        result.update(snapshot=snapshot, verified=True,verifiedAt=datetime.now(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00','Z'))
        if profile:
            point=checkpoint['make'](os.environ,profile,snapshot,captured,result['verifiedAt'])
            # Both data and its catalogue stay pinned until an explicit retention operation.
            with tempfile.TemporaryDirectory(prefix='.gaas-point-',dir=DATA) as staging:
                manifest=Path(staging)/'recovery-point.json';atomic_json(manifest,point)
                output=run(['restic','backup',str(manifest),'--host','lobby-recovery','--tag','lobby-recovery','--tag',point['instanceId'],'--tag','lobby-protected','--json'])
                summary=next(json.loads(line) for line in output.splitlines() if json.loads(line).get('message_type')=='summary')
                entries=json.loads(run(['restic','snapshots','--json',summary['snapshot_id']]))
                if len(entries)!=1 or not re.fullmatch(r'[a-f0-9]{64}',entries[0]['id']):raise ValueError('Recovery catalogue snapshot is ambiguous')
                restored=json.loads(run(['restic','dump',entries[0]['id'],str(manifest)]))
                if restored!=point:raise ValueError('Recovery catalogue verification failed')
                result.update(recoveryPoint=point,catalogSnapshot=entries[0]['id'],catalogPath=str(manifest),catalogCommitted=True)
        atomic_json(DATA / '.gaas-backup.json', result)
    else:
        raise ValueError('Unknown game operation')
    return result


if __name__ == '__main__':
    try:
        receipt = operate(os.environ['GAAS_ACTION'], os.environ['GAAS_REQUEST_ID'], os.environ['GAAS_WORLD_ID'])
    except (OSError, ValueError, RuntimeError, KeyError, sqlite3.Error):
        raise SystemExit('Game operation failed; world retained and no successful receipt emitted')
    print('GAAS_RESULT_JSON=' + json.dumps(receipt, sort_keys=True))
