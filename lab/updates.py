"""End-to-end publication on a disposable, offline management network."""

# ruff: noqa: E402
import contextlib
import http.client
import io
import json
import shutil
import sys
import tempfile
import zipfile
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / d) for d in ("lab", "deploy", "tools")] + [str(ROOT)]
import authority
import config
import deployment as d
import managed
import package
import release
import site_updates as site
import update_hub
import upgrade
from linux import note, verify, wait


def candidate(folder):
    """Same tested program, different test tag. No live publication or workflow is involved."""
    folder.mkdir()
    with tempfile.TemporaryDirectory(dir=folder) as work:
        with zipfile.ZipFile(folder.parent / "app/update-base.zip") as z:
            z.extractall(work)
        root = Path(work) / upgrade.CONTROL
        config.write(root / "VERSION", "v1.2.1\n")
        with patch.object(package, "ROOT", root):
            digest = package.server_zip(folder).split()[0]
    return folder / upgrade.ASSET, digest


def run(lab):
    server, admin, member, cfg = d.create(lab)
    conf = server.dir / "server.conf"
    config.write(conf, conf.read_text().replace("OFFLINE=false", "OFFLINE=true"))
    d.start(server)
    d.command(server, "issue", "office-pc")
    data = server.dir / "data"
    for n, name in [(admin, "admin-pc"), (member, "office-pc")]:
        shutil.copyfile(data / "exports" / name / "client.conf", n.dir / "client.conf")
        d.start(n)
    ctx = managed.browser(admin)
    cookie = ""
    portal = cfg["MGMT_IP"]

    def call(
        path="/api/updates",
        body=None,
        *,
        auth=True,
        origin=True,
        expected=200,
        port=config.DESK_PORT,
    ):
        nonlocal cookie
        with admin.net():
            conn = http.client.HTTPSConnection(portal, port, context=ctx, timeout=70)
            try:
                headers = {"Content-Type": "application/json", "X-ET-Control": "desk"}
                if origin:
                    headers["Origin"] = f"https://{portal}:{port}"
                if auth:
                    headers["Cookie"] = cookie
                conn.request(
                    "POST" if body is not None else "GET",
                    path,
                    body=json.dumps(body) if body is not None else None,
                    headers=headers,
                )
                resp = conn.getresponse()
                raw = resp.read()
                if resp.getheader("Set-Cookie"):
                    cookie = resp.getheader("Set-Cookie").split(";")[0]
                if resp.status != expected:
                    raise AssertionError(f"unexpected portal response for {path}: {resp.status}")
                return raw
            finally:
                conn.close()

    def view():
        raw = call()
        for term in (
            b"client.key",
            b"credential_secret",
            b"network_secret",
            b"PRIVATE KEY",
            b"certificate",
        ):
            if term in raw:
                raise AssertionError("site data in update view")
        return json.loads(raw)

    def publish(action, target=None, **kw):
        return call(
            body={
                "action": action,
                "confirm": update_hub.CONFIRM[action],
                "id": target,
                "revision": view()["revision"],
            },
            **kw,
        )

    def check(n):
        stream = io.StringIO()
        with contextlib.redirect_stdout(stream):
            d.command(n, "check-update")
        return stream.getvalue()

    def install(n):
        # Use exactly the same handoff paths and approvals, redirect only systemd to this lab.
        def handoff(root, parent):
            verify(
                root == parent / upgrade.CONTROL and (root / upgrade.ENTRY).is_file(),
                "client package staged before stopping networks",
            )
            with (
                patch.object(d.setup, "REPO", root),
                patch.object(d.setup, "HERE", root / "deploy"),
            ):
                d.command(n, "apply-release")
            return d.sp.CompletedProcess([], 0)

        before = config.read(n.dir / "data/settings.json")
        old_grant = config.read(n.dir / "data/lease.json")["current"]
        previous = n.jobs["service"].pid
        with (
            n.net(),
            patch.object(upgrade, "run_installer", handoff),
            patch.object(
                release, "request", side_effect=AssertionError("unexpected GitHub request")
            ),
        ):
            repo = site.Repository(n.dir, "linux")
            with patch.object(repo, "fetch", wraps=repo.fetch) as fetch:
                upgrade.run(n.dir, "linux", source=repo, prompt=lambda _: "UPDATE")
                downloads = {c.args[0]: c.args[2].size for c in fetch.call_args_list if c.args}
        verify(
            n.jobs["service"].pid != previous
            and config.read(n.dir / "version.json")["control"] == "v1.2.1",
            "client service restarted with v1.2.1",
        )
        verify(
            before == config.read(n.dir / "data/settings.json")
            and old_grant == config.read(n.dir / "data/lease.json")["current"],
            "client identity, certificate settings and management grant retained",
        )
        verify("无需重启" in check(n), "already current, no second restart")
        note("TRANSFER BYTES", downloads)
        return downloads

    verify(not member.tcp(server.addr, cfg["RENEW_PORT"]), "no public update listener")
    call(auth=False, expected=401)
    login = {
        "username": "admin",
        "password": authority.Web.form(config.read(data / "secrets.json")["admin"]),
    }
    call("/api/v1/auth/login", login, port=cfg["HTTPS_PORT"])
    verify(bool(cookie) and b"updates.js" in call("/updates"), "administrator UI and login")
    call(body={"action": "publish"}, origin=False, expected=403)
    call(body={"action": "trial", "revision": "obsolete", "confirm": "TRIAL"}, expected=409)
    hub = update_hub.Hub(server.dir)
    verify(view()["offline"] and not view()["current"], "offline server starts without publishing")
    verify("尚未" in check(admin) and "尚未" in check(member), "no updates before publication")
    original = view()["choices"][0]
    publish("publish", original["id"])
    verify("无需重启" in check(member), "original release for all")
    path, digest = candidate(server.dir / "new-package")
    imported = hub.import_zip(path, digest)
    uid = imported["id"]
    verify(
        "无需重启" in check(admin) and "无需重启" in check(member),
        "new cache invisible before approval",
    )
    publish("trial", uid)
    verify(
        "v1.2.1" in check(admin) and "无需重启" in check(member),
        "trial visible only on admin device",
    )
    denied = False
    with member.net(), tempfile.TemporaryDirectory(dir=member.dir) as folder:
        repo = site.Repository(member.dir, "linux")
        repo.offer = hub.offered(True)
        ctl = upgrade.Control(**repo.offer["manifest"]["bundle"]["clients"]["linux"])
        try:
            repo.fetch("control", Path(folder) / "trial.zip", ctl)
        except config.Problem:
            denied = True
    verify(denied, "member cannot download trial by its serial")
    running = member.jobs["service"].pid
    with (
        admin.net(),
        patch.object(upgrade, "run_installer", side_effect=AssertionError("unconfirmed operation")),
    ):
        upgrade.run(
            admin.dir, "linux", source=site.Repository(admin.dir, "linux"), prompt=lambda _: ""
        )
    verify(
        config.read(admin.dir / "version.json")["control"] == "v1.2.0",
        "declined upgrade preserved client",
    )

    def stop_trial(_):
        publish("end-trial")
        return "UPDATE"

    with (
        admin.net(),
        patch.object(upgrade, "run_installer", side_effect=AssertionError("revoked offer")),
    ):
        try:
            upgrade.run(
                admin.dir, "linux", source=site.Repository(admin.dir, "linux"), prompt=stop_trial
            )
        except config.Problem:
            pass
        else:
            raise AssertionError("stale release was available")
    verify("无需重启" in check(admin), "revoked offer cannot be used")
    publish("trial", uid)
    traffic = install(admin)
    verify(
        traffic == {"control": imported["clientSizes"]["linux"]}
        and member.jobs["service"].pid == running,
        "only small Linux application fetched, member stayed online",
    )
    wait(
        lambda: any(
            r["admin"] and r["fresh"] and r["control"] == "v1.2.1" for r in view()["devices"]
        ),
        50,
        "admin version report",
    )
    publish("publish", uid)
    verify(
        "v1.2.1" in check(member) and "v1.2.1" in check(server),
        "published release offered to member and server",
    )
    pkg = release.baseline("linux")
    cache = member.dir / "downloads" / pkg.digest / pkg.name
    config.write(cache, b"corrupted lab cache")
    traffic = install(member)
    verify(
        traffic == {"control": imported["clientSizes"]["linux"], "core": pkg_size()}
        and upgrade.digest(cache) == pkg.digest,
        "corrupt cache repaired over management with the correct core only",
    )
    wait(
        lambda: len([r for r in view()["devices"] if r["fresh"] and r["control"] == "v1.2.1"]) == 2,
        60,
        "member version report",
    )
    verify(view()["previous"]["id"] == original["id"], "last approved release retained")
    publish("withdraw")
    verify(
        "尚未" in check(member) and config.read(member.dir / "version.json")["control"] == "v1.2.1",
        "withdrawal stops distribution without uninstalling",
    )
    with patch("builtins.input", return_value="ROLLBACK"):
        d.command(member, "rollback")
    verify(
        config.read(member.dir / "version.json")["control"] == "v1.2.0",
        "operator can roll back locally",
    )
    for n in (member, admin, server):
        d.command(n, "uninstall", "--yes")
    note("UPDATES OK")


def pkg_size():
    pkg = release.baseline("linux")
    return (ROOT / "vendor/easytier" / pkg.tag / pkg.name).stat().st_size


if __name__ == "__main__":
    d.scenario = run
    d.main()
