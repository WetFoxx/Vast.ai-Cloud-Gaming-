"""Only an unprivileged GEM test image. Check the real filesystem before registry login."""
import hashlib, json, os, re, subprocess as sp, tarfile
from pathlib import Path, PurePosixPath
import sys

def image(tag):
    img, = json.loads(sp.check_output(['docker','image','inspect',tag]))
    return img
base, new = image('local/gem-base:52d84e24'),image(os.environ['TARGET'])
assert __debug__ and new['Architecture']=='amd64' and new['Os']=='linux'
layers=new['RootFS']['Layers']
assert layers[:49]==base['RootFS']['Layers'] and len(layers)==51
for field in ('Entrypoint','Cmd','Env','WorkingDir','ExposedPorts','Healthcheck','Volumes','Shell'):
    assert new['Config'].get(field)==base['Config'].get(field),field
assert new['Config']['Entrypoint']==['/opt/gem-next/r0-bootstrap-entrypoint.sh']
assert new['Config']['User']=='root'
assert new['Config']['Labels']['org.vastgame.desktop']=='plasma-5.27-x11-preview'
assert new['Config']['Labels']['org.opencontainers.image.revision']==os.environ['REVISION']
print('source',os.environ['REVISION'],'image',new['Id'],'diffIDs',len(layers),layers[-2:])
sensitive=re.compile(rb'-----BEGIN (?:OPENSSH |RSA |EC |DSA |ENCRYPTED )?PRIVATE KEY-----|gh[pousr]_[A-Za-z0-9]{28,}|github_pat_[A-Za-z0-9_]{25,}|tskey-[a-z]+-[a-zA-Z0-9_-]{20,}|ya29\.[A-Za-z0-9_-]{20,}|1//[A-Za-z0-9_-]{40,}|AKIA[A-Z0-9]{16}|Authorization:\s*(?:Basic|Bearer)\s+[a-zA-Z0-9_=-]{20,}|https?://[^/\s:]{1,60}:[^/\s@]{6,80}@',re.I)
assert not sensitive.search(json.dumps(new['Config']).encode())
count=0
with tarfile.open(fileobj=sys.stdin.buffer,mode='r|*') as tar:
    for m in tar:
        name=str(PurePosixPath(m.name))
        if not m.isfile() or not m.size:
            continue
        assert not name.endswith(('rclone.conf','/auth.json','/authorized_keys','/id_rsa','/id_ed25519','/restic.password','/tailscaled.state')) and not re.search(r'/ssh_host_[^/]+_key$',name), 'unexpected credential path'
        if name.startswith(('root/', 'home/', 'etc/', 'opt/gem-next/', 'usr/share/vastgame-desktop/', 'usr/share/applications/vg-','var/log/')) and m.size<8*1024*1024:
            data=tar.extractfile(m).read()
            if b'\x00' not in data:
                assert not sensitive.search(data), 'unexpected secret pattern in '+name
                count+=1
print('Credential paths and text checks passed',count)
