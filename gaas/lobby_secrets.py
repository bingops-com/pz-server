"""Trusted credential broker. Parent R2 credentials never reach a game workload."""
import base64
import hashlib
import hmac
import json
import re
import secrets
import time
from urllib.parse import urlsplit
from gaas.kube import job_state,receipt


def binary_secret(release):
    return 'lobby-release-'+hashlib.sha256((release['binaryRepository']+release['binarySnapshot']).encode()).hexdigest()[:16]


def temporary(parent,repository,write=False,now=None):
    now=int(time.time() if now is None else now);url=urlsplit(repository[3:])
    if not repository.startswith('s3:https://') or url.username or url.password or url.query or url.fragment:raise ValueError('Invalid scoped repository')
    bucket,prefix=url.path.lstrip('/').split('/',1)
    if not bucket or not prefix or '..' in prefix.split('/'):raise ValueError('A bounded repository prefix is required')
    account=url.hostname.split('.')[0]
    if not re.fullmatch(r'[0-9a-f]{32}',account):raise ValueError('R2 account endpoint required')
    encode=lambda value:base64.urlsafe_b64encode(json.dumps(value,separators=(',',':')).encode()).rstrip(b'=').decode()
    claims={'sub':account,'iss':parent['AWS_ACCESS_KEY_ID'],'aud':url.netloc,'iat':now,'exp':now+7200,'bucket':bucket,'scope':'object-read-write' if write else 'object-read-only','paths':{'prefixPaths':[prefix.rstrip('/')+'/'],'objectPaths':[]}}
    token=encode({'alg':'HS256','typ':'JWT'})+'.'+encode(claims)
    token+='.'+base64.urlsafe_b64encode(hmac.new(parent['AWS_SECRET_ACCESS_KEY'].encode(),token.encode(),hashlib.sha256).digest()).rstrip(b'=').decode()
    return {'AWS_ACCESS_KEY_ID':parent['AWS_ACCESS_KEY_ID'],'AWS_SECRET_ACCESS_KEY':hashlib.sha256(token.encode()).hexdigest(),'AWS_SESSION_TOKEN':base64.b64encode(('jwt/'+token).encode()).decode()},now+7200


class LobbySecrets:
    def __init__(self,kube,namespace,settings):self.kube,self.namespace,self.settings=kube,namespace,settings

    def ensure(self,room,release):
        identity=room['metadata'].get('labels',{}).get('lobby.bingo/instance-id')
        if not identity:return
        if not self.settings.get('enabled'):raise ValueError('Lobby credential provisioning is not enabled')
        if not re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}',identity):raise ValueError('Invalid instance identity')
        compact=identity.replace('-','');world=room['spec']['world'];repository=self.settings['worldRepositoryBase'].rstrip('/')+'/'+identity+'/world'
        if (room['metadata']['namespace']!=self.namespace or room['metadata']['name']!='i-'+compact or world['id']!='i-'+compact or world['repository']!=repository or world['credentialsSecretRef']!='lobby-world-'+compact or room['spec']['serverCredentialsSecretRef']!='lobby-game-'+compact):raise ValueError('Credential scope does not match the instance')
        annotations=room['metadata'].get('annotations',{})
        if world.get('bootstrapProtocol')==1 and not annotations.get('lobby.bingo/bootstrap-room-uid') and not annotations.get('lobby.bingo/world-established'):return False
        missing=any(not self.existing(name,identity) for name in ('lobby-key-'+compact,'lobby-game-'+compact))
        established=any(room.get('status',{}).get(key) for key in ('everStarted','worldReady','version'))
        if established and missing and not self.settings.get('recoveryEnabled'):
            raise ValueError('Established instance credentials require recovery, never automatic replacement')
        parent_obj=self.kube.get('secret',self.settings['parentSecretRef'],self.namespace)
        if not parent_obj:raise ValueError('Parent storage credentials unavailable')
        parent={k:base64.b64decode(v).decode() for k,v in parent_obj['data'].items()}
        recovered=None
        if missing and self.settings.get('recoveryEnabled'):
            from gaas.recovery_storage import recover_keys
            provision=room['metadata'].get('annotations',{}).get('lobby.bingo/provision-request','')
            allow_new=not established and not annotations.get('lobby.bingo/world-established') and world.get('bootstrap')=='New' and world.get('bootstrapProtocol')==1 and annotations.get('lobby.bingo/bootstrap-room-uid')==room['metadata'].get('uid') and bool(re.fullmatch(r'[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}',provision))
            recovered=recover_keys(parent,self.settings['keyRepositoryBase'].rstrip('/')+'/'+identity,repository,identity,allow_new=allow_new)
            if recovered:
                for name,section in [('lobby-key-'+compact,'worldKey'),('lobby-game-'+compact,'game')]:
                    existing=self.existing(name,identity)
                    if existing and {k:base64.b64decode(v).decode() for k,v in existing['data'].items()}!=recovered[section]:raise ValueError('Existing and recovered instance keys differ')
        key=self.keep('lobby-key-'+compact,recovered['worldKey'] if recovered else {'RESTIC_PASSWORD':secrets.token_urlsafe(32)},identity)
        game=self.keep('lobby-game-'+compact,recovered['game'] if recovered else {k:secrets.token_urlsafe(24) for k in ('ADMIN_PASSWORD','SERVER_PASSWORD','RCON_PASSWORD')},identity)
        if recovered and (key!=recovered['worldKey'] or game!=recovered['game']):raise ValueError('Existing and recovered instance keys differ')
        connection_name='lobby-connection-'+compact
        connection=self.existing(connection_name,identity)
        expected={'SERVER_PASSWORD':base64.b64encode(game['SERVER_PASSWORD'].encode()).decode()}
        if connection is None or connection.get('data')!=expected:
            self.write(connection_name,{'SERVER_PASSWORD':game['SERVER_PASSWORD']},identity,connection)
        self.lease(world['credentialsSecretRef'],parent,repository,key['RESTIC_PASSWORD'],identity,write=True)
        self.lease(binary_secret(release),parent,release['binaryRepository'],parent['RESTIC_PASSWORD'],'release-'+binary_secret(release),write=False)
        if not self.settings.get('keyRepositoryBase'):raise ValueError('Recovery-key archive repository is required')
        payload=json.dumps({'instanceId':identity,'worldKey':key,'game':game},sort_keys=True,separators=(',',':')).encode()
        fingerprint=hashlib.sha256(payload).hexdigest()
        archive_repository=self.settings['keyRepositoryBase'].rstrip('/')+'/'+identity
        recovery_password=hmac.new(parent['RESTIC_PASSWORD'].encode(),('lobby-key-recovery:'+identity).encode(),hashlib.sha256).hexdigest()
        archive_secret='lobby-recovery-'+compact
        self.lease(archive_secret,parent,archive_repository,recovery_password,identity,write=True)
        name='lobby-key-backup-'+compact[:16]+'-'+fingerprint[:12]
        job=self.kube.get('job',name,self.namespace)
        if job is None:
            self.kube.create(self.archive_job(room,release,name,archive_secret,archive_repository,fingerprint))
            return False
        state=job_state(job)
        if state=='Failed':raise ValueError('Recovery-key backup failed; instance startup is blocked')
        if state!='Complete':return False
        value=receipt(self.kube.logs(name,self.namespace),'LOBBY_KEYS_JSON=')
        if value.get('instanceId')!=identity or value.get('fingerprint')!=fingerprint or value.get('verified') is not True or not re.fullmatch(r'[0-9a-f]{64}',value.get('snapshot','')):raise ValueError('Recovery-key backup receipt does not match the instance')
        self.archive_snapshot=value['snapshot']
        return True

    def archive_job(self,room,release,name,secret,repository,fingerprint):
        identity=room['metadata']['labels']['lobby.bingo/instance-id'];compact=identity.replace('-','')
        env={'LOBBY_INSTANCE_ID':identity,'LOBBY_KEYS_FINGERPRINT':fingerprint,'RESTIC_REPOSITORY':repository,'RESTIC_CACHE_DIR':'/tmp/restic-cache','AWS_DEFAULT_REGION':'auto','GOMAXPROCS':'2'}
        return {'apiVersion':'batch/v1','kind':'Job','metadata':{'name':name,'namespace':self.namespace,'labels':{'lobby.bingo/instance-id':identity}},'spec':{'backoffLimit':0,'activeDeadlineSeconds':1800,'template':{'spec':{'restartPolicy':'Never','automountServiceAccountToken':False,'securityContext':{'runAsNonRoot':True,'runAsUser':1000,'runAsGroup':1000,'fsGroup':1000,'seccompProfile':{'type':'RuntimeDefault'}},'containers':[{'name':'recovery','image':release['runtimeImage'],'command':['python3','/usr/local/bin/lobby-key-backup'],'env':[{'name':k,'value':v} for k,v in env.items()],'envFrom':[{'secretRef':{'name':secret}}],'resources':{'requests':{'cpu':'100m','memory':'128Mi'},'limits':{'memory':'512Mi'}},'securityContext':{'allowPrivilegeEscalation':False,'capabilities':{'drop':['ALL']}},'volumeMounts':[{'name':'keys','mountPath':'/run/keys','readOnly':True},{'name':'work','mountPath':'/work'}]}],'volumes':[{'name':'keys','projected':{'defaultMode':288,'sources':[{'secret':{'name':'lobby-key-'+compact,'items':[{'key':'RESTIC_PASSWORD','path':'world/RESTIC_PASSWORD'}]}},{'secret':{'name':'lobby-game-'+compact,'items':[{'key':k,'path':'game/'+k} for k in ('ADMIN_PASSWORD','SERVER_PASSWORD','RCON_PASSWORD')]}}]}},{'name':'work','emptyDir':{}}]}}}}

    def existing(self,name,owner):
        obj=self.kube.get('secret',name,self.namespace)
        if obj and obj['metadata'].get('labels',{}).get('lobby.bingo/credential-owner')!=owner:raise ValueError('Refusing credential adoption')
        return obj

    def keep(self,name,data,owner):
        obj=self.existing(name,owner)
        if obj:return {k:base64.b64decode(v).decode() for k,v in obj['data'].items()}
        self.write(name,data,owner)
        return data

    def lease(self,name,parent,repository,password,owner,write):
        obj=self.existing(name,owner)
        expiry=int((obj or {}).get('metadata',{}).get('annotations',{}).get('lobby.bingo/expires-at','0'))
        if expiry>time.time()+5400:return
        credentials,expiry=temporary(parent,repository,write=write)
        self.write(name,{**credentials,'RESTIC_PASSWORD':password},owner,obj,expiry)

    def write(self,name,data,owner,existing=None,expiry=None):
        metadata={'name':name,'namespace':self.namespace,'labels':{'app.kubernetes.io/managed-by':'gaas-lobby-broker','lobby.bingo/credential-owner':owner}}
        if expiry:metadata['annotations']={'lobby.bingo/expires-at':str(expiry)}
        if existing:metadata['resourceVersion']=existing['metadata']['resourceVersion']
        obj={'apiVersion':'v1','kind':'Secret','type':'Opaque','metadata':metadata,'data':{k:base64.b64encode(v.encode()).decode() for k,v in data.items()}}
        if existing:self.kube.replace(obj)
        else:self.kube.create(obj)
