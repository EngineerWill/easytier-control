"""Run the shipped server/client supervisor in isolated network namespaces."""
# ruff: noqa: E402

import contextlib
import http.client
import io
import json
import os
import secrets
import shutil
import ssl
import subprocess as sp
import sys
import tempfile
import zipfile
from functools import partial
from pathlib import Path
from unittest.mock import patch

project = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(project / "lab"), str(project / "deploy"), str(project)]
import agent
import authority
import config
import firewall
import linux as lab
import linux_commands
import platform_ops
import renewal
import setup
from linux import Lab, note, verify, wait


def create(labenv):
    s = labenv.node("cloud", 1)
    a = labenv.node("admin", 2)
    b = labenv.node("office", 3)
    for n in (s, a, b):
        config.write(n.dir / ".owner", config.VERSION)
    cfg = (
        (project / "server.conf.example")
        .read_text()
        .replace("PUBLIC_HOST=\n", "PUBLIC_HOST=" + s.addr + "\n")
    )
    config.write(s.dir / "server.conf", cfg)
    v = config.server(s.dir / "server.conf")
    return s, a, b, v


@contextlib.contextmanager
def service_host(n):
    """Use the real installer with an isolated service manager and command directory."""
    unit = n.dir / "easytier-control.service"
    commands = n.dir / "local-bin"
    commands.mkdir(mode=0o700, exist_ok=True)

    def system(command, *args):
        if command == "start":
            check = sp.run(
                ["systemd-analyze", "verify", str(unit)], capture_output=True, timeout=25
            )
            if check.returncode:
                raise RuntimeError("systemd-analyze rejected unit")
            firewall.apply(n.dir)
            n.start(
                "service",
                ["python3", "-I", "-B", "-u", str(n.dir / "app" / "agent.py"), str(n.dir)],
            )
        elif command == "stop":
            n.stop("service")
        elif command == "show":
            proc = n.jobs.get("service")
            if "--property=LoadState" in args:
                return sp.CompletedProcess([], 0, "loaded" if unit.exists() else "not-found")
            return sp.CompletedProcess([], 0, str(proc.pid if proc and proc.poll() is None else 0))
        elif command not in ("daemon-reload", "enable", "disable"):
            raise AssertionError("unexpected system operation")
        return sp.CompletedProcess([], 0, "")

    with (
        patch.object(setup, "HOME", n.dir),
        patch.object(setup, "COMMAND_DIR", commands),
        # Exclude executables installed on the host from the simulated node's PATH.
        patch.object(linux_commands, "sync", partial(linux_commands.sync, search=())),
        patch.object(platform_ops, "HOME", n.dir),
        patch.object(platform_ops, "UNIT", unit),
        patch.object(platform_ops, "system", system),
        patch.object(setup, "requirements"),
        n.net(),
    ):
        yield


def command(n, *args):
    with service_host(n), patch.object(sys, "argv", ["setup.py", *args]):
        setup.main()


def start(n):
    role = "server" if n.tag == "cloud" else "client"
    command(n, role, "--config", str(n.dir / (role + ".conf")), "--offline")
    note("PASS agent ready " + n.tag)


def verify_commands(n, management_ip, business_ip=None):
    """Execute the installed commands, not the test harness's separate CLI."""
    directory = n.dir / "local-bin"
    names = {"easytier-cli", "easytier-core", "et-biz", "et-mgmt", "etctl"}
    verify({p.name for p in directory.iterdir()} == names, "registered commands " + n.tag)
    version = config.read(n.dir / "version.json")["version"].removeprefix("v")

    def peers(alias):
        rows = json.loads(lab.run(directory / alias, "-o", "json", "peer", timeout=12).stdout)
        if not isinstance(rows, list) or not rows:
            raise AssertionError("missing local peer for " + alias)
        return {str(row.get(k)).split("/")[0] for row in rows for k in ("ipv4", "cidr")}

    with n.net():
        for binary in ("easytier-cli", "easytier-core"):
            result = lab.run(directory / binary, "--version")
            verify(version in result.stdout, n.tag + " native " + binary)
        help_text = lab.run(directory / "etctl", "--help").stdout
        verify(("queue" in help_text) == (n.tag == "cloud"), "etctl permissions " + n.tag)
        mgmt = peers("et-mgmt")
        biz = peers("et-biz")
        for which, expected in (("mgmt", management_ip), ("biz", business_ip)):
            if expected:
                rows = json.loads(
                    lab.run(directory / "etctl", which, "-o", "json", "peer", timeout=12).stdout
                )
                verify(
                    any(
                        str(r.get("ipv4") or r.get("cidr")).split("/")[0] == expected for r in rows
                    ),
                    f"{n.tag} etctl {which} reaches the requested RPC",
                )
                if which == "biz":
                    summary = setup.business_peers(rows)
                    verify(
                        summary and summary[0] == expected and len(summary[1]) == 1,
                        f"{n.tag} status shows one remote business address",
                    )
        verify(management_ip in mgmt and management_ip not in biz, n.tag + " management RPC")
        if business_ip:
            verify(business_ip in biz and business_ip not in mgmt, n.tag + " business RPC")


def verify_key_repair(server, left, right, left_ip, right_ip):
    """Change only a disposable site's Web key, then use the shipped server commands."""
    data = server.dir / "data"
    path = "networks/" + config.read(data / "business.json")["network_id"]
    web = authority.Web(data)
    pids = [n.jobs["service"].pid for n in (server, left, right)]
    with server.net():
        web.login()
        original = web.api("GET", path)
        fields = ("display_name", "networking_method", "peer_urls", "virtual_cidr", "secure_mode")
        foreign = secrets.token_hex(32)
        web.api(
            "PATCH",
            path,
            {
                "settings": {key: original[key] for key in fields},
                "network_secret": foreign,
            },
        )

    def alone(node):
        try:
            with node.net():
                peers = agent.tool(node.dir / "bin", config.LOOPBACK["BIZ"], "peer")
            return len(peers) == 1 and peers[0]["cost"] == "Local"
        except (OSError, renewal.Retry, sp.TimeoutExpired):
            return False

    wait(lambda: all(alone(n) for n in (server, left, right)), 105, "Web key mismatch")
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        try:
            command(server, "doctor", "--json")
        except SystemExit as exc:
            if exc.code != 1:
                raise
        else:
            raise AssertionError("doctor must report the mismatch")
    report = json.loads(output.getvalue())
    verify(
        report["can_repair"] and report["checks"]["business_key"] is False,
        "server detects the only mismatched setting",
    )
    with (
        contextlib.redirect_stdout(output),
        patch.object(sys.stdin, "isatty", return_value=True),
        patch("builtins.input", return_value="REPAIR") as answer,
    ):
        command(server, "repair-biz-key")
        command(server, "repair-biz-key")
        command(server, "doctor")
        answer.assert_called_once()
    verify(
        all(secret not in output.getvalue() for secret in (foreign, original["network_secret"])),
        "doctor and repair never print keys",
    )
    (backup,) = (server.dir / "backups").glob("web-before-*.json")
    verify(
        backup.stat().st_mode & 0o777 == 0o600 and config.read(backup)["network_secret"] == foreign,
        "exactly one private backup, repeat repair has no effect",
    )
    with server.net():
        verify(web.api("GET", path) == original, "all network settings restored")
    wait(
        lambda: left.has(left_ip)
        and right.has(right_ip)
        and left.ping(right_ip)
        and right.ping(left_ip),
        95,
        "two-way traffic after restoring the key",
    )
    verify(
        pids == [n.jobs["service"].pid for n in (server, left, right)],
        "original business addresses and traffic restored without service restarts",
    )


def scenario(L):
    s, a, b, c = create(L)
    import socket

    # Exercise a non-default subnet through both installers and subsequent upgrades.
    template = s.dir / "server.conf"
    requested = "10.88.20.0/24"
    original = template.read_text()
    config.write(template, original.replace(c["BUSINESS_CIDR"], requested))
    c = config.server(template)
    with s.net():
        sentinel = socket.socket()
        sentinel.bind(("0.0.0.0", 11010))
        sentinel.listen()
    command(s, "deploy", "--config", str(template), "--offline")
    server_pid = s.jobs["service"].pid
    changed = s.dir / "different.conf"
    config.write(changed, original)
    try:
        command(s, "deploy", "--config", str(changed), "--offline")
    except config.Problem as exc:
        verify(
            "BUSINESS_CIDR" in str(exc) and server_pid == s.jobs["service"].pid,
            "changing an existing site's subnet via the template is rejected before restart",
        )
    else:
        raise AssertionError("unexpected subnet change")
    (s.dir / "local-bin" / "etctl").unlink()
    command(s, "register-cli")
    verify(s.jobs["service"].pid == server_pid, "repair server commands without restarting")
    verify_commands(s, c["MGMT_IP"])
    data = s.dir / "data"
    admin_archive = data / "exports/admin-pc/EasyTier-Admin-admin-pc.zip"
    member_archive = s.dir / "downloads/EasyTier-Join.zip"
    before = (
        s.jobs["service"].pid,
        admin_archive.stat().st_ino,
        config.read(data / "bootstrap.json"),
    )
    member_archive.unlink()
    command(s, "deploy", "--config", str(template), "--offline")
    verify(
        before
        == (
            s.jobs["service"].pid,
            admin_archive.stat().st_ino,
            config.read(data / "bootstrap.json"),
        )
        and member_archive.is_file(),
        "repeat deployment repairs member ZIP without restarting or changing credentials",
    )
    command(s, "issue", "spare-admin", "--admin")
    extra = data / "exports/spare-admin/EasyTier-Admin-spare-admin.zip"
    verify(extra.is_file(), "new administrator receives a separate ZIP")
    command(s, "revoke", "spare-admin")
    verify(not extra.exists() and admin_archive.is_file(), "revocation removes only its own ZIP")
    # A real near-expiry grant triggers the normal client renewal path without changing clocks.
    with patch.object(
        authority, "issue", lambda cli, name, group: renewal.issue(cli, name, group, renewal.WINDOW)
    ):
        command(s, "issue", "office-pc")
    for n, name in ((a, "admin-pc"), (b, "office-pc")):
        shutil.copyfile(data / "exports" / name / "client.conf", n.dir / "client.conf")
        obj, _ = config.client(data / "exports" / name / "client.conf")
        n.mgmt = obj["ip"]
        start(n)
    old_id = obj["grant"]["credential_id"]

    def renewed():
        lease = config.read(b.dir / "data" / "lease.json")
        return lease["phase"] == "active" and lease["current"]["credential_id"] != old_id

    wait(renewed, 50, "deployed agent renewal")
    verify(renewed(), "actual TLS renewal confirmed")
    verify(not b.tcp(c["MGMT_IP"], 12111), "web raw blocked on management address")
    verify(
        not any(b.tcp(s.addr, c[k]) for k in ("HTTPS_PORT", "RENEW_PORT", "CONFIG_PORT"))
        and not b.tcp(s.addr, 22121),
        "public API/config/renewal blocked",
    )
    verify(not b.tcp(s.addr, 12111), "web raw not exposed")
    verify(not b.ping(a.mgmt), "management endpoint isolation")
    folder = a.dir / "data" / "admin"
    pem = folder / "test-user.pem"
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

    def webpage(node, context):
        with node.net():
            h = http.client.HTTPSConnection(
                c["MGMT_IP"], c["HTTPS_PORT"], timeout=6, context=context
            )
            try:
                h.request("GET", "/")
                page = h.getresponse()
                return page.status == 200 and b"<html" in page.read().lower()
            except (OSError, http.client.HTTPException):
                return False
            finally:
                h.close()

    verify(webpage(a, ctx), "exported browser certificate works")
    verify(not webpage(b, agent.ctx_client(b.dir / "data")), "ordinary credential denied Web")
    verify(not webpage(b, ctx), "admin credential on wrong admin address rejected")

    def webop():
        try:
            account = authority.Web(data)
            account.login()
            ids = account.api("GET", "machines")["machines"]
            if len(ids) != 2:
                return False
            return account
        except Exception:
            return False

    with s.net():
        admin = wait(webop, 30, "machine registration")
        result = admin.approve("admin-pc")
        other = admin.approve("office-pc")
        note("approved", result, other)
        verify(
            all(ip and ip.startswith("10.88.20.") for ip in (result, other)),
            "business addresses use the server's configured subnet",
        )
    wait(lambda: a.has(result) and b.has(other) and a.ping(other), 100, "peer reachability")
    verify(b.ping(result), "real deployment dual network")
    verify_commands(a, a.mgmt, result)
    verify_commands(b, b.mgmt, other)
    prior = a.jobs["service"].pid
    (a.dir / "local-bin" / "etctl").unlink()
    command(a, "register-cli")
    verify(
        (a.dir / "local-bin" / "etctl").is_file()
        and a.jobs["service"].pid == prior
        and a.ping(other),
        "register-cli restores client menu with business link and PID intact",
    )
    start(a)
    verify(prior == a.jobs["service"].pid, "idempotent client install")
    # Missing commands must be republished on update, not just on first installation.
    (a.dir / "local-bin" / "et-mgmt").unlink()
    command(a, "update", "--offline")
    wait(lambda: a.ping(other), 50, "after client replacement")
    verify(a.has(result), "address and network retained through update")
    verify_commands(a, a.mgmt, result)
    (s.dir / "local-bin" / "etctl").unlink()
    (s.dir / "app/source.sha256").unlink()
    command(s, "deploy", "--config", str(template), "--offline")
    verify(
        (s.dir / "app/source.sha256").is_file() and admin_archive.is_file(),
        "legacy layout upgraded and packages republished",
    )
    wait(lambda: a.ping(other) and webpage(a, ctx), 60, "after server replacement")
    verify_commands(s, c["MGMT_IP"])
    with s.net():
        check = wait(webop, 45, "registration after server upgrade")
        existing = check.api("GET", "networks")["networks"]
        verify(
            len(existing) == 1 and existing[0]["member_count"] == 2,
            "controller DB survived upgrade",
        )
    verify_key_repair(s, a, b, result, other)
    verify(a.tcp(s.addr, 11010), "old port survives")
    sentinel.close()
    replacement = b.dir / "local-bin" / "et-biz"
    config.write(replacement, "other application")
    for node in (a, b, s):
        command(node, "uninstall", "--yes")
        remaining = set((node.dir / "local-bin").iterdir())
        verify(remaining == ({replacement} if node is b else set()), "command cleanup " + node.tag)
        with node.net():
            verify(not firewall.current(), "clean firewall " + node.tag)
    (member_backup,) = (s.dir / "backups").glob("uninstalled-*/downloads/EasyTier-Join.zip")
    verify(
        not member_archive.exists()
        and not member_archive.with_suffix(".zip.sha256").exists()
        and member_backup.with_suffix(".zip.sha256").read_text().split()[0]
        == setup.upgrade.digest(member_backup),
        "uninstall retired the site-specific common package into the protected backup",
    )
    verify(replacement.read_text() == "other application", "replaced command survives uninstall")
    note("OK")


def main():
    global archive
    pkg = lab.initialize()
    archive = pkg
    os.environ.clear()
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="deploy-test-") as t:
        lab.root = Path(t)
        os.environ.update(
            HOME=t,
            PATH="/usr/sbin:/usr/bin:/sbin:/bin",
            LANG="C.UTF-8",
            TZ="UTC",
            XDG_CONFIG_HOME=t,
            XDG_STATE_HOME=t,
        )
        with zipfile.ZipFile(pkg) as z:
            for binary in ("easytier-web-embed", "easytier-core", "easytier-cli"):
                p = lab.root / binary
                p.write_bytes(z.read("easytier-linux-x86_64/" + binary))
                p.chmod(0o700)
        lab.cli = str(lab.root / "easytier-cli")
        L = Lab()
        try:
            scenario(L)
        except Exception:
            L.diagnose()
            for n in L.nodes:
                logfile = n.dir / "service.log"
                if logfile.exists():
                    print(
                        "\n".join(
                            line[:170]
                            for line in logfile.read_text(errors="ignore").splitlines()[-12:]
                            if not any(
                                x in line.lower()
                                for x in ["secret", "password", "credential", "tls", "key", "token"]
                            )
                        )
                    )
            raise
        finally:
            L.close()


if __name__ == "__main__":
    main()
