"""Persistent dual-network process supervisor and private TLS endpoints."""
# ruff: noqa: E402

import asyncio
import base64
import contextlib
import hashlib
import json
import os
import re
import signal
import socket
import ssl
import subprocess as sp
import sys
import threading
import time
from pathlib import Path

APP = Path(__file__).resolve().parent
sys.path.insert(0, str(APP))
sys.path.insert(1, str(APP.parent / "lab"))
from config import DESK_PORT, JOIN_PORT, LOOPBACK, Problem, read, save
from management import Device, INTERVAL
from renewal import Agent, Authority, Grant, Refused, Retry

if os.name != "nt":
    from authority import Web, enroll, grant_lock, recover_enrollment


def log(message):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), message, flush=True)


def tool(bin_path, port, *cmd):
    cli = bin_path / ("easytier-cli.exe" if os.name == "nt" else "easytier-cli")
    p = sp.run(
        [str(cli), "-p", f"127.0.0.1:{port}", "-o", "json", *cmd],
        cwd=bin_path,
        capture_output=True,
        timeout=9,
        creationflags=getattr(sp, "CREATE_NO_WINDOW", 0),
    )
    if p.returncode:
        raise Retry("local API unavailable")
    try:
        return json.loads(p.stdout)
    except ValueError:
        raise Retry("unexpected local API response") from None


def credentials(bin_path, *cmd):
    return tool(bin_path, LOOPBACK["MGMT"], "credential", *cmd)


def _renewal_reply(action, raw):
    """Treat interrupted replies as transport failures, not a change of device identity."""
    if not raw.endswith(b"\n"):
        raise Retry("incomplete renewal response")
    try:
        reply = json.loads(raw)
        state = reply["state"]
        if state == "denied":
            raise Refused("credential rejected")
        if (action, state) in (
            ("check", "unchanged"),
            ("confirm", "confirmed"),
            ("abort", "cancelled"),
        ):
            return reply
        if action == "check" and state == "offered":
            grant = Grant(**reply["grant"])
            if (
                type(grant.expiry_unix) is int
                and re.fullmatch("rotate-[0-9a-f]{32}", grant.credential_id)
                and len(base64.b64decode(grant.credential_secret, validate=True)) == 32
            ):
                return reply
    except (ValueError, KeyError, TypeError, RecursionError):
        pass
    raise Retry("unexpected renewal response")


def ready(port, host="127.0.0.1"):
    try:
        with socket.create_connection((host, port), timeout=1):
            return True
    except OSError:
        return False


def wait(check, stop, timeout=35):
    until = time.monotonic() + timeout
    while not stop.is_set():
        try:
            if check():
                return
        except (OSError, Retry, sp.TimeoutExpired):
            pass
        if time.monotonic() >= until:
            raise TimeoutError("startup timeout")
        stop.wait(0.5)
    raise InterruptedError()


def ctx_client(data):
    ctx = ssl.create_default_context(cafile=str(data / "pki" / "ca.crt"))
    ctx.load_cert_chain(data / "pki" / "client.crt", data / "pki" / "client.key")
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    return ctx


def ctx_server(data):
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(data / "pki" / "gateway.crt", data / "pki" / "gateway.key")
    ctx.load_verify_locations(data / "pki" / "ca.crt")
    ctx.verify_mode = ssl.CERT_REQUIRED
    return ctx


async def pipe(reader, writer):
    while chunk := await reader.read(65536):
        writer.write(chunk)
        await writer.drain()


async def bridge(reader, writer, host, port, tls=None, links=None):
    # HTTP and encrypted configuration streams are both forwarded byte-for-byte.
    other, sink = await asyncio.wait_for(asyncio.open_connection(host, port, ssl=tls), 12)
    if links is not None:
        links.add(sink)
    tasks = [asyncio.create_task(pipe(reader, sink)), asyncio.create_task(pipe(other, writer))]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        if links is not None:
            links.discard(sink)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        sink.close()
        writer.close()


class Runtime:
    def __init__(self, home, stop):
        self.home = Path(home)
        self.data = self.home / "data"
        self.stop = stop
        self.state = read(self.data / "settings.json")
        self.server = self.state["role"] == "server"
        self.cfg = self.state["network"]
        self.ip = self.cfg["MGMT_IP"]
        self.bin = self.home / "bin"
        self.jobs = {}
        self.retry = {}
        self.business_lock = threading.Lock()
        self.loop = None
        self.config_links = set()
        self.last_error = ""
        self.cap = asyncio.Semaphore(192)
        self.join_cap = asyncio.Semaphore(18)
        self.ready_file = self.home / "ready.json"
        if self.server:
            import desk
            from admission import Applications
            from controller import Controller
            from update_hub import Hub

            self.desk = desk
            self.apps = Applications(self.home, self.data, self.cfg, self.cli)
            self.keys = read(self.data / "secrets.json")
            self.tls = ctx_server(self.data)
            self.mutex = threading.Lock()
            self.control = Controller(self, tool)
            self.apps.control = self.control
            self.apps.updates = Hub(self.home)
        else:
            self.tls = ctx_client(self.data)
            self.agent = Agent(self.data / "lease.json", self.exchange, self.change_lease)
            self.control = Device(self, tool)

    def live(self, name):
        return name in self.jobs and self.jobs[name].poll() is None

    def spawn(self, name, opts, extra=None, web=False):
        if self.live(name):
            return
        suffix = ".exe" if os.name == "nt" else ""
        path = self.data / name
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("ET_", "RUST_LOG"))}
        env.update(extra or {})
        exe = self.bin / (("easytier-web-embed" if web else "easytier-core") + suffix)
        self.jobs[name] = sp.Popen(
            [str(exe), "--console-log-level", "warn", *opts],
            cwd=path,
            env=env,
            stdin=sp.DEVNULL,
            stdout=sp.DEVNULL,
            stderr=sp.DEVNULL,
            creationflags=getattr(sp, "CREATE_NO_WINDOW", 0),
        )
        self.retry[name] = time.monotonic() + 5

    def kill(self, name):
        p = self.jobs.pop(name, None)
        if p is not None and p.poll() is None:
            if os.name == "nt":
                p.terminate()
            else:
                p.send_signal(signal.SIGINT)
            try:
                p.wait(timeout=5)
            except sp.TimeoutExpired:
                p.kill()
                p.wait(timeout=5)

    def mgmt(self, grant=None):
        c = self.cfg
        addr = self.ip if self.server else self.state["ip"]
        cmd = [
            "--rpc-portal",
            "127.0.0.1:" + str(LOOPBACK["MGMT"]),
            "--state-dir",
            str(self.data / "mgmt"),
            "--instance-name",
            "et-control",
            "--network-name",
            self.keys["mgmt_name"] if self.server else c["mgmt_name"],
            "--hostname",
            "control-server" if self.server else self.state["name"],
            "--ipv4",
            f"{addr}/{c['PREFIX']}",
            "--dev-name",
            "etctl0",
            "--secure-mode",
            "true",
            "--private-mode",
            "true",
            "--disable-p2p",
            "true",
            "--disable-relay-data",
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
        if self.server:
            from admission import management_acl

            acl = self.data / "access.toml"
            management_acl(acl, c)
            cmd += [
                "-c",
                str(acl),
                "--credential-file",
                str(self.data / "grants.json"),
                "--listeners",
                f"tcp://0.0.0.0:{c['MGMT_PORT']}",
            ]
            env = {
                "ET_NETWORK_SECRET": self.keys["mgmt_key"],
                "ET_LOCAL_PRIVATE_KEY": self.keys["mgmt_id"],
            }
        else:
            cmd += ["--no-listener", "--peers", f"tcp://{c['PUBLIC_HOST']}:{c['MGMT_PORT']}"]
            env = {"ET_CREDENTIAL": (grant or self.agent.current).credential_secret}
        self.spawn("mgmt", cmd, env)

    def biz(self):
        c = self.cfg
        cmd = [
            "--rpc-portal",
            "127.0.0.1:" + str(LOOPBACK["BIZ"]),
            "--secure-mode",
            "true",
            "--state-dir",
            str(self.data / "biz"),
        ]
        if self.server:
            cmd += [
                "--network-name",
                self.keys["biz_name"],
                "--no-tun",
                "true",
                "--private-mode",
                "true",
                "--disable-upnp",
                "true",
                "--listeners",
                f"tcp://0.0.0.0:{c['BUSINESS_PORT']}",
                f"udp://0.0.0.0:{c['BUSINESS_PORT']}",
            ]
            self.spawn(
                "biz",
                cmd,
                {
                    "ET_NETWORK_SECRET": self.keys["biz_key"],
                    "ET_LOCAL_PRIVATE_KEY": self.keys["biz_id"],
                },
            )
        else:
            folder = self.data / "cache"
            folder.mkdir(mode=0o700, exist_ok=True)
            cmd += [
                "--config-dir",
                str(folder),
                "--machine-id",
                self.state["device"],
                "--hostname",
                self.state["name"],
                "-w",
                f"tcp://127.0.0.1:{LOOPBACK['TUNNEL']}/admin",
            ]
            self.spawn("biz", cmd)

    def reconnect_config(self):
        """Close only the local configuration stream so the official core reconnects."""

        def close():
            for stream in list(self.config_links):
                stream.close()

        if self.loop and not self.stop.is_set():
            self.loop.call_soon_threadsafe(close)
        else:
            raise Retry("stopping")

    def restart_business(self, key=None):
        # Never restart the management instance or Web when applying a business change.
        with self.business_lock:
            if self.stop.is_set():
                raise Retry("stopping")
            if self.server and key is not None:
                self.keys["biz_key"] = key
            self.kill("biz")
            self.biz()

            def check():
                if not self.live("biz"):
                    raise Problem("业务实例提前退出。")
                if self.server and not ready(self.cfg["BUSINESS_PORT"]):
                    return False
                return tool(self.bin, LOOPBACK["BIZ"], "peer")

            wait(check, self.stop, 25)

    def web(self):
        self.spawn(
            "web",
            [
                "--db",
                str(self.data / "control.db"),
                "--api-server-addr",
                "127.0.0.1",
                "--web-server-addr",
                "127.0.0.1",
                "--api-server-port",
                str(LOOPBACK["WEB"]),
                "--api-host",
                f"https://{self.ip}:{self.cfg['HTTPS_PORT']}",
                "--config-server-port",
                str(LOOPBACK["RAW"]),
                "--config-server-protocol",
                "tcp",
                "--disable-registration",
            ],
            web=True,
        )

    def cli(self, *args):
        return credentials(self.bin, *args)

    def wait_server(self, *, established=False):
        """Supervise the initial startup before provisioning any accounts or grants."""
        jobs = (
            ("mgmt", "管理网", self.mgmt),
            ("biz", "业务中继", self.biz),
            ("web", "Web 控制台", self.web),
        )
        listeners = (
            ("Web 控制台", LOOPBACK["WEB"]),
            ("配置下发", LOOPBACK["RAW"]),
            ("管理网入口", self.cfg["MGMT_PORT"]),
        )
        rpc = [("管理网", LOOPBACK["MGMT"])]
        if established:
            # After provisioning, expose the private recovery UI even if the
            # relay is not ready. The installer still requires full health.
            jobs = tuple(job for job in jobs if job[0] != "biz")
        else:
            listeners += (("业务中继", self.cfg["BUSINESS_PORT"]),)
            rpc.append(("业务网", LOOPBACK["BIZ"]))
        retried = set()
        waiting = "服务进程"

        def started():
            nonlocal waiting
            for name, label, launch in jobs:
                code = self.jobs[name].poll()
                if code is None:
                    continue
                if name in retried:
                    raise Problem(f"{label}进程重试后仍退出，退出码 {code}。请检查端口和系统日志。")
                waiting = label
                if time.monotonic() >= self.retry.get(name, 0):
                    log(f"{label}进程提前退出，退出码 {code}，正在重试。")
                    retried.add(name)
                    launch()
                return False
            for label, port in listeners:
                waiting = f"{label} TCP {port}"
                if not ready(port):
                    return False
            for label, port in rpc:
                waiting = f"{label}本机 RPC {port}"
                if not tool(self.bin, port, "peer"):
                    return False
            return True

        try:
            wait(started, self.stop, timeout=55)
        except TimeoutError:
            raise Problem(f"{waiting} 启动超时。请检查进程状态、端口和主机资源。") from None

    def prepare_server(self):
        c = self.cfg
        established = (self.data / "initialized").is_file() and (
            self.data / "business.json"
        ).is_file()
        self.mgmt()
        try:
            self.biz()
        except OSError:
            if not established:
                raise
            self.retry["biz"] = time.monotonic() + 5
            log("业务中继暂时无法启动，保留管理服务并重试。")
        self.web()
        self.wait_server(established=established)
        if not (self.data / "business.json").exists():
            try:
                Web(self.data).bootstrap(c)
            except TimeoutError:
                # Do not replay password changes or a network creation with an unknown outcome.
                raise Problem(
                    "本机 Web API 初始化账号或业务网超时，请检查控制台及数据库。"
                ) from None
        if not (self.data / "initialized").exists():
            with grant_lock(self.data):
                recover_enrollment(self.data, self.cli)
                for k in ("ADMIN_DEVICES", "DEVICES"):
                    for name in c[k]:
                        if not (self.data / "devices" / name / "identity.json").is_file():
                            enroll(self.data, self.cli, name, k == "ADMIN_DEVICES")
                save(self.data / "initialized", {"ok": True})
        self.control.recover()
        if self.control.pending.exists():
            log("变更记录待恢复，请在业务管理页核对。新申请及下载暂缓。")
            return
        try:
            self.apps.init_package()
        except (Problem, Retry, OSError, sp.TimeoutExpired):
            if not self.apps.shared.exists() or not self.apps.change.exists():
                raise
            log("通用接入凭据尚未完成更换，新申请已暂停，服务将自动重试。")

    def peer(self, writer, kind):
        src = writer.get_extra_info("peername")[0]
        cert = writer.get_extra_info("ssl_object").getpeercert(binary_form=True)
        fingerprint = hashlib.sha256(cert).hexdigest()
        for meta in (self.data / "devices").glob("*/identity.json"):
            try:
                info = read(meta)
            except (OSError, ValueError):
                # A damaged neighbor must not disable every other device.
                continue
            if not isinstance(info, dict) or info.get("ip") != src:
                continue
            auth = Authority(self.cli, meta.parent / "authority.json")
            if (
                info.get("name") != meta.parent.name
                or auth.record.enabled is not True
                or auth.record.address != src
            ):
                break
            if kind in ("HTTPS_PORT", "DESK"):
                if (
                    info.get("admin") is not True
                    or auth.record.group != "admins"
                    or info.get("browser") != fingerprint
                ):
                    break
            elif auth.record.identity != fingerprint:
                break
            return auth, fingerprint, src
        raise Refused("device denied")

    def authorize(self, auth, fp, src, action, claimed):
        with self.mutex, grant_lock(self.data):
            auth = Authority(self.cli, auth.path)
            return auth.request(fp, src, action, claimed)

    async def handle(self, kind, r, w):
        try:
            if kind == "APPLY":
                if self.join_cap.locked():
                    return
                async with self.join_cap:
                    raw = await asyncio.wait_for(r.readline(), 6)
                    if len(raw) > 1536:
                        return
                    msg = json.loads(raw)
                    src = w.get_extra_info("peername")[0]
                    try:
                        result = await asyncio.to_thread(self.apps.request, src, msg)
                    except (Problem, ValueError, KeyError, TypeError):
                        result = {"state": "invalid"}
                    except Exception:
                        result = {"state": "retry"}
                    w.write(json.dumps(result).encode() + b"\n")
                    await asyncio.wait_for(w.drain(), 8)
                return
            if self.cap.locked():
                return
            async with self.cap:
                if not self.server:
                    if not await asyncio.to_thread(self.delivery_ready):
                        return
                    await bridge(
                        r, w, self.ip, self.cfg["CONFIG_PORT"], self.tls, self.config_links
                    )
                    return
                auth, fp, src = self.peer(w, kind)
                if kind == "DESK":
                    await self.desk.handle(self.apps, r, w, fp)
                elif kind == "RENEW_PORT":
                    msg = json.loads(await asyncio.wait_for(r.readline(), 8))
                    try:
                        update = msg["action"] == "site-update"
                        response = await asyncio.to_thread(
                            self.authorize,
                            auth,
                            fp,
                            src,
                            "confirm" if update else msg["action"],
                            msg["claimed"],
                        )
                        if update and response["state"] == "confirmed":
                            current = Authority(self.cli, auth.path).record
                            if (
                                current.enabled is not True
                                or current.active != msg["claimed"]
                                or current.identity != fp
                                or current.address != src
                                or current.group not in ("admins", "ordinary")
                            ):
                                raise Refused("inactive device")
                            info = read(auth.path.parent / "identity.json")
                            admin = current.group == "admins" and info["admin"] is True
                            await self.apps.updates.deliver(w, admin, msg)
                            return
                        if response["state"] == "confirmed" and "report" in msg:
                            response["control"] = self.control.report(auth, msg["report"])
                        if response["state"] == "confirmed" and msg.get("preflight") is True:
                            if self.control.pending.exists():
                                raise Retry("site operation in progress")
                            response["business_cidr"] = self.cfg["BUSINESS_CIDR"]
                    except Refused:
                        response = {"state": "denied"}
                    except (Retry, OSError, sp.TimeoutExpired):
                        response = {"state": "retry"}
                    w.write(json.dumps(response).encode() + b"\n")
                    await w.drain()
                elif kind == "CONFIG_PORT":
                    await bridge(r, w, "127.0.0.1", LOOPBACK["RAW"])
                elif kind == "HTTPS_PORT":
                    await self.desk.native(self.apps, r, w, fp)
        except (
            OSError,
            ValueError,
            KeyError,
            TypeError,
            Refused,
            Retry,
            Problem,
            asyncio.TimeoutError,
            sp.TimeoutExpired,
        ):
            pass
        finally:
            w.close()

    def delivery_ready(self):
        if self.agent.state["phase"] != "active":
            return False
        response = self.exchange("confirm", self.agent.current.credential_id, preflight=True)
        # v1.0 controllers send only a confirmation; their existing clients keep working.
        if "business_cidr" not in response:
            return not self.control.blocked
        return self.control.sync_subnet(response["business_cidr"])

    def exchange(self, action, claimed, *, report=None, preflight=False):
        with socket.create_connection((self.ip, self.cfg["RENEW_PORT"]), timeout=10) as sock:
            with self.tls.wrap_socket(sock, server_hostname=self.ip) as link:
                link.settimeout(30)
                msg = dict(action=action, claimed=claimed)
                if report is not None:
                    msg["report"] = report
                if preflight:
                    msg["preflight"] = True
                link.sendall(json.dumps(msg).encode() + b"\n")
                with link.makefile("rb") as stream:
                    return _renewal_reply(action, stream.readline(8192))

    def linked(self):
        return self.live("mgmt") and len(tool(self.bin, LOOPBACK["MGMT"], "peer")) >= 2

    def change_lease(self, grant):
        self.kill("mgmt")
        self.mgmt(grant)
        wait(self.linked, self.stop, 35)

    def health(self):
        if not self.live("mgmt"):
            return False
        if self.server:
            return (
                self.live("web")
                and self.live("biz")
                and ready(LOOPBACK["WEB"])
                and ready(LOOPBACK["RAW"])
                and ready(self.cfg["BUSINESS_PORT"])
                and bool(tool(self.bin, LOOPBACK["BIZ"], "peer"))
            )
        if not self.linked():
            return False
        # Recovery commands must work even when the business core or its RPC is down.
        active = self.agent.state["phase"] == "active"
        response = self.exchange(
            "confirm",
            self.agent.current.credential_id,
            report=self.control.report() if active else None,
        )
        if active:
            self.control.apply(response.get("control"))
        return bool(self.live("biz") and self.config_links and ready(LOOPBACK["BIZ"]))

    async def process_requests(self):
        while not self.stop.is_set():
            try:
                await asyncio.to_thread(self.apps.reconcile)
            except Exception:
                log("设备申请队列暂不可用，稍后重试。")
            await asyncio.sleep(3)

    async def run(self):
        self.loop = asyncio.get_running_loop()
        listeners = []
        local = contextlib.AsyncExitStack()
        worker = None
        self.ready_file.unlink(missing_ok=True)
        try:
            if self.server:
                import local_admin
                from admission import registration_tls

                await asyncio.to_thread(self.prepare_server)
                for k, port in [
                    ("CONFIG_PORT", self.cfg["CONFIG_PORT"]),
                    ("RENEW_PORT", self.cfg["RENEW_PORT"]),
                    ("HTTPS_PORT", self.cfg["HTTPS_PORT"]),
                    ("DESK", DESK_PORT),
                    ("APPLY", JOIN_PORT),
                ]:
                    listeners.append(
                        await asyncio.start_server(
                            lambda r, w, k=k: self.handle(k, r, w),
                            self.ip,
                            port,
                            ssl=registration_tls(self.data) if k == "APPLY" else self.tls,
                            ssl_handshake_timeout=8,
                            limit=16384,
                        )
                    )
                await local.enter_async_context(local_admin.listen(self.apps))
                worker = asyncio.create_task(self.process_requests())
            else:
                listeners.append(
                    await asyncio.start_server(
                        lambda r, w: self.handle("local", r, w), "127.0.0.1", LOOPBACK["TUNNEL"]
                    )
                )
                self.mgmt()
                self.biz()
            check_at = 0
            tick_at = time.monotonic() + 4
            cache_at = time.monotonic() + 60
            while not self.stop.is_set():
                if self.server and time.monotonic() >= cache_at:
                    cache_at = time.monotonic() + 60
                    try:
                        self.apps.updates.schedule(automatic=True)
                    except (OSError, ValueError, KeyError, TypeError, Problem):
                        log("更新缓存暂不可用，保留当前发布和管理连接。")
                for name, launch in [("mgmt", self.mgmt), ("biz", self.biz)] + (
                    [("web", self.web)] if self.server else []
                ):
                    if not self.live(name) and time.monotonic() >= self.retry.get(name, 0):
                        self.ready_file.unlink(missing_ok=True)
                        if name == "biz":
                            if not self.business_lock.acquire(blocking=False):
                                continue
                            try:
                                if not self.live("biz"):
                                    launch()
                            except OSError:
                                self.retry[name] = time.monotonic() + 10
                                log("业务进程启动失败，保留管理连接。")
                                continue
                            finally:
                                self.business_lock.release()
                        else:
                            launch()
                        log("重新启动 " + name)
                if time.monotonic() >= tick_at and not self.server:
                    # Wait for the outbound management route before the first renewal poll.
                    # If a previous activation failed, let the renewal state machine repair it.
                    result = await asyncio.to_thread(self.agent.tick)
                    if result in ("manual", "retry", "renewed") and result != self.last_error:
                        log("凭据状态 " + result)
                        self.last_error = result
                    tick_at = time.monotonic() + min(
                        60, max(5, self.agent.state["next"] - time.time())
                    )
                if time.monotonic() >= check_at:
                    try:
                        ok = await asyncio.to_thread(self.health)
                    except (
                        OSError,
                        Refused,
                        Retry,
                        sp.TimeoutExpired,
                        ValueError,
                        Problem,
                        KeyError,
                        TypeError,
                    ):
                        ok = False
                    if ok:
                        save(
                            self.ready_file,
                            dict(time=int(time.time()), pid=os.getpid(), role=self.state["role"]),
                        )
                    else:
                        self.ready_file.unlink(missing_ok=True)
                    period = INTERVAL if not self.server and self.control.enabled else 45
                    check_at = time.monotonic() + (period if ok else 3)
                await asyncio.sleep(0.8)
        finally:
            for listener in listeners:
                listener.close()
            await local.aclose()
            if worker:
                worker.cancel()
            for job in list(self.jobs):
                self.kill(job)
            self.ready_file.unlink(missing_ok=True)


def serve(home, stop):
    runtime = Runtime(home, stop)
    try:
        asyncio.run(runtime.run())
    except Exception as exc:
        save(
            Path(home) / "failure.json",
            dict(
                kind=type(exc).__name__,
                detail=str(exc)
                if isinstance(exc, Problem)
                else "请核对管理网端口、依赖和账号初始状态。",
            ),
        )
        raise


if __name__ == "__main__":
    home = Path(sys.argv[1]).resolve()
    if os.name == "nt":
        from winservice import dispatch

        dispatch(lambda stop: serve(home, stop))
    else:
        signal_stop = threading.Event()
        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, lambda *_: signal_stop.set())
        os.umask(0o077)
        serve(home, signal_stop)
