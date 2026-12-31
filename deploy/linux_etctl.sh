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
    echo 'sudo etctl start            启动本机服务'
    echo 'sudo etctl stop             停止本机服务（会断开双网连接）'
    echo 'sudo etctl restart          重启本机服务'
    echo 'sudo etctl check-update     只查询本站已发布版本'
    echo 'sudo etctl update           检查更新，确认后升级'
    echo 'sudo etctl rollback         校验并回退本机程序'
    echo 'sudo etctl uninstall        卸载本机服务并保留备份'
    if [ -n "$admin" ] && [ -x "$admin" ]; then
        echo 'sudo etctl tui              进入服务器管理台'
        echo 'sudo etctl updates          管理本站升级包和发布范围'
        echo 'sudo etctl doctor [--json]  核对业务网和中继配置，不修改设置'
        echo 'sudo etctl repair-biz-key   核对并按确认恢复中继原业务密钥'
        echo 'sudo etctl issue 名称 [--admin]  签发专属身份，加 --admin 生成管理员包'
        echo 'sudo etctl approve 标识 [--ip 地址]  授权已登记设备加入业务网'
        echo 'sudo etctl withdraw 标识    撤销业务访问，保留管理连接'
        echo 'sudo etctl revoke 标识      吊销管理凭据，请先撤销业务访问'
        echo 'sudo etctl sync-admin       同步已在控制台修改的 admin 密码'
        "$admin" --help
    fi
}

join_help() {
    echo '管理网负责接收配置，业务网用于设备互访。请先按 2 检查管理连接。'
    echo '使用通用包时，把 8 位核对码交给管理员。获批后会自动加入业务网。'
    echo '使用专属包时，管理员设备也需单独授权业务网。'
    echo '服务器上运行 sudo etctl tui，按 1 审批申请，或按 3 选择专属设备并按 A 授权。'
}

check_cli() {
    if [ ! -x "$cli" ]; then
        echo '缺少节点查询工具。请用 sudo etctl status 检查本机安装，必要时从安装包更新。' >&2
        return 126
    fi
}

maintain() {
    if [ ! -r "$runner" ]; then
        echo '缺少维护程序。请在新版安装包目录执行 sudo bash install.sh register-cli。' >&2
        return 2
    fi
    # Use the protected, installed runner even when the original ZIP is gone.
    PATH=/usr/sbin:/usr/bin:/sbin:/bin /usr/bin/python3 -I -B -u -X utf8 "$runner" "$@"
}

# Use the native CLI directly, never another executable found on PATH.
if [ "$#" -gt 0 ]; then
    case "$1" in
        menu)
            if [ "$#" -ne 1 ]; then echo '请直接运行 sudo etctl。' >&2; exit 2; fi ;;
        status|start|stop|restart|check-update|update|rollback|uninstall)
            if [ "$#" -ne 1 ]; then echo '维护命令不接受额外参数。' >&2; exit 2; fi
            if [ "$1" = update ]; then maintain online-update; else maintain "$1"; fi
            exit $? ;;
        issue|approve|withdraw|revoke|sync-admin|doctor|repair-biz-key)
            if [ -z "$admin" ] || [ ! -x "$admin" ]; then
                echo '该操作只能在 Ubuntu 控制服务器上执行。' >&2
                exit 2
            fi
            if [ "$1" = repair-biz-key ] && [ "$#" -ne 1 ]; then
                echo '请直接运行 sudo etctl repair-biz-key，按提示确认。' >&2
                exit 2
            fi
            maintain "$@"
            exit $? ;;
        peer|route)
            check_cli || exit $?
            action=$1
            shift
            exec "$cli" -p "$biz" "$@" "$action" ;;
        biz|mgmt)
            check_cli || exit $?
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
    else
        echo '  3  入网帮助'
    fi
    echo '  4  查看运行状态'
    echo '  5  重启本机服务'
    echo '  6  检查本站更新并升级'
    echo '  7  回退版本'
    echo '  8  卸载本机服务并保留备份'
    if [ -n "$admin" ] && [ -x "$admin" ]; then
        echo '  9  业务网检查与密钥修复'
        echo ' 10  更新中心（缓存、试用、发布）'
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
                join_help
                if [ -n "$admin" ]; then
                    echo '本机缺少管理台，请先更新服务器程序。'
                fi
            fi
            continue ;;
        4) maintain status; continue ;;
        5)
            printf '重启会短暂断开连接，输入 RESTART 确认 › '
            IFS= read -r reply || break
            if [ "$reply" = RESTART ]; then maintain restart; else echo '已取消重启。'; fi
            continue ;;
        6) maintain online-update; exit $? ;;
        7) maintain rollback; exit $? ;;
        8) maintain uninstall; exit $? ;;
        10)
            if [ -n "$admin" ] && [ -x "$admin" ]; then
                "$admin" updates
            else
                echo '更新中心只能在服务器上管理。'
            fi
            continue ;;
        9)
            if [ -n "$admin" ] && [ -x "$admin" ]; then
                maintain repair-biz-key
            else
                echo '请在 Ubuntu 控制服务器上运行 sudo etctl doctor。'
            fi
            continue ;;
        0|q|Q) break ;;
        *) echo '请输入菜单中的数字。'; continue ;;
    esac
    check_cli || continue
    if /usr/bin/timeout -k 1 6 "$cli" -p "$rpc" peer; then
        echo 'Local 为本机，p2p 为直连，relay 为经中继转发。'
        if [ "$choice" = 1 ]; then
            echo '业务中继通常没有 IPv4。地址为空的行不能作为业务 IP 使用。'
            if [ -n "$admin" ] && [ -x "$admin" ]; then
                echo '如果只看到本机，请按 9 核对业务网和中继配置。'
            else
                echo '如果只看到本机，请在控制服务器运行 sudo etctl doctor。'
            fi
        fi
    else
        echo '节点查询失败或超时。请按 4 查看服务状态，并核对设备授权。' >&2
    fi
done
exit 0
