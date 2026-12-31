#!/usr/bin/env bash
set -euo pipefail
test "$TARGET" = ghcr.io/wetfoxx/vastgame-desktop:gem-test-plasma-52d84e24db13-3112
test "$REVISION" = 52d84e24db139306b783f1d7f4a72ba4a9db05c6
export DOCKER_CONFIG="$RUNNER_TEMP/registry-auth"
mkdir -m 700 "$DOCKER_CONFIG"
trap 'docker logout ghcr.io >/dev/null 2>&1 || true' EXIT
printf '%s' "$REGISTRY_ACCESS" | docker login ghcr.io --username "$GITHUB_ACTOR" --password-stdin
unset REGISTRY_ACCESS
python3 -IB - <<'PY'
import os, urllib.request as u, urllib.error as e, json
repo,tag=os.environ['TARGET'].split(':')
with u.urlopen('https://ghcr.io/token?service=ghcr.io&scope=repository:wetfoxx/vastgame-desktop:pull',timeout=15) as x:
    auth=json.load(x)['token']
req=u.Request('https://ghcr.io/v2/wetfoxx/vastgame-desktop/manifests/'+tag)
req.add_unredirected_header('Authorization','Bearer '+auth)
req.add_header('Accept','application/vnd.oci.image.manifest.v1+json, application/vnd.docker.distribution.manifest.v2+json, application/vnd.oci.image.index.v1+json, application/vnd.docker.distribution.manifest.list.v2+json')
try:
    with u.urlopen(req,timeout=15) as resp:
        raise SystemExit('Target already exists')
except e.HTTPError as ex:
    if ex.code != 404 or [obj['code'] for obj in json.load(ex)['errors']] != ['MANIFEST_UNKNOWN']:
        raise SystemExit('Cannot confirm vacant tag')
PY
docker push "$TARGET"
docker image inspect "$TARGET" --format '{{json .RepoDigests}}'
