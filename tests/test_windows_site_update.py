"""Windows loopback coverage: disposable TLS, the real signed package, no SCM or system CA changes."""

# ruff: noqa: E402
import base64
import contextlib
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / f) for f in ("deploy", "lab", "tools", "")]
import agent
import authority
import config
import package
import release
import setup
import site_updates as site
import update_hub
import upgrade

OPENSSL = Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "Git/usr/bin/openssl.exe"


@unittest.skipUnless(os.name == "nt" and OPENSSL.is_file(), "Windows x64 with Git OpenSSL")
class WindowsMirror(unittest.TestCase):
    def test_local_update(self):
        with (
            tempfile.TemporaryDirectory(prefix="et-site-win-") as work,
            contextlib.ExitStack() as stack,
        ):
            top = Path(work).resolve()
            app = top / "mock-server/app"
            home = top / "client"
            app.mkdir(parents=True)
            home.mkdir()
            self.assertNotEqual(setup.HOME, home)
            for k in ("system", "register", "unregister"):
                stack.enter_context(
                    patch.object(
                        setup.host, k, side_effect=AssertionError("real service operation")
                    )
                )
            stack.enter_context(patch.object(setup, "HOME", home))
            stack.enter_context(patch.object(setup.host, "HOME", home))
            stack.enter_context(patch.object(setup, "finish_install"))
            stack.enter_context(patch.object(setup, "sync_commands"))
            start = stack.enter_context(patch.object(setup, "start_service"))
            stack.enter_context(
                patch.object(release, "request", side_effect=AssertionError("no GitHub request"))
            )
            stack.enter_context(patch.object(setup.host, "running", return_value=True))
            stack.enter_context(patch.object(setup.host, "owned_service", return_value=True))
            stop = stack.enter_context(patch.object(setup.host, "stop"))
            sysrun = subprocess.run

            def local_run(args, **kw):
                if args[0] in ("openssl", "/usr/bin/openssl"):
                    args = [str(OPENSSL), *args[1:]]
                return sysrun(args, **kw)

            stack.enter_context(patch.object(subprocess, "run", side_effect=local_run))
            data = app.parent / "data"
            pki = data / "pki"
            gateway = "127.0.0.1"
            authority.init_server(data, {"MGMT_IP": gateway})
            authority.make_pki(pki, "client", "client")
            for filename in ["client.key", "client.crt", "ca.crt"]:
                config.write(home / "data/pki" / filename, (pki / filename).read_bytes())
            tls = agent.ctx_server(data)
            update_hub.install_seed(app, package)
            hub = update_hub.Hub(app.parent)
            bundle = hub._local()
            offer = hub._sign(bundle, "all")
            cli = site.asset(upgrade.Control(**bundle["clients"]["windows"]))
            self.assertLess(cli["size"], 512 * 1024)
            bad = offer | {"signature": base64.b64encode(b"invalid").decode()}
            with self.assertRaisesRegex(config.Problem, "签名"):
                site.verify_offer(home, bad, False)

            # Listen only on the loopback interface. The client must prove its bound identity.
            sock = stack.enter_context(socket.socket())
            sock.bind((gateway, 0))
            sock.listen(5)
            sock.settimeout(1)
            port = sock.getsockname()[1]
            settings = {
                "role": "client",
                "admin": False,
                "device": "test-pc",
                "ip": "127.0.0.2",
                "network": {"MGMT_IP": gateway, "MGMT_CIDR": "127.0.0.0/8", "RENEW_PORT": port},
            }
            config.save(home / "data/settings.json", settings)
            config.save(
                home / "data/lease.json", dict(phase="active", current={"credential_id": "fixture"})
            )
            config.save(
                home / "version.json",
                dict(
                    role="client",
                    control="v1.0.0",
                    version=release.BASE,
                    digest=release.DIGEST["windows"],
                ),
            )
            config.write(home / "app/agent.py", "temporary old version")
            config.write(home / "bin/version", release.BASE)
            # Bootstrap maintenance commands only. No service or network changes.
            kit = top / "kit.zip"
            package.update_link(kit)
            with zipfile.ZipFile(kit) as z:
                z.extractall(top)
            bridge = top / "EasyTier-Update-Setup/app"
            with patch.object(setup, "REPO", bridge):
                setup.manage(Mock(action="register-cli"))
            start.assert_not_called()
            stop.assert_not_called()
            self.assertEqual(upgrade.version(home / "app/maintenance"), upgrade.version(ROOT))

            failures = []
            requests = []
            done = threading.Event()

            def serve():
                with zipfile.ZipFile(app / "update-base.zip") as z:
                    while not done.is_set():
                        try:
                            raw, addr = sock.accept()
                        except TimeoutError:
                            continue
                        try:
                            with raw, tls.wrap_socket(raw, server_side=True) as link:
                                link.settimeout(10)
                                self.assertEqual(addr[0], "127.0.0.2")
                                self.assertTrue(link.getpeercert())
                                with link.makefile("rb") as incoming:
                                    message = json.loads(incoming.readline(16384))
                                    self.assertEqual(message["action"], "site-update")
                                    self.assertEqual(message["claimed"], "fixture")
                                    self.assertEqual(message["system"], "windows")
                                    part = message["part"]
                                    requests.append(part)
                                    if part == "index":
                                        link.sendall(
                                            site.canonical(dict(state="offer", offer=offer)) + b"\n"
                                        )
                                        continue
                                    self.assertEqual(message["serial"], offer["manifest"]["serial"])
                                    self.assertIn(part, ("control", "core"))
                                    base = release.baseline("windows")
                                    name = (
                                        "updates/windows.zip"
                                        if part == "control"
                                        else f"vendor/easytier/{base.tag}/{base.name}"
                                    )
                                    payload = z.read(upgrade.CONTROL + name)
                                    link.sendall(
                                        site.canonical(dict(state="stream", size=len(payload)))
                                        + b"\n"
                                    )
                                    link.sendall(payload)
                        except BaseException as e:
                            failures.append(type(e).__name__)
                            return

            def apply(root, folder):
                self.assertEqual(root, folder / upgrade.CONTROL)
                self.assertTrue((root / "deploy/verify_update.ps1").is_file())
                self.assertFalse((root / "deploy/update_hub.py").exists())
                with (
                    patch.object(setup, "REPO", root),
                    patch.object(setup, "HERE", root / "deploy"),
                ):
                    setup.apply_release(settings)
                return subprocess.CompletedProcess([], 0)

            worker = threading.Thread(target=serve, daemon=True)
            worker.start()
            try:
                with (
                    contextlib.redirect_stdout(io.StringIO()),
                    patch.object(upgrade, "run_installer", apply),
                ):
                    upgrade.run(
                        home,
                        "windows",
                        source=site.Repository(home, "windows"),
                        prompt=lambda _: "UPDATE",
                    )
                    self.assertEqual(requests, ["index", "control", "core", "index"])
                    self.assertEqual(
                        config.read(home / "version.json")["control"], upgrade.version(ROOT)
                    )
                    self.assertEqual(config.read(home / "data/settings.json"), settings)
                    self.assertEqual(
                        config.read(home / "data/lease.json")["current"]["credential_id"], "fixture"
                    )
                    start.assert_called_once()
                    stop.assert_called_once()
                    repo = site.Repository(home, "windows")
                    requests.clear()
                    repo.offer = repo.fetch()
                    _, cores = site.verify_offer(home, repo.offer, False)
                    with tempfile.TemporaryDirectory(dir=home, prefix="release-") as stage:
                        root = repo.stage(upgrade.Control(**cli), cores["windows"], Path(stage))
                        self.assertTrue((root / "deploy/setup.py").is_file())
                    self.assertEqual(requests, ["index", "control", "index"])
            finally:
                done.set()
                worker.join(5)
            self.assertFalse(worker.is_alive())
            self.assertFalse(failures, failures)
