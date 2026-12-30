"""Read the powered-off guest, without trying to chown the runner's exported files."""
from pathlib import Path
import hashlib
import re
import subprocess
import sys

mode = sys.argv[1]
if mode not in ("parallel", "sequential") or not __debug__:
    raise ValueError("invalid invocation")
out = Path(mode)
base = "/upper/home/user/clean/"
def debugfs(command):
    cp = subprocess.run(["/usr/sbin/debugfs", "-R", command, mode+".scratch"],
                        stdin=subprocess.DEVNULL, capture_output=True, check=True, text=True)
    errors = [line for line in cp.stderr.splitlines() if not line.startswith("debugfs ")]
    if errors:
        raise RuntimeError(errors)
    return cp.stdout


def copy_tree(path):
    (out/path).mkdir(parents=True, exist_ok=True)
    for line in debugfs("ls -p " + base + str(path)).splitlines():
        if not line.strip():
            continue
        _, inode, flags, uid, gid, name, size, _ = line.split("/")
        if name in (".", "..") or inode == "0":
            continue
        if not re.fullmatch(r"[a-z0-9][a-z0-9_.-]*", name):
            raise ValueError("unexpected filename")
        child = path/name
        if flags.startswith("04") and len(child.parts) <= 5:
            copy_tree(child)
        else:
            assert flags.startswith("10") and 0 <= int(size) <= 64*1024**2
            target = out/child
            assert not target.exists() and not target.is_symlink()
            debugfs("dump " + base + str(child) + " " + str(target))
            assert target.is_file() and target.stat().st_size == int(size)


copy_tree(Path("evidence/l3_c2"))
copy_tree(Path("l3_c2/agent/wine-logs"))
a = out/"evidence/l3_c2"
b = out/"l3_c2/agent/wine-logs"
names = {p.name for p in a.glob("*.log")}
assert names and names == {p.name for p in b.glob("*.log")}
for name in sorted(names):
    raw = (a/name).read_bytes()
    assert raw == (b/name).read_bytes()
    print("MATCH", hashlib.sha256(raw).hexdigest(), name)
if sys.argv[2] == "0":
    assert len(names) == 12
