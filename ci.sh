#!/bin/bash
# Test-only disposable GitHub runner. Neither a real session nor a native L3 result.
set -euo pipefail
test "$GITHUB_REPOSITORY" = WetFoxx/Vast.ai-Cloud-Gaming-
test "$GITHUB_REF" = refs/heads/gem-test/c2-cold68-e779c319
test "$RUNNER_ARCH" = X64
test "$(uname -m)" = x86_64
mkdir results
cd results
date -u; uname -srm; df -h .
test -c /dev/kvm || { echo 'No KVM on this runner'; exit 2; }
sudo apt-get -qq update
sudo apt-get -qq install --no-install-recommends -y acl skopeo qemu-system-x86 seabios e2fsprogs libzstd1
if ! test -r /dev/kvm || ! test -w /dev/kvm; then
    sudo setfacl -m "u:$(id -un):rw" /dev/kvm
fi
python3 -IB - <<'PY'
import os, fcntl
with open("/dev/kvm", "r+b", buffering=0) as kvm:
    assert fcntl.ioctl(kvm, 0xae00, 0) == 12
    os.close(fcntl.ioctl(kvm, 0xae01, 0))
print("KVM_CREATE_VM OK")
PY
repo=ghcr.io/wetfoxx/vastgame-desktop
manifest=2f5d0d6de22465a971a243456a603ed692e0eae05aa44f5de6cf4d5597dd4dd6
layer=56e30a09ed3700318f52585a36089a40e39db6aae4f6f57ebd28e496d55f8bec
base=cc19626b687401377d0a234850b9cfdcbc8392688791e679a10269d02f529a5f
skopeo copy --src-no-creds --retry-times 3 --preserve-digests "docker://$repo@sha256:$manifest" oci:inputs:test
echo "$manifest  inputs/blobs/sha256/$manifest" | sha256sum -c -
echo "$layer  inputs/blobs/sha256/$layer" | sha256sum -c -
tar xzf "inputs/blobs/sha256/$layer" --no-same-owner
mkdir pkgs
while read -r sha name; do
    case "$name" in
      pkgs/linux-image-*) path=l/linux-signed ;;
      pkgs/linux-modules-*) path=l/linux ;;
      pkgs/busybox-static_*) path=b/busybox ;;
      *) exit 2 ;;
    esac
    curl -fsSL --retry 3 "https://archive.ubuntu.com/ubuntu/pool/main/$path/$(basename "$name")" -o "$name"
done < payload/packages.txt
sha256sum -c payload/packages.txt
curl -fsSL --retry 3 https://github.com/GloriousEggroll/proton-ge-custom/releases/download/GE-Proton9-27/GE-Proton9-27.tar.gz -o GE-Proton9-27.tar.gz
skopeo copy --src-no-creds --retry-times 3 --preserve-digests "docker://$repo@sha256:$base" oci:oci:c2
echo "$base  oci/blobs/sha256/$base" | sha256sum -c -
bash payload/build.sh | tee build.log
# Probing KVM and using it must be the same decision. Never fall back to TCG here.
sed -e 's/^accel=tcg$/accel=kvm/' -e 's/^cpu=max$/cpu=host/' payload/run.sh >payload/kvm.sh
grep -qx 'accel=kvm' payload/kvm.sh
grep -qx 'cpu=host' payload/kvm.sh
dir=$PWD
for mode in parallel sequential; do
    date -u
    rc=0
    sudo setfacl -m "u:$(id -un):rw" /dev/kvm
    getfacl /dev/kvm
    bash payload/kvm.sh "$mode" > "$mode.host.log" 2>&1 || rc=$?
    echo "$rc" > "$mode.rc"
    cat "$mode.host.log"
    grep -qx "$mode accel=kvm cpu=host" "$mode.host.log" || exit 2
    grep -q '^VM_BOOT' "$mode.log" || exit 2
done
test "$(cat parallel.rc)" = 0
test "$(cat sequential.rc)" = 0
(cd rootfs/opt/gem-next && python3 -IB "$dir/payload/replay.py" "$dir/parallel" "$dir/sequential") | tee combined.log
date -u
