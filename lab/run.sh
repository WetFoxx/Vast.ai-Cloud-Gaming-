#!/bin/bash
set -euo pipefail
case "$1" in
 A) prev= ;;
 B) prev=A ;;
 verify) prev=B ;;
 *) exit 2 ;;
esac
test ! -e "$1-vault.tar"
job=$(docker create --network none --shm-size=256m --pull never --platform linux/amd64 --entrypoint /bin/bash \
     -e ROLE="$1" local/gem-lab:cards -ec '
   set -eu
   umask 022
   install -d -o1000 -g100 -m700 /run/user/1000
   install -d -m1777 /tmp/.ICE-unix /tmp/.X11-unix
   dbus-uuidgen --ensure
   install -d -m700 /lab
   if test "$ROLE" != A; then
     tar -C /lab -xpf /input.tar
   fi
   export PYTHONPATH=/opt/gem-next:/opt/vastgame/gem-test/agent.pyz
   export PYTHONDONTWRITEBYTECODE=1
   if test "$ROLE" = A; then python3 -Bu -m unittest -v test_managed.Handover; fi
   python3 -Bu /fixture/cards.py "$ROLE"
   if test "$ROLE" != verify; then tar -C /lab -cpf /final.tar vault; fi')
trap 'docker rm -f "$job" >/dev/null' EXIT
if test -n "$prev"; then docker cp "$prev-vault.tar" "$job:/input.tar"; fi
timeout 240 docker start -a "$job"
test "$(docker inspect -f '{{.State.ExitCode}}' "$job")" = 0
if test "$1" != verify; then docker cp "$job:/final.tar" "$1-vault.tar"; fi
