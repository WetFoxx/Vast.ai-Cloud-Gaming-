#!/bin/bash
set -euo pipefail
umask 077
p=$(realpath "$(dirname "$0")")
dir=$PWD
mode=$1
case "$mode" in parallel|sequential) ;; *) exit 2 ;; esac
test "$(id -u)" -ne 0
test "$(df -Pk .|awk 'END{ print $4 }')" -gt 8500000
test -s disk.raw
accel=kvm
cpu=host
mkdir "$mode" "$mode.media"
echo "$mode" >"$mode.media/mode"
cp "$p"/{cold.py,test.sh,source.sha256} "$mode.media/"
tar -C "$mode.media" -cf "$mode.tar" .
cat /proc/sys/kernel/random/uuid >"$mode.uuid"
test ! -e "$mode.scratch"
/usr/sbin/mke2fs -q -t ext4 -F -m 0 -E lazy_itable_init=1,lazy_journal_init=1 "$mode.scratch" 14G
echo "$mode accel=$accel cpu=$cpu"
rc=0
timeout -k 6 2600 qemu-system-x86_64 \
 -machine pc,accel="$accel" -cpu "$cpu" -m 5376 -smp 4 \
 -no-reboot -nodefaults -display none -nic none -serial stdio -monitor none \
 -uuid "$(cat "$mode.uuid")" -kernel amd64/boot/vmlinuz-6.8.0-31-generic \
 -initrd test-overlay.cpio -drive if=virtio,format=raw,file=disk.raw,readonly=on \
 -drive if=virtio,format=raw,file="$mode.tar",readonly=on \
 -drive if=virtio,format=raw,file="$mode.scratch" \
 -append "console=ttyS0,115200 root=/dev/vda rw init=/geminit loglevel=3 panic=2 random.trust_cpu=on" \
 > "$mode.log" 2>&1 || rc=$?
tail -28 "$mode.log" | cut -c1-450
du -hs "$mode.scratch"
mkdir -p "$mode/l3_c2/agent/state"
for path in context.json c2.json l3_c2/agent/state/ss-state.json l3_c2/{proton-launch,add_proton,add_exp,add_def}.log; do
    /usr/sbin/debugfs -R "dump /upper/home/user/clean/$path $mode/$path" "$mode.scratch" 2>>"$mode.readback"
done
python3 -IB "$dir/readback.py" "$mode" "$rc" >>"$mode.readback"
test "$rc" = 0 && grep -q '^VM_RESULT=0' "$mode.log" || exit 1
(cd rootfs/opt/gem-next && python3 -IB "$p/replay.py" "$dir/$mode")
