"""Bounded read-only game probes. Never return credentials or protocol payloads."""
import base64
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime,timezone
import ipaddress
import secrets
import socket
import struct
import time


def stamp():return datetime.now(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00','Z')

def exact(sock,size,deadline=None):
    value=b''
    while len(value)<size:
        if deadline is not None:
            remaining=deadline-time.monotonic()
            if remaining<=0:raise TimeoutError('Game probe deadline')
            sock.settimeout(remaining)
        chunk=sock.recv(size-len(value))
        if not chunk:raise ValueError('Incomplete game protocol frame')
        value+=chunk
    return value

def rcon(host,port,password,timeout=1):
    deadline=time.monotonic()+3*timeout
    def packet(identity,kind,body):
        payload=struct.pack('<ii',identity,kind)+body.encode()+b'\0\0'
        return struct.pack('<i',len(payload))+payload
    def receive(sock):
        size=struct.unpack('<i',exact(sock,4,deadline))[0]
        if not 10<=size<=16384:raise ValueError('Invalid game protocol frame')
        data=exact(sock,size,deadline)
        if data[-2:]!=b'\0\0':raise ValueError('Invalid game frame terminator')
        return (*struct.unpack('<ii',data[:8]),data[8:-2])
    with socket.create_connection((host,port),timeout=timeout) as sock:
        sock.sendall(packet(1,3,password));authenticated=False
        for _ in range(2):
            identity,kind,_=receive(sock)
            if identity==-1:raise ValueError('Game authentication failed')
            if identity==1 and kind==2:authenticated=True;break
        if not authenticated:raise ValueError('Game authentication incomplete')
        # Existing read-only diagnostic command; discard its entire body.
        sock.sendall(packet(2,2,'players'));identity,kind,body=receive(sock)
        if identity!=2 or kind!=0 or not body:raise ValueError('Game command did not respond')
    return True

def query(host,port,timeout=.75):
    with socket.socket(socket.AF_INET,socket.SOCK_DGRAM) as sock:
        sock.settimeout(timeout);sock.connect((host,port));challenge=b''
        for _ in range(2):
            sock.send(b'\xff'*4+b'TSource Engine Query\0'+challenge);value=sock.recv(4096)
            if value[:5]==b'\xff'*4+b'A' and len(value)==9:challenge=value[5:9];continue
            if value[:5]!=b'\xff'*4+b'I' or len(value)<6:raise ValueError('Unexpected game query response')
            payload=value[6:]
            for _ in range(4):
                field,separator,payload=payload.partition(b'\0')
                if not separator or not field:raise ValueError('Incomplete game query')
            if len(payload)<10 or b'\0' not in payload[9:]:raise ValueError('Incomplete game version')
            return True
    raise ValueError('Game query challenge incomplete')


def direct_query(host,port,timeout=.75):
    # RakNet's offline ping is read-only and does not open a game connection.
    magic=bytes.fromhex('00ffff00fefefefefdfdfdfd12345678')
    nonce=secrets.token_bytes(8)
    with socket.socket(socket.AF_INET,socket.SOCK_DGRAM) as sock:
        sock.settimeout(timeout);sock.connect((host,port))
        sock.send(b'\x01'+nonce+magic+b'\0'*7+b'\x01')
        value=sock.recv(512)
        if len(value)<33 or value[0]!=0x1c or value[1:9]!=nonce or value[17:33]!=magic:
            raise ValueError('Invalid direct game protocol response')
        return True


def collect(kube,room,release,pod,observed,public_ip,endpoint_ready,*,rcon_probe=rcon,query_probe=query,direct_probe=direct_query):
    scope={'roomUid':room['metadata']['uid'],'generation':room['metadata']['generation'],
           'worldId':room['spec']['world']['id'],'runtimeUid':(pod or {}).get('metadata',{}).get('uid',''),'version':room['spec']['version'],
           'steamBuild':release.get('steamBuildId')}
    checks={name:{'status':'unknown','observedAt':stamp()} for name in ('engine','world','release','route')}
    evidence={'schemaVersion':1,'scope':scope,'checks':checks}
    if not pod or not observed.get('ready') or release.get('healthProtocol')!=1:return evidence
    def result(name,ok):checks[name]={'status':'pass' if ok else 'fail','observedAt':stamp()}
    # The new private local readiness probe validates the actual world/release files.
    result('world',observed.get('worldReady') is True)
    actual=next((c.get('image') for c in pod['spec']['containers'] if c['name']=='pz-server'),None)
    result('release',actual==release.get('runtimeImage') and observed.get('version')==room['spec']['version'])
    def engine():
        try:
            host=str(ipaddress.IPv4Address(pod['status']['podIP']))
            secret=kube.get('secret',room['spec']['serverCredentialsSecretRef'],room['metadata']['namespace'])
            password=base64.b64decode(secret['data']['RCON_PASSWORD'],validate=True).decode()
            if not password or len(password)>256:raise ValueError('Invalid game credential')
            return rcon_probe(host,27015,password) is True
        except (OSError,ValueError,KeyError,TypeError,RuntimeError):return False
    def route():
        if not endpoint_ready:return None
        try:
            target=str(ipaddress.IPv4Address(public_ip));ports=room['spec']['network']['publicPorts']
            return query_probe(target,ports['game']) is True and direct_probe(target,ports['direct']) is True
        except (OSError,ValueError,KeyError,TypeError):return False
    with ThreadPoolExecutor(max_workers=2) as pool:
        engine_future=pool.submit(engine);route_future=pool.submit(route)
        result('engine',engine_future.result())
        route_result=route_future.result()
        if route_result is not None:result('route',route_result)
    return evidence
