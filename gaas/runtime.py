"""Project Zomboid Kubernetes adapter. Refuses adoption of existing workloads."""
import copy
import hashlib
import json
import re
from pathlib import Path
import subprocess
from urllib.parse import urlsplit

import yaml

from gaas.lobby_secrets import binary_secret
from gaas.game_health import collect
from gaas.kube import job_state, receipt
from gaas.lifecycle import release_valid as image_valid

UID_LABEL = 'gaming.bingops.com/room-uid'
WORLD_LABEL = 'gaming.bingops.com/world-id'


def names(room):
    uid = room['metadata']['uid']
    release = 'gaas-' + room['metadata']['name'][:24] + '-' + uid[:8]
    world = room['spec']['world']['id']
    volume = 'gaas-world-' + world[:32] + '-' + hashlib.sha256(world.encode()).hexdigest()[:8]
    server=release+'-pz-server'
    backup=server+'-backup'
    # CronJob names reserve eleven characters for generated Job suffixes.
    if len(backup)>52:backup=backup[:43]+'-'+hashlib.sha256(backup.encode()).hexdigest()[:8]
    return {'release': release, 'server': server, 'backup': backup, 'volume': volume}


def rendered(room, release, chart):
    if not image_valid(release):
        raise ValueError('Release catalogue entry is incomplete or mutable')
    network = room['spec']['network']
    ports = network['nodePorts']
    if ports['game'] == ports['direct'] or not all(30000 <= ports[p] <= 32767 for p in ('game', 'direct')):
        raise ValueError('Game NodePorts must be distinct and within the cluster range')
    repository = room['spec']['world']['repository']
    if not repository.startswith('s3:https://'):
        raise ValueError('Only private S3-compatible HTTPS repositories are supported')
    url = urlsplit(repository[3:])
    if url.username or url.password or url.query or url.fragment:
        raise ValueError('Repository URLs must not contain credentials or query parameters')
    parts = url.path.lstrip('/').split('/', 1)
    values = copy.deepcopy(release.get('chartValues', {}))
    values['restore'] = {'enabled': False}
    values['server'] = dict(values.get('server', {}), name=room['spec']['world']['serverName'],
                            secret={'existingSecret': room['spec']['serverCredentialsSecretRef']})
    values['service'] = {'type': 'NodePort', 'nodePorts': ports}
    if room['metadata'].get('labels',{}).get('lobby.bingo/instance-id'):
        public=network['publicPorts']
        values['server']['ports']={'game':public['game'],'direct':public['direct'],'rcon':27015}
        values['server']['ini']=dict(values['server'].get('ini',{}),DefaultPort=public['game'],UDPPort=public['direct'],Public=False)
    values['backup'] = {'enabled': True, 'endpoint': 'https://' + url.netloc, 'bucket': parts[0],
                        'prefix': parts[1] if len(parts) > 1 else '',
                        'secret': {'existingSecret': room['spec']['world']['credentialsSecretRef']}}
    n = names(room)
    process = subprocess.run(['helm', 'template', n['release'], str(chart), '-f', '-'],
                             input=yaml.safe_dump(values), capture_output=True, text=True)
    if process.returncode:
        raise RuntimeError('Game chart rendering failed; diagnostics withheld')
    objects = [obj for obj in yaml.safe_load_all(process.stdout) if obj]
    for obj in objects:
        obj['metadata']['namespace'] = room['metadata']['namespace']
        obj['metadata'].setdefault('labels', {})[UID_LABEL] = room['metadata']['uid']
        if obj['kind'] == 'PersistentVolumeClaim':
            obj['metadata']['name'] = n['volume']
            obj['metadata']['labels'][WORLD_LABEL] = room['spec']['world']['id']
            # World data survives deletion/recreation of the GameRoom.
            obj['metadata'].pop('ownerReferences', None)
        else:
            obj['metadata']['ownerReferences'] = [{
                'apiVersion': room['apiVersion'], 'kind': 'GameRoom',
                'name': room['metadata']['name'], 'uid': room['metadata']['uid'],
                'controller': True, 'blockOwnerDeletion': True}]
        if obj['kind'] == 'StatefulSet':
            obj['spec']['replicas'] = 0
            template = obj['spec']['template']
        elif obj['kind'] == 'CronJob':
            obj['metadata']['name']=n['backup']
            obj['spec']['suspend'] = True
            template = obj['spec']['jobTemplate']['spec']['template']
        else:
            continue
        template['metadata'].setdefault('labels', {})[UID_LABEL] = room['metadata']['uid']
        template['metadata']['labels'][WORLD_LABEL] = room['spec']['world']['id']
        pod = template['spec']
        for container in pod.get('containers', []) + pod.get('initContainers', []):
            container['image'] = release['runtimeImage']
            if container['name']=='pz-server' and release.get('healthProtocol')==1:
                container.setdefault('env',[]).extend([{'name':'GAAS_WORLD_ID','value':room['spec']['world']['id']},{'name':'GAAS_REQUIRE_WORLD_MARKER','value':'true'},{'name':'STEAM_EXPECTED_BUILD_ID','value':release['steamBuildId']}])
                container['readinessProbe']={'exec':{'command':['/usr/local/bin/game-readiness']},'periodSeconds':5,'timeoutSeconds':8,'failureThreshold':2}
            if container['name'] == 'install-server':
                container['env'] = [env for env in container.get('env', []) if env['name'] != 'STEAM_EXPECTED_BUILD_ID']
                container['env'].append({'name': 'STEAM_EXPECTED_BUILD_ID', 'value': release['steamBuildId']})
        for volume in pod.get('volumes', []):
            if 'persistentVolumeClaim' in volume:
                volume['persistentVolumeClaim']['claimName'] = n['volume']
    return objects


class Zomboid:
    def __init__(self, kube, chart):
        self.kube, self.chart = kube, Path(chart)

    def ensure(self, room, release):
        if release.get('recoveryProtocol')==1:
            status=room.get('status',{});pvc=self.kube.get('pvc',names(room)['volume'],room['metadata']['namespace'])
            if pvc and pvc['metadata'].get('deletionTimestamp'):raise ValueError('Previous work volume is still being removed')
            changed=pvc is None or status.get('worldVolumeUid') and pvc['metadata']['uid']!=status['worldVolumeUid']
            planned=status.get('phase')=='Suspended' and (status.get('workloadRelease') or {}).get('complete') is True
            valuable=status.get('everStarted') or status.get('worldReady') or status.get('recoveryPoint') or room['metadata'].get('annotations',{}).get('lobby.bingo/world-established')
            if valuable and changed and not planned:raise ValueError('Unexpected working-volume loss requires explicit recovery')
        objects = rendered(room, release, self.chart)
        # Service allocation is checked before creating a StatefulSet.
        order = {'PersistentVolumeClaim': 0, 'ConfigMap': 1, 'Service': 2, 'CronJob': 3, 'StatefulSet': 4}
        for obj in sorted(objects, key=lambda obj: order.get(obj['kind'], 10)):
            meta = obj['metadata']
            existing = self.kube.get(obj['kind'], meta['name'], meta['namespace'])
            if existing:
                if obj['kind'] == 'PersistentVolumeClaim':
                    if existing['metadata'].get('labels', {}).get(WORLD_LABEL) != room['spec']['world']['id']:
                        raise ValueError('Existing PVC belongs to another world')
                elif existing['metadata'].get('labels', {}).get(UID_LABEL) != room['metadata']['uid']:
                    raise ValueError('Refusing to adopt a workload owned by another controller')
            else:
                self.kube.create(obj)


    def job_name(self, room, action, identity):
        return 'gaas-' + room['metadata']['uid'][:8] + '-' + action.lower()[:12] + '-' + identity[:16]

    def active_jobs(self, room):
        # Generation changes do not cancel a Pod writing to the retained PVC.
        # Serialize against all offline operations owned by this room UID.
        jobs = self.kube.listing('job', room['metadata']['namespace'], UID_LABEL + '=' + room['metadata']['uid'])
        active = []
        for job in jobs:
            if job_state(job) != 'Pending':
                continue
            for container in job['spec']['template']['spec']['containers']:
                action = next((e.get('value') for e in container.get('env', []) if e['name'] == 'GAAS_ACTION'), None)
                if action in ('RestoreWorld', 'InitializeWorld', 'InstallRelease', 'BackupStoppedWorld'):
                    active.append((job, action))
        return active

    def world_users(self,room):
        volume=names(room)['volume'];world=room['spec']['world']['id']
        return [pod for pod in self.kube.listing('pods',room['metadata']['namespace'])
                if pod.get('status',{}).get('phase') not in ('Succeeded','Failed') and
                (pod.get('metadata',{}).get('labels',{}).get(WORLD_LABEL)==world or
                 any(v.get('persistentVolumeClaim',{}).get('claimName')==volume for v in pod.get('spec',{}).get('volumes',[])))]

    def controller_conflict(self,room):
        volume=names(room)['volume'];world=room['spec']['world']['id'];uid=room['metadata']['uid']
        for kind in ('statefulset','cronjob','job'):
            for obj in self.kube.listing(kind,room['metadata']['namespace']):
                template=(obj.get('spec',{}).get('jobTemplate',{}).get('spec',{}) if kind=='cronjob' else obj.get('spec',{})).get('template',{})
                labels=template.get('metadata',{}).get('labels',{})
                if obj['metadata'].get('labels',{}).get(UID_LABEL)==uid or labels.get(UID_LABEL)==uid:continue
                matches=labels.get(WORLD_LABEL)==world or any(v.get('persistentVolumeClaim',{}).get('claimName')==volume for v in template.get('spec',{}).get('volumes',[]))
                active=bool(obj['spec'].get('replicas')) if kind=='statefulset' else not obj['spec'].get('suspend',False) if kind=='cronjob' else job_state(obj)=='Pending'
                if matches and active:return True
        return False

    def observe(self, room, releases, identity, gateway_ready):
        namespace = room['metadata']['namespace']
        n = names(room)
        server = self.kube.get('statefulset', n['server'], namespace)
        cron = self.kube.get('cronjob', n['backup'], namespace)
        if server and server['metadata'].get('labels', {}).get(UID_LABEL) != room['metadata']['uid']:
            raise ValueError('Workload ownership mismatch')
        pods = self.kube.listing('pods', namespace, UID_LABEL + '=' + room['metadata']['uid'])
        game_pods = [p for p in pods if any(c['name'] == 'pz-server' for c in p['spec']['containers'])]
        status = room.get('status', {})
        pvc=self.kube.get('pvc',n['volume'],namespace)
        recoverable=releases.get(room['spec']['version'],{}).get('recoveryProtocol')==1
        replaced=recoverable and (status.get('recoveryRebound') and not status.get('worldVolumeUid') or status.get('worldVolumeUid') and (not pvc or pvc['metadata']['uid']!=status['worldVolumeUid']))
        observed = {'everStarted':bool(status.get('everStarted') or status.get('recoveryPoint') or room['metadata'].get('annotations',{}).get('lobby.bingo/world-established')),'worldReady': status.get('worldReady', False), 'version': status.get('version'),
                    'activeRelease': status.get('activeRelease'),
                    'backup': status.get('backup', {}), 'running': bool(server and server['spec']['replicas']),
                    'volumePresent':pvc is not None,'volumeUid':pvc['metadata'].get('uid') if pvc else None,'recoveryPoint':status.get('recoveryPoint'),'podExists': bool(game_pods), 'runtimePresent':bool(game_pods),'runtimeUid':game_pods[0]['metadata'].get('uid') if len(game_pods)==1 else None,
                    'writerConflict':len(game_pods)>1 or any(p.get('metadata',{}).get('labels',{}).get(UID_LABEL)!=room['metadata']['uid'] for p in self.world_users(room)), 'gatewayReady': gateway_ready,
                    'scheduledBackupSuspended': cron is None or cron['spec'].get('suspend', False),
                    'scheduledBackupActive': bool(cron and cron.get('status', {}).get('active')),
                    'ready': bool(server and server.get('status', {}).get('readyReplicas') == 1)}
        if recoverable and (status.get('recoveryRebound') or pvc and pvc['metadata'].get('labels',{}).get(UID_LABEL)!=room['metadata']['uid']):
            observed['writerConflict']=observed['writerConflict'] or self.controller_conflict(room)
        if replaced:observed.update(worldReady=False,version=None)
        active = self.active_jobs(room)
        observed['activeOperationCount'] = len(active)
        if len(active) == 1:
            job, action = active[0]
            observed.update(activeOperation=action, activeOperationIsCurrent=(
                job['metadata']['name'] == self.job_name(room, action, identity)))
        # Readiness must correspond to the current StatefulSet generation.
        if server and server.get('status', {}).get('observedGeneration') != server['metadata']['generation']:
            observed['ready'] = False
        for action in ('RestoreWorld', 'InitializeWorld', 'InstallRelease', 'BackupStoppedWorld'):
            job = self.kube.get('job', self.job_name(room, action, identity), namespace)
            state = job_state(job)
            if state == 'Failed':
                observed['error'] = action + ' failed'
            elif state == 'Complete':
                value = receipt(self.kube.logs(job['metadata']['name'], namespace), 'GAAS_RESULT_JSON=')
                if value.get('requestId') != identity or value.get('action') != action or value.get('worldId') != room['spec']['world']['id']:
                    raise ValueError('Game operation receipt identity mismatch')
                if recoverable and (value.get('roomUid')!=room['metadata']['uid'] or value.get('generation')!=room['metadata']['generation']):raise ValueError('Recovery receipt is from another resource incarnation')
                if action in ('RestoreWorld','InitializeWorld'):
                    observed['worldReady'] = value['worldReady']
                    if action=='InitializeWorld' and value.get('initializedRuntimeUid'):observed['initializedRuntimeUid']=value['initializedRuntimeUid']
                    point=observed.get('recoveryPoint') or {}
                    if action=='RestoreWorld' and value.get('restoredFromSnapshot') and value['restoredFromSnapshot']==point.get('data',{}).get('snapshotId'):
                        # The new volume contains this exact verified snapshot;
                        # installing binaries cannot require another world backup.
                        observed['backup']={**(observed.get('backup') or {}),'verified':True,'snapshot':value['restoredFromSnapshot'],'verifiedAt':value['verifiedAt'],'worldId':room['spec']['world']['id'],'requestId':identity,'roomUid':room['metadata']['uid'],'generation':room['metadata']['generation']}
                elif action == 'InstallRelease':
                    if value.get('version') != room['spec']['version']:
                        raise ValueError('Installed release differs from the requested version')
                    observed.update(version=value['version'], installedReleaseRequest=identity)
                else:
                    observed['backup'] = value
                    if value.get('catalogCommitted') is True and value.get('recoveryPoint'):observed['recoveryPoint']=value['recoveryPoint']
        return observed

    def perform(self, room, observed, decision, releases):
        namespace, action = room['metadata']['namespace'], decision.operation
        n = names(room)
        if action in ('SuspendScheduledBackup', 'ResumeScheduledBackup'):
            cron = self.kube.get('cronjob', n['backup'], namespace)
            if cron:
                self.kube.patch('cronjob', n['backup'], namespace,
                                {'spec': {'suspend': action == 'SuspendScheduledBackup'}})
            return
        if action == 'Stop':
            self.kube.patch('statefulset', n['server'], namespace, {'spec': {'replicas': 0}})
            return
        if action in ('Start', 'VerifyRelease'):
            if action == 'Start':
                if self.world_users(room):raise ValueError('A previous world writer has not been excluded')
                if self.controller_conflict(room):raise ValueError('A previous world controller has not been excluded')
                if self.active_jobs(room):
                    raise ValueError('An offline operation is still using the world volume')
                objects = rendered(room, releases[room['spec']['version']], self.chart)
                for obj in objects:
                    if obj['kind'] == 'ConfigMap':
                        self.kube.patch('configmap', obj['metadata']['name'], namespace, {'data': obj['data']})
                    elif obj['kind'] == 'CronJob':
                        self.kube.patch('cronjob', obj['metadata']['name'], namespace, {'spec': obj['spec']})
                desired = next(obj for obj in objects if obj['kind'] == 'StatefulSet')
                self.kube.patch('statefulset', n['server'], namespace,
                                {'spec': {'replicas': 1, 'template': desired['spec']['template']}})
            return
        if action == 'EnsureGateway' or action is None:
            return
        if action not in ('RestoreWorld', 'InitializeWorld', 'InstallRelease', 'BackupStoppedWorld'):
            raise ValueError('Unsupported runtime action')
        job_name = self.job_name(room, action, decision.request_id)
        if self.kube.get('job', job_name, namespace):
            return
        if self.active_jobs(room):
            raise ValueError('An earlier offline operation is still using the world volume')
        if observed.get('podExists') or observed.get('running'):
            raise ValueError('Offline operations require a terminated game Pod')
        version = (observed.get('version') or room['spec']['version']) if action == 'BackupStoppedWorld' else room['spec']['version']
        release = releases.get(version) or (observed.get('activeRelease') if action == 'BackupStoppedWorld' else None)
        if not image_valid(release):
            raise ValueError('Runtime release for this operation is unavailable')
        world = room['spec']['world']
        snapshot=world.get('restoreSnapshot','latest')
        if action=='RestoreWorld' and room['metadata'].get('labels',{}).get('lobby.bingo/instance-id'):
            backup=observed.get('backup',{})
            explicit=world.get('restoreSnapshot')
            snapshot=(explicit if explicit and explicit!='latest' else None) or (observed.get('recoveryPoint') or {}).get('data',{}).get('snapshotId') or (backup.get('snapshot') if backup.get('verified') and backup.get('worldId')==world['id'] else None)
            if not isinstance(snapshot,str) or not re.fullmatch(r'[a-f0-9]{64}',snapshot):raise ValueError('Exact verified recovery snapshot required')
        env = { 'GAAS_ROOM_UID':room['metadata']['uid'],'GAAS_GENERATION':str(room['metadata']['generation']),'GAAS_ACTION': action, 'GAAS_REQUEST_ID': decision.request_id, 'GAAS_WORLD_ID': world['id'],
                'GAAS_SERVER_NAME': world['serverName'], 'SERVER_NAME':world['serverName'],
                'GAAS_VERSION': room['spec']['version'], 'GAAS_STEAM_BUILD_ID': release['steamBuildId'],
                'GAAS_BINARY_REPOSITORY': release['binaryRepository'], 'GAAS_BINARY_SNAPSHOT': release['binarySnapshot'],
                'RESTIC_REPOSITORY': world['repository'], 'RESTIC_SNAPSHOT': snapshot,
                'RESTIC_CACHE_DIR': '/tmp/restic-cache', 'AWS_DEFAULT_REGION': 'auto'}
        if release.get('recoveryProtocol')==1:
            env.update(GAAS_RECOVERY_PROTOCOL='1',GAAS_INSTANCE_ID=room['metadata']['labels']['lobby.bingo/instance-id'],GAAS_VERSION=version,GAAS_RECOVERY_RELEASE_JSON=json.dumps(release,sort_keys=True,separators=(',',':')),GAAS_APPLICATION_REQUEST_ID=room['metadata'].get('annotations',{}).get('lobby.bingo/last-request',''),GAAS_RUNTIME_UID=observed.get('runtimeUid') or observed.get('initializedRuntimeUid') or room.get('status',{}).get('lastRuntimeUid',''),GAAS_KEY_ARCHIVE_SNAPSHOT=room.get('status',{}).get('keyArchiveSnapshot',''))
            if action=='RestoreWorld' and observed.get('recoveryPoint'):env['GAAS_EXPECTED_PROFILE_SHA256']=observed['recoveryPoint']['configuration']['sha256']
        obj = {'apiVersion': 'batch/v1', 'kind': 'Job', 'metadata': {
            'name': job_name, 'namespace': namespace, 'labels': {UID_LABEL: room['metadata']['uid']},
            'ownerReferences': [{'apiVersion': room['apiVersion'], 'kind': 'GameRoom', 'name': room['metadata']['name'],
                                 'uid': room['metadata']['uid'], 'controller': True, 'blockOwnerDeletion': True}]},
            'spec': {'backoffLimit': 0, 'activeDeadlineSeconds': 3600, 'template': {'metadata':{'labels':{UID_LABEL:room['metadata']['uid'],WORLD_LABEL:world['id']}},'spec': {
                'restartPolicy': 'Never', 'automountServiceAccountToken': False,
                'securityContext': {'runAsNonRoot': True, 'runAsUser': 1000, 'runAsGroup': 1000,
                                    'fsGroup': 1000, 'seccompProfile': {'type': 'RuntimeDefault'}},
                'containers': [{'name': 'operation', 'image': release['runtimeImage'],
                    'command': ['/usr/local/bin/gaas-operation'],
                    'env': [{'name': key, 'value': value} for key, value in env.items()],
                    'envFrom': [{'secretRef': {'name': (binary_secret(release) if room['metadata'].get('labels',{}).get('lobby.bingo/instance-id') else release.get('credentialsSecretRef',world['credentialsSecretRef'])) if action=='InstallRelease' else world['credentialsSecretRef']}}]+([{'secretRef':{'name':room['spec']['serverCredentialsSecretRef']}}] if action=='InitializeWorld' else []),
                    'resources': {'requests': {'cpu': '100m', 'memory': '256Mi'}, 'limits': {'memory': '2Gi'}},
                    'securityContext': {'allowPrivilegeEscalation': False, 'capabilities': {'drop': ['ALL']}},
                    'volumeMounts': [{'name': 'data', 'mountPath': '/data'}]}],
                'volumes': [{'name': 'data', 'persistentVolumeClaim': {'claimName': n['volume']}}]}}}}
        if action=='InitializeWorld':
            pod=obj['spec']['template']['spec'];container=pod['containers'][0]
            container['resources']=copy.deepcopy(release.get('chartValues',{}).get('resources',{'requests':{'cpu':'1','memory':'8Gi'},'limits':{'cpu':'4','memory':'16Gi'}}))
            pod['volumes'].append({'name':'config','configMap':{'name':n['server']+'-config'}})
            container['volumeMounts'].append({'name':'config','mountPath':'/config','readOnly':True})
            if release.get('recoveryProtocol')==1:container['env'].append({'name':'GAAS_POD_UID','valueFrom':{'fieldRef':{'fieldPath':'metadata.uid'}}})
        self.kube.create(obj)
