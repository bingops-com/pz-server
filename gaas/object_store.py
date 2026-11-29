"""Bounded HTTPS S3 access. Never logs URLs, credentials, payloads or raw errors."""
from datetime import datetime, timezone
import hashlib
import hmac
import http.client
import re
from urllib.parse import quote, urlsplit
import xml.etree.ElementTree as ET


class ObjectStore:
    def __init__(self, repository, credentials):
        url = urlsplit(repository[3:])
        if not repository.startswith('s3:https://') or url.username or url.password or url.query or url.fragment or not re.fullmatch(r'[a-f0-9]{32}\.r2\.cloudflarestorage\.com', url.netloc):
            raise ValueError('Unapproved object endpoint')
        parts = url.path.strip('/').split('/', 1)
        if len(parts) != 2 or not parts[0] or not parts[1] or any(s in ('', '.', '..') for s in parts[1].split('/')):
            raise ValueError('A nonempty scoped prefix is required')
        self.host, self.bucket, self.prefix, self.credentials = url.netloc, parts[0], parts[1].rstrip('/')+'/', credentials

    def request(self, method, key=None, query=None, body=b'', missing_ok=False):
        if key is not None and not key.startswith(self.prefix):
            raise ValueError('Object is outside the authorized prefix')
        uri = quote('/'+self.bucket+('/'+key if key is not None else ''), safe='/~')
        query = query or {}
        canonical_query = '&'.join(quote(str(k), safe='~')+'='+quote(str(v), safe='~') for k,v in sorted(query.items()))
        moment = datetime.now(timezone.utc);stamp = moment.strftime('%Y%m%dT%H%M%SZ');day = moment.strftime('%Y%m%d')
        payload = hashlib.sha256(body).hexdigest()
        headers = {'host':self.host,'x-amz-date':stamp,'x-amz-content-sha256':payload,'x-amz-security-token':self.credentials['AWS_SESSION_TOKEN']}
        signed = ';'.join(sorted(headers));canonical_headers = ''.join(k+':'+headers[k]+'\n' for k in sorted(headers))
        canonical = '\n'.join([method,uri,canonical_query,canonical_headers,signed,payload])
        scope = day+'/auto/s3/aws4_request';message = 'AWS4-HMAC-SHA256\n'+stamp+'\n'+scope+'\n'+hashlib.sha256(canonical.encode()).hexdigest()
        signing = ('AWS4'+self.credentials['AWS_SECRET_ACCESS_KEY']).encode()
        for value in [day,'auto','s3','aws4_request']:signing = hmac.new(signing,value.encode(),hashlib.sha256).digest()
        signature = hmac.new(signing,message.encode(),hashlib.sha256).hexdigest()
        headers['Authorization'] = 'AWS4-HMAC-SHA256 Credential='+self.credentials['AWS_ACCESS_KEY_ID']+'/'+scope+', SignedHeaders='+signed+', Signature='+signature
        connection = http.client.HTTPSConnection(self.host,timeout=30)
        try:
            connection.request(method,uri+('?' + canonical_query if canonical_query else ''),body=body,headers=headers)
            response=connection.getresponse();data=response.read(2*1024*1024+1)
            if missing_ok and method=='HEAD' and response.status==404:return None
            if len(data)>2*1024*1024 or response.status not in (200,204):raise RuntimeError('Scoped object request failed')
            return data
        finally:connection.close()

    def exists(self,key):return self.request('HEAD',key,missing_ok=True) is not None

    def listing(self, multipart=False):
        query={'prefix':self.prefix,**({'uploads':''} if multipart else {'list-type':'2','max-keys':'1000'})}
        seen=set()
        while True:
            root=ET.fromstring(self.request('GET',query=query));ns={'s':'http://s3.amazonaws.com/doc/2006-03-01/'}
            expected='ListMultipartUploadsResult' if multipart else 'ListBucketResult'
            if root.tag!='{'+ns['s']+'}'+expected or root.findtext('s:IsTruncated',namespaces=ns) not in ('true','false'):
                raise ValueError('Unrecognized object listing response')
            returned=root.findtext('s:Prefix',namespaces=ns)
            if returned is not None and returned!=self.prefix:raise ValueError('Listing prefix changed')
            records=[]
            for item in root.findall('s:Upload' if multipart else 's:Contents',ns):
                key=item.findtext('s:Key',namespaces=ns)
                if not isinstance(key,str) or not key.startswith(self.prefix):raise ValueError('Listing escaped the instance prefix')
                records.append((key,item.findtext('s:UploadId',namespaces=ns)) if multipart else key)
            yield records
            if root.findtext('s:IsTruncated',namespaces=ns)!='true':return
            if multipart:
                cursor=(root.findtext('s:NextKeyMarker',namespaces=ns),root.findtext('s:NextUploadIdMarker',namespaces=ns))
                if not cursor[0] or not cursor[0].startswith(self.prefix):raise ValueError('Invalid multipart continuation')
                query.update({'key-marker':cursor[0],'upload-id-marker':cursor[1] or ''})
            else:
                cursor=root.findtext('s:NextContinuationToken',namespaces=ns)
                if not cursor:raise ValueError('Missing continuation')
                query['continuation-token']=cursor
            if cursor in seen:raise ValueError('Object continuation did not advance')
            seen.add(cursor)

    def purge(self):
        removed=aborted=0
        for batch in self.listing(multipart=True):
            for key,identity in batch:
                if not identity:raise ValueError('Missing upload identity')
                self.request('DELETE',key,{'uploadId':identity});aborted+=1
        # Restart listing after each bounded batch, avoiding skipped keys while deleting.
        for _ in range(10000):
            batch=next(self.listing())
            if not batch:break
            for key in batch:self.request('DELETE',key);removed+=1
        else:raise RuntimeError('Purge has exceeded its bounded work budget')
        if any(batch for batch in self.listing()) or any(batch for batch in self.listing(multipart=True)):
            raise RuntimeError('Instance storage is not empty')
        return {'objectsRemoved':removed,'uploadsAborted':aborted,'empty':True}
