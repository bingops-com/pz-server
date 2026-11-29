"""GameRoom reconciliation loop. Read-only unless --apply is explicitly set."""
import argparse
import copy
from datetime import datetime, timedelta, timezone
import hashlib
import json
import socket
from pathlib import Path
import time
import uuid

from gaas.gateway import Gateway
from gaas.kube import Kube
from gaas.lifecycle import Decision, FINALIZER, decide, request_id, shared_gateway_required
from gaas.lobby_secrets import LobbySecrets
from gaas.runtime import Zomboid, image_valid, names
from gaas.game_health import collect
from gaas.purge import Purge, REQUEST as DELETE_REQUEST
from gaas import checkpoints, bootstrap
from gaas.volumes import release as release_workload

RESOURCE = 'gamerooms.gaming.bingops.com'


def now():
    return datetime.now(timezone.utc)


def timestamp(value):
    return value.isoformat(timespec='microseconds').replace('+00:00', 'Z')


class Leader:
    def __init__(self, kube, namespace):
        self.kube, self.namespace = kube, namespace
        self.identity = str(uuid.uuid4())

    def acquire(self):
        lease = self.kube.get('lease', 'gaas-controller', self.namespace)
        current = now()
        if lease:
            spec = lease['spec']
            renewed = datetime.fromisoformat(spec.get('renewTime', '1970-01-01T00:00:00Z').replace('Z', '+00:00'))
            if spec.get('holderIdentity') != self.identity and renewed + timedelta(seconds=spec.get('leaseDurationSeconds', 30)) > current:
                return False
            lease['spec'].update(holderIdentity=self.identity, renewTime=timestamp(current), leaseDurationSeconds=30)
            self.kube.replace(lease)  # resourceVersion rejects competing leaders
        else:
            self.kube.create({'apiVersion': 'coordination.k8s.io/v1', 'kind': 'Lease',
                              'metadata': {'name': 'gaas-controller', 'namespace': self.namespace},
                              'spec': {'holderIdentity': self.identity, 'leaseDurationSeconds': 30,
                                       'renewTime': timestamp(current)}})
        return True


def config(kube, namespace, name, key):
    value = kube.get('configmap', name, namespace)
    if value is None:
        raise ValueError('Required operator configuration is missing: ' + name)
    return json.loads(value['data'][key])


def duplicates(rooms):
    seen, invalid = {}, set()
    for room in rooms:
        meta, spec = room['metadata'], room['spec']
        allocations = [('world', meta['namespace'], spec['world']['id']),
                       ('repository', spec['world']['repository'].rstrip('/'))]
        for protocol, ports in [('udp', spec.get('network', {}).get('publicPorts', {})),
                                ('nodeport', spec.get('network', {}).get('nodePorts', {}))]:
            deleted=room.get('status',{}).get('deletion',{}) or {}
            if meta.get('annotations',{}).get(DELETE_REQUEST)==deleted.get('requestId') and deleted.get('roomUid')==meta['uid'] and deleted.get('complete') is True and deleted.get('dependenciesAbsent') is True and deleted.get('volumeAbsent') is True:
                continue
            for port in ports.values():
                allocations.append((protocol, spec.get('gatewayRef', 'shared') if protocol == 'udp' else 'cluster', port))
        for key in allocations:
            if key in seen:
                invalid.update((meta['uid'], seen[key]))
            seen[key] = meta['uid']
    return invalid


class Controller:
    def __init__(self, kube, namespace, chart, namespaces, apply=False):
        self.kube, self.namespace, self.namespaces, self.apply = kube, namespace, set(namespaces), apply
        self.runtime = Zomboid(kube, chart)
        self.leader = Leader(kube, namespace)
        # Slow storage reads must not let a previous lease holder mutate later.
        if apply:kube.mutation_guard=self.leader.acquire

    def tick(self):
        rooms = self.kube.listing(RESOURCE)  # failures abort; never assume zero consumers
        releases = config(self.kube, self.namespace, 'gaas-release-catalog', 'releases.json')
        settings = config(self.kube, self.namespace, 'gaas-gateway', 'config.json')
        gateway = Gateway(self.kube, self.namespace, settings)
        managed = [room for room in rooms if room['metadata']['namespace'] in self.namespaces
                   and room['spec'].get('gatewayRef', 'shared') == settings.get('name', 'shared')]
        invalid = duplicates(rooms)
        decisions, reports = [], []
        if self.apply and not self.leader.acquire():
            return [{'phase': 'Standby'}]
        if self.apply:
            lobby=settings.get('lobby',{})
            contract={'protocol':2,'healthProtocol':1,'deletionProtocol':1 if lobby.get('deletionEnabled') else 0,'recoveryPointSchema':1,'recoveryPointsPersisted':bool(lobby.get('recoveryEnabled') and releases.get(lobby.get('release'),{}).get('recoveryProtocol')==1),'ready':bool(lobby.get('enabled') and lobby.get('workerProtocol')==2 and image_valid(releases.get(lobby.get('release'))) and releases.get(lobby.get('release'),{}).get('healthProtocol')==1),'release':lobby.get('release'),'dnsZone':'play.lab.bingo','nodeStart':31000,'nodeEnd':31039,'publicStart':20000,'backupLimitsEnforced':False}
            name='lobby-provisioning-capabilities';data={'contract.json':json.dumps(contract,sort_keys=True)}
            existing=self.kube.get('configmap',name,self.namespace)
            if existing is None:self.kube.create({'apiVersion':'v1','kind':'ConfigMap','metadata':{'name':name,'namespace':self.namespace},'data':data})
            elif existing.get('data')!=data:self.kube.patch('configmap',name,self.namespace,{'data':data})
        for room in managed:
            meta, spec = room['metadata'], room['spec']
            try:
                if self.apply and not self.leader.acquire():
                    raise RuntimeError('Controller leadership lost')
                if meta['uid'] in invalid:
                    raise ValueError('World, backup repository or port allocation is shared by multiple GameRooms')
                if meta.get('annotations',{}).get(DELETE_REQUEST):
                    phase=Purge(self.kube,self.runtime,self.namespace,settings.get('lobby',{})).reconcile(room,settings.get('workerImage')) if self.apply else 'Deleting'
                    decisions.append(Decision(phase,None,'',False))
                    reports.append({'room':meta['name'],'phase':phase})
                    continue
                release = releases.get(spec['version'])
                ephemeral=spec.get('world',{}).get('workloadPolicy','Retain')=='Ephemeral'
                if spec['world'].get('bootstrapProtocol')==1:
                    bootstrap.established(room)
                    if not settings.get('lobby',{}).get('recoveryEnabled') or not release or release.get('recoveryProtocol')!=1:raise ValueError('Fresh-world authorization requires the durable recovery protocol')
                if ephemeral and (not settings.get('lobby',{}).get('recoveryEnabled') or not release or release.get('recoveryProtocol')!=1):raise ValueError('Disposable workloads require the committed recovery protocol')
                active = room.get('status', {}).get('activeRelease')
                stopping = meta.get('deletionTimestamp') or spec.get('state') == 'Suspended'
                if not stopping:
                    forwards = settings.get('variables', {}).get('forwards', {})
                    network = spec.get('network', {})
                    for port in ('game', 'direct'):
                        matching = [forward for forward in forwards.values() if forward['protocol'] == 'udp'
                                    and forward['listen_port'] == network.get('publicPorts', {}).get(port)
                                    and forward['target_port'] == network.get('nodePorts', {}).get(port)
                                    and forward['target_ip'] == network.get('targetIP')]
                        if not matching:
                            raise ValueError('Public route is not declared in the shared gateway configuration')
                if not stopping and image_valid(release) and active:
                    if int(release['steamBuildId']) < int(active['steamBuildId']):
                        raise ValueError('Downgrading requires an explicit restored-world workflow')
                    if room.get('status', {}).get('version') == spec['version'] and active != release:
                        raise ValueError('Existing release catalogue keys are immutable')
                if self.apply and FINALIZER not in meta.get('finalizers', []):
                    if meta.get('deletionTimestamp'):
                        raise ValueError('Deleting room has no world-preservation finalizer')
                    self.kube.patch(RESOURCE, meta['name'], meta['namespace'], {'metadata': {
                        'resourceVersion': meta['resourceVersion'], 'finalizers': meta.get('finalizers', []) + [FINALIZER]}})
                    reports.append({'room': meta['name'], 'phase': 'ProtectingWorld'})
                    continue
                key_archive_snapshot=room.get('status',{}).get('keyArchiveSnapshot')
                credentials_ready=None
                if self.apply and (image_valid(release) or stopping and image_valid(active)):
                    broker=LobbySecrets(self.kube,self.namespace,settings.get('lobby',{}))
                    credentials_ready=broker.ensure(room,release if image_valid(release) else active)
                    key_archive_snapshot=getattr(broker,'archive_snapshot',None) or key_archive_snapshot
                    if credentials_ready is False and not stopping:
                        decisions.append(Decision('ProtectingCredentials',None,'',bool(room.get('status',{}).get('gatewayRequired'))))
                        status=dict(room.get('status',{}),phase='ProtectingCredentials',observedGeneration=meta['generation'])
                        self.kube.patch(RESOURCE,meta['name'],meta['namespace'],{'status':status},status=True)
                        reports.append({'room':meta['name'],'phase':'ProtectingCredentials'})
                        continue
                if self.apply and release and release.get('recoveryProtocol')==1 and settings.get('lobby',{}).get('recoveryEnabled') and not room.get('status',{}).get('recoveryPoint') and not room.get('status',{}).get('worldReady') and not room.get('status',{}).get('worldVolumeUid'):
                    recovered=checkpoints.load(self.kube,room,release,self.namespace,settings['lobby'],require=bootstrap.require_catalogue(room))
                    if recovered:
                        if spec['state']!='Suspended' or recovered['point']['provenance']['requestId']!=meta.get('annotations',{}).get('lobby.bingo/last-request'):raise ValueError('Recovery requires a confirmed shutdown intent and excluded previous writer')
                        room=copy.deepcopy(room)
                        room.setdefault('status',{}).update(recoveryPoint=recovered['point'],recoveryRebound=True,lastRuntimeUid=recovered['point']['provenance']['runtimeUid'],worldReady=False,version=None,activeRelease=release,everStarted=True,recoveredCatalogSnapshot=recovered['catalogSnapshot'])
                if self.apply and not stopping and image_valid(release):self.runtime.ensure(room,release)
                purpose = 'delete' if meta.get('deletionTimestamp') else 'suspend' if stopping else 'release:' + spec['version']
                identity = request_id(room, purpose)
                if room.get('status',{}).get('recoveryRebound') and not room['status'].get('backup'):
                    point=room['status']['recoveryPoint']
                    retained=self.kube.get('pvc',names(room)['volume'],self.namespace)
                    room['status']['backup']={'verified':retained is None,'verifiedAt':point['validation']['checkedAt'],'snapshot':point['data']['snapshotId'],'worldId':spec['world']['id'],'roomUid':meta['uid'],'generation':meta['generation'],'requestId':identity,'recoveryPoint':point,'catalogCommitted':True,'catalogSnapshot':room['status']['recoveredCatalogSnapshot']}
                endpoint_ready=gateway.ready
                hostname=spec.get('network',{}).get('hostname')
                if hostname and endpoint_ready:
                    try:endpoint_ready=gateway.state.get('publicIPv4') in {value[4][0] for value in socket.getaddrinfo(hostname,None,socket.AF_INET)}
                    except OSError:endpoint_ready=False
                observed = self.runtime.observe(room, releases, identity, endpoint_ready)
                health=None
                if release and release.get('healthProtocol')==1:
                    pods=self.kube.listing('pods',meta['namespace'],'gaming.bingops.com/room-uid='+meta['uid'])
                    pods=[p for p in pods if any(c['name']=='pz-server' for c in p['spec']['containers'])]
                    health=collect(self.kube,room,release,pods[0] if len(pods)==1 else None,observed,gateway.state.get('publicIPv4'),endpoint_ready)
                    observed['ready']=observed.get('ready',False) and all(c['status']=='pass' for c in health['checks'].values())
                decision = bootstrap.before_start(room,observed,decide(room, observed, releases),identity)
                if decision.phase=='Suspended' and room.get('status',{}).get('recoveryRebound') and stopping and observed.get('volumePresent') and not observed.get('worldReady'):
                    decision=Decision('Restoring','RestoreWorld',identity,False)
                workload_release=room.get('status',{}).get('workloadRelease')
                if self.apply and ephemeral and decision.phase=='Suspended':
                    if credentials_ready is not True:raise ValueError('Recovery-key archive must be verified before workload release')
                    backup=observed.get('backup') or {};point=observed.get('recoveryPoint')
                    if not point or backup.get('catalogCommitted') is not True:raise ValueError('A committed recovery point is required before workload release')
                    context={'point':point,'catalogSnapshot':backup.get('catalogSnapshot')}
                    if workload_release and workload_release.get('complete') and (workload_release.get('requestId')!=point['provenance']['requestId'] or workload_release.get('generation')!=meta['generation']):workload_release=None
                    rebound=room.get('status',{}).get('recoveryRebound') and not observed.get('volumePresent') and not room.get('status',{}).get('worldVolumeUid')
                    if rebound:
                        # There is no local volume to delete. The recovered point
                        # already proved the last confirmed shutdown request.
                        workload_release={'requestId':point['provenance']['requestId'],'roomUid':meta['uid'],'generation':meta['generation'],'pointId':point['id'],'catalogSnapshot':backup['catalogSnapshot'],'complete':True,'recovered':True}
                    elif not workload_release:
                        loaded=checkpoints.load(self.kube,room,release,self.namespace,settings['lobby'])
                        if loaded['point']!=point or loaded['catalogSnapshot']!=backup.get('catalogSnapshot'):raise ValueError('Published recovery point differs from the shutdown receipt')
                        context=loaded
                    if not rebound:
                        working=copy.deepcopy(room);working.setdefault('status',{}).update(backup=backup,workloadRelease=workload_release)
                        workload_release=release_workload(self.kube,self.runtime,working,context,self.namespace)
                    if not workload_release.get('complete'):decision=Decision('ReleasingVolume',None,identity,False)
                elif ephemeral and decision.phase=='Suspended' and not self.apply:decision=Decision('ReleasingVolume',None,identity,False)
                if self.apply:
                    if decision.operation:
                        self.runtime.perform(room, observed, decision, releases)
                    status = dict(room.get('status', {}),workloadRelease=workload_release,worldVolumeUid=observed.get('volumeUid') or room.get('status',{}).get('worldVolumeUid'),recoveryPoint=observed.get('recoveryPoint'),keyArchiveSnapshot=key_archive_snapshot,lastRuntimeUid=observed.get('runtimeUid') or observed.get('initializedRuntimeUid') or room.get('status',{}).get('lastRuntimeUid'),health=health,operationRequest=identity,volumePresent=observed.get('volumePresent'),runtimePresent=observed.get('runtimePresent',False),runtimeUid=observed.get('runtimeUid'),observedGeneration=meta['generation'], phase=decision.phase,
                                  message=observed.get('error', '') if decision.phase == 'Blocked' else '',
                                  worldReady=observed.get('worldReady', False), version=observed.get('version'),
                                  backup=observed.get('backup', {}), gatewayRequired=decision.needs_gateway,
                                  gatewayPhase='WaitingForDNS' if gateway.ready and not endpoint_ready else gateway.phase, gatewayPublicIPv4=gateway.state.get('publicIPv4'),
                                  gatewayPublicHostnames=([hostname] if hostname and endpoint_ready else gateway.state.get('publicHostnames',[]) if not hostname else []),
                                  everStarted=room.get('status', {}).get('everStarted', False) or observed.get('podExists', False))
                    if observed.get('version') in releases:
                        status['activeRelease'] = releases[observed['version']]
                    if status != room.get('status', {}):
                        self.kube.patch(RESOURCE, meta['name'], meta['namespace'], {'status': status}, status=True)
                    if decision.phase == 'Finalized':
                        # Children are GC-owned; retained world PVC has no ownerRef.
                        self.kube.patch(RESOURCE, meta['name'], meta['namespace'], {'metadata': {
                            'finalizers': [f for f in meta.get('finalizers', []) if f != FINALIZER]}})
                decisions.append(decision)
                reports.append({'room': meta['name'], 'namespace': meta['namespace'], 'phase': decision.phase,
                                'operation': decision.operation, 'needsGateway': decision.needs_gateway})
            except (ValueError, RuntimeError, KeyError) as error:
                # Conservative retention on any incomplete room observation.
                holds=not bool(meta.get('annotations',{}).get(DELETE_REQUEST))
                decisions.append(Decision('Blocked', None, '', holds))
                if self.apply:
                    status = dict(room.get('status', {}), phase='Blocked', message=str(error),
                                  observedGeneration=meta['generation'], gatewayRequired=holds)
                    if status != room.get('status', {}):
                        self.kube.patch(RESOURCE, meta['name'], meta['namespace'], {'status': status}, status=True)
                reports.append({'room': meta['name'], 'phase': 'Blocked', 'reason': str(error)})
        # Finalizer-only room processing is incomplete this tick. Do not infer
        # a zero-consumer gateway transition until every room was observed.
        if len(decisions) != len(managed):
            return reports
        required = shared_gateway_required(decisions, inventory_complete=True)
        if self.apply:
            if not self.leader.acquire():
                raise RuntimeError('Controller leadership lost')
            gateway.reconcile(required, activation_allowed=any(
                r['spec'].get('state', 'Running') == 'Running' and not r['metadata'].get('deletionTimestamp')
                for r in managed))
        reports.append({'gateway': settings.get('name', 'shared'), 'required': required, 'provisioned': gateway.ready})
        return reports


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--context')
    parser.add_argument('--namespace', default='pz-server')
    parser.add_argument('--game-namespace', action='append')
    parser.add_argument('--chart', type=Path, default=Path(__file__).resolve().parents[1] / 'charts/pz-server')
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--once', action='store_true')
    parser.add_argument('--interval', type=int, default=5)
    args = parser.parse_args()
    controller = Controller(Kube(args.context), args.namespace, args.chart,
                            args.game_namespace or [args.namespace], apply=args.apply)
    while True:
        try:
            print(json.dumps(controller.tick()), flush=True)
        except (RuntimeError, ValueError, KeyError):
            print(json.dumps({'phase': 'Blocked', 'reason': 'Reconciliation incomplete; no gateway removal authorized'}), flush=True)
            if args.once:
                raise SystemExit(1)
        if args.once:
            return
        time.sleep(max(1, args.interval))


if __name__ == '__main__':
    main()
