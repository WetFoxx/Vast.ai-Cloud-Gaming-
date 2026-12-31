#!/usr/bin/env bash
set -euo pipefail
test "$(uname -m)" = x86_64
sha256sum --check SHA256SUMS
python3 -IB load.py
# The build receives only six allowlisted files, never the CI workspace or its credentials.
DOCKER_BUILDKIT=1 docker build --platform linux/amd64 --provenance=false --pull=false --progress=plain \
  --label "org.opencontainers.image.revision=$REVISION" --build-arg GEM_BASE=local/gem-base:52d84e24 \
  --tag "$TARGET" desktop
probe=$(docker create --network none --entrypoint /bin/true "$TARGET")
trap 'docker rm -f "$probe" >/dev/null' EXIT
docker export "$probe" | python3 -IB inspect_image.py
tar -cf - -C check . -C ../ desktop/open.py | docker run --pull never --rm --platform linux/amd64 --network none -i --workdir /work \
  --tmpfs /opt/gem-next/build:exec,size=128m,mode=0700 --tmpfs /work:exec,size=128m --tmpfs /tmp:exec,size=192m --entrypoint /bin/bash "$TARGET" -ec '
  tar --no-same-owner -xf -
  mkdir -p docker
  mv desktop docker/gem-plasma
  bash verify.sh'
docker run --network none --read-only --user 1000:100 --workdir /opt/gem-next --pull never --rm --cap-drop ALL \
  -i --entrypoint /usr/bin/python3 "$TARGET" -B - <check/uid.py
df -h .
