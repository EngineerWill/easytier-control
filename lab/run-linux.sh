#!/usr/bin/env bash
# Matches Python 3.12+ on Ubuntu 24.04. Never run outside a fresh network namespace.
set -euo pipefail
if [[ $# != 1 || ! -f "$1" ]]; then
    echo 'Usage: bash lab/run-linux.sh /path/to/easytier-linux-x86_64-v2.7.2.zip' >&2
    exit 2
fi
if [[ $EUID == 0 ]]; then
    echo 'Run as a normal Linux user. No sudo or host network privileges are needed.' >&2
    exit 2
fi
for tool in python3 unshare nsenter ip nft ping openssl timeout; do
    command -v "$tool" >/dev/null || { echo "Missing $tool" >&2; exit 2; }
done
python3 -I -B -c 'import os,sys; sys.exit(0 if hasattr(os,"setns") else "Requires Python 3.12+ with os.setns")'
here=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
exec timeout -k 5s 12m unshare --user --map-root-user --net --pid --fork --mount-proc --kill-child -- python3 -I -B -u "$here/linux.py" "$1"
