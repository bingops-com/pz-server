"""Single-prefix deletion worker, with only temporary instance credentials."""
import json
import os
import re
from gaas.object_store import ObjectStore


def purge(env=os.environ):
    identity=env['LOBBY_INSTANCE_ID'];request=env['LOBBY_DELETE_REQUEST'];room=env['LOBBY_ROOM_UID'];kind=env['LOBBY_PURGE_KIND']
    for value in (identity,request,room):
        if not re.fullmatch(r'[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}',value):raise ValueError('Invalid purge identity')
    if kind not in ('world','keys'):raise ValueError('Unknown purge scope')
    store=ObjectStore(env['LOBBY_PURGE_REPOSITORY'],env)
    suffix=identity+'/world/' if kind=='world' else identity+'/'
    if not store.prefix.endswith('/'+suffix):raise ValueError('Purge repository is not instance-scoped')
    result=store.purge()
    return {'schemaVersion':1,'instanceId':identity,'requestId':request,'roomUid':room,'kind':kind,**result}


if __name__=='__main__':
    try:result=purge()
    except Exception:raise SystemExit('Instance purge failed; private diagnostics withheld')
    print('LOBBY_PURGE_JSON='+json.dumps(result))
