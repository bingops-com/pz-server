"""Exercise packaged kubectl authentication against a disposable local TLS API."""
import http.server
import json
import os
from pathlib import Path
import ssl
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch
from gaas.kube import Kube


@unittest.skipUnless(os.environ.get('LOBBY_INCLUSTER_TEST')=='true','Requires the isolated CI service-account tmpfs')
class InClusterAuthenticationTests(unittest.TestCase):
    def test_default_config_uses_service_account_ca_and_token_without_external_network(self):
        account=Path('/var/run/secrets/kubernetes.io/serviceaccount')
        self.assertEqual(list(account.iterdir()),[],'Never overwrite a real service-account mount')
        with tempfile.TemporaryDirectory(prefix='synthetic-api-') as folder:
            root=Path(folder);certificate=root/'certificate.pem';key=root/'key.pem';requests=[]
            subprocess.run(['openssl','req','-x509','-newkey','rsa:2048','-nodes','-days','1','-subj','/CN=127.0.0.1','-addext','subjectAltName=IP:127.0.0.1','-keyout',str(key),'-out',str(certificate)],capture_output=True,check=True)
            class Handler(http.server.BaseHTTPRequestHandler):
                def do_GET(self):
                    requests.append((self.path,self.headers.get('Authorization')))
                    data=b'{"gitVersion":"test-only-incluster"}';self.send_response(200);self.send_header('Content-Type','application/json');self.send_header('Content-Length',str(len(data)));self.end_headers();self.wfile.write(data)
                def log_message(self,*args):pass
            server=http.server.ThreadingHTTPServer(('127.0.0.1',0),Handler);context=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER);context.load_cert_chain(certificate,key);server.socket=context.wrap_socket(server.socket,server_side=True)
            (account/'ca.crt').write_bytes(certificate.read_bytes());(account/'token').write_text('SYNTHETIC_SERVICE_ACCOUNT_ONLY');(account/'namespace').write_text('test-only')
            thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
            try:
                with patch.dict(os.environ,{'KUBERNETES_SERVICE_HOST':'127.0.0.1','KUBERNETES_SERVICE_PORT':str(server.server_port),'HOME':folder,'KUBECONFIG':str(root/'no-kubeconfig')}):
                    self.assertEqual(json.loads(Kube().call(['get','--raw','/version']))['gitVersion'],'test-only-incluster')
                self.assertEqual(requests,[('/version','Bearer SYNTHETIC_SERVICE_ACCOUNT_ONLY')])
            finally:
                server.shutdown();server.server_close();thread.join(timeout=3)
                for name in ('ca.crt','token','namespace'):(account/name).unlink()
