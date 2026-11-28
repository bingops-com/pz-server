"""Read-only scope verification. Never emits credentials, object data or raw errors."""
import base64
from datetime import datetime,timezone
import hashlib
import hmac
import json
import os
import subprocess
from urllib.error import HTTPError
from urllib.parse import quote,urlsplit
from urllib.request import Request,urlopen
from gaas.kube import Kube
from gaas.lobby_secrets import temporary


def get_status(endpoint,path,credentials):
 now=datetime.now(timezone.utc);stamp=now.strftime('%Y%m%dT%H%M%SZ');day=now.strftime('%Y%m%d');empty=hashlib.sha256(b'').hexdigest()
 headers={'host':urlsplit(endpoint).netloc,'x-amz-date':stamp,'x-amz-content-sha256':empty,'x-amz-security-token':credentials['AWS_SESSION_TOKEN']}
 signed=';'.join(sorted(headers));canonical=''.join(k+':'+headers[k]+'\n' for k in sorted(headers));uri=quote(path,safe='/~')
 request='\n'.join(['GET',uri,'',canonical,signed,empty]);scope=day+'/auto/s3/aws4_request';message='AWS4-HMAC-SHA256\n'+stamp+'\n'+scope+'\n'+hashlib.sha256(request.encode()).hexdigest()
 key=('AWS4'+credentials['AWS_SECRET_ACCESS_KEY']).encode()
 for value in [day,'auto','s3','aws4_request']:key=hmac.new(key,value.encode(),hashlib.sha256).digest()
 signature=hmac.new(key,message.encode(),hashlib.sha256).hexdigest();headers['Authorization']='AWS4-HMAC-SHA256 Credential='+credentials['AWS_ACCESS_KEY_ID']+'/'+scope+', SignedHeaders='+signed+', Signature='+signature
 try:
  with urlopen(Request(endpoint+uri,headers=headers),timeout=20) as response:return response.status
 except HTTPError as error:return error.code


def probe():
 kube=Kube('labprod');catalog=json.loads(kube.get('configmap','gaas-release-catalog','gaming')['data']['releases.json']);release=catalog['pz-steam-26486687-r1'];repo=release['binaryRepository']
 source=kube.get('secret','pz-r2-credentials','gaming')['data'];parent={k:base64.b64decode(source[k]).decode() for k in ['AWS_ACCESS_KEY_ID','AWS_SECRET_ACCESS_KEY']}
 credentials,_=temporary(parent,repo,write=False);url=urlsplit(repo[3:]);endpoint='https://'+url.netloc
 allowed=get_status(endpoint,url.path.rstrip('/')+'/config',credentials)
 bucket=url.path.lstrip('/').split('/')[0];denied=get_status(endpoint,'/'+bucket+'/lobby-scope-denied/config',credentials)
 listing=subprocess.run(['restic','--no-cache','--no-lock','-r',repo,'snapshots','--json'],capture_output=True,text=True,env={**os.environ,**credentials,'RESTIC_PASSWORD':base64.b64decode(source['RESTIC_PASSWORD']).decode()},timeout=60)
 restic_ok=listing.returncode==0 and isinstance(json.loads(listing.stdout),list)
 result={'readOnly':True,'resticReadSucceeded':restic_ok,'allowedPrefixStatus':allowed,'otherPrefixStatus':denied,'scopeVerified':allowed==200 and denied==403 and restic_ok,'parentCredentialsPersisted':False}
 print(json.dumps(result))
 return result['scopeVerified']

if __name__=='__main__':
 try:ok=probe()
 except Exception:raise SystemExit('R2 scope probe failed; private diagnostics withheld')
 raise SystemExit(0 if ok else 1)
