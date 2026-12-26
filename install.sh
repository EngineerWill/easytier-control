#!/usr/bin/env bash
# Ubuntu 22.04/24.04, amd64. The single-network installer is not invoked.
set -euo pipefail
umask 077
export ETCTL_INSTALL_PATH="${PATH:-}"
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
root=$(cd -- "$(dirname -- "$0")" && pwd -P)
resources="$root"
if [[ ! -f "$resources/deploy/setup.py" ]]; then resources="$root/payload"; fi
[[ -f "$resources/deploy/setup.py" ]] || { echo '请完整解压安装包后再运行。' >&2; exit 2; }
if [[ $# -eq 0 && ! -f "$root/deploy/etctl.py" && ( -f "$root/client.conf" || -f "$root/join.json" ) ]]; then
    set -- client
fi
if [[ $# -eq 0 && -f "$root/deploy/etctl.py" && -f "$root/server.conf" ]]; then
    set -- deploy
fi
menu_conf=""
if [[ $# -eq 3 && "$1" == menu && "$2" == --config ]]; then
    menu_conf=$3
    set --
elif [[ $# -eq 1 && "$1" == menu ]]; then
    set --
fi
if [[ $# -eq 0 ]]; then
    echo '1  部署云服务器        2  安装客户端'
    echo '3  查看状态            4  启动'
    echo '5  停止                6  重启'
    echo '7  更新程序            8  手动回退 v2.7.2'
    echo '9  卸载并保留备份      0  退出'
    if [[ -f "$root/deploy/etctl.py" ]]; then
        echo '10 终端管理台（申请审批、设备、业务网、通用包）'
        echo '11 注册或修复系统命令（无需重启服务）'
        echo '12 检查并修复两类客户端安装包'
    else
        echo '11 注册或修复系统命令（无需重启服务）'
    fi
    read -rp '请选择 ' answer
    case "$answer" in
        1)
            if [[ -n "$menu_conf" ]]; then set -- deploy --config "$menu_conf"
            else set -- server; fi ;;
        2) set -- client ;; 3) set -- status ;;
        4) set -- start ;; 5) set -- stop ;; 6) set -- restart ;;
        7) set -- update ;; 8) set -- update --offline ;; 9) set -- uninstall ;;
        10) set -- tui ;;
        11) set -- register-cli ;;
        12) set -- packages ;;
        0) exit 0 ;; *) echo '无效选项' >&2; exit 2 ;;
    esac
fi
case "$1" in
    tui|queue|devices|accept|reject|join-package|rotate-join|packages)
        [[ -f "$root/deploy/etctl.py" ]] || { echo '终端管理台需要 Ubuntu 服务器包。' >&2; exit 2; }
        exec /usr/bin/python3 -I -B -u "$root/deploy/etctl.py" "$@" ;;
esac
check=no
offline=no
conf="$root/$1.conf"
if [[ "$1" == deploy ]]; then conf="$root/server.conf"; fi
last=''
for arg in "$@"; do
    if [[ "$last" == --config ]]; then conf=$arg; fi
    case "$arg" in
        --check|-h|--help) check=yes ;;
        --offline) offline=yes ;;
        --config=*) conf=$(printf '%s' "$arg" | cut -d= -f2-) ;;
    esac
    last=$arg
done
if [[ "$check" == no ]]; then
    [[ $EUID -eq 0 ]] || { echo '请使用 sudo bash install.sh 操作' >&2; exit 1; }
    if [[ "$1" == server || "$1" == deploy || "$1" == client ]]; then
        [[ -f "$conf" || ( "$1" == client && -f "$root/join.json" ) ]] || { echo "请使用本站通用包，或准备 $conf。" >&2; exit 2; }
        if [[ -f $conf ]] && grep -Eq '^OFFLINE=true[[:space:]]*$' "$conf"; then offline=yes; fi
        [[ -d /run/systemd/system && -c /dev/net/tun && $(uname -m) == x86_64 ]] || { echo '需要 x86_64 Ubuntu、systemd 和 TUN。' >&2; exit 2; }
        missing=()
        command -v python3 >/dev/null || missing+=(python3)
        command -v ip >/dev/null || missing+=(iproute2)
        command -v nft >/dev/null || missing+=(nftables)
        command -v openssl >/dev/null || missing+=(openssl)
        [[ -s /etc/ssl/certs/ca-certificates.crt ]] || missing+=(ca-certificates)
        if (( ${#missing[@]} )); then
            echo "缺少依赖：${missing[*]}"
            [[ $offline == no ]] || exit 2
            apt-get update
            DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends "${missing[@]}"
        fi
    fi
fi
exec /usr/bin/python3 -I -B -u "$resources/deploy/setup.py" "$@"
