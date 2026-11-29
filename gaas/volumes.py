"""Guarded removal of a disposable working volume, never of durable backups."""
from datetime import datetime, timezone
import copy
from gaas.runtime import names,UID_LABEL,WORLD_LABEL
from gaas.kube import job_state
from gaas.checkpoints import contract


def binding(kube,room,namespace):
    name=names(room)['volume'];pvc=kube.get('pvc',name,namespace)
    if not pvc:return None
    if pvc['metadata'].get('labels',{}).get(WORLD_LABEL)!=room['spec']['world']['id']:raise ValueError('Working volume identity mismatch')
    volume=pvc.get('spec',{}).get('volumeName');pv=kube.get('pv',volume,namespace) if volume else None
    if not pv or pv.get('spec',{}).get('claimRef',{}).get('uid')!=pvc['metadata']['uid'] or pv['spec'].get('persistentVolumeReclaimPolicy')!='Delete':raise ValueError('Working volume reclamation is not verifiable')
    terms=pv['spec'].get('nodeAffinity',{}).get('required',{}).get('nodeSelectorTerms',[])
    hosts={v for term in terms for item in term.get('matchExpressions',[]) if item.get('key')=='kubernetes.io/hostname' and item.get('operator')=='In' for v in item.get('values',[])}
    if len(hosts)!=1:raise ValueError('Working volume requires an identified local node')
    nodes=kube.listing('nodes',labels='kubernetes.io/hostname='+next(iter(hosts)))
    if len(nodes)!=1:raise ValueError('Storage node identity is missing')
    node=nodes[0]
    result={'name':name,'uid':pvc['metadata']['uid'],'pvName':pv['metadata']['name'],'pvUid':pv['metadata']['uid'],'nodeName':node['metadata']['name'],'nodeUid':node['metadata']['uid']}
    healthy(kube,result,namespace);return result


def healthy(kube,volume,namespace):
    node=kube.get('node',volume['nodeName'],namespace)
    if not node or node['metadata']['uid']!=volume['nodeUid'] or not any(c.get('type')=='Ready' and c.get('status')=='True' for c in node.get('status',{}).get('conditions',[])):raise ValueError('Previous storage writer is not safely excluded')


def release(kube,runtime,room,checkpoint,namespace):
    identity=room['metadata']['labels']['lobby.bingo/instance-id'];point=checkpoint['point'];contract['validate'](point,identity,room['spec']['world']['id'])
    backup=room.get('status',{}).get('backup') or {};meta=room['metadata']
    if room['spec']['state']!='Suspended' or point['provenance']['roomUid']!=meta['uid'] or point['provenance']['generation']!=meta['generation'] or point['provenance']['requestId']!=meta.get('annotations',{}).get('lobby.bingo/last-request') or backup.get('recoveryPoint')!=point or not backup.get('catalogCommitted') or backup.get('catalogSnapshot')!=checkpoint['catalogSnapshot'] or not backup.get('verified'):
        raise ValueError('Working volume has no committed recovery proof for this shutdown')
    if runtime.world_users(room) or runtime.active_jobs(room) or runtime.controller_conflict(room):raise ValueError('A world writer has not been excluded')
    progress=copy.deepcopy(room.get('status',{}).get('workloadRelease') or {})
    if progress and (progress.get('requestId')!=point['provenance']['requestId'] or progress.get('roomUid')!=meta['uid']):raise ValueError('Workload release belongs to another request')
    if progress.get('complete') is True:return progress
    if not progress:
        volume=binding(kube,room,namespace)
        if not volume:raise ValueError('Working volume disappeared without a release proof')
        progress={'requestId':point['provenance']['requestId'],'roomUid':meta['uid'],'generation':meta['generation'],'pointId':point['id'],'catalogSnapshot':checkpoint['catalogSnapshot'],'volume':volume,'complete':False}
        return progress
    volume=progress['volume'];healthy(kube,volume,namespace)
    # Re-read intent immediately before a destructive boundary. API writes are
    # additionally fenced by the controller's renewed leadership lease.
    current=kube.get('gamerooms.gaming.bingops.com',meta['name'],namespace)
    if not current or current['metadata']['uid']!=meta['uid'] or current['metadata']['generation']!=meta['generation'] or current['spec']['state']!='Suspended' or current['metadata'].get('annotations',{}).get('lobby.bingo/last-request')!=progress['requestId']:raise ValueError('Intent changed while releasing the workload')
    cron=kube.get('cronjob',names(room)['backup'],namespace)
    if cron:
        if cron['metadata'].get('labels',{}).get(UID_LABEL)!=meta['uid'] or not any(r.get('kind')=='GameRoom' and r.get('uid')==meta['uid'] for r in cron['metadata'].get('ownerReferences',[])) or not cron['spec'].get('suspend'):raise ValueError('Scheduled backup is not safely stopped')
        kube.delete_uid(cron);return progress
    for job in kube.listing('jobs',namespace,UID_LABEL+'='+meta['uid']):
        if job_state(job)=='Pending':raise ValueError('Offline operation is still active')
        if not any(r.get('kind')=='GameRoom' and r.get('uid')==meta['uid'] for r in job['metadata'].get('ownerReferences',[])):raise ValueError('Offline operation ownership mismatch')
        kube.delete_uid(job);return progress
    pvc=kube.get('pvc',volume['name'],namespace)
    if pvc:
        if pvc['metadata']['uid']!=volume['uid']:raise ValueError('Working volume was replaced')
        if pvc.get('spec',{}).get('volumeName')!=volume['pvName']:raise ValueError('Working volume binding changed')
        kube.delete_uid(pvc);return progress
    pv=kube.get('pv',volume['pvName'],namespace)
    if pv:
        if pv['metadata']['uid']!=volume['pvUid']:raise ValueError('Storage allocation was replaced')
        return progress
    progress.update(complete=True,completedAt=datetime.now(timezone.utc).isoformat().replace('+00:00','Z'))
    return progress
