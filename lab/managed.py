"""Exercise the private control UI against real, disposable Web, relay and client instances."""

import http.client
import json
import secrets
import shutil
import ssl
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / d) for d in ("lab", "deploy")] + [str(ROOT)]
import deployment as d  # noqa: E402
import agent  # noqa: E402
import authority  # noqa: E402
import config  # noqa: E402
from linux import note, verify, wait  # noqa: E402
from renewal import Retry  # noqa: E402


def browser(node):
    folder = node.dir / "data/admin"
    pem = folder / "test-browser.pem"
    subprocess.run(
        [
            "openssl",
            "pkcs12",
            "-nodes",
            "-in",
            folder / "management.p12",
            "-passin",
            "stdin",
            "-out",
            pem,
        ],
        input=(folder / "password.txt").read_bytes(),
        check=True,
        capture_output=True,
        timeout=12,
    )
    ctx = ssl.create_default_context(cafile=str(folder / "ca.crt"))
    ctx.load_cert_chain(pem)
    return ctx


def child_pid(node, name):
    parent = node.jobs["service"].pid
    for pid in Path(f"/proc/{parent}/task/{parent}/children").read_text().split():
        if Path(f"/proc/{pid}/cwd").resolve() == node.dir / "data" / name:
            return int(pid)
    # Server launch and client restart run on asyncio worker threads.
    for file in Path(f"/proc/{parent}/task").glob("*/children"):
        for pid in file.read_text().split():
            if Path(f"/proc/{pid}/cwd").resolve() == node.dir / "data" / name:
                return int(pid)
    raise RuntimeError("missing child " + name)


def run(lab):
    server, admin, office, cfg = d.create(lab)
    d.start(server)
    d.command(server, "issue", "office-pc")
    data = server.dir / "data"
    for node, name in ((admin, "admin-pc"), (office, "office-pc")):
        shutil.copyfile(data / "exports" / name / "client.conf", node.dir / "client.conf")
        d.start(node)

    def enroll(name):
        try:
            with server.net():
                return authority.Web(data).approve(name)
        except config.Problem:
            return None

    a = wait(lambda: enroll("admin-pc"), 45, "first member")
    b = wait(lambda: enroll("office-pc"), 45, "second member")
    control = cfg["MGMT_IP"]
    native = cfg["HTTPS_PORT"]
    desk = config.DESK_PORT
    browser_ctx = browser(admin)
    token = ""

    def request(path, body=None, *, port=desk, method=None, origin=True, auth=True):
        nonlocal token
        with admin.net():
            conn = http.client.HTTPSConnection(control, port, context=browser_ctx, timeout=85)
            headers = {"Content-Type": "application/json", "X-ET-Control": "desk"}
            if auth:
                headers["Cookie"] = token
            if origin:
                headers["Origin"] = f"https://{control}:{port}"
            try:
                conn.request(
                    method or ("GET" if body is None else "POST"),
                    path,
                    body=json.dumps(body) if body is not None else None,
                    headers=headers,
                )
                response = conn.getresponse()
                if response.getheader("Set-Cookie"):
                    token = response.getheader("Set-Cookie").split(";")[0]
                return response.status, response.read()
            finally:
                conn.close()

    def view():
        status, raw = request("/api/control")
        if status != 200:
            raise AssertionError("control overview HTTP " + str(status))
        for key in (
            "network_secret",
            "biz_key",
            "client.key",
            "ENROLLMENT_B64",
            "credential_secret",
        ):
            verify_no_private(key.encode(), raw)
        return json.loads(raw)

    def action(name, *, code=200, **options):
        message = dict(action=name, confirm=name, revision=view()["revision"], **options)
        status, raw = request("/api/control", message)
        if status != code:
            raise AssertionError(
                f"{name} HTTP {status}, expected {code}: "
                + str(json.loads(raw).get("message", ""))[:170]
            )
        return json.loads(raw)

    def active():
        nodes = view()["devices"]
        return len(nodes) == 2 and all(
            r["fresh"] and r["ip"] == r["assigned"] and r["ip"] for r in nodes
        )

    def traffic():
        nodes = view()["devices"]
        ips = {r["name"]: r["assigned"] for r in nodes}
        u, v = ips["admin-pc"], ips["office-pc"]
        return bool(u and v and admin.has(u) and office.has(v) and admin.ping(v) and office.ping(u))

    verify(not office.tcp(server.addr, desk), "no public management listener")
    verify(
        request("/api/control", auth=False)[0] == 401,
        "administrator certificate alone cannot view controls",
    )
    verify(
        request("/network")[0] == 200 and request("/network.js")[0] == 200,
        "managed page assets available",
    )
    verify(request("/", port=native)[0] == 200, "native page served over private TLS")
    site_keys = config.read(data / "secrets.json")
    login = dict(username="admin", password=authority.Web.form(site_keys["admin"]))
    verify(
        request("/api/v1/auth/login", login, port=native)[0] == 200 and token,
        "native login through the private gateway",
    )
    verify(request("/api/control", {}, origin=False)[0] == 403, "missing origin denied")
    verify(
        request("/api/control", dict(action="restart", revision="stale"))[0] == 409,
        "stale operation denied",
    )
    wait(lambda: active() and traffic(), 105, "baseline connections and fresh reports")
    verify(a != b and view()["matches"], "heartbeat carries assigned and observed IPs")
    relay_before = child_pid(server, "biz")
    pids = [child_pid(n, "mgmt") for n in (server, admin, office)]
    original_lease = config.read(office.dir / "data/lease.json")["current"]
    path = "networks/" + config.read(data / "business.json")["network_id"]
    api = "/api/v1/" + path
    with server.net():
        backend = authority.Web(data)
        backend.login()
        initial = backend.api("GET", path)

    def change(*, key=None, cidr=None, code=200, origin=True):
        values = {
            k: initial[k] for k in ("display_name", "networking_method", "peer_urls", "secure_mode")
        }
        values.update(network_name=None, virtual_cidr=cidr or cfg["BUSINESS_CIDR"])
        payload = {"settings": values}
        if key is not None:
            payload["network_secret"] = key
        status, body = request(api, payload, port=native, method="PATCH", origin=origin)
        if status != code:
            raise AssertionError(
                f"settings HTTP {status}, expected {code}: "
                + str(json.loads(body).get("message", ""))[:145]
            )
        return json.loads(body)

    change(key=secrets.token_hex(32), origin=False, code=403)
    new_key = secrets.token_hex(32)
    change(key=new_key)
    verify(
        child_pid(server, "biz") != relay_before
        and config.read(data / "secrets.json")["biz_key"] == new_key,
        "native Web save switches the relay key",
    )

    def cached(node, key):
        return any(key.encode() in f.read_bytes() for f in (node.dir / "data/cache").glob("*.toml"))

    wait(
        lambda: all(cached(n, new_key) for n in (admin, office)) and traffic(),
        100,
        "both received the new key",
    )
    verify(view()["matches"], "online clients and relay carry the same new key")
    action("rollback")
    wait(
        lambda: all(cached(n, initial["network_secret"]) for n in (admin, office)) and traffic(),
        95,
        "restored previous key",
    )
    verify(view()["matches"], "key rollback synchronizes the relay and both devices")
    with server.net():
        fields = {
            k: initial[k]
            for k in (
                "display_name",
                "networking_method",
                "peer_urls",
                "secure_mode",
                "virtual_cidr",
            )
        }
        backend.api("PATCH", path, dict(settings=fields, network_secret=secrets.token_hex(32)))

    def disconnected():
        try:
            for n in (server, office, admin):
                with n.net():
                    if len(agent.tool(n.dir / "bin", config.LOOPBACK["BIZ"], "peer")) != 1:
                        return False
            return True
        except (Retry, OSError, subprocess.TimeoutExpired):
            return False

    wait(disconnected, 90, "out-of-band key mismatch")
    verify(not view()["matches"], "management UI available while business is disconnected")
    target = config.read(office.dir / "data/settings.json")["device"]

    def acknowledged(name):
        item = next(row for row in view()["devices"] if row["id"] == target)
        return item.get("command") == {"action": name, "state": "done"}

    before = child_pid(office, "biz")
    action("resync", device=target)
    wait(lambda: acknowledged("resync"), 45, "resync receipt")
    verify(
        child_pid(office, "biz") == before,
        "configuration stream reconnected without killing the business process",
    )
    admin_before = child_pid(admin, "biz")
    action("restart", device=target)
    wait(lambda: acknowledged("restart"), 55, "restart receipt")
    verify(
        child_pid(office, "biz") != before and child_pid(admin, "biz") == admin_before,
        "restart affects only the requested business process",
    )
    action("restore-key")
    wait(lambda: view()["matches"] and traffic(), 100, "restore-key from management")
    verify(True, "Web-only recovery without SSH while the business network was down")

    wanted = "10.88.20.0/24"
    office.do("ip", "route", "add", wanted, "dev", "lo")
    try:
        rejected = action("subnet", cidr=wanted, code=409)
        verify(
            "office-pc" in rejected["message"] and view()["cidr"] == cfg["BUSINESS_CIDR"],
            "on-device route conflict blocks before the Web mutation",
        )
    finally:
        office.do("ip", "route", "del", wanted, "dev", "lo")
    change(cidr=wanted)

    def synchronized(cidr):
        return (
            all(
                config.read(n.dir / "data/settings.json")["network"]["BUSINESS_CIDR"] == cidr
                for n in (server, admin, office)
            )
            and active()
            and traffic()
        )

    wait(lambda: synchronized(wanted), 105, "subnet propagation")
    verify(
        view()["web_cidr"] == wanted,
        "Web, relay, device records and live traffic agree on the subnet",
    )
    with zipfile.ZipFile(server.dir / "downloads/EasyTier-Join.zip") as archive:
        join = json.loads(archive.read("easytier-control/join.json"))
        verify(join["settings"]["BUSINESS_CIDR"] == wanted, "new join ZIP uses the current subnet")
        verify_no_private(site_keys["biz_key"].encode(), json.dumps(join).encode())
    for name in ("office-pc", "admin-pc"):
        profile = data / "exports" / name / "client.conf"
        verify(
            config.client(profile)[0]["network"]["BUSINESS_CIDR"] == wanted,
            "dedicated profile follows CIDR " + name,
        )
    with zipfile.ZipFile(data / "exports/admin-pc/EasyTier-Admin-admin-pc.zip") as archive:
        verify(
            archive.read("easytier-control/client.conf")
            == (data / "exports/admin-pc/client.conf").read_bytes(),
            "admin ZIP refreshed",
        )
    action("rollback")
    wait(lambda: synchronized(cfg["BUSINESS_CIDR"]), 110, "rollback to initial subnet")
    verify(
        config.read(office.dir / "data/lease.json")["current"] == original_lease,
        "management grant preserved",
    )
    verify(
        [child_pid(n, "mgmt") for n in (server, admin, office)] == pids,
        "all management processes stayed up",
    )
    # An offline device may miss both a subnet and a key change. Check routes
    # before reconnecting its configuration stream, not just after applying it.
    d.command(office, "stop")

    def remote():
        return next(row for row in view()["devices"] if row["id"] == target)

    wait(lambda: not remote()["fresh"] and not remote()["registered"], 75, "offline status")
    action("restart", device=target, code=409)
    action("rotate-key")
    replacement = config.read(data / "secrets.json")["biz_key"]
    verify(replacement != site_keys["biz_key"], "portal generated a fresh key on the server")
    second = "10.88.21.0/24"
    action("subnet", cidr=second)
    verify(
        config.read(office.dir / "data/settings.json")["network"]["BUSINESS_CIDR"] != second,
        "offline member retains its last local record",
    )
    office.do("ip", "route", "add", second, "dev", "lo")
    try:
        with d.service_host(office):
            d.platform_ops.required("start", d.platform_ops.SERVICE)
        wait(lambda: remote()["fresh"] and remote().get("blocked"), 60, "offline conflict reported")
        verify(
            not office.has(remote()["assigned"]) and not cached(office, replacement),
            "conflicting offline device keeps management but declines the new config",
        )
    finally:
        office.do("ip", "route", "del", second, "dev", "lo")
    wait(lambda: synchronized(second) and cached(office, replacement), 120, "offline resync")
    verify(
        not remote()["blocked"], "offline member resumes without reinstall after conflict clears"
    )
    for n in (office, admin, server):
        d.command(n, "uninstall", "--yes")
    note("MANAGED OK")


def verify_no_private(secret, body):
    if secret in body:
        raise AssertionError("unexpected private data in response")


if __name__ == "__main__":
    d.scenario = run
    d.main()
