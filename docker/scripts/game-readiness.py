#!/usr/bin/env python3
"""Private local readiness: verified world binding, Steam build and RCON reply."""
import json,os,runpy,sys
from pathlib import Path

def ready():
    root=Path(os.environ.get('PZ_DATA_DIR','/data'))
    marker=json.loads((root/'Zomboid/.gaas-world.json').read_text())
    if not isinstance(marker,dict):return False
    if marker.get('worldId')!=os.environ['GAAS_WORLD_ID'] or marker.get('serverName')!=os.environ['SERVER_NAME']:return False
    operation=runpy.run_path('/usr/local/bin/gaas-operation',run_name='readiness')
    if operation['steam_build'](root/'server')!=os.environ['STEAM_EXPECTED_BUILD_ID']:return False
    return operation['rcon_ready']() is True

if __name__=='__main__':
    try:ok=ready()
    except (OSError,ValueError,KeyError,RuntimeError):ok=False
    sys.exit(0 if ok else 1)
