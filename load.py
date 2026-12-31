"""Materialize the verified test runtime as an untagged OCI archive, without account credentials."""
import concurrent.futures as cf
import hashlib, json, os, shutil, subprocess as sp, tempfile, time
from pathlib import Path
from urllib import request as u
from urllib.parse import urlparse

ROOT = 'https://ghcr.io'
REPO = 'wetfoxx/vastgame-desktop'
SHA = '1e02c6d5ebe82f16e0f74485dc0f58fc2147cb24ddc4d4ec92ba2b04cb848387'
ALIAS = 'local/gem-base:52d84e24'
raw = Path('runtime.json').read_bytes()
assert __debug__ and hashlib.sha256(raw).hexdigest() == SHA
m = json.loads(raw)
assert len(m['layers']) == 49
url = ROOT + '/token?service=ghcr.io&scope=repository:' + REPO + ':pull'
with u.urlopen(url,timeout=20) as res:
    bearer = 'Bearer ' + json.load(res)['token']


class Redirect(u.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, new):
        dest = urlparse(new)
        if dest.scheme != 'https' or dest.netloc != 'pkg-containers.githubusercontent.com':
            raise ValueError('unexpected CDN')
        return u.Request(new)


def get(d):
    h = d['digest'].split(':')[1]
    req = u.Request(ROOT+'/v2/'+REPO+'/blobs/'+d['digest'])
    req.add_unredirected_header('Authorization', bearer)
    for i in range(4):
        try:
            with u.build_opener(Redirect()).open(req, timeout=100) as f, (blobs/h).open('wb') as out:
                shutil.copyfileobj(f, out, length=1048576)
            with (blobs/h).open('rb') as f:
                assert (blobs/h).stat().st_size == d['size'] and hashlib.file_digest(f, 'sha256').hexdigest() == h
            return
        except Exception as e:
            if i == 3:
                raise RuntimeError('failed to fetch '+h+' '+type(e).__name__) from None
            time.sleep(i+1)


with tempfile.TemporaryDirectory() as work:
    root = Path(work)
    blobs = root/'blobs/sha256'
    blobs.mkdir(parents=True)
    (blobs/SHA).write_bytes(raw)
    (root/'oci-layout').write_text('{"imageLayoutVersion":"1.0.0"}')
    desc = dict(digest='sha256:'+SHA, mediaType=m['mediaType'], size=len(raw),
                platform=dict(os='linux', architecture='amd64'), annotations={'org.opencontainers.image.ref.name':ALIAS})
    (root/'index.json').write_text(json.dumps(dict(schemaVersion=2,manifests=[desc])))
    def name(d): return 'blobs/sha256/' + d['digest'].split(':')[1]
    (root/'manifest.json').write_text(json.dumps([dict(Config=name(m['config']), RepoTags=[ALIAS], Layers=list(map(name,m['layers'])))]))
    with cf.ThreadPoolExecutor(5) as pool:
        list(pool.map(get, [m['config'], *m['layers']]))
    with sp.Popen(['tar','-C',work,'-cf','-','oci-layout','index.json','manifest.json','blobs'],stdout=sp.PIPE) as archive:
        sp.run(['docker','image','load'], stdin=archive.stdout, check=True)
        assert archive.wait()==0
    cfg = m['config']['digest']
    sp.run(['docker','image','tag',cfg,ALIAS],check=True)
    img, = json.loads(sp.check_output(['docker','image','inspect',ALIAS]))
    assert img['Id']==cfg and img['Architecture']=='amd64' and len(img['RootFS']['Layers'])==49
    print('All 49 base layers checked',cfg)
