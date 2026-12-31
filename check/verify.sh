set -euo pipefail
stat -c "%n uid=%u mode=%a" /opt /opt/gem-next /opt/gem-next/build /run
export PYTHONPATH=/opt/gem-next:/opt/vastgame/gem-test/agent.pyz PYTHONDONTWRITEBYTECODE=1
/usr/bin/python3 -B - <<'PY'
from pathlib import Path
import json, hashlib, subprocess
from gem_r0_lifecycle import desktop_video as v, finish_session, finish_pending
assert finish_session.PendingWriters is finish_pending.PendingWriters
assert Path(finish_pending.__file__).is_relative_to("/opt/gem-next")
from tests.qualification.r0.r0_lifecycle_validator import collect_code_hashes
root = Path("/opt/gem-next")
from tests.qualification.r0.r0_managed_l4_evidence import CONTRACT
from gem_r0_lifecycle.finish_session import SessionBoundary
from gem_r0_lifecycle.finish_obligations import BOUNDARY
assert BOUNDARY=="session-boundary-2"
assert CONTRACT=="r0-l4-session-boundary-v2"
assert b"session_wide=True" in (root/"tests/qualification/r0/qualify_r0_native_l3_l4.py").read_bytes()
print("L4",CONTRACT, SessionBoundary.__name__, flush=True)
assert Path(v.__file__).is_relative_to(root)
from gem_r0_lifecycle.plasma import installed, ROOT as profile
assert installed()
print("Plasma profile",hashlib.sha256((profile/"profile.json").read_bytes()).hexdigest())
print("Desktop packages",subprocess.check_output(["dpkg-query","-W","plasma-desktop","plasma-workspace","kwin-x11","dolphin"],text=True))
pins=json.loads(Path("code-sha256.json").read_bytes())
files=json.loads(Path("expected-runtime.json").read_bytes())
assert len(files)==123 and len(pins)==103
for name,h in {**files,**v.LIBRARIES}.items():
    p = root/name
    assert p.resolve()==p and p.is_file() and hashlib.sha256(p.read_bytes()).hexdigest()==h,name
assert {str(f.relative_to(root)) for f in root.rglob("*") if not f.is_dir()}=={k for k in files if not k.startswith("/")}
assert pins==collect_code_hashes(root)
from gem_r0_lifecycle.wine_scm import verified_wine_scm_helper, HELPER_SHA256
helper = verified_wine_scm_helper()
assert helper == root/"gem_r0_lifecycle/wine-device-scm.exe"
assert HELPER_SHA256==pins["gem_r0_lifecycle/wine-device-scm.exe"]
print("SCM", HELPER_SHA256, "mode",oct(helper.stat().st_mode & 0o777))
print("Image runtime verified",len(files),"code",len(pins),"video libraries",len(v.LIBRARIES),flush=True)
PY
/bin/bash -n /opt/gem-next/r0-bootstrap-entrypoint.sh
/usr/bin/python3 -IB /opt/vastgame/gem-test/agent.pyz selftest
# The installed shell helper is the subject of the test; present it at the location used by the source test.
mkdir -p /work/docker/rootfs/usr/local/bin
ln -s /usr/local/bin/wolf-res /work/docker/rootfs/usr/local/bin/wolf-res
mkdir /work/stub
printf "#!/bin/sh\necho 00000000:40:00.0\n" >/work/stub/nvidia-smi
chmod 700 /work/stub/nvidia-smi
for mode in monitor headless; do
  PATH=/work/stub:$PATH /opt/vastgame/display-setup.sh 1920x1200 "$mode"
  grep -E "(BusID|ConnectedMonitor|CustomEDID|UseDisplayDevice|Virtual|MetaModes)" /etc/X11/xorg.conf
  grep -q "PCI:64:0:0" /etc/X11/xorg.conf
  if test "$mode" = monitor; then
    grep -q "CustomEDID" /etc/X11/xorg.conf
    if grep -q "UseDisplayDevice" /etc/X11/xorg.conf; then exit 31; fi
  else
    grep -Eq "UseDisplayDevice.*none" /etc/X11/xorg.conf
    if grep -q "CustomEDID" /etc/X11/xorg.conf; then exit 32; fi
  fi
  python3 -B -c "d=open(\"/etc/X11/wolf.edid\",\"rb\").read(); assert len(d)==128 and sum(d)%256==0"
done
python3 -B -m unittest -v tests.qualification.l4_prep.test_desktop_video tests.qualification.l4_prep.test_desktop_geometry tests.qualification.r0.test_r0_early_gate tests.qualification.r0.test_r0_l4_desktop_profile tests.qualification.r0.test_r0_l4_evidence_export tests.qualification.r0.test_wine_scm tests.qualification.r0.test_exit_ledger.DurableStateFormat tests.preview.test_plasma
