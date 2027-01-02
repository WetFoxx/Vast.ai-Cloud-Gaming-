"""Add the tested agent and service-wait fix to the public isolated Plasma image, Linux/amd64."""
import base64, copy, gzip, hashlib, http.client, io, json, os, sys, tarfile, time, urllib.parse
from pathlib import Path

REPO = "wetfoxx/vastgame-desktop"
ROOT = "/v2/" + REPO + "/"
BASE = "sha256:fdeab6cb4578b9859aa348f1ea800c736a8287241748b32fb516623f7db07a97"
REV = "08e74ac358e2257467bb779aaac468bca3ea7da3"
TAG = "gem-test-personal-08e74ac358e2-0201-r2"
AGENT = "8856cb42a5a674bef9b578ce207b9b71ba1be53c3f913f337830228ad2cf66e6"
MIME = "application/vnd.oci.image.manifest.v1+json"
FILE = "opt/vastgame/gem-test/agent.pyz"
ADAPTER = "opt/gem-next/gem_r0_lifecycle/adapters.py"
SUPERVISOR = "opt/gem-next/gem_r0_lifecycle/supervisor.py"
WAIT = "opt/gem-next/tests/qualification/r0/test_unit_exit_wait.py"
WAIT_SHA = "514277d02cceab9cde0604de308ad0cd2a3acd8c4498176c0042f0815df83f41"
SUPERVISOR_SHA = "69d8b042c631d420478cf1bb52f9e4c72c1c912ac42acf917d8c463dc1a050f9"
ADAPTER_SHA = "9e414baf5768a9e71c5530123c716607874550aa1f516a3a1d0ca631ebfd04d5"


def sha(b):
    return "sha256:" + hashlib.sha256(b).hexdigest()


def wire(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def request(path, auth="", method="GET", body=None, content=None, host="ghcr.io"):
    assert path.startswith("/") and (host == "ghcr.io" or (
        host == "pkg-containers.githubusercontent.com" and not auth and method == "GET"))
    con = http.client.HTTPSConnection(host, timeout=45)
    headers = {"Accept": MIME if "/manifests/" in path else "*/*"}
    if auth:
        headers["Authorization"] = auth
    if content:
        headers["Content-Type"] = content
    try:
        con.request(method, path, headers=headers, body=body)
        r = con.getresponse()
        return r.status, r.read(1048576), r.getheader("Docker-Content-Digest"), r.getheader("Location")
    finally:
        con.close()


def token(write=False):
    auth = ""
    if write:
        assert os.environ["GITHUB_REPOSITORY"].lower() == "wetfoxx/vast.ai-cloud-gaming-"
        assert os.environ["GITHUB_REF"] == "refs/heads/gem-test-08e74ac3-0201"
        auth = "Basic " + base64.b64encode((os.environ["GITHUB_ACTOR"] + ":" + os.environ["JOB_TOKEN"]).encode()).decode()
    status, data, _, _ = request("/token?service=ghcr.io&scope=repository:" + REPO + (":pull,push" if write else ":pull"), auth)
    assert status == 200, ("token", status)
    return "Bearer " + json.loads(data)["token"]


def manifest(t, ref):
    st, data, dg, _ = request(ROOT + "manifests/" + ref, t)
    assert st == 200 and sha(data) == dg, ("manifest", st)
    return data


def blob(t, obj):
    st, data, _, loc = request(ROOT + "blobs/" + obj["digest"], t)
    if st in (302, 307):
        u = urllib.parse.urlsplit(loc)
        assert u.scheme == "https" and u.netloc == "pkg-containers.githubusercontent.com"
        st, data, _, _ = request(u.path + "?" + u.query, host=u.netloc)
    assert st == 200 and len(data) == obj["size"] and sha(data) == obj["digest"], ("blob", st)
    return data


def assemble(parent, config, agent, compressed=None):
    assert sha(parent) == BASE and sha(agent) == "sha256:" + AGENT
    m, c = json.loads(parent), json.loads(config)
    assert m["mediaType"] == MIME and m["config"]["digest"] == sha(config)
    assert len(config) == m["config"]["size"] and len(m["layers"]) == len(c["rootfs"]["diff_ids"]) == 51
    assert (c["os"], c["architecture"], c["config"]["User"]) == ("linux", "amd64", "root")
    assert c["config"]["Entrypoint"][:3] == ["/usr/bin/python3", "-ISB", "-c"] and not c["config"].get("Cmd")
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.USTAR_FORMAT) as tar:
        adapter = Path("adapters.py").read_bytes()
        assert sha(adapter) == "sha256:" + ADAPTER_SHA
        supervisor = Path("supervisor.py").read_bytes()
        assert sha(supervisor) == "sha256:" + SUPERVISOR_SHA
        wait = Path("unit_wait.py").read_bytes()
        assert sha(wait) == "sha256:" + WAIT_SHA
        for path, content in ((FILE, agent), (ADAPTER, adapter), (SUPERVISOR, supervisor), (WAIT, wait)):
            f = tarfile.TarInfo(path)
            f.mode, f.size = 0o644, len(content)
            tar.addfile(f, io.BytesIO(content))
    layer = buf.getvalue()
    if compressed is None:
        out = io.BytesIO()
        with gzip.GzipFile(fileobj=out, mode="wb", mtime=0, compresslevel=0) as stream:
            stream.write(layer)
        compressed = out.getvalue()
    assert gzip.decompress(compressed) == layer
    c["rootfs"]["diff_ids"].append(sha(layer))
    c["history"].append({"created_by": "COPY agent.pyz adapters.py supervisor.py test_unit_exit_wait.py for GEM test"})
    c["config"]["Labels"].update({"org.opencontainers.image.base.digest": BASE,
        "org.opencontainers.image.base.name": "ghcr.io/" + REPO + "@" + BASE,
        "org.opencontainers.image.revision": REV, "org.gem-next.test-agent": sha(agent)})
    m["annotations"].update({"org.opencontainers.image.revision": REV,
        "org.opencontainers.image.title": "GEM test / Plasma / managed storage"})
    m["layers"].append({"mediaType": "application/vnd.oci.image.layer.v1.tar+gzip",
                        "size": len(compressed), "digest": sha(compressed)})
    new = wire(c)
    m["config"].update(size=len(new), digest=sha(new))
    return compressed, new, wire(m)


def upload(t, data):
    status, _, _, location = request(ROOT+"blobs/uploads/", t, "POST", b"", "application/octet-stream")
    assert status == 202, ("upload", status)
    u = urllib.parse.urlsplit(location)
    assert u.netloc in ("", "ghcr.io") and u.scheme in ("", "https") and not u.fragment
    assert u.path.startswith((ROOT+"blobs/upload/", ROOT+"blobs/uploads/")) and ".." not in u.path
    path = u.path+"?"+(u.query+"&" if u.query else "")+"digest="+sha(data)
    status, _, dg, _ = request(path, t, "PUT", data, "application/octet-stream")
    assert status == 201 and dg == sha(data), ("blob upload", status)


def read_base(t):
    m = manifest(t, BASE)
    assert sha(m) == BASE
    return m, blob(t, json.loads(m)["config"])


def verify(t, parent, cfg, agent):
    actual = manifest(t, TAG)
    assert actual == manifest(t, sha(actual))
    data = json.loads(actual)
    assert len(data["layers"]) == 52 and data["layers"][:-1] == json.loads(parent)["layers"]
    compressed = blob(t, data["layers"][-1])
    layer, new, expected = assemble(parent, cfg, agent, compressed)
    assert actual == expected and blob(t, data["config"]) == new
    return layer, new, expected


def main():
    mode, = sys.argv[1:]
    assert mode in ("plan", "publish", "verify")
    agent = Path("agent.pyz").read_bytes()
    t = token()
    parent, cfg = read_base(t)
    layer, new, expected = assemble(parent, cfg, agent)
    if mode != "verify":
        assert request(ROOT+"manifests/"+TAG, t)[0] == 404, "target tag must be new"
    if mode == "publish":
        auth = token(True)
        assert manifest(auth, BASE) == parent
        upload(auth, layer)
        upload(auth, new)
        assert request(ROOT+"manifests/"+TAG, auth)[0] == 404, "refuse existing tag"
        status, _, dg, _ = request(ROOT+"manifests/"+TAG, auth, "PUT", expected, MIME)
        assert status == 201 and dg == sha(expected), ("publish", status)
        time.sleep(3)
    if mode != "plan":
        layer, new, expected = verify(token(), parent, cfg, agent)
    print(json.dumps(dict(mode=mode, revision=REV, base=BASE, platform="linux/amd64",
          tag=TAG, layers=52, agent=sha(agent), adapter=sha(Path("adapters.py").read_bytes()), supervisor=sha(Path("supervisor.py").read_bytes()), unit_test=sha(Path("unit_wait.py").read_bytes()), config=sha(new), layer=sha(layer),
          digest=sha(expected)), sort_keys=True))


if __name__ == "__main__":
    assert __debug__
    main()
