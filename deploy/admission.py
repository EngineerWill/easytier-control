"""Server side of the private-network onboarding protocol. No public listener."""

import hashlib
import http.client
import ipaddress
import json
import os
import re
import secrets
import shutil
import ssl
import subprocess
import tempfile
import threading
import time
import uuid
import zipfile
from collections import deque
from pathlib import Path

from authority import ISSUE_JOURNAL, Web, enroll, grant_lock, recover_enrollment
from config import (
    DESK_PORT,
    JOIN_PORT,
    PENDING_SECONDS,
    PORT_KEYS,
    SHARED_DAYS,
    Problem,
    pool,
    read,
    save,
    write,
)
from renewal import Authority, Refused, Retry


def management_acl(path, network):
    """The hub admits groups authenticated by EasyTier, never a role from client JSON."""
    rules = [
        ("apply", "pending", [JOIN_PORT]),
        (
            "manage",
            "admins",
            [network["HTTPS_PORT"], DESK_PORT, network["CONFIG_PORT"], network["RENEW_PORT"]],
        ),
        ("ordinary", "ordinary", [network["CONFIG_PORT"], network["RENEW_PORT"]]),
        ("probe-admin", "admins", []),
        ("probe-node", "ordinary", []),
    ]
    lines = [
        "[[acl.acl_v1.chains]]",
        'name = "device-admission"',
        "chain_type = 1",
        "enabled = true",
        "default_action = 2",
    ]
    for label, group, ports in rules:
        lines.extend(
            [
                "[[acl.acl_v1.chains.rules]]",
                f'name = "{label}"',
                "enabled = true",
                "priority = 500",
                "action = 1",
                f"protocol = {1 if ports else 3}",
                f'source_groups = ["{group}"]',
                "ports = " + json.dumps(list(map(str, ports))),
            ]
        )
    write(path, "\n".join(lines) + "\n")


def registration_tls(data):
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(data / "pki" / "gateway.crt", data / "pki" / "gateway.key")
    return ctx


def validate_request(body):
    if not isinstance(body, dict) or set(body) != {"id", "token", "label", "platform", "action"}:
        raise Problem("请求字段无效")
    if not all(isinstance(v, str) for v in body.values()):
        raise Problem("参数类型无效")
    if not re.fullmatch("[0-9a-f]{32}", body["id"]) or not re.fullmatch(
        "[0-9a-f]{64}", body["token"]
    ):
        raise Problem("申请标识无效")
    if (
        body["platform"] not in ("Windows", "Linux")
        or body["action"] not in ("apply", "poll", "ack")
        or not re.fullmatch(r"[\w .\-]{1,48}", body["label"])
        or not body["label"].strip()
    ):
        raise Problem("申请信息无效")


def _stream_hash(file):
    digest = hashlib.sha256()
    for block in iter(lambda: file.read(1024 * 1024), b""):
        digest.update(block)
    return digest


class Applications:
    """Single process, durable per-request state. Only authorized ordinary identities can be issued."""

    def __init__(self, home, data, network, cli, clock=time.time):
        self.home = Path(home)
        self.data = Path(data)
        self.network = network
        self.cli = cli
        self.clock = clock
        self.folder = self.data / "applications"
        self.folder.mkdir(mode=0o700, exist_ok=True)
        self.shared = self.data / "bootstrap.json"
        self.change = self.data / "intake-change.json"
        self.paused = False
        self.next_repair = 0
        self.archive = self.home / "downloads" / "EasyTier-Join.zip"
        self.lock = threading.RLock()
        self.limit = {}
        self.recent = deque()
        self.retry_at = {}

    def now(self):
        return int(self.clock())

    def _check_archive_path(self):
        # Windows TEMP can use an 8.3 alias. Compare canonical paths while still
        # rejecting a redirected downloads/ directory, even after publication.
        if (
            self.home.is_symlink()
            or self.archive.parent.is_symlink()
            or self.archive.parent.resolve() != self.home.resolve() / "downloads"
            or self.archive.is_symlink()
        ):
            raise Problem("通用安装包路径含链接，已停止。")

    def download(self):
        """Check the bytes on the same file handle the browser will receive."""
        with self.lock:
            if self.intake_paused():
                raise Problem("接入凭据正在恢复，请稍后重试。")
            profile = read(self.shared)
            if profile["expires"] <= self.now():
                raise Problem("通用接入凭据已过期，请先更换接入凭据。")
            self._check_archive_path()
            package = self.archive.open("rb")
            try:
                if _stream_hash(package).hexdigest() != profile["sha256"]:
                    raise Problem("通用安装包校验失败，请在服务器执行 sudo etctl packages。")
                package.seek(0)
                return package
            except BaseException:
                package.close()
                raise

    def verified_package(self):
        """Return the already published path only if it matches the active credentials."""
        with self.lock, self.download():
            return {"path": str(self.archive), "sha256": read(self.shared)["sha256"]}

    def _save_checksum(self, digest):
        path = self.archive.with_suffix(".zip.sha256")
        text = f"{digest}  {self.archive.name}\n"
        if path.is_symlink():
            raise Problem("拒绝向链接写入通用包校验值。")
        if not path.exists() or path.stat().st_size > 200 or path.read_bytes() != text.encode():
            write(path, text)

    def live_grants(self):
        return {c["credential_id"] for c in self.cli("list").get("credentials", [])}

    def finish_change(self, profile, live):
        """Retire the old grant after commit, or the uncommitted candidate after an interruption."""
        change = read(self.change)
        active = profile["grant_id"] if profile else ""
        if active not in (change["candidate"], change["previous"]):
            raise Problem("通用接入状态不一致，请检查备份。")
        committed = active == change["candidate"]
        stale = change["previous"] if committed else change["candidate"]
        if stale and stale != active and stale in live:
            self.cli("revoke", stale)
            if stale in self.live_grants():
                raise Problem("旧接入凭据吊销未确认，正在重试。")
        if committed and change["previous"]:
            for path, req in self.records():
                if req["state"] in ("pending", "approved"):
                    req.update(state="expired", updated=self.now())
                    save(path, req)
        self.change.unlink()

    def init_package(self, force=False):
        """Publish the site ZIP and retire obsolete grants before accepting new requests."""
        with self.lock, grant_lock(self.data):
            if (self.data / "managed-pending.json").exists():
                raise Problem("正在恢复业务变更，请稍后刷新部署包。")
            self._init_package_locked(force)

    def _init_package_locked(self, force=False):
        """Called with both locks held when changing the business network."""
        if force and self.intake_paused():
            raise Problem("上次凭据变更未完成，服务将自动重试。")
        self.paused = True
        self.next_repair = self.now() + 10
        prev = read(self.shared) if self.shared.exists() else None
        mgmt = read(self.data / "secrets.json")["mgmt_name"]
        live = self.live_grants()
        if self.change.exists():
            # If generation failed before publication, the user's rotation request is still due.
            force = not prev or read(self.change)["candidate"] != prev["grant_id"]
            self.finish_change(prev, live)
            live = self.live_grants()
        create = force or not prev or prev["expires"] <= self.now() or prev["grant_id"] not in live
        if create:
            grant_id = "intake-" + uuid.uuid4().hex
            # Journal before the first external side effect. No secrets go in this file.
            save(
                self.change,
                {"candidate": grant_id, "previous": prev["grant_id"] if prev else ""},
            )
            grant = self.cli(
                "generate",
                "--ttl",
                str(SHARED_DAYS * 86400),
                "--credential-id",
                grant_id,
                "--groups",
                "pending",
                "--reusable",
                "true",
            )
            if grant.get("credential_id") != grant_id or not grant.get("credential_secret"):
                raise Problem("临时凭据签发未确认。")
            value = {
                "grant_id": grant_id,
                "expires": int(grant["expiry_unix"]),
                "secret": grant["credential_secret"],
            }
        else:
            value = prev.copy()
        # The common profile conveys only the limited, expiring registration capability.
        profile = {
            "format": "et-join-1",
            "settings": {
                k: self.network[k]
                for k in (*PORT_KEYS, "PUBLIC_HOST", "MGMT_CIDR", "BUSINESS_CIDR")
            },
            "network": mgmt,
            "ca": (self.data / "pki" / "ca.crt").read_text(),
            "offline": self.network["OFFLINE"],
            "grant": value["secret"],
            "expires": value["expires"],
        }
        base = self.home / "app" / "join-base.zip"
        self.archive.parent.mkdir(mode=0o700, exist_ok=True)
        self._check_archive_path()
        with base.open("rb") as src:
            build = _stream_hash(src)
        text = json.dumps(profile, sort_keys=True)
        build.update(text.encode())
        if not create and value.get("build") == build.hexdigest() and self.archive.exists():
            with self.archive.open("rb") as current:
                if value.get("sha256") == _stream_hash(current).hexdigest():
                    self._save_checksum(value["sha256"])
                    self.paused = False
                    return
        with tempfile.TemporaryDirectory(dir=self.archive.parent) as tmp:
            dest = Path(tmp) / self.archive.name
            shutil.copyfile(base, dest)
            dest.chmod(0o600)
            with zipfile.ZipFile(dest, "a") as z:
                if any(
                    n.lower().endswith((".conf", ".json", ".key", ".pem", ".p12", ".pfx", ".crt"))
                    for n in z.namelist()
                ):
                    raise Problem("通用包模板含凭据或站点配置，已停止发布。")
                z.writestr(zipfile.ZipInfo("easytier-control/join.json"), text + "\n")
            with dest.open("rb") as finished:
                value.update(build=build.hexdigest(), sha256=_stream_hash(finished).hexdigest())
            # Profile is the commit point. A missing or mismatched archive is rebuilt on retry.
            save(self.shared, value)
            os.replace(dest, self.archive)
            self._save_checksum(value["sha256"])
        if create:
            self.finish_change(value, live)
        self.paused = False

    def intake_paused(self):
        return self.paused or self.change.exists() or (self.data / "managed-pending.json").exists()

    def records(self):
        for path in self.folder.glob("*.json"):
            if re.fullmatch("[a-f0-9]{32}", path.stem):
                yield path, read(path)

    def path(self, rid):
        if not isinstance(rid, str) or not re.fullmatch("[0-9a-f]{32}", rid):
            raise Problem("无效的申请编号")
        return self.folder / (rid + ".json")

    def from_bootstrap(self, src):
        addr = ipaddress.IPv4Address(src)
        net, first = pool(self.network)
        if not net[first] <= addr < net[-1]:
            return False
        cfg = read(self.shared)
        if cfg["expires"] <= self.now():
            return False
        groups = self.cli("peers").get("credentials", [])
        sources = [
            p.get("ipv4")
            for g in groups
            if g["credential_id"] == cfg["grant_id"]
            for p in g.get("peers", [])
        ]
        return sources.count(src) == 1

    def throttle(self, src):
        now = self.now()
        self.limit = {
            addr: bucket for addr, bucket in self.limit.items() if bucket and now - bucket[-1] < 60
        }
        individual = self.limit.setdefault(src, deque())
        for bucket in [individual, self.recent]:
            while bucket and now - bucket[0] >= 60:
                bucket.popleft()
        if len(individual) >= 30 or len(self.recent) >= 1800:
            return False
        individual.append(now)
        self.recent.append(now)
        return True

    def request(self, src, body):
        validate_request(body)
        with self.lock:
            if self.intake_paused() or not self.throttle(src):
                return {"state": "busy"}
            now = self.now()
            rid = body["id"]
            path = self.path(rid)
            digest = hashlib.sha256(body["token"].encode()).hexdigest()
            if not path.exists():
                if body["action"] != "apply":
                    return {"state": "expired"}
                if not self.from_bootstrap(src):
                    return {"state": "retry"}
                active = [
                    q
                    for _, q in self.records()
                    if q["state"] in ("pending", "approved", "offered") and q["expires"] > now
                ]
                if len(active) >= 128 or sum(q["src"] == src for q in active) >= 3:
                    return {"state": "busy"}
                suffix = secrets.token_hex(4)
                stem = re.sub("[^a-z0-9]+", "-", body["label"].lower()).strip("-")[:18]
                if not stem or not stem[0].isalpha():
                    stem = "device"
                record = dict(
                    id=rid,
                    digest=digest,
                    name=stem + "-" + suffix,
                    code=secrets.token_hex(4).upper(),
                    label=body["label"],
                    platform=body["platform"],
                    src=src,
                    created=now,
                    updated=now,
                    expires=min(now + PENDING_SECONDS, read(self.shared)["expires"]),
                    state="pending",
                )
                save(path, record)
            req = read(path)
            if (
                not secrets.compare_digest(digest, req["digest"])
                or req["platform"] != body["platform"]
                or req["label"] != body["label"]
            ):
                raise Problem("无法核对申请")
            state = req["state"]
            if state in ("rejected", "expired", "received", "active", "review"):
                return {"state": state}
            if req["expires"] <= now:
                return {"state": "expired"}
            if state == "pending":
                return {
                    "state": "pending",
                    "code": req["code"],
                    "expires": req["expires"],
                    "name": req["name"],
                }
            if not self.from_bootstrap(src):
                return {"state": "retry"}
            if state == "approved":
                if body["action"] == "ack":
                    raise Problem("尚未领取")
                with grant_lock(self.data):
                    bundle = enroll(self.data, self.cli, req["name"], request_id=rid)
                    req.update(state="offered", bundle=bundle, updated=now)
                    try:
                        save(path, req)
                    finally:
                        recover_enrollment(self.data, self.cli)
            if body["action"] == "ack":
                req.pop("bundle", None)
                req.update(state="received", updated=now)
                save(path, req)
                return {"state": "received"}
            return {"state": "offered", "bundle": req["bundle"]}

    def checked_decision(self, rid, code, action, admin):
        """Verify the saved Web login before either UI approves a permanent grant."""
        if action == "approve":
            try:
                Web(self.data).login()
            except Problem:
                raise Problem(
                    "服务端无法登录控制台。如已更改 admin 密码，请在服务器运行 sudo bash install.sh sync-admin 后重试。"
                ) from None
        self.decide(rid, code, action, admin)

    def decide(self, rid, code, action, admin):
        with self.lock:
            path = self.path(rid)
            if self.intake_paused():
                raise Problem("接入凭据正在恢复，请稍后重试。")
            if not path.exists():
                raise Problem("申请不存在")
            req = read(path)
            if req["state"] != "pending" or req["expires"] <= self.now():
                raise Problem("申请已处理或过期，请刷新")
            if code != req["code"] or action not in ("approve", "reject"):
                raise Problem("请核对申请信息")
            req.update(
                state="approved" if action == "approve" else "rejected",
                operator=admin,
                updated=self.now(),
            )
            save(path, req)

    def snapshot(self):
        with self.lock:
            rows = []
            for _, r in self.records():
                item = {
                    k: r[k]
                    for k in (
                        "id",
                        "name",
                        "code",
                        "label",
                        "platform",
                        "src",
                        "state",
                        "created",
                        "updated",
                        "expires",
                    )
                }
                if item["state"] in ("pending", "approved") and item["expires"] <= self.now():
                    item["state"] = "expired"
                rows.append(item)
            cfg = read(self.shared)
            rows.sort(key=lambda x: (x["state"] == "pending", x["updated"]), reverse=True)
            return dict(
                rows=rows,
                paused=self.intake_paused(),
                expires=cfg["expires"],
                sha256=cfg["sha256"],
                now=self.now(),
                host=self.network["PUBLIC_HOST"],
            )

    def reconcile(self):
        """Grant business membership only after receipt and a separate authenticated management connection."""
        with self.lock:
            now = self.now()
            if (self.data / ISSUE_JOURNAL).exists():
                with grant_lock(self.data):
                    recover_enrollment(self.data, self.cli)
            if (
                self.intake_paused()
                and now >= self.next_repair
                and not (self.data / "managed-pending.json").exists()
            ):
                try:
                    self.init_package()
                except (Problem, OSError, Retry, subprocess.TimeoutExpired):
                    # Keep processing already delivered independent grants while intake recovers.
                    self.next_repair = now + 10
            for path, req in list(self.records()):
                key = req["id"]
                state = req["state"]
                if state in ("active", "rejected", "expired", "review"):
                    self.retry_at.pop(key, None)
                    if req["updated"] < now - 7 * 86400:
                        path.unlink(missing_ok=True)
                    continue
                if state in ("approved", "pending") and req["expires"] <= now:
                    req.update(state="expired", updated=now)
                    save(path, req)
                    continue
                if state not in ("received", "offered") or self.retry_at.get(key, 0) > now:
                    continue
                self.retry_at[key] = now + 5
                try:
                    device = self.data / "devices" / req["name"]
                    auth = Authority(self.cli, device / "authority.json")
                    disabled = auth.record.enabled is not True
                    if disabled or not auth.connected(auth.record.active):
                        expired = state == "offered" and req["expires"] <= now
                        if disabled or expired:
                            # disable() persists the local denial before contacting the core.
                            # A prior failed revoke must finish before closing the request.
                            with grant_lock(self.data):
                                Authority(self.cli, auth.path).disable()
                            req.pop("bundle", None)
                            req.update(state="expired" if expired else "rejected", updated=now)
                            save(path, req)
                        elif state == "received" and now - req["updated"] > 1800:
                            req.update(state="review", updated=now)
                            save(path, req)
                        continue
                    req.pop("bundle", None)
                    if state == "offered":
                        req.update(state="received", updated=now)
                        save(path, req)
                    with grant_lock(self.data):
                        if (device / "manual.json").exists() or now - req["updated"] > 1800:
                            req.update(state="review", updated=now)
                        else:
                            Web(self.data).approve(req["name"])
                            req.update(state="active", updated=now)
                        save(path, req)
                    self.retry_at.pop(key, None)
                except (
                    OSError,
                    ValueError,
                    KeyError,
                    TypeError,
                    http.client.HTTPException,
                    RuntimeError,
                    Problem,
                    Retry,
                    Refused,
                    subprocess.TimeoutExpired,
                ):
                    continue
