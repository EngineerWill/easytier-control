"""Signed site offers. Clients connect directly to the enrolled gateway over management mTLS."""

import base64
import hashlib
import ipaddress
import json
import os
import re
import socket
import ssl
import subprocess
import tempfile
import time
from pathlib import Path

import release
import upgrade
from config import Problem, fingerprint, read

SIGNER = "et-control-updates"
PROTOCOL = "et-control-update-1"
SYSTEMS = ("linux", "windows")
MAX_REPLY = 16384
BLOCK = 128 * 1024
TRANSFER_TIMEOUT = 900


def valid_hash(value):
    return isinstance(value, str) and bool(re.fullmatch("[a-f0-9]{64}", value))


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("ascii")


def identifier(bundle):
    return hashlib.sha256(canonical(bundle)).hexdigest()


def asset(item):
    return dict(tag=item.tag, digest=item.digest, size=item.size)


def packages(bundle):
    """There are no filenames, URLs, commands or service arguments in a release."""
    if set(bundle) != {"control", "cores", "clients", "baseline"} or any(
        set(bundle[k]) != set(SYSTEMS) for k in ("cores", "clients", "baseline")
    ):
        raise ValueError("incomplete package list")
    for item in (
        bundle["control"],
        *bundle["cores"].values(),
        *bundle["clients"].values(),
        *bundle["baseline"].values(),
    ):
        if (
            set(item) != {"tag", "size", "digest"}
            or not valid_hash(item["digest"])
            or type(item["size"]) is not int
            or not 0 < item["size"] <= release.LIMIT
        ):
            raise ValueError("invalid asset")
        release.version(item["tag"])
    ctl = upgrade.Control(**bundle["control"])
    cores = {key: release.Package(key, **item) for key, item in bundle["cores"].items()}
    if len({pkg.tag for pkg in cores.values()}) != 1:
        raise ValueError("inconsistent core versions")
    for key, core in cores.items():
        backup = bundle["baseline"][key]
        if (
            backup["tag"] != release.BASE
            or backup["digest"] != release.DIGEST[key]
            or bundle["clients"][key]["tag"] != ctl.tag
        ):
            raise ValueError("inconsistent platform bundle")
        if release.version(core.tag) < release.version(release.BASE) or (
            core.tag == release.BASE and core.digest != release.DIGEST[key]
        ):
            raise ValueError("invalid baseline")
    return ctl, cores


def openssl(*args, data=None):
    return subprocess.run(
        ["/usr/bin/openssl", *args],
        input=data,
        capture_output=True,
        timeout=15,
        check=True,
    ).stdout


def verify_signature(ca, certificate, message, signature, folder):
    """Verify using only the installed site root and the installed verifier."""
    with tempfile.TemporaryDirectory(dir=folder, prefix="verify-") as tmp:
        tmp = Path(tmp)
        cert, sig = tmp / "publisher.crt", tmp / "approval.sig"
        cert.write_bytes(certificate.encode("ascii"))
        sig.write_bytes(signature)
        if os.name == "nt":
            (tmp / "approval.json").write_bytes(message)
            exe = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
            subprocess.run(
                [
                    str(exe),
                    "-NoProfile",
                    "-NonInteractive",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(Path(__file__).with_name("verify_update.ps1")),
                    str(ca),
                    str(tmp),
                ],
                check=True,
                timeout=20,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            return
        openssl("verify", "-trusted", ca, "-verify_depth", "0", cert)
        fields = openssl(
            "x509",
            "-in",
            cert,
            "-noout",
            "-subject",
            "-nameopt",
            "RFC2253",
            "-ext",
            "extendedKeyUsage",
        ).splitlines()
        if fields[0] != f"subject=CN={SIGNER}".encode() or fields[-1].strip() != b"Code Signing":
            raise ValueError("wrong certificate purpose")
        key = tmp / "publisher.pub"
        key.write_bytes(openssl("x509", "-in", cert, "-noout", "-pubkey"))
        openssl("dgst", "-sha256", "-verify", key, "-signature", sig, data=message)


def verify_offer(home, offer, admin):
    try:
        if not isinstance(offer, dict) or set(offer) != {"manifest", "cert", "signature"}:
            raise ValueError
        doc = offer["manifest"]
        ca = home / "data/pki/ca.crt"
        if (
            set(doc) != {"protocol", "site", "scope", "issued", "serial", "bundle"}
            or doc["protocol"] != PROTOCOL
            or doc["site"] != fingerprint(ca.read_text(encoding="ascii"))
            or doc["scope"] not in ("trial", "all")
            or (doc["scope"] == "trial" and not admin)
            or type(doc["issued"]) is not int
            or not 0 < doc["issued"] <= time.time() + 300
            or not valid_hash(doc["serial"])
            or not isinstance(offer["cert"], str)
            or len(canonical(offer)) > MAX_REPLY - 512
        ):
            raise ValueError
        ctl, cores = packages(doc["bundle"])
        verify_signature(
            ca,
            offer["cert"],
            canonical(doc),
            base64.b64decode(offer["signature"], validate=True),
            home,
        )
        return ctl, cores
    except (OSError, ValueError, TypeError, KeyError, IndexError, subprocess.SubprocessError):
        raise Problem("更新清单签名、站点证书或版本信息无效，未运行安装程序。") from None


def copy_blob(stream, path, size):
    started = printed = time.monotonic()
    total = 0
    with path.open("xb") as output:
        while total < size:
            chunk = stream.read(min(size - total, BLOCK))
            now = time.monotonic()
            if not chunk or now - started > TRANSFER_TIMEOUT:
                raise Problem("从管理网下载中断，未切换服务。请重新检查更新。")
            output.write(chunk)
            total += len(chunk)
            if now - printed >= 4:
                print(f"管理网下载 {total / 1048576:.1f} / {size / 1048576:.1f} MiB", flush=True)
                printed = now


class Repository:
    """Only a new local UPDATE confirmation may activate a signed site release."""

    def __init__(self, home, system):
        self.home = home
        self.system = system
        self.data = home / "data"
        self.state = read(self.data / "settings.json")
        self.server = self.state["role"] == "server"
        if self.state["role"] not in ("server", "client") or system not in SYSTEMS:
            raise Problem("无法确认本机角色或系统。")
        self.admin = not self.server and self.state.get("admin") is True
        self.network = self.state["network"]
        self.offer = None

    def _fetch(self, part="index", dest=None, item=None):
        serial = self.offer["manifest"]["serial"] if self.offer else None
        if self.server:
            # The server may only install the release approved for all members.
            from update_hub import Hub

            hub = Hub(self.home)
            offer = hub.offered(False)
            if part == "index":
                return offer
            stream, _ = hub.open_part(False, serial, self.system, part, local=True)
            with stream:
                copy_blob(stream, dest, item.size)
            return None
        lease = read(self.data / "lease.json")
        if lease.get("phase") != "active":
            raise Problem("管理网凭据正在切换，请稍后再检查。")
        network = ipaddress.IPv4Network(self.network["MGMT_CIDR"])
        ip = self.network["MGMT_IP"]
        local = self.state["ip"]
        if (
            str(network.network_address + 1) != ip
            or ipaddress.IPv4Address(local) not in network
            or local == ip
        ):
            raise Problem("管理地址和站点记录不一致，未连接更新中心。")
        pki = self.data / "pki"
        tls = ssl.create_default_context(cafile=str(pki / "ca.crt"))
        tls.minimum_version = ssl.TLSVersion.TLSv1_2
        tls.load_cert_chain(pki / "client.crt", pki / "client.key")
        query = dict(
            action="site-update",
            claimed=lease["current"]["credential_id"],
            system=self.system,
            part=part,
            serial=serial,
        )
        with (
            socket.create_connection(
                (ip, self.network["RENEW_PORT"]), timeout=12, source_address=(local, 0)
            ) as raw,
            tls.wrap_socket(raw, server_hostname=ip) as conn,
        ):
            conn.settimeout(40)
            conn.sendall(canonical(query) + b"\n")
            with conn.makefile("rb") as stream:
                line = stream.readline(MAX_REPLY + 1)
                if not line.endswith(b"\n") or len(line) > MAX_REPLY:
                    raise ValueError("invalid response")
                reply = json.loads(line)
                state = reply.get("state")
                if state == "empty" and part == "index":
                    return None
                if state == "offer" and part == "index" and isinstance(reply.get("offer"), dict):
                    return reply["offer"]
                if state == "stream" and part != "index" and reply.get("size") == item.size:
                    copy_blob(stream, dest, item.size)
                    return None
                if state == "denied":
                    raise Problem(
                        "设备未获更新权限，或服务器版本过旧。请检查管理网授权和服务器版本。"
                    )
                if state == "changed":
                    raise Problem("发布已撤回或版本已变化，请重新检查。")
                raise Problem("管理网更新中心暂不可用，未切换服务。请稍后再试。")

    def fetch(self, *args):
        try:
            return self._fetch(*args)
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            raise Problem(
                "未能从本站更新中心获取文件，请检查管理网和服务器版本。未切换服务，可改用已核验的本地包。"
            ) from None

    def plan(self, current):
        print(f"正在查询管理网更新中心 {self.network['MGMT_IP']}…", flush=True)
        self.offer = self.fetch()
        if self.offer is None:
            print("本站尚未向本机发布升级。管理员可在更新中心确认发布。未更改本机。")
            return None
        ctl, cores = verify_offer(self.home, self.offer, self.admin)
        if not self.server:
            ctl = upgrade.Control(**self.offer["manifest"]["bundle"]["clients"][self.system])
        channel = "管理员试用" if self.offer["manifest"]["scope"] == "trial" else "本站发布"
        print(f"签名已验证 · {channel} · 安装包 SHA-256 {ctl.digest}", flush=True)
        return upgrade.compare(current, ctl, cores[self.system], channel)

    def _cached(self, core):
        path = self.home / "downloads" / core.digest / core.name
        if path.resolve() != path:
            raise Problem("核心缓存目录含重定向路径。")
        if (
            path.is_file()
            and path.stat().st_size == core.size
            and upgrade.digest(path) == core.digest
        ):
            return path
        return None

    def _needed(self, core):
        if not (self.server and core.tag == release.BASE):
            yield "core", core
        if not self.server and core.tag != release.BASE:
            backup = self.offer["manifest"]["bundle"]["baseline"][self.system]
            yield "baseline", release.Package(self.system, **backup)

    def transfer_size(self, ctl, core):
        return ctl.size + sum(item.size for _, item in self._needed(core) if not self._cached(item))

    def stage(self, ctl, core, folder):
        self.fetch("control", folder / upgrade.ASSET, ctl)
        candidate = upgrade.extract_control(
            ctl, folder, client=None if self.server else self.system
        )
        for part, item in self._needed(core):
            path = (
                candidate / "vendor/easytier" / item.tag / item.name
                if item.tag == release.BASE
                else folder / "core.zip"
            )
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            cached = self._cached(item)
            if cached:
                print(f"本机已缓存并核验核心 {item.tag}。", flush=True)
                with cached.open("rb") as stream:
                    copy_blob(stream, path, item.size)
            else:
                self.fetch(part, path, item)
            release.check_archive(item, path)
        if self.server and core.tag == release.BASE:
            release.check_archive(core, candidate / "vendor/easytier" / core.tag / core.name)
        if self.fetch() != self.offer:
            raise Problem("下载期间发布已撤回或变更，未安装。请重新检查。")
        return candidate
