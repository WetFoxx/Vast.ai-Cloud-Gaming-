"""Assemble only the verified configuration and the two new layers atop the original 49."""
import gzip, hashlib, json, os, tarfile, subprocess as sp, shutil
from pathlib import Path
w=Path(os.environ['RUNNER_TEMP'])/'tested'
w.mkdir(mode=0o700)
target=os.environ['TARGET']
m=json.loads(Path('runtime.json').read_bytes())
source, result=json.loads(sp.check_output(['docker','image','inspect','local/gem-base:52d84e24',target]))
assert __debug__ and len(m['layers'])==49
diff=result['RootFS']['Layers']
assert len(diff)==51 and diff[:49]==source['RootFS']['Layers']
assert result['Config']['Labels']['org.opencontainers.image.revision']==os.environ['REVISION']
def sha(f):
    return 'sha256:'+hashlib.file_digest(f,'sha256').hexdigest()
def desc(p,mt):
    with p.open('rb') as f:
        return dict(mediaType=mt,digest=sha(f),size=p.stat().st_size)
archive=w.parent/'desktop.tar'
sp.run(['docker','save','-o',archive,target],check=True)
with tarfile.open(archive,mode='r:') as tar:
    meta,=json.load(tar.extractfile('manifest.json'))
    cfg=tar.extractfile(meta['Config']).read()
    assert json.loads(cfg)['rootfs']['diff_ids']==diff and len(meta['Layers'])==51
    path=w/'config.json'
    path.write_bytes(cfg)
    m['config']=desc(path,'application/vnd.oci.image.config.v1+json')
    assert m['config']['digest']==result['Id']
    for i in [49,50]:
        name=meta['Layers'][i]
        with tar.extractfile(name) as f:
            gz=f.read(2)==b'\x1f\x8b'
        p=w/('layer%d.gz'%i)
        with tar.extractfile(name) as f,p.open('wb') as out:
            if gz: shutil.copyfileobj(f,out,1024*1024)
            else:
                with gzip.GzipFile(filename='',fileobj=out,mode='wb',mtime=0,compresslevel=5) as z:
                    shutil.copyfileobj(f,z,1024*1024)
        with gzip.open(p) as x:
            assert sha(x)==diff[i]
        m['layers'].append(desc(p,'application/vnd.oci.image.layer.v1.tar+gzip'))
archive.unlink()
m['annotations']={'org.opencontainers.image.revision':os.environ['REVISION'],'org.opencontainers.image.title':'VASTGAME Desktop GEM test'}
assert m['mediaType']=='application/vnd.oci.image.manifest.v1+json'
out=w/'manifest.json'
out.write_text(json.dumps(m,separators=(',',':'),sort_keys=True))
print('tested descriptors',m['config'],m['layers'][-2:])
print('validated manifest',desc(out,m['mediaType'])['digest'])
print('exact compact manifest',out.read_text())
