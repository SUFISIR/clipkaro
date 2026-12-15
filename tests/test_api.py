import sys; sys.path.insert(0,'api')
from fastapi.testclient import TestClient
import main
c=TestClient(main.app)
def test_health(): assert c.get('/health').status_code==200
def test_shorten_ok():
 r=c.post('/shorten',json={'url':'https://example.com/x'}); assert r.status_code==200 and r.json()['code']
def test_shorten_reject_js(): assert c.post('/shorten',json={'url':'javascript:alert(1)'}).status_code==400
def test_ssrf_blocked(): assert c.post('/info',json={'url':'http://127.0.0.1/admin'}).status_code==400
def test_probe_removed(): assert c.get('/probe?url=x').status_code==404
def test_batch_too_many(): assert c.post('/batch',json={'urls':['https://example.com']*6}).status_code==400
def test_body_too_large(): assert c.post('/shorten',content=b'x'*70000,headers={'Content-Type':'application/json'}).status_code==413
def test_cors_restricted():
 r=c.get('/health',headers={'Origin':'https://evil.example'}); assert r.headers.get('access-control-allow-origin')!='*'
def test_security_headers(): assert c.get('/health').headers.get('x-content-type-options')=='nosniff'

def test_private_host_rejected():
    assert main._public_host("http://127.0.0.1/") is False
    assert main._public_host("http://169.254.169.254/latest/meta-data/") is False

def test_shorten_rejects_non_http():
    assert c.post('/shorten',json={'url':'ftp://example.com/file'}).status_code==400

def test_file_path_traversal_rejected():
    r=c.get('/file/000000000000/../../etc/passwd')
    assert r.status_code in (400,404)
