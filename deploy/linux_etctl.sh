#!/bin/sh
# EasyTier Control. The installer substitutes only fixed paths and loopback endpoints.
set -u
cli=@CLI@
admin=@ADMIN@
runner=@RUNNER@
biz=@BUSINESS@
mgmt=@MANAGEMENT@

if [ ! -x "$cli" ] && [ ! -r "$runner" ]; then
    echo '请使用 sudo etctl，并确认 EasyTier Control 已安装。' >&2
    exit 126
fi

usage() {
    echo 'sudo etctl                  打开中文菜单'
    echo 'sudo etctl peer             业务网节点'
    echo 'sudo etctl mgmt peer        管理网节点'
    echo 'sudo etctl biz route        业务网路由'
    echo 'sudo etctl mgmt route       管理网路由'
    echo 'sudo etctl status           查看本机服务和版本'
    echo 'sudo etctl restart          重启本机服务'
    echo 'sudo etctl check-update     只查询两个仓库的正式版'
    echo 'sudo etctl update           检查更新，确认后升级'
    echo 'sudo etctl rollback         校验并回退本机程序'
    echo 'sudo etctl uninstall        卸载本机服务并保留备份'
    if [ -n "$admin" ] && [ -x "$admin" ]; then
        echo 'sudo etctl tui              进入服务器管理台'
        "$admin" --help
    fi
}

maintain() {
    if [ ! -r "$runner" ]; then
        echo '缺少维护程序。请在新版安装包目录执行 sudo bash install.sh register-cli。' >&2
        return 2
    fi
    # Use the protected, installed runner even when the original ZIP is gone.
    PATH=/usr/sbin:/usr/bin:/sbin:/bin /usr/bin/python3 -I -B -u -X utf8 "$runner" "$1"
}

# Use the native CLI directly, never another executable found on PATH.
if [ "$#" -gt 0 ]; then
    case "$1" in
        status|restart|check-update|update|rollback|uninstall)
            if [ "$#" -ne 1 ]; then echo '维护命令不接受额外参数。' >&2; exit 2; fi
            if [ "$1" = update ]; then maintain online-update; else maintain "$1"; fi
            exit $? ;;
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
    printf '\n%s\n' 'EasyTier Control · 本机管理'
    echo '  1  业务网节点'
    echo '  2  管理网节点'
    if [ -n "$admin" ] && [ -x "$admin" ]; then
        echo '  3  服务器管理台（审批、设备、安装包）'
    fi
    echo '  4  查看运行状态'
    echo '  5  重启本机服务'
    echo '  6  检查更新并升级'
    echo '  7  回退版本'
    echo '  8  卸载本机服务并保留备份'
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
        4) maintain status; continue ;;
        5)
            printf '重启会短暂断开连接，输入 RESTART 确认 › '
            IFS= read -r reply || break
            if [ "$reply" = RESTART ]; then maintain restart; fi
            continue ;;
        6) maintain online-update; exit $? ;;
        7) maintain rollback; exit $? ;;
        8) maintain uninstall; exit $? ;;
        0|q|Q) break ;;
        *) echo '请输入菜单中的数字。'; continue ;;
    esac
    "$cli" -p "$rpc" peer || echo '节点查询失败，请检查本机服务和入网状态。' >&2
done
exit 0
