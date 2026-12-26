"""Install both generated client packages, exclusively in the isolated Linux lab."""

# ruff: noqa: E402
import hashlib
import http.client
import io
import json
import secrets
import ssl
import stat
import subprocess as sp
import sys
import threading
import time
import zipfile
from concurrent.futures import Future
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

project = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(project / "lab"), str(project / "deploy"), str(project)]
import authority
import config
import deployment as d
import etctl
import join
import local_admin
from linux import note, verify, wait


def digest(path):
    result = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            result.update(chunk)
    return result.hexdigest()


def unpack_client(bundle, node, profile):
    """Check both distribution paths before allowing their installers to run."""
    stage = node.dir / "unpacked"
    with zipfile.ZipFile(bundle) as archive:
        names = archive.namelist()
        prefix = "easytier-control/"
        verify(
            len(names) == len(set(names))
            and all(
                name.startswith(prefix) and ".." not in name.split("/") and "\\" not in name
                for name in names
            ),
            f"{profile} package paths are unique and contained",
        )
        private = (".conf", ".pem", ".crt", ".key", ".p12", ".pfx", ".json", "admin-login.txt")
        verify(
            [name for name in names if name.lower().endswith(private)] == [prefix + profile],
            f"only {profile} is present, no other credentials or server state",
        )
        archive.extractall(stage)
    base = stage / "easytier-control"
    verify(
        all((base / name).is_file() for name in ("install.cmd", "install.ps1", "install.sh")),
        f"{profile} includes Windows and Linux entry points",
    )
    check = sp.run(["bash", "install.sh", "client", "--check"], cwd=base, capture_output=True)
    verify(check.returncode == 0, f"{profile} installer preflight without --config")
    return base


def install_bundle(node, base, *args):
    # Use the binaries, service modules and enrollment file from this ZIP. Keep
    # the simulation's service manager, so no process can alter the host's service.
    resources = base / "payload"
    with (
        patch.object(d.setup, "REPO", resources),
        patch.object(d.setup, "HERE", resources / "deploy"),
        patch.object(d.setup.release, "ROOT", resources),
    ):
        d.command(node, "client", "--offline", *args)


def run(L):
    server, admin, user, _ = d.create(L)
    # Exercise the minimal one-field deployment, with no manually issued credentials.
    template = server.dir / "server.conf"
    config.write(template, f"PUBLIC_HOST={server.addr}\n")
    network = config.server(template)
    d.start(server)
    data = server.dir / "data"
    export = data / "exports" / "admin-pc"
    admin_zip = export / "EasyTier-Admin-admin-pc.zip"
    verify(
        admin_zip.is_file()
        and stat.S_IMODE(admin_zip.stat().st_mode) == 0o600
        and (server.dir / "downloads" / "EasyTier-Join.zip").is_file(),
        "deployment published a private administrator ZIP and a separate member ZIP",
    )
    verify(
        admin_zip.with_suffix(".zip.sha256").read_text(encoding="ascii")
        == f"{digest(admin_zip)}  {admin_zip.name}\n",
        "administrator ZIP matches its published checksum",
    )
    admin_base = unpack_client(admin_zip, admin, "client.conf")
    profile = admin_base / "client.conf"
    enrollment, _ = config.client(profile)
    verify(
        enrollment["admin"]
        and enrollment["name"] == "admin-pc"
        and profile.read_bytes() == (export / "client.conf").read_bytes(),
        "administrator package contains the intended signed device identity",
    )
    install_bundle(admin, admin_base)
    verify(
        config.read(admin.dir / "data" / "settings.json")["device"] == enrollment["device"]
        and not (admin.dir / "pending.json").exists(),
        "administrator installed directly from its package without applying for membership",
    )
    folder = admin.dir / "data" / "admin"
    pem = folder / "demo.pem"
    sp.run(
        [
            "openssl",
            "pkcs12",
            "-nodes",
            "-in",
            str(folder / "management.p12"),
            "-passin",
            "stdin",
            "-out",
            str(pem),
        ],
        input=(folder / "password.txt").read_bytes(),
        check=True,
        capture_output=True,
    )
    ctx = ssl.create_default_context(cafile=str(folder / "ca.crt"))
    ctx.load_cert_chain(pem)
    address = network["MGMT_IP"]
    desk = config.DESK_PORT
    cookie = ""

    def request(path, body=None, port=desk, auth=True, origin=True):
        nonlocal cookie
        with admin.net():
            con = http.client.HTTPSConnection(address, port, context=ctx, timeout=22)
            try:
                headers = {"Content-Type": "application/json", "X-ET-Control": "desk"}
                if auth:
                    headers["Cookie"] = cookie
                if origin:
                    headers["Origin"] = f"https://{address}:{port}"
                con.request(
                    "POST" if body is not None else "GET",
                    path,
                    body=json.dumps(body) if body is not None else None,
                    headers=headers,
                )
                res = con.getresponse()
                raw = res.read()
                if res.getheader("Set-Cookie"):
                    cookie = res.getheader("Set-Cookie").split(";")[0]
                return res.status, raw
            finally:
                con.close()

    def get():
        status, raw = request("/api/requests")
        if status != 200:
            raise AssertionError(f"admin list status {status}")
        return json.loads(raw)

    def decision(row, action):
        return request("/api/decision", dict(id=row["id"], code=row["code"], action=action))[0]

    def local(action, **params):
        with server.net():
            return local_admin.request(server.dir, action, **params)

    def devices():
        with d.service_host(server):
            return {r["name"]: r for r in etctl.Console().devices()["devices"]}

    def cli(*args):
        out = io.StringIO()
        with d.service_host(server), redirect_stdout(out):
            etctl.main(list(args))
        return out.getvalue()

    entry = server.dir / "app" / "etctl.py"
    verify(
        sp.run([str(entry), "--help"], capture_output=True, timeout=10).returncode == 0,
        "installed terminal launcher has all dependencies",
    )

    verify(
        not user.tcp(server.addr, desk) and not user.tcp(server.addr, config.JOIN_PORT),
        "no public approval or registration socket",
    )
    verify(request("/api/requests", auth=False)[0] == 401, "mTLS without Web login denied")
    verify(request("/download", auth=False)[0] == 401, "common ZIP requires Web login")
    cookie = "invalid=not-a-session"
    verify(request("/api/requests")[0] == 401, "invalid session cookie denied")
    cookie = ""
    creds = config.read(data / "secrets.json")
    other = request(
        "/api/v1/auth/login",
        dict(username="user", password=authority.Web.form(creds["user"])),
        network["HTTPS_PORT"],
    )
    verify(other[0] == 200 and cookie, "valid login for unrelated user")
    verify(request("/api/requests")[0] == 401, "other network account denied")
    cookie = ""
    login = request(
        "/api/v1/auth/login",
        dict(username="admin", password=authority.Web.form(creds["admin"])),
        network["HTTPS_PORT"],
    )
    verify(login[0] == 200 and cookie, "official console login")
    verify(
        b"EasyTier" in request("/")[1] and b"/api/" in request("/desk.js")[1],
        "approval page and script served",
    )
    verify(request("/api/decision", {}, origin=False)[0] == 403, "missing origin rejected")
    verify(
        request("/api/rotate", {"confirm": "no"})[0] == 400,
        "rotation requires explicit confirmation",
    )
    site_info = get()
    status, raw = request("/download")
    verify(
        status == 200 and hashlib.sha256(raw).hexdigest() == site_info["sha256"],
        "download authenticated ZIP and checksum",
    )
    exported = local("export")
    verify(
        digest(Path(exported["path"])) == exported["sha256"] == site_info["sha256"],
        "local export matches the authenticated download",
    )
    base = unpack_client(io.BytesIO(raw), user, "join.json")
    del raw
    site = join.site(base / "join.json")
    verify(
        site["grant"] != creds["mgmt_key"] and creds["biz_key"] not in json.dumps(site),
        "no management or business master secret",
    )
    with server.net():
        svc = authority.Web(data)
        wait(lambda: machine_count(svc) == 1, 30, "admin registration")
    initial = devices()["admin-pc"]
    verify(
        initial["admin"] and initial["registered"] and initial["member"] is False,
        "inventory distinguishes an administrator from a business member",
    )
    with server.net():
        admin.biz = svc.approve("admin-pc")
    extra = L.node("reject", 4)
    x = join.application(site, extra.dir, "same-name")["request"]
    result = Future()

    def install():
        try:
            install_bundle(user, base, "--label", "same-name")
            result.set_result("done")
        except BaseException as e:
            result.set_exception(e)

    thread = threading.Thread(target=install, daemon=True)
    with extra.net(), join.temporary_link(site, server.dir / "bin", extra.dir, "10.240.61.240"):

        def req2():
            try:
                return join.exchange(site, x, "apply").get("state") == "pending"
            except OSError:
                return False

        wait(req2, 35, "pending registration")
        verify(
            not extra.tcp(address, desk) and not extra.tcp(address, network["HTTPS_PORT"]),
            "pending device denied admin ports",
        )
        verify(
            not extra.tcp(address, network["CONFIG_PORT"])
            and not extra.tcp(address, network["RENEW_PORT"]),
            "pending device denied control ports",
        )
        verify(
            not extra.ping("10.240.61.2") and not extra.ping(address),
            "no pending peer reachability",
        )
        wrong = dict(x, token="f" * 64)
        verify(
            join.exchange(site, wrong, "poll")["state"] == "invalid",
            "polling another request denied",
        )
        verify(
            join.exchange(site, dict(x, admin=True), "apply")["state"] == "invalid",
            "self-assigned admin denied",
        )
        thread.start()

        def both():
            if result.done():
                result.result()
            rows = get()["rows"]
            return rows if len(rows) == 2 else None

        rows = wait(both, 55, "two simultaneous applications")
        verify(local("snapshot")["rows"] == rows, "local queue matches the approval page")
        verify(
            json.loads(cli("queue", "--all", "--json"))["rows"] == rows,
            "SSH queue and web approval page agree",
        )
        verify(
            len({r["name"] for r in rows}) == 2
            and len({r["code"] for r in rows}) == 2
            and all(r["label"] == "same-name" for r in rows),
            "duplicate names get independent identities",
        )
        rejected = next(r for r in rows if r["id"] == x["id"])
        accepted = next(r for r in rows if r["id"] != x["id"])
        verify(
            decision(dict(accepted, code="unknown"), "approve") == 409,
            "wrong confirmation code denied",
        )
        verify(
            decision(rejected, "reject") == 200
            and join.exchange(site, x, "poll")["state"] == "rejected",
            "rejected device obtains no credential",
        )
        # Rotate this test site's native password, including the case where the browser
        # has logged back in but the unattended service has not been updated yet.
        replacement = secrets.token_urlsafe(24)
        with server.net():
            svc.api("PUT", "auth/password", {"new_password": svc.form(replacement)})
        cookie = ""
        verify(
            request(
                "/api/v1/auth/login",
                dict(username="admin", password=svc.form(replacement)),
                network["HTTPS_PORT"],
            )[0]
            == 200,
            "admin login after password change",
        )
        bad_status, detail = request(
            "/api/decision", dict(id=accepted["id"], code=accepted["code"], action="approve")
        )
        verify(
            bad_status == 409
            and b"sync-admin" in detail
            and not (data / "devices" / accepted["name"]).exists(),
            "no automatic issuance with stale controller password",
        )
        try:
            local("approve", id=accepted["id"], code=accepted["code"])
        except config.Problem as exc:
            verify("sync-admin" in str(exc), "local approval detects stale controller password")
        else:
            raise AssertionError("local approval accepted stale controller password")
        with server.net():
            try:
                authority.Web(data).sync_admin("incorrect-test-password")
            except config.Problem:
                pass
            else:
                raise AssertionError("invalid controller password accepted")
            verify(
                config.read(data / "secrets.json") == creds,
                "rejected password preserves server data",
            )
            svc = authority.Web(data)
            svc.sync_admin(replacement)
            verify(
                (data / "admin-login.txt").read_text().splitlines()[-1] == replacement,
                "admin password synchronized",
            )
        cli("accept", accepted["name"], "--code", accepted["code"])
        verify(decision(accepted, "approve") == 409, "web cannot repeat a local approval")

        # Two fresh requests on the same temporary connection need no extra nodes.
        def pending():
            req = dict(x, id=secrets.token_hex(16), token=secrets.token_hex(32))
            reply = join.exchange(site, req, "apply")
            assert reply["state"] == "pending"
            return dict(id=req["id"], code=reply["code"])

        refused = pending()
        local("reject", **refused)
        verify(decision(refused, "approve") == 409, "web cannot undo a local rejection")
        unclaimed = pending()
        verify(
            decision(unclaimed, "approve") == 200 and decision(unclaimed, "approve") == 409,
            "web approval once, no duplicate issue",
        )
    result.result(timeout=100)
    thread.join(timeout=5)
    actual = config.read(user.dir / "data" / "settings.json")
    verify(
        not actual["admin"] and not (user.dir / "data" / "admin").exists(),
        "new identity has no administrator capability",
    )
    verify(
        not (user.dir / "pending.json").exists()
        and not (data / "exports" / actual["name"] / "client.conf").exists(),
        "no client.conf handoff and local claim cleaned",
    )
    verify(
        not user.tcp(address, desk) and not user.tcp(address, network["HTTPS_PORT"]),
        "approved ordinary device cannot open either admin interface",
    )

    def active():
        job = next(r for r in get()["rows"] if r["id"] == accepted["id"])
        return job["state"] == "active"

    wait(active, 45, "automatic business authorization")
    with server.net():
        nid = config.read(data / "business.json")["network_id"]
        members = svc.api("GET", "networks/" + nid + "/members")["members"]
        verify(len(members) == 2, "business contains admin and the approved machine only")
        user.biz = next(m["allocated_ipv4"] for m in members if m["device_id"] == actual["device"])
    wait(lambda: admin.ping(user.biz) and user.ping(admin.biz), 100, "end-to-end business traffic")
    verify(user.has(user.biz), "one approval to direct business connectivity")

    def online():
        rows = devices()
        return (
            set(rows) == {"admin-pc", actual["name"]}
            and rows["admin-pc"]["business_ip"] == admin.biz
            and rows[actual["name"]]["business_ip"] == user.biz
            and all(
                r["online"] and r["registered"] and r["member"] and r["business_online"]
                for r in rows.values()
            )
        )

    wait(online, 30, "inventory reports management and business connectivity for both members")
    verify(local("snapshot")["rows"] == get()["rows"], "approval progress matches both ways")
    first_grant = config.read(data / "bootstrap.json")["grant_id"]
    verify(request("/api/rotate", {"confirm": "rotate"})[0] == 200, "rotate shared credential")
    with server.net():
        grants = d.agent.credentials(server.dir / "bin", "list")["credentials"]
        verify(
            first_grant not in {x["credential_id"] for x in grants},
            "old shared grant revoked in core",
        )
    changed = get()
    states = {r["id"]: r["state"] for r in changed["rows"]}
    verify(
        states[refused["id"]] == "rejected" and states[unclaimed["id"]] == "expired",
        "rotation expires unclaimed approvals and preserves local rejections",
    )
    verify(
        changed["sha256"] != site_info["sha256"] and user.ping(admin.biz),
        "existing signed device survives shared package change",
    )
    local("rotate", confirm="rotate")
    verify(
        changed["sha256"] != get()["sha256"] == local("export")["sha256"],
        "local rotation publishes the same replacement on the approval page",
    )
    verify(not (data / "devices" / rejected["name"]).exists(), "no rejected device material")
    d.command(server, "withdraw", actual["name"])
    with server.net():
        wait(
            lambda: len(svc.api("GET", "networks/" + nid + "/members")["members"]) == 1,
            30,
            "business removal",
        )
    wait(lambda: not user.has(user.biz), 60, "withdrawn client loses business interface")
    withdrawn = devices()[actual["name"]]
    verify(
        withdrawn["online"] and withdrawn["member"] is False and not withdrawn["business_ip"],
        "inventory shows revoked business access while management stays connected",
    )
    time.sleep(7)
    with server.net():
        verify(
            len(svc.api("GET", "networks/" + nid + "/members")["members"]) == 1,
            "previous approval never re-adds withdrawn member",
        )
    note("ONBOARDING OK")


def machine_count(web):
    web.login()
    return len(web.api("GET", "machines")["machines"])


if __name__ == "__main__":
    d.scenario = run
    d.main()
