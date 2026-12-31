"""Coordinate the managed Web network, independent local relay, and enrollment packages."""

import contextlib
import hashlib
import json
import secrets
import threading
import time
import uuid

import admin_packages
import authority
import business
import config
import management
import platform_ops as host
from config import Problem, read, save, write

FIELDS = ("display_name", "networking_method", "peer_urls", "virtual_cidr", "secure_mode")
SPEC = (*FIELDS, "network_id", "network_name", "network_secret", "public_server_url")
MUTATIONS = {"rotate-key", "subnet", "rollback", "restore-key", "restart-relay", "recover"}


def same(left, right):
    return all(left.get(k) == right.get(k) for k in SPEC)


def signature(net):
    payload = json.dumps([net.get(k) for k in SPEC], separators=(",", ":"))
    return hashlib.sha256(payload.encode()).hexdigest()


def api_path(data):
    return "networks/" + str(uuid.UUID(read(data / "business.json")["network_id"]))


def apply_web(web, path, expected, target):
    """The official API requires a full settings object. Never blindly retry a mutation."""
    payload = {"settings": {k: target[k] for k in FIELDS}}
    if not same(web.api("GET", path), expected):
        raise Problem("业务配置已发生变化，未覆盖网页设置。")
    if expected["network_secret"] != target["network_secret"]:
        payload["network_secret"] = target["network_secret"]
    try:
        web.api("PATCH", path, payload)
    except business.API_ERRORS:
        pass
    if not same(web.api("GET", path), target):
        raise Problem("控制台没有确认变更。请核对固定地址、网段容量和账号权限。")


def exports(data, name, original, current):
    """Return checked edits only. A migration never reissues a credential or a certificate."""
    result = []
    folder = data / "exports"
    if folder.resolve() != folder:
        raise Problem("导出目录含重定向路径。")
    for path in folder.glob("*/client.conf"):
        if path.resolve() != path or not path.is_file() or path.stat().st_nlink != 1:
            raise Problem("专属配置路径异常。")
        node = data / "devices" / config.device_name(path.parent.name)
        if read(node / "authority.json")["enabled"] is not True:
            continue
        item, _ = config.client(path)
        network = item["network"]
        identity = read(node / "identity.json")
        if (
            identity["id"] != item["device"]
            or identity["name"] != path.parent.name
            or item["name"] != identity["name"]
            or network["mgmt_name"] != name
            or network["BUSINESS_CIDR"] not in (original, current)
        ):
            raise Problem("专属设备文件与本站记录不匹配。")
        if network["BUSINESS_CIDR"] == current:
            continue
        network["BUSINESS_CIDR"] = current
        lines = path.read_text(encoding="utf-8-sig").splitlines()
        content = "\n".join(
            "ENROLLMENT_B64=" + config.encode(item) if line.startswith("ENROLLMENT_B64=") else line
            for line in lines
        )
        result.append((path, content + "\n"))
    return result


class Controller:
    def __init__(self, runtime, tool):
        self.app = runtime
        self.home = runtime.home
        self.data = runtime.data
        self.tool = tool
        self.fleet = management.Fleet()
        self.pending = self.data / "managed-pending.json"
        self.history = self.data / "managed-last.json"
        self.revision = uuid.uuid4().hex
        self.mutation = threading.Lock()
        self.stage = ""

    @contextlib.contextmanager
    def operation(self):
        if not self.mutation.acquire(False):
            raise Problem("另一项管理操作正在进行。")
        self.stage = "核对站点"
        try:
            yield
        finally:
            self.stage = ""
            self.mutation.release()

    def report(self, auth, raw):
        # The TLS fingerprint, source address, active credential and peer connection
        # have already been confirmed by Runtime.authorize on this same connection.
        identity = read(auth.path.parent / "identity.json")
        return self.fleet.update(identity["id"], raw, self.app.cfg["BUSINESS_CIDR"])

    def records(self):
        for file in sorted((self.data / "devices").glob("*/identity.json")):
            try:
                info = read(file)
                if (
                    info["name"] != file.parent.name
                    or read(file.parent / "authority.json")["enabled"] is not True
                ):
                    continue
                yield (
                    str(uuid.UUID(info["id"])),
                    config.device_name(info["name"]),
                    info["admin"] is True,
                )
            except management.ERRORS:
                continue

    def view(self, web):
        path = api_path(self.data)
        net = web.api("GET", path)
        members = {row["device_id"]: row for row in web.api("GET", path + "/members")["members"]}
        devices = []
        for device, name, admin in self.records():
            member = members.get(device)
            state = self.fleet.state(device)
            devices.append(
                dict(
                    id=device,
                    name=name,
                    admin=admin,
                    member=bool(member),
                    registered=bool(member and member.get("online")),
                    assigned=authority.reported_ipv4(
                        member.get("virtual_ipv4") or member.get("allocated_ipv4")
                    )
                    if member
                    else None,
                    fixed=bool(member and member.get("virtual_ipv4")),
                    **state,
                )
            )
        saved = {}
        previous = None
        if self.history.is_file():
            try:
                saved = read(self.history)
                prior = self._previous(saved, net)
                previous = dict(
                    cidr=prior["virtual_cidr"],
                    key_changed=prior["network_secret"] != net["network_secret"],
                )
            except management.ERRORS:
                # A damaged backup must not hide the current network or device states.
                saved = {}
        _, count, _ = management.peers(self.app.bin, self.tool)
        return dict(
            revision=self.revision,
            cidr=self.app.cfg["BUSINESS_CIDR"],
            web_cidr=net.get("virtual_cidr"),
            matches=self.app.keys["biz_key"] == net["network_secret"],
            secure=net.get("secure_mode") is True,
            running=self.app.live("biz"),
            relay_peers=count,
            stage=self.stage,
            recovery=self.pending.exists(),
            rollback=previous is not None,
            previous=previous,
            changed=saved.get("time"),
            devices=devices,
        )

    def preflight(self, web, path, cidr):
        self.stage = "检查新网段和在线设备路由"
        if host.business_route_check(cidr) != "clear":
            raise Problem("控制服务器路由存在冲突或无法核对，未修改配置。")
        before = web.api("GET", path + "/members")["members"]
        if any(row.get("virtual_ipv4") for row in before):
            raise Problem("请先将成员手工固定的业务 IP 调整为自动分配，再更换网段。")
        known = {uid: name for uid, name, _ in self.records()}
        targets = set()
        for member in before:
            device = member["device_id"]
            fresh = self.fleet.state(device)["fresh"]
            if (member.get("online") or fresh) and (not fresh or device not in known):
                raise Problem("有在线成员尚未回报。请先更新客户端或等待管理连接恢复。")
            if fresh:
                targets.add(device)
        results = self.fleet.preflight(targets, cidr)
        for device, state in results.items():
            if state != "clear":
                reason = "路由冲突" if state == "conflict" else "未能确认路由"
                raise Problem(f"{known.get(device, '在线设备')} {reason}，未修改配置。")
        return {m["device_id"] for m in before}, targets

    def recheck_members(self, web, path, checked):
        members = web.api("GET", path + "/members")["members"]
        ids, confirmed = checked
        if ids != {m["device_id"] for m in members} or any(
            m.get("virtual_ipv4")
            or (
                (m.get("online") or self.fleet.state(m["device_id"])["fresh"])
                and m["device_id"] not in confirmed
            )
            for m in members
        ):
            raise Problem("检查期间设备状态已变化，请刷新后重试。")

    def _local(self, target, previous):
        """Requires the site and grant locks. Update live references, retaining all other fields."""
        cfg = self.app.cfg
        cidr = target["virtual_cidr"]
        if cidr != previous["virtual_cidr"]:
            self.stage = "同步站点与安装包"
            changes = exports(self.data, self.app.keys["mgmt_name"], previous["virtual_cidr"], cidr)
            site = read(self.data / "settings.json")
            site["network"]["BUSINESS_CIDR"] = cidr
            save(self.data / "settings.json", site)
            cfg["BUSINESS_CIDR"] = cidr
            for path, content in changes:
                write(path, content)
            admin_packages.sync(self.home)
            self.app.apps._init_package_locked()
        key = target["network_secret"]
        if key != previous["network_secret"]:
            self.stage = "同步公网业务中继"
            saved = read(self.data / "secrets.json")
            saved["biz_key"] = key
            save(self.data / "secrets.json", saved)
            if self.app.keys["biz_key"] != key or not self.app.live("biz"):
                self.app.restart_business(key)

    def _backup(self, uid):
        if not management.identifier(uid):
            raise Problem("无效的变更记录。")
        path = self.home / "backups" / ("managed-" + uid + ".json")
        if path.resolve() != path:
            raise Problem("变更备份路径异常。")
        return path

    def _previous(self, history, current):
        path = self._backup(history["id"])
        if (
            history["signature"] != signature(current)
            or not path.is_file()
            or path.stat().st_mode & 0o077
            or path.stat().st_nlink != 1
        ):
            raise Problem("当前配置或备份已变化，无法回退。")
        saved = read(path)
        if saved["network_id"] != current["network_id"] or signature(saved) != history["previous"]:
            raise Problem("业务变更备份校验失败。")
        return saved

    def _finish(self, change, after):
        if after:
            save(
                self.history,
                dict(
                    id=change["id"],
                    time=int(time.time()),
                    signature=signature(change["after"]),
                    previous=signature(change["before"]),
                ),
            )
        self.pending.unlink(missing_ok=True)
        self.revision = uuid.uuid4().hex

    def _restore(self, web, path, change):
        self.stage = "恢复原业务配置"
        old, new = change["before"], change["after"]
        active = web.api("GET", path)
        if same(active, new):
            apply_web(web, path, new, old)
        elif not same(active, old):
            raise Problem("控制台出现其他变更，已保留现场。")
        self._local(old, new)
        self._finish(change, False)

    def recover(self):
        """Recover an interrupted transaction before serving new administrative requests."""
        if not self.pending.exists():
            return
        try:
            with self.operation(), self.app.apps.lock, authority.grant_lock(self.data):
                web = authority.Web(self.data)
                web.login()
                change = read(self.pending)
                path = api_path(self.data)
                if any(path != "networks/" + change[k]["network_id"] for k in ("before", "after")):
                    raise Problem("恢复记录与站点不一致。")
                if read(self._backup(change["id"])) != change["before"]:
                    raise Problem("无法验证业务备份。")
                active = web.api("GET", path)
                if same(active, change["after"]):
                    self._local(change["after"], change["before"])
                    self._finish(change, True)
                else:
                    self._restore(web, path, change)
        except Exception:
            # Keep the management plane reachable and the journal available for a retry.
            return

    def _commit(self, web, path, old, new, checked):
        with host.mutex(self.home), self.app.apps.lock, authority.grant_lock(self.data):
            stored = read(self.data / "settings.json")["network"]
            keys = read(self.data / "secrets.json")
            if (
                stored != self.app.cfg
                or keys["biz_name"] != self.app.keys["biz_name"]
                or keys["biz_key"] != self.app.keys["biz_key"]
            ):
                raise Problem("服务运行参数与本机保存的记录不一致，请先核对本站配置。")
            if checked is not None:
                self.recheck_members(web, path, checked)
                if host.business_route_check(new["virtual_cidr"]) != "clear":
                    raise Problem("检查期间服务器路由发生变化，请稍后重试。")
                if self.app.apps.intake_paused():
                    raise Problem("接入凭据正在恢复，稍后再试。")
                if any(
                    r["state"] in ("pending", "approved", "offered") and r["expires"] > time.time()
                    for _, r in self.app.apps.records()
                ):
                    raise Problem("仍有设备正在申请入网，请在当前申请结束后切换网段。")
                exports(
                    self.data, self.app.keys["mgmt_name"], old["virtual_cidr"], new["virtual_cidr"]
                )
            if not same(web.api("GET", path), old):
                raise Problem("操作期间网络配置有变，请刷新后重试。")
            uid = uuid.uuid4().hex
            backup = self._backup(uid)
            if backup.exists():
                raise Problem("备份路径冲突。")
            self.stage = "备份并下发配置"
            save(backup, old)
            if read(backup) != old or backup.stat().st_mode & 0o077:
                raise Problem("私密备份校验失败。")
            change = dict(id=uid, before=old, after=new)
            save(self.pending, change)
            try:
                apply_web(web, path, old, new)
                self._local(new, old)
                if not same(web.api("GET", path), new):
                    raise Problem("未能确认控制台的配置。")
                self._finish(change, True)
            except Exception:
                try:
                    self._restore(web, path, change)
                except Exception:
                    raise Problem(
                        "未能确认恢复结果，已保留私密备份和变更记录，请检查管理页。"
                    ) from None
                raise Problem("变更失败，已恢复原业务配置。") from None

    def change(self, web, action, options):
        with self.operation():
            if action != "native" and options.get("revision") != self.revision:
                raise Problem("网络设置已更新，请刷新后重试。")
            if self.pending.exists():
                raise Problem("上一笔变更尚未恢复，请先处理。")
            path = api_path(self.data)
            net = web.api("GET", path)
            cfg = self.app.cfg
            host_port = f"{cfg['PUBLIC_HOST']}:{cfg['BUSINESS_PORT']}"
            if (
                path != "networks/" + net["network_id"]
                or net["network_name"] != self.app.keys["biz_name"]
                or net.get("secure_mode") is not True
                or net.get("networking_method") != "Manual"
                or {u.removesuffix("/") for u in net["peer_urls"]}
                != {f"tcp://{host_port}", f"udp://{host_port}"}
            ):
                raise Problem("本站网络标识、安全模式或中继入口异常，请先运行 sudo etctl doctor。")
            if (
                net.get("virtual_cidr") != cfg["BUSINESS_CIDR"]
                or net["network_secret"] != self.app.keys["biz_key"]
            ):
                raise Problem("现有配置不一致，请先检查站点或恢复中继密钥。")
            new = net.copy()
            if action == "native":
                form = options["settings"]
                if (
                    form.get("network_name") not in (None, net["network_name"])
                    or form.get("secure_mode") is not True
                    or form.get("networking_method") != "Manual"
                    or sorted(form.get("peer_urls", [])) != sorted(net["peer_urls"])
                    or form.get("public_server_url")
                ):
                    raise Problem("本站中继的标识、安全模式和入口由部署配置管理。")
                new["display_name"] = form["display_name"]
                new["virtual_cidr"] = management.valid_subnet(cfg, form.get("virtual_cidr"))
                if options.get("network_secret") is not None:
                    key = options["network_secret"]
                    if (
                        not isinstance(key, str)
                        or not 16 <= len(key) <= 256
                        or not key.isprintable()
                    ):
                        raise Problem("请使用随机生成的密钥，或 16 至 256 个可打印字符。")
                    new["network_secret"] = key
            elif action == "rotate-key":
                new["network_secret"] = secrets.token_hex(32)
            elif action == "subnet":
                new["virtual_cidr"] = management.valid_subnet(cfg, options.get("cidr"))
            elif action == "rollback":
                previous = read(self.history)
                saved = self._previous(previous, net)
                new.update(
                    {k: saved[k] for k in ("network_secret", "virtual_cidr", "display_name")}
                )
                management.valid_subnet(cfg, new["virtual_cidr"])
            else:
                raise Problem("无法识别业务操作。")
            checked = None
            if new["virtual_cidr"] != net["virtual_cidr"]:
                checked = self.preflight(web, path, new["virtual_cidr"])
            if not same(new, net):
                self._commit(web, path, net, new, checked)
            return web.api("GET", path)

    def action(self, web, msg):
        action = msg.get("action")
        if msg.get("revision") != self.revision:
            raise Problem("页面已过期，请刷新后重新确认。")
        if action != "recover" and self.pending.exists():
            raise Problem("上一笔变更尚未恢复，请先处理。")
        if action in management.ACTIONS:
            if msg.get("confirm") != action:
                raise Problem("请确认终端操作。")
            uid = msg.get("device")
            if not any(device == uid for device, _, _ in self.records()):
                raise Problem("设备不存在或已停用。")
            if self.mutation.locked():
                raise Problem("请等待当前业务配置变更完成。")
            self.fleet.request(uid, action)
            return
        if action not in MUTATIONS or msg.get("confirm") != action:
            raise Problem("请确认操作和当前站点。")
        if action == "recover":
            self.recover()
            if self.pending.exists():
                raise Problem("恢复未完成，请检查站点。")
        elif action == "restart-relay":
            with self.operation(), host.mutex(self.home):
                self.app.restart_business()
        elif action == "restore-key":
            with self.operation(), host.mutex(self.home), authority.grant_lock(self.data):
                _, current = business.inspect(self.home)
                if not current.can_repair:
                    raise Problem("仅业务密钥不一致时可恢复中继密钥。")
                business.restore(self.home, current)
                self.revision = uuid.uuid4().hex
        else:
            self.change(web, action, msg)
