"""Durable, incarnation-scoped authorization for an initially empty world."""
import re
from gaas.lifecycle import Decision

UUID = re.compile(r'[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}')


def established(room):
    annotations=room['metadata'].get('annotations',{})
    marker=annotations.get('lobby.bingo/world-established')
    if marker and (not UUID.fullmatch(marker) or marker!=annotations.get('lobby.bingo/provision-request')):
        raise ValueError('World establishment does not match the original creation')
    return bool(marker)


def require_catalogue(room):
    world=room['spec']['world'];meta=room['metadata'];annotations=meta.get('annotations',{})
    return world.get('bootstrap')!='New' or established(room) or world.get('bootstrapProtocol')==1 and annotations.get('lobby.bingo/bootstrap-room-uid')!=meta['uid']


def before_start(room,observed,decision,identity):
    if room['spec']['world'].get('bootstrapProtocol')!=1 or established(room) or room['spec']['state']!='Running':return decision
    meta=room['metadata'];annotations=meta.get('annotations',{})
    if annotations.get('lobby.bingo/bootstrap-room-uid')!=meta['uid']:
        raise ValueError('Fresh-world creation is not authorized for this resource incarnation')
    if observed.get('running') or observed.get('podExists'):
        raise ValueError('An unestablished world cannot have a public game writer')
    if decision.phase not in {'WaitingForGateway','Starting','Running'}:return decision
    backup=observed.get('backup') or {};point=observed.get('recoveryPoint') or {};provenance=point.get('provenance') or {}
    committed=backup.get('verified') is True and backup.get('catalogCommitted') is True and backup.get('requestId')==identity and backup.get('roomUid')==meta['uid'] and backup.get('generation')==meta['generation'] and provenance.get('roomUid')==meta['uid'] and provenance.get('generation')==meta['generation'] and provenance.get('requestId')==annotations.get('lobby.bingo/provision-request')
    if not committed:
        if not observed.get('scheduledBackupSuspended'):return Decision('Stopping','SuspendScheduledBackup',identity,False)
        return Decision('BackingUp','BackupStoppedWorld',identity,False)
    return Decision('EstablishingWorld',None,identity,False)
