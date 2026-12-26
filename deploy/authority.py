"""Local Web bootstrap and per-device enrollment. Run as the owner of the deployment only."""

import base64
import contextlib
import hashlib
import http.client
import ipaddress
import json
import os
import secrets
import ssl
import subprocess
import tempfile
import uuid
from dataclasses import asdict
from pathlib import Path

from config import (
    LOOPBACK,
    PORT_KEYS,
    VERSION,
    Problem,
    device_name,
    encode,
    fingerprint,
    read,
    save,
    write,
)
from renewal import Authority, Record, issue


@contextlib.contextmanager
def grant_lock(data):
    import fcntl

    with (data / "renewal.lock").open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def make_pki(folder, name, usage):
    """Create a keypair in a mode-0700 directory. Never send a server private key to a client."""
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    key = folder / (name + ".key")
    cert = folder / (name + ".crt")

    def run(*args):
        subprocess.run(["openssl", *args], cwd=folder, check=True, timeout=20, capture_output=True)

    if cert.exists() and key.exists():
        return
    if key.exists() or cert.exists():
        raise Problem("证书文件不完整，请先检查备份。")
    with tempfile.TemporaryDirectory(dir=folder) as scratch:
        p = Path(scratch)
        if usage == "ca":
            run(
                "req",
                "-x509",
                "-newkey",
                "rsa:3072",
                "-nodes",
                "-sha256",
                "-days",
                "3650",
                "-subj",
                "/CN=ET Control Private CA",
                "-addext",
                "basicConstraints=critical,CA:TRUE,pathlen:0",
                "-addext",
                "keyUsage=critical,keyCertSign,cRLSign",
                "-keyout",
                str(p / "key"),
                "-out",
                str(p / "crt"),
            )
        else:
            run(
                "req",
                "-new",
                "-newkey",
                "rsa:2048",
                "-nodes",
                "-subj",
                "/CN=" + name,
                "-keyout",
                str(p / "key"),
                "-out",
                str(p / "req"),
            )
            ext = "basicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature,keyEncipherment\nsubjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid,issuer\n"
            if usage == "client":
                ext += "extendedKeyUsage=clientAuth\n"
            else:
                ext += (
                    "extendedKeyUsage=serverAuth\nsubjectAltName=IP:"
                    + str(ipaddress.IPv4Address(usage))
                    + "\n"
                )
            write(p / "extensions", ext)
            run(
                "x509",
                "-req",
                "-in",
                str(p / "req"),
                "-CA",
                "ca.crt",
                "-CAkey",
                "ca.key",
                "-set_serial",
                str(secrets.randbits(150) + 1),
                "-days",
                "1095",
                "-sha256",
                "-extfile",
                str(p / "extensions"),
                "-out",
                str(p / "crt"),
            )
        os.replace(p / "key", key)
        os.replace(p / "crt", cert)


def browser_bundle(pki, name):
    password = secrets.token_urlsafe(24)
    proc = subprocess.run(
        [
            "openssl",
            "pkcs12",
            "-export",
            "-in",
            name + ".crt",
            "-inkey",
            name + ".key",
            "-name",
            "EasyTier Control " + name,
            "-passout",
            "stdin",
        ],
        cwd=pki,
        capture_output=True,
        timeout=15,
        check=True,
        input=(password + "\n").encode(),
    )
    return dict(password=password, pfx=base64.b64encode(proc.stdout).decode())


def init_server(data, conf):
    pki = data / "pki"
    make_pki(pki, "ca", "ca")
    make_pki(pki, "gateway", conf["MGMT_IP"])
    save(
        data / "secrets.json",
        dict(
            mgmt_name="etctl-" + secrets.token_hex(8),
            mgmt_key=secrets.token_hex(32),
            biz_name="etwork-" + secrets.token_hex(8),
            biz_key=secrets.token_hex(32),
            admin=secrets.token_urlsafe(24),
            user=secrets.token_urlsafe(24),
            mgmt_id=base64.b64encode(secrets.token_bytes(32)).decode(),
            biz_id=base64.b64encode(secrets.token_bytes(32)).decode(),
        ),
    )
    (data / "devices").mkdir(mode=0o700)
    (data / "exports").mkdir(mode=0o700)
    save(data / "settings.json", dict(role="server", network=conf))


def init_client(data, obj):
    tls = data / "pki"
    for field in ("ca.crt", "client.key", "client.crt"):
        write(tls / field, obj["tls"][field])
    # Check that the key matches the certificate before installing a service.
    ctx = ssl.create_default_context(cafile=str(tls / "ca.crt"))
    ctx.load_cert_chain(tls / "client.crt", tls / "client.key")
    if obj["admin"]:
        write(
            data / "admin" / "management.p12",
            base64.b64decode(obj["browser"]["pfx"], validate=True),
        )
        write(data / "admin" / "password.txt", obj["browser"]["password"] + "\n")
        write(data / "admin" / "ca.crt", obj["tls"]["ca.crt"])
    save(data / "lease.json", dict(phase="active", current=obj["grant"], failures=0, next=0))
    save(
        data / "settings.json",
        {k: obj[k] for k in ("device", "ip", "name", "admin", "network")} | {"role": "client"},
    )


class Web:
    def __init__(self, data):
        self.data = data
        self.secrets = read(data / "secrets.json")
        self.cookie = ""

    @staticmethod
    def form(value):
        # Protocol used by the upstream web form, always confined to server loopback.
        return hashlib.md5(value.encode(), usedforsecurity=False).hexdigest()

    def api(self, method, path, obj=None):
        conn = http.client.HTTPConnection("127.0.0.1", LOOPBACK["WEB"], timeout=12)
        try:
            headers = {"Content-Type": "application/json", "Cookie": self.cookie}
            conn.request(
                method, "/api/v1/" + path, json.dumps(obj) if obj is not None else None, headers
            )
            response = conn.getresponse()
            payload = response.read()
            if response.status >= 300:
                raise Problem(
                    f"本机 Web API {method} 请求失败 HTTP {response.status}，请核对账号及版本。"
                )
            if response.getheader("Set-Cookie"):
                self.cookie = response.getheader("Set-Cookie").split(";")[0]
            return json.loads(payload) if payload else None
        finally:
            conn.close()

    def login(self, user="admin", initial=False):
        self.cookie = ""
        self.api(
            "POST",
            "auth/login",
            dict(username=user, password=self.form(user if initial else self.secrets[user])),
        )

    def bootstrap(self, conf):
        # Restrict bootstrap to a freshly generated local data directory. No public listeners yet.
        for user in ["user", "admin"]:
            self.login(user, True)
            self.api("PUT", "auth/password", {"new_password": self.form(self.secrets[user])})
            self.login(user)
        host = conf["PUBLIC_HOST"]
        port = conf["BUSINESS_PORT"]
        settings = dict(
            display_name="业务网络",
            network_name=self.secrets["biz_name"],
            networking_method="Manual",
            peer_urls=[f"tcp://{host}:{port}", f"udp://{host}:{port}"],
            virtual_cidr=conf["BUSINESS_CIDR"],
            secure_mode=True,
        )
        net = self.api(
            "POST", "networks", dict(settings=settings, network_secret=self.secrets["biz_key"])
        )
        save(self.data / "business.json", dict(network_id=net["network_id"]))
        self.write_admin_login(conf)

    def write_admin_login(self, conf):
        write(
            self.data / "admin-login.txt",
            "https://"
            + conf["MGMT_IP"]
            + ":"
            + str(conf["HTTPS_PORT"])
            + "\nadmin\n"
            + self.secrets["admin"]
            + "\n",
        )

    def sync_admin(self, password):
        """Verify a Web password changed by the operator before updating local service data."""
        if not password or "\r" in password or "\n" in password:
            raise Problem("请输入控制台 admin 账号当前使用的密码。")
        self.secrets["admin"] = password
        self.login()
        nid = read(self.data / "business.json")["network_id"]
        members = self.api("GET", f"networks/{nid}/members")
        if not isinstance(members, dict) or not isinstance(members.get("members"), list):
            raise Problem("无法验证本站业务网权限，未保存密码。")
        save(self.data / "secrets.json", self.secrets)
        self.write_admin_login(read(self.data / "settings.json")["network"])

    def approve(self, name, ip=None):
        name = device_name(name)
        device = read(self.data / "devices" / name / "identity.json")
        record = read(self.data / "devices" / name / "authority.json")
        if not record["enabled"]:
            raise Problem("该设备的管理凭据已停用。")
        conf = read(self.data / "settings.json")["network"]
        if ip:
            net = ipaddress.ip_network(conf["BUSINESS_CIDR"])
            if ipaddress.ip_address(ip) not in net.hosts():
                raise Problem("指定地址不在业务网的可分配范围")
        path = (
            "networks/"
            + str(uuid.UUID(read(self.data / "business.json")["network_id"]))
            + "/members"
        )
        uid = device["id"]
        self.login()

        def listed(item):
            info = item.get("info") or {}
            parts = info.get("machine_id") or {}
            if isinstance(parts, dict):
                # Verify the exported device identifier against the registered machine.
                chunks = [parts.get(f"part{i}", 0) for i in range(1, 5)]
                return str(uuid.UUID(bytes=b"".join(i.to_bytes(4, "big") for i in chunks))) == uid
            return str(parts) == uid

        if not any(listed(m) for m in self.api("GET", "machines")["machines"]):
            raise Problem("设备尚未登记或设备标识不一致，请先核对中台设备。")
        members = self.api("GET", path)["members"]
        if ip and any(
            m["device_id"] != uid and ip in (m.get("virtual_ipv4"), m.get("allocated_ipv4"))
            for m in members
        ):
            raise Problem("指定业务地址已分配给其他设备。")
        if uid not in {m["device_id"] for m in members}:
            self.api("POST", path, dict(device_ids=[uid]))
        target = path + "/" + uid
        settings = self.api("GET", target + "/config")
        if not settings.get("listener_urls"):
            settings.update(
                listener_urls=[f"{p}://0.0.0.0:{conf['CLIENT_PORT']}" for p in ("tcp", "udp")],
                disable_upnp=True,
            )
            self.api("PUT", target + "/config", {"config": settings})
        if ip:
            self.api("PATCH", target, {"virtual_ipv4": ip})
        row = next(m for m in self.api("GET", path)["members"] if m["device_id"] == uid)
        return row.get("virtual_ipv4") or row.get("allocated_ipv4")


def manage_device(home, action, name, *, ip=None, admin=False):
    """Share the same server-side operations between setup and the terminal."""
    from agent import credentials

    data = home / "data"
    name = device_name(name or "")
    folder = data / "devices" / name

    def cli(*cmd):
        return credentials(home / "bin", *cmd)

    with grant_lock(data):
        if action == "issue":
            export = enroll(data, cli, name, admin)
            if admin and (home / "app" / "admin_packages.py").is_file():
                import admin_packages

                try:
                    for path in admin_packages.sync(home):
                        if path.parent == export.parent:
                            return f"管理员专属包已生成，仅供该设备使用 {path}"
                except (OSError, Problem):
                    pass
                raise Problem("设备已签发，打包未完成。请执行 sudo etctl packages，请勿重复签发。")
            return "已生成专属文件 " + str(export)
        if not (folder / "authority.json").is_file():
            raise Problem("设备未登记。通用包申请请在待审批列表处理。")
        web = Web(data)
        if action == "approve":
            try:
                address = web.approve(name, ip)
            except ValueError:
                raise Problem("请核对业务 IP 和设备登记信息。") from None
            except (Problem, OSError, http.client.HTTPException) as exc:
                reason = str(exc) if isinstance(exc, Problem) else "控制台通信失败。"
                raise Problem(reason + "请刷新核对实际授权和业务 IP。") from None
            return "已提交授权，待设备同步。业务 IP " + str(address or "待分配")
        web.login()
        uid = read(folder / "identity.json")["id"]
        nid = read(data / "business.json")["network_id"]
        path = f"networks/{nid}/members"
        if action == "withdraw":
            # Never let an in-flight automatic approval restore a withdrawn member.
            save(folder / "manual.json", {"automatic": False})
            web.api("DELETE", f"{path}/{uid}")
            return "已移除业务权限，在线同步后生效。管理凭据仍保留。"
        if action == "revoke":
            if any(m["device_id"] == uid for m in web.api("GET", path)["members"]):
                raise Problem("请先撤销业务权限并确认同步，再吊销管理凭据。")
            Authority(cli, folder / "authority.json").disable()
            if (home / "app" / "admin_packages.py").is_file():
                import admin_packages

                try:
                    admin_packages.sync(home)
                except (OSError, Problem):
                    raise Problem("凭据已吊销，清理旧包失败。请执行 sudo etctl packages。") from None
            return "已禁用管理凭据和该设备的新证书连接。离线缓存须单独检查。"
        raise Problem("未知设备操作。")


def enroll(data, cli, name, admin=False, *, automatic=False):
    """Create exactly one device grant. Never export the business password or a CA key."""
    name = device_name(name)
    if automatic and admin:
        raise Problem("通用包只允许登记普通设备。")
    folder = data / "devices" / name
    export = data / "exports" / name / "client.conf"
    if folder.exists() or export.exists():
        raise Problem("设备名已存在，不会覆盖或重发旧凭据。")
    cfg = read(data / "settings.json")["network"]
    network = {k: cfg[k] for k in (*PORT_KEYS, "PUBLIC_HOST", "MGMT_CIDR", "BUSINESS_CIDR")}
    network["mgmt_name"] = read(data / "secrets.json")["mgmt_name"]
    used = {read(p)["ip"] for p in (data / "devices").glob("*/identity.json")}
    from config import pool

    net, limit = pool(cfg)
    ip = next((str(net[n]) for n in range(2, limit) if str(net[n]) not in used), None)
    if not ip:
        raise Problem("管理网地址不足。")
    pki = data / "pki"
    uid = str(uuid.uuid4())
    group = "admins" if admin else "ordinary"
    tag = "ctl-" + uuid.uuid4().hex
    keyname = "node-" + uid
    akey = "browser-" + uid
    grant = None
    try:
        make_pki(pki, keyname, "client")
        tls = {f"client.{ext}": (pki / f"{keyname}.{ext}").read_text() for ext in ["crt", "key"]}
        tls["ca.crt"] = (pki / "ca.crt").read_text()
        admin_cert = ""
        if admin:
            make_pki(pki, akey, "client")
            admin_cert = fingerprint((pki / f"{akey}.crt").read_text())
        grant = issue(cli, tag, group)
        bundle = dict(
            format=VERSION,
            device=uid,
            network=network,
            ip=ip,
            name=name,
            admin=admin,
            grant=asdict(grant),
            tls=tls,
        )
        if admin:
            bundle["browser"] = browser_bundle(pki, akey)
        folder.mkdir(mode=0o700)
        Authority(
            cli, folder / "authority.json", Record(fingerprint(tls["client.crt"]), ip, group, tag)
        )
        save(
            folder / "identity.json",
            dict(name=name, id=uid, admin=admin, ip=ip, browser=admin_cert),
        )
        if automatic:
            return bundle
        write(
            export,
            "# 设备专属文件，请通过可信渠道传输，勿跨设备复用或提交 Git。\n"
            f"SERVER_HOST={network['PUBLIC_HOST']}\nDEVICE_NAME={name}\nOFFLINE={str(cfg['OFFLINE']).lower()}\nENROLLMENT_B64={encode(bundle)}\n",
        )
        return export
    except Exception:
        if grant:
            cli("revoke", tag)
        raise
    finally:
        for n in (keyname, akey):
            for e in ("key", "crt"):
                (pki / f"{n}.{e}").unlink(missing_ok=True)
