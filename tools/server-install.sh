#!/usr/bin/env bash
# Compact release entry point. Always resolve the configuration beside this file.
set -euo pipefail
umask 077
root=$(cd -- "$(dirname -- "$0")" && pwd -P)
loader="$root/app/install.sh"
[[ -f "$loader" ]] || { echo '请完整解压服务器包，保留 app 目录。' >&2; exit 2; }
case "${1-}" in
    ''|--offline|--check) set -- deploy "$@" ;;
esac
case "$1" in
    menu)
        [[ $# == 1 ]] || { echo 'menu 不接受其他选项。预检请用 bash install.sh --check。' >&2; exit 2; }
        exec /bin/bash "$loader" menu --config "$root/server.conf" ;;
    deploy|server)
        action=$1
        shift
        exec /bin/bash "$loader" "$action" --config "$root/server.conf" "$@"
        ;;
    *) exec /bin/bash "$loader" "$@" ;;
esac
