"""Verify two independent Windows node pairs on loopback only. No TUN or service installation."""

import contextlib
import hashlib
import json
import os
import secrets
import socket
import subprocess as sp
import sys
import tempfile
import time
import zipfile
from pathlib import Path

if sys.platform != "win32" or len(sys.argv) != 2:
    raise SystemExit("Use Windows Python with the path to the Windows x86_64 release zip.")
p = Path(sys.argv[1]).resolve()
if (
    hashlib.sha256(p.read_bytes()).hexdigest()
    != "db80fa6721df18cd2a11df9a9ee5061fc39d6ce2ffca005f213eb2b5d9c8bc95"
):
    raise SystemExit("Expected the official EasyTier 2.7.2 Windows x86_64 archive.")


def verify(r, msg):
    if not r:
        raise RuntimeError(msg)
    print("PASS", msg, flush=True)


def wait(f, tag, sec=16):
    when = time.monotonic() + sec
    while True:
        if f():
            verify(True, tag)
            return
        if time.monotonic() > when:
            raise TimeoutError(tag)
        time.sleep(0.5)


def free_ports(n):
    with contextlib.ExitStack() as stack:
        ports = []
        for i in range(n):
            s = stack.enter_context(socket.socket())
            s.bind(("127.0.0.1", 0))
            ports.append(s.getsockname()[1])
        return ports


def test(root):
    with zipfile.ZipFile(p) as archive:
        for name in [
            "easytier-core.exe",
            "easytier-cli.exe",
            "wintun.dll",
            "WinDivert64.sys",
            "Packet.dll",
        ]:
            item = "easytier-windows-x86_64/" + name
            if item in archive.namelist():
                (root / name).write_bytes(archive.read(item))
    cli = str(root / "easytier-cli.exe")
    core = str(root / "easytier-core.exe")
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("ET_")}
    env["USERPROFILE"] = env["APPDATA"] = env["LOCALAPPDATA"] = str(root)
    rp = free_ports(8)
    ps = {}

    def et(i, *args):
        x = sp.run(
            [cli, "-p", f"127.0.0.1:{rp[i]}", "-o", "json", *args],
            cwd=root,
            env=env,
            capture_output=True,
            timeout=5,
            creationflags=sp.CREATE_NO_WINDOW,
        )
        if x.returncode:
            return None
        return json.loads(x.stdout)

    def node(i, auth):
        d = root / f"n{i}"
        d.mkdir(exist_ok=True)
        flags = [
            core,
            "--rpc-portal",
            f"127.0.0.1:{rp[i]}",
            "--state-dir",
            str(d),
            "--hostname",
            f"lab{i}",
            "--no-tun",
            "true",
            "--disable-ipv6",
            "true",
            "--disable-upnp",
            "true",
            "--stun-servers",
            "--stun-servers-v6",
            "--tcp-stun-servers",
            "--bind-device",
            "false",
            "--secure-mode",
            "true",
            "--private-mode",
            "true",
            "--network-name",
            "lab-control" if i < 2 else "lab-business",
            "--disable-p2p",
            "true",
        ]
        if i % 2:
            flags += ["--no-listener", "--peers", f"tcp://127.0.0.1:{rp[4 + i - 1]}"]
        else:
            flags += ["--listeners", f"tcp://127.0.0.1:{rp[4 + i]}"]
        if i == 0:
            flags += ["--credential-file", str(d / "grants.json")]
        ps[i] = sp.Popen(
            flags,
            env={**env, **auth},
            cwd=d,
            stdin=sp.DEVNULL,
            stdout=sp.DEVNULL,
            stderr=sp.DEVNULL,
            creationflags=sp.CREATE_NO_WINDOW,
        )

    def stop(i):
        child = ps.pop(i)
        if child.poll() is None:
            child.kill()
        child.wait(timeout=5)

    def addresses():
        netstat = sp.check_output(
            [os.path.join(os.environ["SystemRoot"], "System32", "netstat.exe"), "-ano"], timeout=10
        )
        services = {str(p.pid) for p in ps.values()}
        lines = [
            s.split()
            for s in netstat.decode(errors="ignore").splitlines()
            if s.split() and s.split()[-1] in services
        ]
        verify(
            bool(lines)
            and all(
                s[1].startswith("127.0.0.1:") and s[2].startswith(("127.0.0.1:", "0.0.0.0:0"))
                for s in lines
            ),
            "test sockets are loopback only",
        )

    try:
        node(0, dict(ET_NETWORK_SECRET=secrets.token_hex(24)))
        wait(lambda: bool(et(0, "peer")), "Windows temporary management core")
        grant = et(
            0,
            "credential",
            "generate",
            "--ttl",
            "3600",
            "--reusable",
            "false",
            "--credential-id",
            "windows-test",
        )
        verify(isinstance(grant, dict) and "credential_secret" in grant, "credential generated")
        ckey = grant["credential_secret"]
        node(1, dict(ET_CREDENTIAL=ckey))
        wait(lambda: len(et(1, "peer") or []) == 2, "one device credential accepted")
        key = secrets.token_hex(24)
        for i in [2, 3]:
            node(i, dict(ET_NETWORK_SECRET=key))
        wait(lambda: len(et(3, "peer") or []) == 2, "separate business network established")
        addresses()
        stop(1)
        verify(
            len(et(3, "peer") or []) == 2, "business peers remain during control instance restart"
        )
        node(1, dict(ET_CREDENTIAL=ckey))
        wait(lambda: len(et(1, "peer") or []) == 2, "same device credential accepted after restart")
        verify(len(et(3, "peer") or []) == 2, "business network remains available")
        stop(1)
        result = et(0, "credential", "revoke", grant["credential_id"])
        verify(
            bool(result) and result.get("success") is True, "individual management grant revoked"
        )
        node(1, dict(ET_CREDENTIAL=ckey))
        wait(lambda: bool(et(1, "peer")), "restarted client RPC ready")
        time.sleep(5)
        verify(len(et(1, "peer") or []) == 1, "revoked grant cannot reconnect")
        stop(1)
        replacement = et(
            0,
            "credential",
            "generate",
            "--ttl",
            "3600",
            "--reusable",
            "false",
            "--credential-id",
            "new-lab-device",
        )
        node(1, dict(ET_CREDENTIAL=replacement["credential_secret"]))
        wait(lambda: len(et(1, "peer") or []) == 2, "replacement credential accepted")
        verify(
            len(et(3, "peer") or []) == 2,
            "separate business pair unaffected by credential rotation",
        )
        addresses()
    finally:
        for i in list(ps):
            stop(i)
        time.sleep(1)


with tempfile.TemporaryDirectory(prefix="et-loop-") as td:
    loc = Path(td).resolve()
    if loc.parent != Path(tempfile.gettempdir()).resolve() or not loc.name.startswith("et-loop-"):
        raise RuntimeError("unexpected scratch path")
    test(loc)
