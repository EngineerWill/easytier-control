#!/bin/sh
# EasyTier Control. The installer substitutes only fixed paths and loopback endpoints.
set -u
cli=@CLI@
admin=@ADMIN@
biz=@BUSINESS@
mgmt=@MANAGEMENT@

if [ ! -x "$cli" ]; then
    echo '请使用 sudo etctl，并确认 EasyTier Control 已安装。' >&2
    exit 126
fi

usage() {
    echo 'sudo etctl                  打开中文菜单'
    echo 'sudo etctl peer             业务网节点'
    echo 'sudo etctl mgmt peer        管理网节点'
    echo 'sudo etctl biz route        业务网路由'
    echo 'sudo etctl mgmt route       管理网路由'
    if [ -n "$admin" ] && [ -x "$admin" ]; then
        echo 'sudo etctl tui              进入服务器管理台'
        "$admin" --help
    fi
}

# Use the native CLI directly, never another executable found on PATH.
if [ "$#" -gt 0 ]; then
    case "$1" in
        peer|route)
            action=$1
            shift
            exec "$cli" -p "$biz" "$@" "$action" ;;
        biz|mgmt)
            rpc=$biz
            if [ "$1" = mgmt ]; then rpc=$mgmt; fi
            shift
            if [ "$#" -eq 0 ]; then set -- peer; fi
            exec "$cli" -p "$rpc" "$@" ;;
        help|-h|--help) usage; exit 0 ;;
        *)
            if [ -n "$admin" ] && [ -x "$admin" ]; then exec "$admin" "$@"; fi
            echo '该操作需要新版 Ubuntu 服务器管理台。使用 sudo etctl --help 查看本机命令。' >&2
            exit 2 ;;
    esac
fi

if [ ! -t 0 ] || [ ! -t 1 ]; then usage; exit 0; fi

while :; do
    printf '\n%s\n' 'EasyTier Control · 节点查询'
    echo '  1  业务网节点'
    echo '  2  管理网节点'
    if [ -n "$admin" ] && [ -x "$admin" ]; then
        echo '  3  服务器管理台（审批、设备、安装包）'
    fi
    echo '  0  退出'
    printf '请选择 › '
    IFS= read -r choice || break
    case "$choice" in
        1) rpc=$biz; echo '业务网节点' ;;
        2) rpc=$mgmt; echo '管理网节点' ;;
        3)
            if [ -n "$admin" ] && [ -x "$admin" ]; then
                "$admin" tui
            else
                echo '本机没有服务器管理台。'
            fi
            continue ;;
        0|q|Q) break ;;
        *) echo '请输入菜单中的数字。'; continue ;;
    esac
    "$cli" -p "$rpc" peer || echo '节点查询失败，请检查本机服务和入网状态。' >&2
done
exit 0
