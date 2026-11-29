import base64
import hashlib
import hmac
import json
import unittest
from gaas.lobby_secrets import temporary,LobbySecrets

REPO='s3:https://'+'a'*32+'.r2.cloudflarestorage.com/test-only/lobby/one/world'
PARENT={'AWS_ACCESS_KEY_ID':'example-parent','AWS_SECRET_ACCESS_KEY':'example-parent-secret','RESTIC_PASSWORD':'example-binary-password'}

class Kube:
 def __init__(self):self.objects={};self.writes=0
 def get(self,kind,name,namespace):return self.objects.get((namespace,name))
 def create(self,obj):
  obj['metadata']['resourceVersion']='1';self.objects[(obj['metadata']['namespace'],obj['metadata']['name'])]=obj;self.writes+=1
 def replace(self,obj):self.create(obj)

class LobbyCredentialTests(unittest.TestCase):
 def test_short_lived_credentials_bind_bucket_prefix_and_actions(self):
  value,expiry=temporary(PARENT,REPO,now=100,write=False)
  token=base64.b64decode(value['AWS_SESSION_TOKEN']).decode()[4:];header,payload,signature=token.split('.')
  claims=json.loads(base64.urlsafe_b64decode(payload+'='*(-len(payload)%4)))
  self.assertEqual(claims['bucket'],'test-only');self.assertEqual(claims['paths']['prefixPaths'],['lobby/one/world/']);self.assertEqual(claims['scope'],'object-read-only');self.assertEqual(claims['exp'],expiry);self.assertEqual(claims['exp']-claims['iat'],7200)
  self.assertEqual(value['AWS_SECRET_ACCESS_KEY'],hashlib.sha256(token.encode()).hexdigest());self.assertNotEqual(value['AWS_SECRET_ACCESS_KEY'],PARENT['AWS_SECRET_ACCESS_KEY'])
  expected=base64.urlsafe_b64encode(hmac.new(PARENT['AWS_SECRET_ACCESS_KEY'].encode(),(header+'.'+payload).encode(),hashlib.sha256).digest()).rstrip(b'=').decode();self.assertEqual(signature,expected)
 def test_unbounded_and_embedded_credentials_are_refused(self):
  for url in ['https://example.invalid','s3:https://user:pass@example.invalid/bucket/path','s3:https://'+'a'*32+'.r2.cloudflarestorage.com/bucket','s3:https://'+'a'*32+'.r2.cloudflarestorage.com/bucket/../other']:
   with self.subTest(url=url),self.assertRaises((ValueError,IndexError)):temporary(PARENT,url)
 def fixture(self):
  k=Kube();identity='12345678-1234-1234-1234-123456789abc';compact=identity.replace('-','');base=REPO.rsplit('/lobby/',1)[0]+'/lobby';room={'metadata':{'name':'i-'+compact,'namespace':'gaming','labels':{'lobby.bingo/instance-id':identity}},'spec':{'world':{'id':'i-'+compact,'repository':base+'/'+identity+'/world','credentialsSecretRef':'lobby-world-'+compact},'serverCredentialsSecretRef':'lobby-game-'+compact}}
  k.objects[('gaming','parent')]={'data':{key:base64.b64encode(value.encode()).decode() for key,value in PARENT.items()}}
  release={'runtimeImage':'example.invalid/test@sha256:'+'a'*64,'binaryRepository':REPO.rsplit('/lobby/',1)[0]+'/releases','binarySnapshot':'a'*64};broker=LobbySecrets(k,'gaming',{'enabled':True,'worldRepositoryBase':base,'parentSecretRef':'parent','keyRepositoryBase':base+'-keys'})
  return k,room,release,broker
 def test_game_secrets_never_contain_parent_or_storage_credentials(self):
  k,room,release,broker=self.fixture();broker.ensure(room,release);game=k.objects[('gaming',room['spec']['serverCredentialsSecretRef'])]
  self.assertEqual(set(game['data']),{'ADMIN_PASSWORD','SERVER_PASSWORD','RCON_PASSWORD'});before=k.writes;broker.ensure(room,release);self.assertEqual(k.writes,before)
  lease=k.objects[('gaming',room['spec']['world']['credentialsSecretRef'])];self.assertIn('AWS_SESSION_TOKEN',lease['data']);self.assertNotEqual(base64.b64decode(lease['data']['RESTIC_PASSWORD']).decode(),PARENT['RESTIC_PASSWORD'])
 def test_established_credentials_cannot_be_silently_regenerated(self):
  k,room,release,broker=self.fixture();broker.ensure(room,release);del k.objects[('gaming',room['spec']['serverCredentialsSecretRef'])];room['status']={'everStarted':True}
  with self.assertRaises(ValueError):broker.ensure(room,release)
 def test_another_world_repository_is_never_authorized(self):
  k,room,release,broker=self.fixture();room['spec']['world']['repository']=REPO
  with self.assertRaises(ValueError):broker.ensure(room,release)

 def test_connection_projection_contains_only_the_join_password_and_tracks_rotation(self):
  k,room,release,broker=self.fixture();broker.ensure(room,release);compact=room['metadata']['labels']['lobby.bingo/instance-id'].replace('-','')
  view=k.objects[('gaming','lobby-connection-'+compact)];game=k.objects[('gaming','lobby-game-'+compact)]
  self.assertEqual(view['data'],{'SERVER_PASSWORD':game['data']['SERVER_PASSWORD']})
  game['data']['SERVER_PASSWORD']=base64.b64encode(b'ROTATED_TEST_ONLY').decode();broker.ensure(room,release)
  self.assertEqual(k.objects[('gaming','lobby-connection-'+compact)]['data'],{'SERVER_PASSWORD':game['data']['SERVER_PASSWORD']})
