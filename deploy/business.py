"""Ubuntu server checks for drift between the local relay and the Web controller."""

import http.client
import json
import sys
import uuid
from dataclasses import dataclass
from pathlib import Path

import authority
import platform_ops as host
from config import Problem, read, save

LABELS = {
    "network_name": "网络标识",
    "business_key": "业务密钥",
    "secure_mode": "安全模式",
    "business_cidr": "业务网段",
    "manual": "组网方式",
    "initial_nodes": "TCP、UDP 初始节点",
}
API_ERRORS = (
    Problem,
    OSError,
    http.client.HTTPException,
    ValueError,
    TypeError,
    KeyError,
    AttributeError,
)


@dataclass(frozen=True, repr=False)
class Snapshot:
    """Keep secret-bearing data local. Only report() may be serialized for diagnostics."""

    path: str
    network: dict
    relay_key: str
    checks: dict[str, bool]

    @property
    def ok(self):
        return all(self.checks.values())

    @property
    def can_repair(self):
        return {name for name, ok in self.checks.items() if not ok} == {"business_key"}

    def report(self):
        return {"ok": self.ok, "can_repair": self.can_repair, "checks": self.checks}


def inspect(home: Path):
    """Read fresh site settings and session data. Never include response bodies in errors."""
    data = home / "data"
    try:
        site = read(data / "settings.json")
        if site["role"] != "server":
            raise Problem("请在 Ubuntu 公网控制服务器上执行。")
        cfg = site["network"]
        path = "networks/" + str(uuid.UUID(read(data / "business.json")["network_id"]))
        endpoint = f"{cfg['PUBLIC_HOST']}:{cfg['BUSINESS_PORT']}"
        web = authority.Web(data, timeout=4)
        key, name = web.secrets["biz_key"], web.secrets["biz_name"]
        if not all(isinstance(value, str) and value for value in (key, name)):
            raise ValueError
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        raise Problem("无法读取本站业务网记录，请核对站点备份。") from None
    try:
        web.login()
    except API_ERRORS:
        raise Problem(
            "无法登录本机控制台。请检查服务，改过管理密码请先运行 sudo etctl sync-admin。"
        ) from None
    try:
        net = web.api("GET", path)
        if (
            path != "networks/" + net["network_id"]
            or not all(
                isinstance(net[k], str) and net[k]
                for k in ("network_name", "display_name", "network_secret")
            )
            or not isinstance(net["peer_urls"], list)
        ):
            raise ValueError
        nodes = {url.removesuffix("/") for url in net["peer_urls"]}
        checks = {
            "network_name": net["network_name"] == name,
            "business_key": net["network_secret"] == key,
            "secure_mode": net["secure_mode"] is True,
            "business_cidr": net.get("virtual_cidr") == cfg["BUSINESS_CIDR"],
            "manual": net["networking_method"] == "Manual",
            "initial_nodes": nodes == {f"tcp://{endpoint}", f"udp://{endpoint}"},
        }
    except API_ERRORS:
        raise Problem("未能核对本站业务网，请检查控制台版本和业务网记录。") from None
    return web, Snapshot(path, net, key, checks)


def describe(snapshot, *, brief=False):
    if not brief:
        for key, label in LABELS.items():
            print(f"  {'通过' if snapshot.checks[key] else '异常'}  {label}")
    if snapshot.ok:
        print("业务配置与中继一致。请用菜单 1 确认在线节点。")
    elif snapshot.can_repair:
        print("业务密钥不一致。确认原密钥仍可信后，可在菜单 9 或 sudo etctl repair-biz-key 修复。")
    else:
        failed = "、".join(label for key, label in LABELS.items() if not snapshot.checks[key])
        print(f"业务配置异常（{failed}）。请先核对网页与本站设置，暂不允许修复密钥。")


def status(home):
    """A failed Web check must not make the ordinary service status unavailable."""
    try:
        _, snapshot = inspect(home)
    except Problem as exc:
        print("业务配置暂时无法核对。" + str(exc))
        return
    describe(snapshot, brief=True)


def restore(home, expected):
    """Caller holds both locks. Recheck after operator input and never replay a PATCH."""
    web, current = inspect(home)
    if current != expected or not current.can_repair:
        raise Problem("确认期间站点配置发生变化，已取消。请重新检查。")
    net = current.network
    folder = home / "backups"
    backup = folder / f"web-before-{uuid.uuid4().hex}.json"
    try:
        if folder.resolve() != home.resolve() / "backups" or backup.exists() or backup.is_symlink():
            raise ValueError
        save(backup, net)
        if read(backup) != net or backup.stat().st_mode & 0o077:
            raise ValueError
    except API_ERRORS:
        raise Problem("私密备份未通过检查，未提交修复。") from None
    print(f"已保存修复前的私密备份 {backup}，请勿分享。", flush=True)
    fields = ("display_name", "networking_method", "peer_urls", "virtual_cidr", "secure_mode")
    payload = {"settings": {key: net[key] for key in fields}, "network_secret": current.relay_key}
    try:
        unchanged = web.api("GET", current.path) == net
    except API_ERRORS:
        raise Problem("无法再次核对业务设置，未提交修复。") from None
    if not unchanged:
        raise Problem("备份期间网页设置发生变化，未提交修复。")
    try:
        web.api("PATCH", current.path, payload)
    except API_ERRORS:
        # A transport failure may have occurred after the controller accepted the write.
        pass
    try:
        verified = web.api("GET", current.path) == dict(net, network_secret=current.relay_key)
    except API_ERRORS:
        verified = False
    if not verified:
        raise Problem("未能确认修复结果。请先运行 sudo etctl doctor 并核对网页，勿重复提交。")
    print("已确认业务密钥一致，其余网络设置未变。请刷新网页，等待设备同步后用菜单 1 检查。")


def run(home, *, repair=False, as_json=False):
    """The interactive confirmation must never hold a service or enrollment lock."""
    try:
        with host.mutex():
            if not host.owned_service() or not host.running():
                raise Problem("控制服务未运行，请先检查 sudo etctl status。")
            _, snapshot = inspect(home)
    except Problem as exc:
        if not as_json:
            raise
        print(json.dumps({"ok": False, "can_repair": False, "error": str(exc)}, ensure_ascii=False))
        return False
    if as_json:
        print(json.dumps(snapshot.report()))
        return snapshot.ok
    describe(snapshot)
    if not repair or not snapshot.can_repair:
        return snapshot.ok
    if not sys.stdin.isatty():
        raise Problem("恢复密钥需要交互终端。")
    print("将用中继原密钥覆盖控制台业务密钥并重新下发。如因泄露主动换密钥，请取消。")
    try:
        confirm = input("输入 REPAIR 确认，回车取消 › ")
    except (EOFError, KeyboardInterrupt):
        confirm = ""
    if confirm != "REPAIR":
        print("已取消，未修改配置。")
        return False
    with host.mutex():
        host.assert_home()
        if not host.owned_service() or not host.running():
            raise Problem("控制服务已发生变化，未提交修复。")
        with authority.grant_lock(home / "data"):
            restore(home, snapshot)
    return True
