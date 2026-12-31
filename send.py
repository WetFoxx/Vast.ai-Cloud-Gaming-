"""Only after local tests. No credentials in the image, command line or publication logs."""
import hashlib, json, os, subprocess as sp, time
from pathlib import Path
from urllib import request as u, error as e
w=Path(os.environ['RUNNER_TEMP'])/'tested'
repo,tag=os.environ['TARGET'].split(':')
secret=os.environ.pop('REGISTRY_ACCESS').encode()+b'\n'
assert __debug__ and repo=='ghcr.io/wetfoxx/vastgame-desktop' and tag=='gem-test-plasma-52d84e24db13-3112'
raw=(w/'manifest.json').read_bytes()
m=json.loads(raw)
assert m['layers'][:-2]==json.loads(Path('runtime.json').read_bytes())['layers']
dg='sha256:'+hashlib.sha256(raw).hexdigest()
print('verified tag candidate',dg,flush=True)
def upload(args):
    p=sp.run([str(w.parent/'oras'),*args[:2],*(['--no-tty'] if args[0]=='blob' else []),'--username','WetFoxx','--password-stdin',*args[2:]],
             cwd=w,capture_output=True,input=secret,timeout=240)
    if p.returncode:
        print('registry result',p.returncode, next((s for s in ('unknown blob','DENIED','denied','unauthorized','timeout','429','403','404','500') if s.encode() in p.stderr),'unconfirmed'),flush=True)
    return p
def token():
    with u.urlopen('https://ghcr.io/token?service=ghcr.io&scope=repository:wetfoxx/vastgame-desktop:pull',timeout=15) as x:
        return json.load(x)['token']
def read(path,auth,head=False):
    req=u.Request('https://ghcr.io/v2/wetfoxx/vastgame-desktop/'+path,method='HEAD' if head else 'GET')
    req.add_unredirected_header('Authorization','Bearer '+auth)
    req.add_header('Accept','application/vnd.oci.image.manifest.v1+json, application/vnd.docker.distribution.manifest.v2+json, application/vnd.oci.image.index.v1+json, application/vnd.docker.distribution.manifest.list.v2+json')
    try:
        with u.urlopen(req,timeout=30) as resp:
            assert resp.status==200
            return resp.headers['Docker-Content-Digest'] if head else resp.read()
    except e.HTTPError as ex:
        if ex.code==404 and (head or [r['code'] for r in json.load(ex)['errors']]==['MANIFEST_UNKNOWN']):
            return None
        raise
auth=token()
assert read('manifests/'+tag,auth) is None
for name,item in zip(['config.json','layer49.gz','layer50.gz'],[m['config'],*m['layers'][-2:]]):
    d=item['digest']
    if read('blobs/'+d,auth,True)!=d:
        p=upload(['blob','push','--descriptor','--media-type',item['mediaType'],repo+'@'+d,name])
        assert p.returncode==0 and json.loads(p.stdout)['digest']==d
    print('verified upload',d,flush=True)
import concurrent.futures
auth=token()
def verify(item):
    d=item['digest']
    for i in range(4):
        if read('blobs/'+d,auth,True)==d:return
        time.sleep(2**i)
    raise RuntimeError('unavailable '+d)
with concurrent.futures.ThreadPoolExecutor(4) as pool:
    list(pool.map(verify,[m['config'],*m['layers']]))
assert read('manifests/'+tag,auth) is None
p=upload(['manifest','push','--media-type',m['mediaType'],os.environ['TARGET'],'manifest.json'])
assert read('manifests/'+tag,token())==raw==read('manifests/'+dg,token())
print('anonymous pull by exact tag + digest',dg)
