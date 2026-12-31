"""Run the isolated Linux test only via run-linux.sh, in a new private network and PID namespace."""

import contextlib
import hashlib
import http.client
import json
import os
import secrets
import signal
import socket
import ssl
import subprocess as sp
import sys
import tempfile
import time
import uuid
import zipfile
from pathlib import Path

lab = Path(__file__).resolve().parent
sys.path[:0] = [str(lab), str(lab.parent / "deploy")]
from renewal import (  # noqa: E402
    VALIDITY,
    WINDOW,
    Agent,
    Authority,
    Record,
    Refused,
    Retry,
    issue,
)


def initialize():
    if sys.platform != "linux" or os.getpid() != 1 or os.getuid() != 0 or len(sys.argv) != 2:
        raise SystemExit("Use lab/run-linux.sh with the path to the Linux v2.7.2 archive.")
    if (
        os.getuid() != int(Path("/proc/self/uid_map").read_text().split()[0])
        or int(Path("/proc/self/uid_map").read_text().split()[2]) != 1
    ):
        raise SystemExit("A temporary single-UID user namespace is required.")
    links = sp.check_output(["ip", "-o", "link"]).splitlines()
    if (
        len(links) != 1
        or b"lo:" not in links[0]
        or sp.check_output(["ip", "route"])
        or sp.check_output(["ip", "-6", "route", "show", "default"])
    ):
        raise SystemExit("Isolation check failed. The test requires an empty network namespace.")
    pkg = Path(sys.argv[1]).resolve()
    expected = "5778924eea15fc83f5019cbc26f578bb7d20e9e597c9306244d3561304b1329f"
    if pkg.name != "easytier-linux-x86_64-v2.7.2.zip":
        expected = os.environ.pop("ET_LAB_VERIFIED_SHA256", expected)
    if hashlib.sha256(pkg.read_bytes()).hexdigest() != expected:
        raise SystemExit("EasyTier Linux archive digest mismatch.")
    os.umask(0o077)
    return pkg


start = time.monotonic()


def note(*s):
    print(f"{time.monotonic() - start:.2f}s", *s, flush=True)


def run(*args, check=True, data=None, timeout=6):
    p = sp.run(args, capture_output=True, text=True, timeout=timeout, input=data)
    if check and p.returncode:
        raise RuntimeError(f"failed {args[0]} status {p.returncode}")
    return p


def verify(ok, what):
    if not ok:
        raise AssertionError(what)
    note("PASS", what)


def wait(fn, sec=18, reason="condition"):
    t = time.monotonic()
    while True:
        val = fn()
        if val:
            return val
        if time.monotonic() - t > sec:
            raise TimeoutError(reason)
        time.sleep(0.4)


def _set_lab_netns(fd):
    # Ubuntu 22.04 ships Python 3.10. Only switch the network namespace of this
    # test thread, after initialize() verified the PID/user/network sandbox.
    if os.getpid() != 1:
        raise RuntimeError("Network switching requires the isolated lab")
    clone_newnet = 0x40000000  # CLONE_NEWNET in linux/sched.h
    if hasattr(os, "setns"):
        os.setns(fd, clone_newnet)
        return
    import ctypes

    switch = ctypes.CDLL(None, use_errno=True).setns
    switch.argtypes = (ctypes.c_int, ctypes.c_int)
    switch.restype = ctypes.c_int
    if switch(fd, clone_newnet) != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))


class Lab:
    def __init__(self):
        # Fresh, unrouted Ethernet segment. There is no connection to the host or Internet.
        self.nodes = []
        self.dbdir = tempfile.TemporaryDirectory(prefix="et-db-", dir="/dev/shm")
        run("ip", "link", "set", "lo", "up")
        run("ip", "link", "add", "br0", "type", "bridge")
        run("ip", "link", "set", "br0", "up")
        self.mgmtkey = secrets.token_hex(24)
        self.bizkey = secrets.token_hex(24)
        self.logs = []

    def node(self, tag, i):
        node = Node(self, tag, i)
        self.nodes.append(node)
        return node

    def close(self):
        for node in self.nodes[::-1]:
            for name in list(node.jobs):
                node.stop(name)
            if node.proc.poll() is None:
                node.proc.kill()
            node.proc.wait(timeout=5)
        for f in self.logs:
            f.close()
        self.dbdir.cleanup()

    def diagnose(self):
        for n in self.nodes:
            note(
                "DIAG",
                n.tag,
                [(name, p.poll()) for name, p in n.jobs.items()],
                n.do("ip", "-br", "-4", "addr", check=False).stdout.strip(),
            )


class Node:
    def __init__(self, lab, tag, i):
        self.lab = lab
        self.tag = tag
        self.dir = root / tag
        self.dir.mkdir()
        self.addr = f"198.18.0.{i}"
        self.mgmt = f"10.100.0.{i}"
        self.device = str(uuid.uuid4())
        self.proc = sp.Popen(["unshare", "--net", "--", "sleep", "1200"])
        self.jobs = {}
        self.pid = str(self.proc.pid)
        wait(
            lambda: os.readlink("/proc/" + self.pid + "/ns/net")
            != os.readlink("/proc/self/ns/net"),
            3,
            "netns",
        )
        v = "v" + str(i)
        run("ip", "link", "add", v, "type", "veth", "peer", "name", "eth0", "netns", self.pid)
        run("ip", "link", "set", v, "master", "br0")
        run("ip", "link", "set", v, "up")
        self.do("ip", "link", "set", "lo", "up")
        self.do("ip", "addr", "add", self.addr + "/24", "dev", "eth0")
        self.do("ip", "link", "set", "eth0", "up")
        # Placeholder gateway for interfaces with a default route. No device owns this address.
        self.do("ip", "route", "add", "default", "via", "198.18.0.254")

    def cmd(self, *args):
        return ["nsenter", "-t", self.pid, "--net", "--", *args]

    def do(self, *args, **kw):
        return run(*self.cmd(*args), **kw)

    def start(self, name, args, extra=None):
        if name in self.jobs:
            raise RuntimeError("duplicate test process")
        if name == "service" and os.getpid() != 1:
            raise RuntimeError("A private test PID namespace is required")
        path = self.dir / name
        path.mkdir(exist_ok=True)
        log = open(self.dir / (name + ".log"), "ab")
        self.lab.logs.append(log)
        env = {
            **os.environ,
            "HOME": str(path),
            "XDG_CONFIG_HOME": str(path),
            "XDG_STATE_HOME": str(path),
            "RUST_LOG": "warn",
        }
        if name in ("biz", "web"):
            args = args + ["--console-log-level", "warn"]
        if extra:
            env.update(extra)
        self.jobs[name] = sp.Popen(
            self.cmd(*args),
            cwd=path,
            env=env,
            stdout=log,
            stderr=log,
            stdin=sp.DEVNULL,
            start_new_session=name == "service",
        )

    @staticmethod
    def _stop_service(p):
        """Mirror the test unit's TimeoutStopSec=60 and KillMode=mixed."""
        if os.getpid() != 1 or p.pid <= 1 or p.pid == os.getpgrp():
            raise RuntimeError("Refusing to stop a group outside the isolated lab")
        if p.poll() is None:
            p.terminate()
            with contextlib.suppress(sp.TimeoutExpired):
                p.wait(timeout=60)
        # The private session belongs only to this mock unit. A dead supervisor
        # can leave its cores holding the same RPC ports during an upgrade.
        with contextlib.suppress(ProcessLookupError):
            os.killpg(p.pid, signal.SIGKILL)
        p.wait(timeout=5)

        def reaped():
            while True:
                try:
                    pid, _ = os.waitpid(-p.pid, os.WNOHANG)
                except ChildProcessError:
                    return True
                if pid == 0:
                    return False

        wait(reaped, 5, "orphaned processes in the simulated service")

    def stop(self, name):
        if name not in self.jobs:
            return
        p = self.jobs.pop(name)
        if name == "service":
            self._stop_service(p)
            return
        if p.poll() is None:
            p.send_signal(signal.SIGINT)
            try:
                p.wait(timeout=2)
            except sp.TimeoutExpired:
                p.kill()
                p.wait(timeout=3)

    def has(self, ip):
        return (ip + "/") in self.do("ip", "-o", "-4", "addr").stdout

    def ping(self, ip):
        return self.do("ping", "-n", "-q", "-W", "1", "-c", "1", ip, check=False).returncode == 0

    @contextlib.contextmanager
    def net(self):
        with (
            open("/proc/thread-self/ns/net") as parent,
            open("/proc/" + self.pid + "/ns/net") as ns,
        ):
            _set_lab_netns(ns.fileno())
            try:
                yield
            finally:
                _set_lab_netns(parent.fileno())

    def tcp(self, ip, port):
        try:
            with self.net(), socket.create_connection((ip, port), timeout=1.2):
                return True
        except OSError:
            return False

    def ui(self, method, path, body=None):
        # Exercise the same firewall, client certificate and login as the management page.
        with self.administrator.net():
            con = http.client.HTTPSConnection(self.mgmt, 443, timeout=10, context=self.admin_tls)
            try:
                headers = {
                    "Content-Type": "application/json",
                    "Cookie": getattr(self, "cookie", ""),
                }
                con.request(
                    method,
                    "/api/v1/" + path,
                    body=json.dumps(body) if body is not None else None,
                    headers=headers,
                )
                r = con.getresponse()
                if r.getheader("Set-Cookie"):
                    self.cookie = r.getheader("Set-Cookie").split(";")[0]
                content = r.read()
                if r.status >= 300:
                    raise RuntimeError("HTTP " + str(r.status) + " " + method + " " + path)
                return json.loads(content) if content else None
            finally:
                con.close()

    def et(self, port, *args):
        res = self.do(
            cli, "-p", "127.0.0.1:" + str(port), "-o", "json", *args, check=False, timeout=7
        )
        if res.returncode:
            raise RuntimeError("CLI " + args[0] + " " + str(res.returncode))
        return json.loads(res.stdout)

    def control(self):
        self.start(
            "web",
            [
                web,
                "--db",
                str(Path(self.lab.dbdir.name) / "et.db"),
                "--api-server-addr",
                "127.0.0.1",
                "--web-server-addr",
                "127.0.0.1",
                "--api-server-port",
                "11211",
                "--config-server-port",
                "22020",
                "--config-server-protocol",
                "tcp",
                "--disable-registration",
            ],
        )
        wait(lambda: self.tcp("127.0.0.1", 11211), 35, "local web")

    def login(self, administrator, files):
        self.administrator = administrator
        self.admin_tls = client_context(files, administrator.tag)
        self.cookie = ""
        # Match the v2.7.2 Web form for this isolated, newly created fixture only.
        self.ui(
            "POST",
            "auth/login",
            dict(
                username="admin", password=hashlib.md5(b"admin", usedforsecurity=False).hexdigest()
            ),
        )
        note("PASS authenticated API session over the management overlay")

    def mgmt_up(self, cred=None):
        cmd = [
            core,
            "--rpc-portal",
            "127.0.0.1:15888",
            "--instance-name",
            "mgmt",
            "--hostname",
            self.tag,
            "--network-name",
            "lab-mgmt",
            "--ipv4",
            self.mgmt + "/24",
            "--dev-name",
            "mgmt0",
            "--secure-mode",
            "true",
            "--private-mode",
            "true",
            "--disable-ipv6",
            "true",
            "--disable-upnp",
            "true",
            "--bind-device",
            "false",
            "--disable-p2p",
            "true",
            "--stun-servers",
            "--stun-servers-v6",
            "--tcp-stun-servers",
        ]
        if cred:
            cmd += ["--no-listener", "--peers", "tcp://198.18.0.1:11020"]
            e = {"ET_CREDENTIAL": cred}
        else:
            cmd += [
                "--credential-file",
                str(self.dir / "grants.json"),
                "--listeners",
                "tcp://198.18.0.1:11020",
            ]
            e = {"ET_NETWORK_SECRET": self.lab.mgmtkey}
        self.start("mgmt", cmd, e)
        wait(lambda: self.has(self.mgmt), 8, "management TUN " + self.tag)

    def credentials(self, *args):
        return self.et(15888, "credential", *args)

    def grant(self, tag, group, ttl=VALIDITY):
        return issue(self.credentials, tag, group, ttl)

    def business_up(self):
        store = self.dir / "cache"
        store.mkdir(exist_ok=True)
        self.start(
            "biz",
            [
                core,
                "--rpc-portal",
                "127.0.0.1:15889",
                "--secure-mode",
                "true",
                "--hostname",
                self.tag,
                "--machine-id",
                self.device,
                "--config-dir",
                str(store),
                "--state-dir",
                str(self.dir / "biz"),
                "-w",
                "tcp://10.100.0.1:22020/admin",
            ],
        )


def mint_certificates(files, names):
    files.mkdir(exist_ok=True)

    def sslcmd(*args):
        sp.run(["openssl", *args], cwd=files, check=True, capture_output=True, timeout=12)

    sslcmd(
        "req",
        "-x509",
        "-newkey",
        "ec",
        "-pkeyopt",
        "ec_paramgen_curve:prime256v1",
        "-nodes",
        "-days",
        "2",
        "-subj",
        "/CN=LabCA",
        "-keyout",
        "ca.key",
        "-out",
        "ca.crt",
    )
    for n in ["site", *names]:
        sslcmd(
            "req",
            "-new",
            "-newkey",
            "ec",
            "-pkeyopt",
            "ec_paramgen_curve:prime256v1",
            "-nodes",
            "-subj",
            "/CN=" + n,
            "-keyout",
            n + ".key",
            "-out",
            n + ".csr",
        )
        (files / "ext").write_text(
            "subjectAltName=IP:10.100.0.1\nextendedKeyUsage=serverAuth\n"
            if n == "site"
            else "extendedKeyUsage=clientAuth\n"
        )
        sslcmd(
            "x509",
            "-req",
            "-in",
            n + ".csr",
            "-CA",
            "ca.crt",
            "-CAkey",
            "ca.key",
            "-CAcreateserial",
            "-days",
            "1",
            "-extfile",
            "ext",
            "-out",
            n + ".crt",
        )
    return files


def admin_proxy(s):
    files = mint_certificates(s.dir / "gate", ("admin1", "admin2"))
    s.start("gate", ["python3", "-B", str(lab / "gate.py")])
    wait(lambda: s.tcp(s.mgmt, 443), 5, "TLS front end")
    return files


def client_context(files, cert):
    context = ssl.create_default_context(cafile=str(files / "ca.crt"))
    if cert:
        context.load_cert_chain(files / (cert + ".crt"), files / (cert + ".key"))
    return context


def https_get(n, files, cert=None):
    context = client_context(files, cert)
    with n.net():
        conn = http.client.HTTPSConnection("10.100.0.1", 443, timeout=4, context=context)
        try:
            conn.request("GET", "/")
            response = conn.getresponse()
            return response.status == 200 and b"<html" in response.read().lower()
        except (OSError, http.client.HTTPException):
            return False
        finally:
            conn.close()


def server_policy(s):
    s.do(
        "nft",
        "-f",
        "-",
        data="""table inet etlab {
  chain input {
    type filter hook input priority 0; policy accept;
    iifname "lo" accept
    iifname "mgmt0" ip daddr 10.100.0.1 ip saddr { 10.100.0.2,10.100.0.3 } tcp dport 443 accept
    iifname "mgmt0" ip daddr 10.100.0.1 ip saddr 10.100.0.0/24 tcp dport { 22020,9443 } accept
    iifname "mgmt0" ip daddr 10.100.0.1 icmp type echo-request accept
    tcp dport { 443,11211,22020,9443 } reject
    udp dport { 443,11211,22020,9443 } drop
    iifname "mgmt0" drop
  }
}""",
    )


def client_policy(n):
    n.do(
        "nft",
        "-f",
        "-",
        data="""table inet local_policy {
  chain input {
    type filter hook input priority 0; policy accept;
    iifname "mgmt0" ip saddr 10.100.0.1 ct state established,related accept
    iifname "mgmt0" drop
  }
}""",
    )


def relay(s):
    args = [
        core,
        "--rpc-portal",
        "127.0.0.1:15890",
        "--network-name",
        "lab-biz",
        "--hostname",
        "relay",
        "--no-tun",
        "true",
        "--secure-mode",
        "true",
        "--listeners",
        "tcp://198.18.0.1:11010",
        "--private-mode",
        "true",
        "--disable-ipv6",
        "true",
        "--disable-upnp",
        "true",
        "--bind-device",
        "false",
        "--stun-servers",
        "--stun-servers-v6",
        "--tcp-stun-servers",
    ]
    s.start("relay", args, {"ET_NETWORK_SECRET": s.lab.bizkey})
    wait(lambda: s.tcp("127.0.0.1", 15890), 6)


def enrolled(s, clients):
    online = {
        x["info"].get("hostname")
        for x in s.ui("GET", "machines")["machines"]
        if x["online"] and x.get("info")
    }
    return all(c.tag in online for c in clients)


def create(s):
    net = s.ui(
        "POST",
        "networks",
        dict(
            settings=dict(
                display_name="Lab",
                network_name="lab-biz",
                networking_method="Manual",
                peer_urls=["tcp://198.18.0.1:11010"],
                virtual_cidr="10.200.0.0/24",
                secure_mode=True,
            ),
            network_secret=s.lab.bizkey,
        ),
    )
    return "networks/" + net["network_id"] + "/members"


def members(s, path):
    return {r["device_id"]: r for r in s.ui("GET", path)["members"]}


def approve(s, path, clients):
    s.ui("POST", path, dict(device_ids=[c.device for c in clients]))
    index = members(s, path)
    for c in clients:
        c.biz = index[c.device]["allocated_ipv4"]
        verify(c.biz and c.biz.startswith("10.200.0."), c.tag + " approved, assigned " + str(c.biz))


def availability(cs):
    return all(c.has(c.biz) for c in cs)


def peer_link(c, target):
    rows = c.et(15889, "peer")
    for row in rows:
        if target in (str(row.get("ipv4")).split("/")[0], str(row.get("cidr")).split("/")[0]):
            return row.get("cost")
    return "unknown"


def rotate_management(s, device, other):
    """Issue through a dedicated mTLS connection in the management namespace only."""
    from concurrent.futures import ThreadPoolExecutor

    files = mint_certificates(s.dir / "renewal", ("device", "unrelated"))
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(files / "site.crt", files / "site.key")
    tls.load_verify_locations(files / "ca.crt")
    tls.verify_mode = ssl.CERT_REQUIRED
    pin = hashlib.sha256(ssl.PEM_cert_to_DER_cert((files / "device.crt").read_text())).hexdigest()
    enrolled_record = Record(pin, device.mgmt, "ordinary", device.grant.credential_id)
    authority = Authority(s.credentials, s.dir / "device-record.json", enrolled_record)
    wait(lambda: authority.connected(enrolled_record.active), 15, "verified grant peer")

    def serve(listener):
        raw, addr = listener.accept()
        with raw:
            raw.settimeout(10)
            with tls.wrap_socket(raw, server_side=True) as link:
                identity = hashlib.sha256(link.getpeercert(binary_form=True)).hexdigest()
                with link.makefile("rb") as src:
                    req = json.loads(src.readline(2048))
                    try:
                        reply = authority.request(identity, addr[0], req["action"], req["claimed"])
                    except Refused:
                        reply = {"state": "denied"}
                    except Retry:
                        reply = {"state": "retry"}
                    link.sendall(json.dumps(reply).encode() + b"\n")

    def send(action, claimed, cert="device"):
        with s.net(), socket.socket() as listener, ThreadPoolExecutor(max_workers=1) as pool:
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listener.settimeout(12)
            listener.bind((s.mgmt, 9443))
            listener.listen()
            worker = pool.submit(serve, listener)
            with device.net(), socket.create_connection((s.mgmt, 9443), timeout=10) as sock:
                with client_context(files, cert).wrap_socket(sock, server_hostname=s.mgmt) as link:
                    link.sendall(json.dumps(dict(action=action, claimed=claimed)).encode() + b"\n")
                    with link.makefile("rb") as src:
                        reply = json.loads(src.readline(8192))
            worker.result()
        if reply["state"] == "denied":
            raise Refused("unregistered renewal identity")
        if reply["state"] == "retry":
            raise Retry("not confirmed")
        return reply

    def activate(grant):
        device.stop("mgmt")
        device.mgmt_up(grant.credential_secret)
        wait(
            lambda: authority.connected(grant.credential_id) and device.ping(s.mgmt),
            18,
            "replacement authenticated",
        )

    old = device.grant
    try:
        send("check", old.credential_id, "unrelated")
    except Refused:
        verify(not authority.record.pending, "another device certificate cannot renew this grant")
    else:
        raise AssertionError("unexpected renewal authorization")
    agent = Agent(device.dir / "mgmt-lease.json", send, activate, old)
    for _ in range(5):
        state = agent.tick()
        if state != "retry":
            break
        # Exercise a retry without sleeping for the full backoff interval.
        agent.clock = lambda: agent.state["next"]
    verify(state == "renewed", "management grant rotated through mTLS with Web offline")
    device.grant = agent.current
    device.grant_secret = agent.current.credential_secret
    live = authority.live()
    verify(
        old.credential_id not in live
        and device.grant.credential_id in live
        and 0 <= int(time.time()) + VALIDITY - device.grant.expiry_unix < 120,
        "old grant removed after confirmation and replacement valid for 365 days",
    )
    verify(
        device.ping(other.biz) and device.has(device.biz),
        "business address and connectivity remain after management renewal",
    )
    verify(agent.tick() in ("waiting", "not-due"), "healthy grant not reissued prematurely")


def scenario(L):
    import tomllib

    s = L.node("cloud", 1)
    clients = [L.node("admin1", 2), L.node("admin2", 3), L.node("user", 4)]
    a, b, u = clients
    verify(a.ping(s.addr), "isolated underlay reachability")
    server_policy(s)
    s.control()
    s.mgmt_up()
    certs = admin_proxy(s)
    relay(s)
    for c in clients:
        client_policy(c)
        # An already-near-expiry device exercises the real renewal window without changing clocks.
        c.grant = s.grant(
            c.tag, "admins" if c is not u else "ordinary", WINDOW if c is u else VALIDITY
        )
        lifetime = WINDOW if c is u else VALIDITY
        verify(
            0 <= int(time.time()) + lifetime - c.grant.expiry_unix < 10,
            f"{c.tag} initial TTL verified at issuance ({lifetime // 86400} days)",
        )
        c.grant_secret = c.grant.credential_secret
        c.mgmt_up(c.grant_secret)
    verify(len({c.grant_secret for c in clients}) == 3, "three distinct management credentials")
    wait(lambda: all(c.ping(s.mgmt) for c in clients), 22, "all management tunnels")
    verify(all(c.tcp(s.mgmt, 22020) for c in clients), "devices reach configuration listener")
    verify(
        not any(u.tcp(s.addr, p) for p in (443, 11211, 22020, 9443)),
        "no direct access from simulated public network",
    )
    verify(
        not any(c.tcp(s.mgmt, 11211) for c in clients),
        "raw Web API hidden from every managed device",
    )
    verify(
        https_get(a, certs, a.tag) and https_get(b, certs, b.tag),
        "two management devices open TLS dashboard",
    )
    verify(not https_get(a, certs), "admin address alone, no client certificate, denied")
    verify(not u.tcp(s.mgmt, 443), "ordinary device blocked at firewall")
    verify(not u.ping(a.mgmt) and not b.ping(u.mgmt), "management clients isolated")
    s.login(b, certs)
    for c in clients:
        c.business_up()
    wait(lambda: enrolled(s, clients), 30, "all device registrations")
    path = create(s)
    verify(not members(s, path), "registered devices not automatically approved")
    approve(s, path, [a, b])
    wait(lambda: availability([a, b]), 85, "addresses after approval")
    note("PASS virtual interfaces present after approval")
    verify(
        "10.200.0." not in u.do("ip", "-o", "addr").stdout, "no business address for pending device"
    )
    wait(lambda: a.ping(b.biz) and b.ping(a.biz), 32, "two-way traffic")
    verify(a.ping(b.biz), "approved business access")
    approve(s, path, [u])
    wait(lambda: u.has(u.biz) and u.ping(a.biz), 60, "third device admitted")
    verify(
        all(c.ping(t.biz) for c in clients for t in clients if t is not c),
        "six directions of business traffic",
    )
    peers = [(c, t) for c in clients for t in clients if t is not c]

    def links():
        return [peer_link(c, t.biz) for c, t in peers]

    time.sleep(5)
    note("initial path costs", links())
    sample = tomllib.loads(next((a.dir / "cache").glob("*.toml")).read_text())
    note("initial listeners", sample.get("listeners", []))
    for c in clients:
        uri = path + "/" + c.device + "/config"
        settings = s.ui("GET", uri)
        settings.update(
            listener_urls=["tcp://0.0.0.0:21151", "udp://0.0.0.0:21151"],
            mapped_listeners=[],
            disable_upnp=True,
            disable_ipv6=True,
        )
        s.ui("PUT", uri, {"config": settings})
    wait(lambda: all(c.tcp("127.0.0.1", 21151) for c in clients), 85, "business listeners")
    time.sleep(6)
    note("listener-only costs (no address mapping)", links())
    wait(lambda: links() == ["p2p"] * 6, 35, "direct paths in the virtual Ethernet segment")
    verify(links() == ["p2p"] * 6, "all business pairs report P2P without fixed mappings")
    sample = tomllib.loads(next((a.dir / "cache").glob("*.toml")).read_text())
    verify(
        sample.get("secure_mode", {}).get("enabled") is True,
        "cached business configuration enables secure mode",
    )
    verify(all(c.has(c.biz) for c in clients), "automatic IPs stable after config update")
    s.ui("PATCH", path + "/" + u.device, {"virtual_ipv4": "10.200.0.40"})
    u.biz = "10.200.0.40"
    wait(lambda: u.has(u.biz) and b.ping(u.biz), 80, "IP override")
    verify(u.has(u.biz), "ordinary device uses reserved IP 10.200.0.40")
    verify(
        a.has(a.biz) and b.has(b.biz), "manual IP override leaves both other allocations in place"
    )
    verify(
        all(list((c.dir / "cache").glob("*.toml")) for c in clients),
        "business config persisted on every device",
    )
    wait(lambda: links() == ["p2p"] * 6, 35, "P2P after IP override")
    s.stop("web")
    verify(
        not a.tcp(s.mgmt, 22020) and a.ping(b.biz) and b.ping(u.biz),
        "existing traffic during control outage",
    )
    rotate_management(s, u, b)
    s.stop("relay")
    time.sleep(3)
    verify(
        all(c.ping(t.biz) for c, t in peers),
        "six direct paths working with both Web and relay offline",
    )
    relay(s)
    a.stop("biz")
    a.stop("mgmt")
    # Simulate roaming without changing the device ID or either overlay address.
    a.do("ip", "addr", "del", a.addr + "/24", "dev", "eth0")
    a.addr = "198.18.0.22"
    a.do("ip", "addr", "add", a.addr + "/24", "dev", "eth0")
    a.do("ip", "route", "replace", "default", "via", "198.18.0.254")
    a.mgmt_up(a.grant_secret)
    a.business_up()
    wait(lambda: a.ping(s.mgmt), 25, "management after changing the underlay address")
    wait(
        lambda: a.has(a.biz) and a.ping(b.biz), 35, "cached business instance after offline restart"
    )
    verify(
        u.ping(a.biz),
        "cached device restores its IP after changing access network while Web is offline",
    )
    s.control()
    s.login(b, certs)
    verify(
        https_get(a, certs, a.tag), "second administrator retains dashboard access after roaming"
    )
    wait(lambda: enrolled(s, clients), 40, "reconnect all devices")
    verify(all(x["online"] for x in members(s, path).values()), "three devices reconnected")
    u.stop("mgmt")
    verify(
        u.ping(b.biz), "management tunnel interruption does not immediately stop business traffic"
    )
    t0 = time.monotonic()
    wait(
        lambda: not any(
            m["online"]
            for m in s.ui("GET", "machines")["machines"]
            if m["info"]["hostname"] == u.tag
        ),
        85,
        "server notices disconnected agent",
    )
    note("offline detection seconds", round(time.monotonic() - t0, 1))
    s.ui("DELETE", path + "/" + u.device)
    verify(u.device not in members(s, path), "revocation recorded while client disconnected")
    time.sleep(5)
    note("offline previously authorized device can still exchange traffic:", u.ping(b.biz))
    t1 = time.monotonic()
    u.mgmt_up(u.grant_secret)
    wait(lambda: enrolled(s, clients), 50, "management link reconnected")
    wait(lambda: not u.has(u.biz), 85, "revoked business interface removed upon sync")
    note("revocation sync after reconnect seconds", round(time.monotonic() - t1, 1))
    verify(not b.ping(u.biz) and not u.ping(a.biz), "business connectivity withdrawn")
    verify(
        a.ping(b.biz) and u.tcp(s.mgmt, 22020),
        "unaffected peers online, revoked device can still reach management",
    )
    verify(
        not list((u.dir / "cache").glob("*.toml")), "no cached business network left after removal"
    )
    # Removing a business membership and revoking the bootstrap credential are independent.
    u.stop("biz")
    u.stop("mgmt")
    result = s.et(15888, "credential", "revoke", u.grant.credential_id)
    verify(result.get("success") is True, "management grant revoked independently")
    u.mgmt_up(u.grant_secret)
    time.sleep(5)
    verify(not u.ping(s.mgmt) and not u.tcp(s.mgmt, 22020), "revoked credential cannot reconnect")
    verify(
        a.ping(b.biz) and https_get(b, certs, b.tag), "other grants and business traffic unaffected"
    )
    u.stop("mgmt")
    u.grant_secret = s.grant("user-replacement", "ordinary").credential_secret
    u.mgmt_up(u.grant_secret)
    wait(lambda: u.tcp(s.mgmt, 22020), 25, "reissued management credential")
    u.business_up()
    wait(lambda: enrolled(s, clients), 35, "device reappears with new management credential")
    verify(
        u.device not in members(s, path) and not u.has(u.biz) and not u.tcp(s.mgmt, 443),
        "reissuing management access grants neither business access nor Web administration",
    )
    note("OK")


if __name__ == "__main__":
    pkg = initialize()
    tmp = tempfile.TemporaryDirectory(prefix="et-island-")
    root = Path(tmp.name)
    os.environ.clear()
    os.environ.update(
        HOME=str(root),
        PATH="/usr/sbin:/usr/bin:/sbin:/bin",
        LANG="C.UTF-8",
        TZ="UTC",
        XDG_CONFIG_HOME=str(root),
        XDG_STATE_HOME=str(root),
        RUST_LOG="warn",
    )
    os.chdir(root)
    with zipfile.ZipFile(pkg) as z:
        for name in ("easytier-core", "easytier-cli", "easytier-web-embed"):
            p = root / name
            p.write_bytes(z.read("easytier-linux-x86_64/" + name))
            p.chmod(0o700)
    core, cli, web = [
        str(root / v) for v in ("easytier-core", "easytier-cli", "easytier-web-embed")
    ]

    L = Lab()
    try:
        scenario(L)
    except Exception:
        L.diagnose()
        raise
    finally:
        L.close()
        os.chdir("/")
        tmp.cleanup()
