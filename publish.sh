#!/usr/bin/env bash
set -euo pipefail
test "$TARGET" = ghcr.io/wetfoxx/vastgame-desktop:gem-test-plasma-52d84e24db13-3112
test "$REVISION" = 52d84e24db139306b783f1d7f4a72ba4a9db05c6
python3 -IB send.py
