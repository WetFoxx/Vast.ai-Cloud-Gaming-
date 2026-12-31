from gem_r0_lifecycle.wine_scm import verified_wine_scm_helper
from gem_r0_lifecycle.runner_binding import proof
from gem_r0_lifecycle.adapters import WineShutdownAdapter
from tests.qualification.r0.r0_lifecycle_validator import collect_code_hashes
from pathlib import Path
import os, hashlib
p=verified_wine_scm_helper()
assert os.geteuid()==1000 and os.getegid()==100 and os.access(p,os.R_OK)
assert not os.access(p,os.W_OK)
assert p.read_bytes()[:2]==b"MZ"
pins=collect_code_hashes(Path.cwd())
assert len(pins)==103 and pins["gem_r0_lifecycle/wine-device-scm.exe"]==hashlib.sha256(p.read_bytes()).hexdigest()
print("UID/GID",os.geteuid(),os.getegid(),"pinned",len(pins),"SCM",p,"readable, not writable",oct(p.stat().st_mode & 0o777))
from gem_r0_lifecycle.plasma import installed
assert installed()
