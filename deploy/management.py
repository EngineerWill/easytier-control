"""Device telemetry and the two fixed operations available over management mTLS."""

import ipaddress
import re
import subprocess
import threading
import time
import uuid

import platform_ops as host
from authority import peer_ipv4
from config import LOOPBACK, Problem, read, routing, save
from renewal import Retry

INTERVAL = 6
FRESH = 30
COMMAND_TTL = 60
ACTIONS = ("restart", "resync")
ERRORS = (
    OSError,
    ValueError,
    TypeError,
    KeyError,
    AttributeError,
    Problem,
    Retry,
    subprocess.SubprocessError,
)


def identifier(value):
    return isinstance(value, str) and bool(re.fullmatch("[0-9a-f]{32}", value))


def valid_subnet(network, value):
    if not isinstance(value, str) or len(value) > 18:
        raise Problem("请填写有效的业务网段。")
    checked = routing(dict(network, BUSINESS_CIDR=value))
    return checked["BUSINESS_CIDR"]


def peers(bin_dir, tool):
    try:
        rows = tool(bin_dir, LOOPBACK["BIZ"], "peer")
        local = [r for r in rows if r.get("cost") == "Local"]
        if len(local) != 1:
            return None, None, None
        address = peer_ipv4(local[0])
        others = {peer_ipv4(row) for row in rows} - {None, address}
        return address, len(others), len(rows) > 1
    except ERRORS:
        return None, None, None


class Device:
    """Send no keys, local route lists, host paths or process arguments."""

    def __init__(self, runtime, tool):
        self.runtime = runtime
        self.tool = tool
        self.receipt = runtime.data / "control-receipt.json"
        self.probe = None
        self.enabled = False
        self.blocked = False
        self.site_lock = threading.Lock()
        self.version = read(runtime.home / "version.json")

    def report(self):
        app = self.runtime
        ip, count, connected = peers(app.bin, self.tool)
        return {
            "schema": 1,
            "device": app.state["device"],
            "version": self.version.get("control", ""),
            "core": self.version["version"],
            "running": app.live("biz"),
            "ip": ip,
            "peers": count,
            "connected": connected,
            "cidr": app.cfg["BUSINESS_CIDR"],
            "blocked": self.blocked,
            "probe": self.probe,
            "ack": read(self.receipt) if self.receipt.is_file() else None,
        }

    def sync_subnet(self, value):
        """Recheck missed changes before opening the official configuration stream."""
        app = self.runtime
        with self.site_lock:
            new = valid_subnet(app.cfg, value)
            if new == app.cfg["BUSINESS_CIDR"]:
                self.blocked = False
                return True
            ip, _, _ = peers(app.bin, self.tool)
            applied = ip and ipaddress.IPv4Address(ip) in ipaddress.IPv4Network(new)
            self.blocked = not applied and host.business_route_check(new) != "clear"
            if self.blocked:
                return False
            state = read(app.data / "settings.json")
            if state["device"] != app.state["device"] or state["role"] != "client":
                raise Problem("设备身份变化，请检查本机。")
            state["network"]["BUSINESS_CIDR"] = new
            save(app.data / "settings.json", state)
            app.cfg["BUSINESS_CIDR"] = new
            return True

    def apply(self, message):
        if not isinstance(message, dict) or message.get("schema") != 1:
            return  # An older server confirms credentials without returning operations.
        app = self.runtime
        self.enabled = True
        self.sync_subnet(message.get("cidr"))

        probe = message.get("probe")
        if probe is None:
            self.probe = None
        elif isinstance(probe, dict) and identifier(probe.get("id")):
            cidr = valid_subnet(app.cfg, probe.get("cidr"))
            if not self.probe or self.probe["id"] != probe["id"]:
                self.probe = {"id": probe["id"], "state": host.business_route_check(cidr)}
        command = message.get("command")
        if command and not self.blocked:
            self.execute(command)

    def execute(self, cmd):
        app = self.runtime
        if (
            not isinstance(cmd, dict)
            or set(cmd) != {"id", "action", "device", "expires"}
            or cmd["action"] not in ACTIONS
            or cmd["device"] != app.state["device"]
            or not identifier(cmd["id"])
            or type(cmd["expires"]) is not int
            or not time.time() < cmd["expires"] <= time.time() + COMMAND_TTL + 30
        ):
            return
        if self.receipt.is_file() and read(self.receipt).get("id") == cmd["id"]:
            return
        # Commit acceptance before the side effect. A lost response must not
        # trigger a second restart after the device reconnects.
        receipt = {"id": cmd["id"], "state": "uncertain"}
        save(self.receipt, receipt)
        try:
            if cmd["action"] == "restart":
                app.restart_business()
            else:
                app.reconnect_config()
            receipt["state"] = "done"
        except ERRORS:
            receipt["state"] = "failed"
        save(self.receipt, receipt)


def validated_report(raw, device):
    if not isinstance(raw, dict) or raw.get("schema") != 1 or raw.get("device") != device:
        raise ValueError
    version, core = raw["version"], raw["core"]
    if not all(
        isinstance(v, str) and re.fullmatch(r"v\d{1,9}\.\d{1,9}\.\d{1,9}", v)
        for v in (version, core)
    ):
        raise ValueError
    ip, count = raw["ip"], raw["peers"]
    if type(raw["running"]) is not bool or (
        count is not None and (type(count) is not int or not 0 <= count <= 65535)
    ):
        raise ValueError
    if ip is not None and (not isinstance(ip, str) or str(ipaddress.IPv4Address(ip)) != ip):
        raise ValueError
    # Only project this fixed set into the administrator interface.
    return dict(
        version=version,
        core=core,
        running=raw["running"],
        ip=ip,
        peers=count,
        cidr=str(ipaddress.IPv4Network(raw["cidr"])),
        blocked=raw.get("blocked") is True,
        connected=raw.get("connected") if type(raw.get("connected")) is bool else None,
    )


class Fleet:
    """Reports are indexed by the certified identity, never by the reported host name."""

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.changed = threading.Condition()
        self.devices = {}
        self.commands = {}
        self.probe = None
        self.results = {}

    def state(self, device):
        with self.changed:
            record = self.devices.get(device)
            if not record:
                return {"fresh": False, "age": None}
            stamp, info = record
            age = self.clock() - stamp
            result = dict(info, fresh=age < FRESH, age=int(age))
            cmd = self.commands.get(device)
            if cmd:
                if cmd["state"] == "pending" and self.clock() >= cmd["deadline"]:
                    cmd["state"] = "expired"
                result["command"] = {k: cmd[k] for k in ("state", "action")}
            return result

    def request(self, device, action):
        if action not in ACTIONS:
            raise Problem("不支持的终端操作。")
        with self.changed:
            info = self.state(device)
            if not info["fresh"]:
                raise Problem("设备离线或不支持管理回报。不会排队到下一次开机。")
            if info["blocked"]:
                raise Problem("设备报告路由冲突或无法核对，请先解决本机路由问题。")
            if info.get("command", {}).get("state") == "pending":
                raise Problem("设备已有待处理操作，请等待回报。")
            self.commands[device] = dict(
                id=uuid.uuid4().hex,
                action=action,
                device=device,
                deadline=self.clock() + COMMAND_TTL,
                expires=int(time.time()) + COMMAND_TTL,
                state="pending",
            )

    def update(self, device, raw, cidr):
        info = validated_report(raw, device)
        with self.changed:
            self.devices[device] = (self.clock(), info)
            reply = {"schema": 1, "cidr": cidr}
            if self.probe and device in self.probe["targets"]:
                probe = raw.get("probe")
                if (
                    isinstance(probe, dict)
                    and probe.get("id") == self.probe["id"]
                    and probe.get("state") in ("clear", "conflict", "unknown")
                ):
                    self.results[device] = probe["state"]
                    self.changed.notify_all()
                reply["probe"] = {k: self.probe[k] for k in ("cidr", "id")}
            cmd = self.commands.get(device)
            if cmd and cmd["state"] == "pending":
                ack = raw.get("ack")
                if (
                    isinstance(ack, dict)
                    and ack.get("id") == cmd["id"]
                    and ack.get("state") in ("done", "failed", "uncertain")
                ):
                    cmd["state"] = ack["state"]
                elif self.clock() < cmd["deadline"]:
                    reply["command"] = {k: cmd[k] for k in ("action", "id", "device", "expires")}
                else:
                    cmd["state"] = "expired"
            return reply

    def preflight(self, targets, cidr, timeout=25):
        if not targets:
            return {}
        with self.changed:
            if self.probe:
                raise Problem("已有网段检查正在进行。")
            self.probe = {"id": uuid.uuid4().hex, "targets": set(targets), "cidr": cidr}
            self.results = {}
            try:
                self.changed.wait_for(lambda: self.results.keys() >= set(targets), timeout)
                return {device: self.results.get(device, "timeout") for device in targets}
            finally:
                self.probe = None
                self.results = {}
