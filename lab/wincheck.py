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

lab = Path(__file__).resolve().parent
sys.path[:0] = [str(lab), str(lab.parent / "deploy")]
from renewal import (  # noqa: E402
    VALIDITY,
    WINDOW,
    Agent,
    Authority,
    Record,
    Retry,
    issue,
)

if sys.platform != "win32" or len(sys.argv) != 2:
    raise SystemExit("Use Windows Python with the path to the Windows x86_64 release zip.")
p = Path(sys.argv[1]).resolve()
expected = "db80fa6721df18cd2a11df9a9ee5061fc39d6ce2ffca005f213eb2b5d9c8bc95"
if p.name != "easytier-windows-x86_64-v2.7.2.zip":
    expected = os.environ.pop("ET_LAB_VERIFIED_SHA256", expected)
if hashlib.sha256(p.read_bytes()).hexdigest() != expected:
    raise SystemExit("EasyTier Windows archive digest mismatch.")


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
        child = ps.pop(i, None)
        if child is None:
            return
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

        def credentials(*args):
            result = et(0, "credential", *args)
            if result is None:
                raise Retry("CLI not ready")
            return result

        grant = issue(credentials, "windows-test", "ordinary", WINDOW)
        ckey = grant.credential_secret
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
        # Only the certificate transport is simulated on Windows. CLI, reconnects and keys are real.
        pin = secrets.token_hex(32)
        record = Record(pin, None, "ordinary", grant.credential_id)
        authority = Authority(credentials, root / "registry.json", record)
        wait(
            lambda: authority.connected(grant.credential_id),
            "management server verifies live grant",
        )

        def request(action, key):
            return authority.request(pin, None, action, key)

        injected_failure = True

        def reconnect(new):
            nonlocal injected_failure
            stop(1)
            if injected_failure:
                injected_failure = False
                raise Retry("test interrupted switch")
            node(1, dict(ET_CREDENTIAL=new.credential_secret))
            wait(
                lambda: len(et(1, "peer") or []) == 2 and authority.connected(new.credential_id),
                "confirmed management peer",
            )

        agent = Agent(root / "client.json", request, reconnect, grant)
        verify(
            agent.tick() == "retry"
            and agent.current == grant
            and authority.connected(grant.credential_id),
            "old grant usable after failed switch",
        )
        verify(
            agent.tick() == "waiting" and len(authority.live()) == 1,
            "retry backed off and unused replacement revoked",
        )
        retry_at = agent.state["next"]
        agent = Agent(root / "client.json", request, reconnect, clock=lambda: retry_at)
        verify(agent.tick() == "renewed", "automatic retry after reloading the client state")
        verify(
            grant.credential_id not in authority.live()
            and 0 <= int(time.time()) + VALIDITY - agent.current.expiry_unix < 90,
            "365 day grant replaced old ID",
        )
        verify(len(et(3, "peer") or []) == 2, "business network unchanged by management renewal")
        ckey = agent.current.credential_secret
        stop(1)
        result = et(0, "credential", "revoke", agent.current.credential_id)
        verify(
            bool(result) and result.get("success") is True, "individual management grant revoked"
        )
        node(1, dict(ET_CREDENTIAL=ckey))
        wait(lambda: bool(et(1, "peer")), "restarted client RPC ready")
        time.sleep(5)
        verify(len(et(1, "peer") or []) == 1, "revoked grant cannot reconnect")
        stop(1)
        replacement = issue(credentials, "new-lab-device", "ordinary")
        node(1, dict(ET_CREDENTIAL=replacement.credential_secret))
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
