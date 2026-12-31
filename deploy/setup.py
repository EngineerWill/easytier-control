"""Installer CLI for the parallel network. The single-net service is never managed."""
# ruff: noqa: E402

import argparse
import hashlib
import os
import platform
import shutil
import subprocess as sp
import sys
import time
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path[:0] = [str(HERE), str(REPO / "lab"), str(REPO)]
import authority
import config
import join
import platform_ops as host
import site_updates
import upgrade
from agent import tool
from config import LOOPBACK, VERSION, Problem, read, save, write
from platform_ops import HOME, SERVICE, WIN
from renewal import Retry

import release

if not WIN:
    import firewall

COMMAND_DIR = Path("/usr/local/bin")


def sync_commands(role, *, remove=False, required=False):
    """Publish only a committed installation. A PATH conflict must not roll back a service."""
    try:
        if WIN:
            import windows_commands

            if HOME != Path(os.environ["ProgramFiles"]) / "EasyTierControl":
                return
            messages = windows_commands.sync(HOME, remove=remove)
        else:
            import linux_commands

            # Test homes may only publish into their own disposable directory.
            if HOME != Path("/opt/easytier-control") and not COMMAND_DIR.is_relative_to(HOME):
                return
            messages = linux_commands.sync(HOME, role, remove=remove, directory=COMMAND_DIR)
        for message in messages:
            print(message)
    except Exception as exc:
        note = str(exc) if isinstance(exc, Problem) else type(exc).__name__
        if required:
            raise Problem("系统命令注册失败，请检查权限和路径。" + note) from None
        action = "清理" if remove else "注册"
        print(f"系统命令{action}未完成。{note}", file=sys.stderr)
        if not remove:
            print("可用 register-cli 单独重试，无需重装服务。", file=sys.stderr)


def requirements(action):
    if (
        platform.machine().lower() not in ("amd64", "x86_64")
        or sys.maxsize <= 2**32
        or sys.version_info < (3, 10)
    ):
        raise Problem("需要 x86_64 和 Python 3.10 或更新版本。")
    if WIN:
        return
    if not Path("/run/systemd/system").is_dir() or not shutil.which("systemctl"):
        raise Problem("需要 systemd 和 systemctl。")
    # Diagnosis and shutdown must remain available after a host loses TUN support.
    if action in ("status", "stop", "register-cli", "check-update", "doctor", "repair-biz-key"):
        return
    if action == "uninstall":
        if not shutil.which("nft"):
            raise Problem("缺少 nft，无法清理本项目的防火墙表。请先恢复 nftables。")
        return
    if not Path("/dev/net/tun").is_char_device():
        raise Problem("需要 /dev/net/tun。请先检查云服务器是否允许 TUN。")
    for name in ("ip", "nft", "openssl"):
        if not shutil.which(name):
            raise Problem("缺少依赖 " + name + "，请安装 iproute2 nftables openssl。")


def core_version_matches(output, tag):
    # Official builds append a commit and date, e.g. 2.7.2-2d5d1c9e-20261223.
    parts = output.split()
    return (
        len(parts) >= 2
        and parts[0] == "easytier-core"
        and parts[1].partition("-")[0].removeprefix("v") == tag.removeprefix("v")
    )


def verified_release(pkg, archive, dest):
    import io
    import zipfile

    raw = release.read_archive(pkg, archive)
    dest.mkdir(mode=0o700, parents=True)
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        for member, name in pkg.archive_members(z).items():
            path = dest / name
            with z.open(member) as source, path.open("xb") as out:
                shutil.copyfileobj(source, out)
            path.chmod(0o700)
    if not release.matches_install(pkg, raw, dest):
        raise Problem("二进制文件校验失败")
    suffix = ".exe" if WIN else ""
    for name in ("easytier-core", "easytier-cli", "easytier-web-embed"):
        path = dest / (name + suffix)
        result = host.check(path, "--help")
        if result.returncode:
            raise Problem(name + " 运行检查失败。")
        if name == "easytier-core" and not all(
            x in result.stdout
            for x in ("--secure-mode", "--config-dir", "--machine-id", "--credential-file")
        ):
            raise Problem("官方版本缺少所需的管理参数。")
    version = host.check(dest / ("easytier-core" + suffix), "--version")
    if version.returncode or not core_version_matches(version.stdout, pkg.tag):
        raise Problem("核心版本号与发布标签不匹配。")


def write_app(app):
    app.mkdir(mode=0o700)
    for name in (
        "config.py",
        "agent.py",
        "management.py",
        "authority.py",
        "firewall.py",
        "winservice.py",
        "platform_ops.py",
        "join.py",
    ):
        shutil.copyfile(HERE / name, app / name)
    shutil.copyfile(REPO / "lab" / "renewal.py", app / "renewal.py")


def server_packager():
    sys.path.insert(0, str(REPO / "tools"))
    import package

    return package


def write_portal(app):
    import update_hub

    package = server_packager()
    for name in (
        "desk.py",
        "controller.py",
        "business.py",
        "admission.py",
        "local_admin.py",
        "inventory.py",
        "etctl.py",
        "terminal.py",
        "admin_packages.py",
        "update_hub.py",
        "site_updates.py",
        "upgrade.py",
    ):
        shutil.copyfile(HERE / name, app / name)
    shutil.copyfile(REPO / "release.py", app / "release.py")
    (app / "etctl.py").chmod(0o700)
    (app / "desk").mkdir()
    for name in (
        "index.html",
        "style.css",
        "desk.js",
        "network.html",
        "network.css",
        "network.js",
        "updates.html",
        "updates.css",
        "updates.js",
    ):
        shutil.copyfile(HERE / "desk" / name, app / "desk" / name)
    shutil.copyfile(REPO / package.H11, app / "h11.whl")
    package.client_base(app / "join-base.zip")
    write(app / "update-link.sha256", package.update_link(app / "update-link.zip"))
    update_hub.install_seed(app, package)
    write(app / "source.sha256", package.server_build())


def initial_data(data, role, settings):
    data.mkdir(mode=0o700)
    if role == "server":
        authority.init_server(data, settings)
    else:
        authority.init_client(data, settings)


def preflight(role, settings, installed, *, recheck=False):
    server = role == "server"
    if WIN and server:
        raise Problem("服务器请使用 Ubuntu x86_64。")
    if not server and settings["grant"]["expiry_unix"] <= time.time():
        if "device" not in settings:
            raise Problem("通用接入凭据已过期，请向管理员领取最新的 EasyTier-Join.zip。")
        raise Problem("本机专属凭据已过期，请联系管理员重新签发。")
    net = settings if server else settings["network"]
    if WIN and recheck and host.owned_service():
        import windows_preflight

        windows_preflight.check(settings)
    elif not installed:
        host.route_conflicts(net)
        host.ports(role, net)
    print(
        "预检通过，目标角色 "
        + role
        + "，管理网 "
        + net["MGMT_CIDR"]
        + "，业务网 "
        + net["BUSINESS_CIDR"]
    )
    print(
        f"服务器 {net['PUBLIC_HOST']}   管理 TCP {net['MGMT_PORT']}   业务 TCP/UDP {net['BUSINESS_PORT']}"
    )
    if server:
        print("请勿向公网开放管理网页、配置、续期或 RPC 端口。")
    else:
        print(
            "设备 "
            + settings["name"]
            + "，管理 IP "
            + settings["ip"]
            + "，管理员证书 "
            + ("有" if settings["admin"] else "无")
        )


def wait_started():
    server = (HOME / "app" / "etctl.py").is_file()
    stage = "管理网、业务中继和 Web 控制台" if server else "本机服务、管理连接和设备认证"
    started = time.monotonic()
    limit = started + 100
    last = started - 10
    while time.monotonic() < limit:
        if (HOME / "failure.json").exists():
            err = read(HOME / "failure.json")
            raise Problem("进程启动失败 " + err["kind"] + " " + err["detail"])
        if (HOME / "ready.json").exists():
            stamp = read(HOME / "ready.json")
            if stamp["pid"] == host.running_pid() and time.time() - stamp["time"] < 90:
                return
        now = time.monotonic()
        if now >= last + 10:
            print(f"正在等待{stage}就绪… 已等待 {int(now - started)} 秒。", flush=True)
            last = now
            if not host.running():
                raise Problem("服务提前停止，请检查 systemd 日志或 Windows 服务事件。")
        time.sleep(0.5)
    if server:
        raise Problem(
            "本机服务启动超时。请检查 TUN、端口、主机资源和 easytier-control.service 日志。"
        )
    raise Problem("启动或设备认证超时。请查管理 TCP 入口、服务器运行状态、网段和设备凭据。")


def start_service():
    for n in ("failure.json", "ready.json"):
        (HOME / n).unlink(missing_ok=True)
    host.required("start", SERVICE)
    wait_started()


def guarded_move(source, target):
    for path in (source, target):
        if (
            path.resolve() != path
            or not path.resolve().is_relative_to(HOME.resolve())
            or path == HOME
        ):
            raise Problem("拒绝移动安装目录以外的文件。")
    if target.exists():
        raise Problem("回滚目标已存在。")
    for attempt in range(12):
        try:
            source.rename(target)
            return
        except PermissionError:
            if not WIN or attempt == 11:
                raise
            time.sleep(0.4)


class Unrecovered(BaseException):
    pass


def new_job():
    job = HOME / "backups" / (time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:8])
    job.mkdir(mode=0o700, parents=True)
    new = job / "new"
    new.mkdir(mode=0o700)
    return job, new


def keep_baseline(pkg):
    """Make a later offline core fallback available even after deleting the installer."""
    baseline = release.baseline(pkg.system)
    bundled = REPO / "vendor" / "easytier" / baseline.tag / baseline.name
    path = HOME / "downloads" / baseline.digest / baseline.name
    if path.resolve() != path:
        raise Problem("回退包缓存目录含重定向路径。")
    if path.is_file() and upgrade.digest(path) == baseline.digest:
        return
    write(path, release.read_archive(baseline, bundled))


def stage_candidate(new, pkg, archive, role, settings, existing, signup):
    """Build the candidate in private storage before changing any active files."""
    verified_release(pkg, archive, new / "bin")
    write_app(new / "app")
    upgrade.install_runner(REPO, new / "app", role == "server", WIN)
    if role == "server":
        write_portal(new / "app")
    if signup:
        settings = join.acquire(signup["site"], new / "bin", HOME, signup["label"])
        # The site was preflighted before connection and validate_delivery checked the same
        # networks and ports. Windows can retain the temporary adapter's routes briefly.
        preflight("client", settings, True)
    if not existing:
        initial_data(new / "data", role, settings)
    keep_baseline(pkg)
    return dict(version=pkg.tag, digest=pkg.digest, role=role, control=upgrade.version(REPO))


def install_candidate(pkg, archive, role, settings, existing, signup=None):
    job, new = new_job()
    try:
        metadata = stage_candidate(new, pkg, archive, role, settings, existing, signup)
    except BaseException:
        # Never remove a backup or the separate receipt used to resume an approved join.
        if new.resolve() == new and job.parent == HOME.resolve() / "backups":
            shutil.rmtree(new, ignore_errors=True)
            try:
                job.rmdir()
            except OSError:
                print(f"未能清空暂存目录，请检查 {job}。", file=sys.stderr)
        raise
    return activate(job, new, metadata, existing)


def activate(job, new, metadata, existing, *, rolling_back=False):
    """Prepare everything first, then replace the stopped service and its consistent state."""
    paths = ["app", "bin", "data", "version.json"]
    saved = []
    placed = []
    started = False
    was_running = existing and host.running()
    if existing:
        host.stop()
    try:
        if existing:
            for n in paths:
                guarded_move(HOME / n, job / n)
                saved.append(n)
            # SQLite and the previous API's data are kept together, with all processes stopped.
            shutil.copytree(job / "data", new / "data")
            if not rolling_back:
                metadata["previous"] = dict(folder=job.name, sha256=upgrade.program_hash(job))
        save(new / "version.json", metadata)
        for n in paths:
            guarded_move(new / n, HOME / n)
            placed.append(n)
        if not existing:
            host.register()
        started = True
        start_service()
        return metadata["version"]
    except BaseException:
        try:
            if host.owned_service():
                if not existing:
                    host.unregister()
                elif started:
                    host.stop()
            if not existing and not WIN:
                firewall.apply(HOME, remove=True)
            for name in reversed(placed):
                guarded_move(HOME / name, new / name)
            for name in saved:
                guarded_move(job / name, HOME / name)
            if was_running:
                start_service()
            if existing:
                print("切换失败，已恢复升级前的程序、数据和服务运行状态。", file=sys.stderr)
        except BaseException as recovery:
            raise Unrecovered(
                f"自动恢复未完成。保留现场 {job}，检查 {SERVICE} 后再操作。"
            ) from recovery
        raise


def install(role, settings, offline, existing, signup=None):
    # Run from a fixed private directory, never the caller's current directory.
    release.CACHE = HOME / "downloads"
    system = "windows" if WIN else "linux"
    print(
        "采用随附回退包。" if offline else "检查官方最新稳定版，下载或启动失败时回退到随附版本…",
        flush=True,
    )

    def attempt(pkg, path):
        try:
            return install_candidate(pkg, path, role, settings, existing, signup)
        except join.RegistrationError:
            raise
        except Problem as e:
            print("本次尝试失败，" + str(e), file=sys.stderr)
            raise

    version = release.select_and_run(
        system, attempt, offline=offline, stop_on=(join.RegistrationError,)
    )
    if signup:
        (HOME / "pending.json").unlink(missing_ok=True)
        print("本机独立身份已生效。业务网配置会自动同步，请在审批页的全部记录查看进度。")
    print("服务已启动 " + SERVICE + " · " + version)
    finish_install(role)


def finish_install(role):
    sync_commands(role)
    if role == "server" and (HOME / "app" / "admin_packages.py").is_file():
        sync_admin_packages()
    show_status()


def sync_admin_packages():
    # Never roll back a healthy service or issue new credentials on an export failure.
    import admin_packages

    try:
        with authority.grant_lock(HOME / "data"):
            admin_packages.sync(HOME)
    except (Problem, OSError) as exc:
        detail = str(exc) if isinstance(exc, Problem) else "请检查导出目录。"
        raise Problem(
            "服务已启动，专属包未全部生成。" + detail + "处理后执行 sudo etctl packages。"
        ) from None


def business_peers(rows):
    """Count distinct remote addresses, ignoring stale self rows after a restart."""
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        return None
    local = [row for row in rows if row.get("cost") == "Local"]
    if len(local) != 1:
        return None
    ip = authority.peer_ipv4(local[0])
    addresses = {authority.peer_ipv4(row) for row in rows}
    return ip, addresses - {ip, None}


def show_business_status(state):
    """Report this client's assignment separately from relay or other peer rows."""
    try:
        rows = tool(HOME / "bin", LOOPBACK["BIZ"], "peer")
    except (OSError, Retry, sp.TimeoutExpired):
        rows = None
    summary = business_peers(rows)
    if summary and summary[0]:
        ip, peers = summary
        print(f"本机业务 IP {ip}，其他有业务 IP 的设备 {len(peers)} 台。")
        if len(rows) == 1:
            print(
                "业务网目前只有本机。请先检查服务器业务入口，并在控制服务器运行 sudo etctl doctor。"
            )
        return
    print("本机暂未分配业务 IP。" if summary else "尚未取得业务节点列表。")
    print("请等待配置同步，或在服务器用 sudo etctl devices 核对授权。")
    if state["admin"]:
        print(f"管理员也需单独授权业务访问。在服务器执行 sudo etctl approve {state['name']}。")


def show_status():
    data = HOME / "data"
    state = read(data / "settings.json")
    cfg = state["network"]
    installed = read(HOME / "version.json")
    print(
        f"角色 {state['role']}  EasyTier Control {installed.get('control') or '旧版（无版本记录）'}  EasyTier 核心 {installed['version']}"
    )
    print(
        "进程 "
        + str(host.running_pid())
        + "  管理网 "
        + cfg["MGMT_CIDR"]
        + "  业务网 "
        + cfg["BUSINESS_CIDR"]
    )
    healthy = False
    if (HOME / "ready.json").is_file():
        stamp = read(HOME / "ready.json")
        healthy = stamp["pid"] == host.running_pid() and time.time() - stamp["time"] < 100
    print("最近管理检查 " + ("正常" if healthy else "未就绪或已停止"))
    if state["role"] == "server":
        print(f"管理网页 https://{cfg['MGMT_IP']}:{cfg['HTTPS_PORT']}  仅限指定设备")
        print("账号信息仅保存在 " + str(data / "admin-login.txt"))
        print(f"设备审批 https://{cfg['MGMT_IP']}:{config.DESK_PORT}/  登录管理网页后打开。")
        print(
            f"更新中心 https://{cfg['MGMT_IP']}:{config.DESK_PORT}/updates  或 sudo etctl updates"
        )
        import admin_packages

        member = HOME / "downloads" / "EasyTier-Join.zip"
        print("\n普通成员共用 · 申请后须审批")
        print(
            "  " + str(member) if member.is_file() else "  成员包缺失，请执行 sudo etctl packages"
        )
        print("管理员专属 · 包含私钥，每个 ZIP 仅交给对应设备")
        private = admin_packages.available(HOME)
        for path in private:
            print("  " + str(path))
        if not private:
            print("  未找到有效管理员包。旧版请先更新，新版可运行 sudo etctl packages 检查。")
        ca = data / "pki" / "ca.crt"
        if ca.is_file():
            print("浏览器信任前请核对 CA SHA-256  " + hashlib.sha256(ca.read_bytes()).hexdigest())
        if (HOME / "app" / "etctl.py").is_file():
            print(
                "管理台  sudo etctl  ·  待审批  sudo etctl queue  ·  检查安装包  sudo etctl packages"
            )
        build = HOME / "app" / "source.sha256"
        if build.is_file():
            print("部署包指纹  " + build.read_text(encoding="ascii").strip()[:12])
        print("Windows 解压后双击 install.cmd，Ubuntu 解压后运行 sudo bash install.sh。")
    else:
        print("设备 " + state["name"] + "  管理 IP " + state["ip"])
        if state["admin"]:
            print(
                f"管理员证书目录 {data / 'admin'}；管理地址 https://{cfg['MGMT_IP']}:{cfg['HTTPS_PORT']}"
            )
            print(f"同一浏览器登录后打开设备审批 https://{cfg['MGMT_IP']}:{config.DESK_PORT}/")
            if WIN:
                print("尚未启用网页时，也可用浏览器所在账号运行 .\\install.cmd certificate。")
        show_business_status(state)


def check_local_version():
    """A local package can replace both the running app and a separately repaired CLI."""
    current = read(HOME / "version.json").get("control")
    runner = HOME / "app" / upgrade.RUNNER
    versions = [upgrade.tag(current)] if current is not None else []
    if (runner / "VERSION").is_file():
        versions.append(upgrade.version(runner))
    candidate = upgrade.version(REPO)
    for installed in versions:
        if release.version(candidate) < release.version(installed):
            raise Problem(
                f"安装包 {candidate} 低于本机控制程序或维护工具 {installed}，已保留原服务。"
                "请换用新版安装包。如需回退，请在 etctl 菜单选择 7。"
            )


def check_upgrade(state):
    if state["role"] == "server":
        config.routing(dict(state["network"]))
        if not (HOME / "app" / "admission.py").is_file():
            host.check_ports(host.intake_ports())


def apply_release(state):
    """Install exactly the release pair the operator approved. No re-resolution or fallback."""
    system = "windows" if WIN else "linux"
    pkg = upgrade.approved(HOME, REPO, system)
    check_local_version()
    check_upgrade(state)
    release.CACHE = HOME / "downloads"
    if pkg.tag == release.BASE:
        archive = REPO / "vendor" / "easytier" / pkg.tag / pkg.name
    elif read(REPO.parent.parent / "approved.json").get("site") is True:
        archive = REPO.parent.parent / "core.zip"
        cached = release.CACHE / pkg.digest / pkg.name
        if cached.resolve() != cached:
            raise Problem("核心缓存目录含重定向路径。")
        if not cached.is_file() or upgrade.digest(cached) != pkg.digest:
            write(cached, release.read_archive(pkg, archive))
    else:
        print("下载并校验 EasyTier 核心 " + pkg.tag, flush=True)
        archive = release.download(pkg)
    release.check_archive(pkg, archive)
    install_candidate(pkg, archive, state["role"], None, True)
    print("已安装本机确认的版本，服务启动检查通过。")
    finish_install(state["role"])


def rollback(state):
    current = read(HOME / "version.json")
    prior = upgrade.previous(HOME, current)
    if prior:
        metadata = read(prior / "version.json")
        print(
            f"上一版  EasyTier Control {metadata.get('control') or '旧版'}  核心 {metadata['version']}"
        )
    else:
        if release.version(current["version"]) <= release.version(release.BASE):
            print("没有上一版程序备份，当前核心已是随包基线。")
            return
        base = release.baseline("windows" if WIN else "linux")
        archive = HOME / "downloads" / base.digest / base.name
        if not archive.is_file():
            archive = REPO / "vendor" / "easytier" / base.tag / base.name
        release.check_archive(base, archive)
        metadata = dict(current, version=base.tag, digest=base.digest)
        print(f"无上一版程序备份，仅回退核心至 {base.tag}。")
    check_upgrade(state)
    print("将备份并重启本机服务，保留当前设备、授权和数据库。跨版本数据库可能不兼容。")
    if input("输入 ROLLBACK 确认回退，回车取消 ") != "ROLLBACK":
        print("已取消，未修改本机。")
        return
    job, new = new_job()
    if prior:
        for name in ("app", "bin"):
            shutil.copytree(prior / name, new / name)
        # Hash the files actually staged, with the original version file's byte encoding.
        shutil.copyfile(prior / "version.json", new / "version.json")
        if upgrade.program_hash(new) != current["previous"]["sha256"]:
            raise Problem("待回退程序校验失败，未停止服务。")
        if not (new / "app" / upgrade.RUNNER).exists():
            upgrade.install_runner(REPO, new / "app", state["role"] == "server", WIN)
    else:
        verified_release(base, archive, new / "bin")
        shutil.copytree(HOME / "app", new / "app")
    activate(job, new, metadata, True, rolling_back=True)
    print("已回退，服务启动检查通过。")
    finish_install(state["role"])


def archive_join_package(backup):
    """Retire the site's public-facing copy without claiming unrelated cache entries."""
    archive = HOME / "downloads" / "EasyTier-Join.zip"
    checksum = archive.with_suffix(".zip.sha256")
    if not archive.exists() and not archive.is_symlink():
        return
    try:
        profile = read(backup / "data" / "bootstrap.json")
        if (
            not archive.is_file()
            or archive.resolve() != archive
            or not isinstance(profile, dict)
            or upgrade.digest(archive) != profile.get("sha256")
        ):
            raise Problem("无法确认安装包归属。")
        target = backup / "downloads"
        target.mkdir(mode=0o700)
        guarded_move(archive, target / archive.name)
        expected = f"{profile['sha256']}  {archive.name}\n".encode()
        if (
            checksum.is_file()
            and checksum.resolve() == checksum
            and checksum.stat().st_size == len(expected)
            and checksum.read_bytes() == expected
        ):
            guarded_move(checksum, target / checksum.name)
    except (OSError, ValueError, Problem):
        print(f"请手动核对 {archive} 及其校验文件，未归档的文件仍在原处。", file=sys.stderr)


def manage(args):
    data = HOME / "data"
    action = args.action
    state = read(data / "settings.json")
    if action == "register-cli":
        check_local_version()
        link_only = (REPO / "UPDATE-LINK").is_file()
        if link_only and state["role"] != "client":
            raise Problem("接入工具只用于已有客户端。请用通用服务器包升级控制服务器。")
        upgrade.install_runner(REPO, HOME / "app", state["role"] == "server", WIN)
        if not link_only:
            existing_meta = read(HOME / "version.json")
            keep_baseline(
                release.Package(
                    "windows" if WIN else "linux", existing_meta["version"], existing_meta["digest"]
                )
            )
        sync_commands(state["role"], required=True)
        if link_only:
            print(
                "已更新本机维护入口，运行中的服务未重启。请在新终端用 etctl 菜单 6 检查本站发布。"
            )
        return
    if action == "status":
        show_status()
        if (
            state["role"] == "server"
            and not WIN
            and host.running()
            and (HERE / "business.py").is_file()
        ):
            import business

            business.status(HOME)
        return
    if action == "stop":
        host.stop()
        return
    if action == "start":
        if not host.running():
            start_service()
        show_status()
        return
    if action == "restart":
        host.stop()
        start_service()
        show_status()
        return
    if action == "apply-release":
        apply_release(state)
        return
    if action == "rollback":
        rollback(state)
        return
    if action == "update":
        check_local_version()
        check_upgrade(state)
        install(state["role"], None, args.offline, True)
        return
    if action == "uninstall":
        if (
            not args.yes
            and input(f"停用并卸载 {SERVICE}，保留本项目备份，输入 DELETE 继续 ") != "DELETE"
        ):
            raise Problem("已取消。")
        dest = HOME / "backups" / ("uninstalled-" + uuid.uuid4().hex)
        dest.mkdir(mode=0o700, parents=True)
        host.unregister()
        sync_commands(state["role"], remove=True)
        cleanup_failed = False
        if not WIN:
            try:
                firewall.apply(HOME, remove=True)
            except (OSError, sp.SubprocessError, ValueError, Problem):
                # The service is already unregistered. Finish the private backup even
                # if the host firewall has changed or its table can no longer be verified.
                cleanup_failed = True
        for n in ("app", "bin", "version.json", "data"):
            guarded_move(HOME / n, dest / n)
        if state["role"] == "server":
            archive_join_package(dest)
        else:
            print("设备退役时，请在服务器撤销业务授权和管理凭据。")
        print("已卸载并保留含密钥的受保护备份 " + str(dest))
        if cleanup_failed:
            raise Problem(
                "服务已卸载，备份已保存。请检查本机 nftables 表 inet et_control_v1，未能确认清理结果。"
            )
        return
    if state["role"] != "server" or WIN:
        raise Problem("请在 Ubuntu 服务器上管理设备。")
    if not host.running():
        raise Problem("请先启动控制服务。")
    if action == "sync-admin":
        import getpass

        if not sys.stdin.isatty():
            raise Problem("请在服务器交互终端运行 sync-admin，密码不可通过命令行参数传入。")
        password = getpass.getpass("输入已在 Web 控制台更改的 admin 密码（不回显） ")
        authority.Web(data).sync_admin(password)
        print("已验证控制台身份和本站业务网权限，服务端保存的账号信息已更新。")
        return
    print(authority.manage_device(HOME, action, args.name, ip=args.ip, admin=args.admin))


def check_server_profile(source, conf, original):
    # A short template may omit previously customized addresses and administrator names.
    keys = {
        line.partition("=")[0]
        for line in source.read_text(encoding="utf-8-sig").splitlines()
        if line.partition("=")[0] in config.SERVER_FIELDS
    }
    changed = sorted(
        k for k in (keys | {"PUBLIC_HOST"}) - {"OFFLINE"} if conf[k] != original.get(k)
    )
    if changed:
        detail = ""
        if {"BUSINESS_CIDR", "MGMT_CIDR"}.intersection(changed):
            detail = (
                "已有站点不能通过重跑安装切换网段。仅升级程序请执行 sudo bash install.sh update。"
            )
        raise Problem(
            "与本机站点不一致的配置项 " + ", ".join(changed) + "。已保留原配置并停止。" + detail
        )


def deploy_existing(args, state, source, conf):
    check_server_profile(source, conf, state["network"])
    stamp = HOME / "app" / "source.sha256"
    if not stamp.is_file() or stamp.read_text() != server_packager().server_build():
        print("检测到新版部署包，将备份并更新服务，保留原配置、设备和身份。")
        args.action = "update"
        args.offline = args.offline or conf["OFFLINE"] or state["network"].get("OFFLINE", False)
        manage(args)
        return
    import local_admin

    print("已安装相同版本，保留配置和身份，检查命令和两类部署包。")
    if not host.running():
        start_service()
    sync_commands("server")
    local_admin.request(HOME, "packages")
    sync_admin_packages()
    show_status()


def main():
    ap = argparse.ArgumentParser(description="EasyTier Control 双网部署", allow_abbrev=False)
    ap.add_argument(
        "action",
        choices=(
            "deploy",
            "server",
            "client",
            "start",
            "stop",
            "restart",
            "status",
            "doctor",
            "repair-biz-key",
            "update",
            "check-update",
            "online-update",
            "apply-release",
            "rollback",
            "sync-admin",
            "register-cli",
            "issue",
            "approve",
            "withdraw",
            "revoke",
            "uninstall",
        ),
    )
    ap.add_argument("name", nargs="?")
    ap.add_argument("--config", type=Path)
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--json", action="store_true", help="仅供服务器 doctor 以 JSON 输出检查结果")
    ap.add_argument("--offline", action="store_true")
    ap.add_argument("--admin", action="store_true")
    ap.add_argument("--yes", action="store_true")
    ap.add_argument("--ip")
    ap.add_argument("--label", help="通用包申请时显示的设备名称，默认使用电脑名称")
    args = ap.parse_args()
    if (REPO / "UPDATE-LINK").is_file() and args.action != "register-cli":
        raise Problem("该工具仅支持已有客户端接入更新中心。请使用压缩包顶层的入口。")
    one_step = args.action == "deploy"
    if one_step:
        if WIN or not (HERE / "etctl.py").is_file():
            raise Problem("请使用 Ubuntu 服务端部署包。")
        args.action = "server"
    os.umask(0o077)
    if args.json and args.action != "doctor":
        raise Problem("--json 仅适用于服务器 doctor 检查。")
    if args.action in ("doctor", "repair-biz-key") and (args.offline or args.name is not None):
        raise Problem("业务网检查和修复不接受额外参数。")
    if args.check and args.action not in ("server", "client"):
        raise Problem("预检仅支持 server/client。")
    if args.config and args.action not in ("server", "client"):
        raise Problem("--config 只用于首次安装或部署预检。update 沿用已安装的站点配置。")
    if args.yes and args.action != "uninstall":
        raise Problem("--yes 仅用于卸载。")
    if args.ip is not None and args.action != "approve":
        raise Problem("--ip 仅用于 approve 指定业务网地址。")
    if args.admin and args.action != "issue":
        raise Problem("仅可在服务器上以 issue --admin 签发管理员专属文件。")
    if args.label is not None and args.action != "client":
        raise Problem("--label 仅适用于通用包客户端申请。")
    if args.name and args.action not in ("issue", "approve", "withdraw", "revoke"):
        raise Problem("无法识别的额外参数")
    conf = None
    signup = None
    if args.action in ("server", "client"):
        # Client ZIPs keep the two platform launchers and their profile above payload/.
        root = (
            REPO.parent if REPO.name == "payload" and not (REPO / "install.sh").exists() else REPO
        )
        source = (args.config or (root / (args.action + ".conf"))).resolve()
        if args.action == "server":
            conf = config.server(source)
            offline = conf["OFFLINE"]
        elif source.exists() and (root / "join.json").is_file():
            raise Problem(
                "通用包与专属 client.conf 混在同一目录。请解压到空目录，避免安装错误身份。"
            )
        elif not args.config and not source.exists() and (root / "join.json").is_file():
            info = join.site(root / "join.json")
            signup = {"site": info, "label": args.label}
            offline = info["offline"]
            conf = {
                "network": info["settings"] | {"mgmt_name": info["network"]},
                "grant": {"expiry_unix": info["expires"]},
                "name": "自动申请",
                "ip": "临时地址",
                "admin": False,
            }
        else:
            conf, offline = config.client(source)
            if args.label is not None:
                raise Problem("专属配置已绑定设备名，不能使用 --label。")
        if args.check:
            if one_step and host.owned_service():
                host.assert_home()
                state = read(HOME / "data/settings.json")
                if state["role"] != "server":
                    raise Problem("该机器已安装其他角色。")
                check_server_profile(source, conf, state["network"])
                print("已安装站点与所填配置一致。未重新测试已占用的端口或执行部署。")
                return
            preflight(args.action, conf, False, recheck=True)
            print("仅检查模板、端口和网段。未执行部署，未验证异地连通性。")
            return
    requirements(args.action)
    if WIN:
        import ctypes

        if not ctypes.windll.shell32.IsUserAnAdmin():
            raise Problem("需要管理员权限。")
    elif os.geteuid() != 0:
        raise Problem("请使用 sudo")
    host.assert_home()
    existing = host.owned_service()
    if not existing and conf is None:
        raise Problem("未安装本项目服务。")
    if existing and not (HOME / "data" / "settings.json").is_file():
        raise Problem("同名服务缺少本项目配置，已停止。")
    if not HOME.exists():
        if WIN:
            raise Problem("请从 install.ps1 启动以设置目录权限。")
        HOME.mkdir(mode=0o700)
        write(HOME / ".owner", VERSION)
    if args.action in ("doctor", "repair-biz-key"):
        if WIN or not (HERE / "business.py").is_file():
            raise Problem("请在 Ubuntu 控制服务器上使用新版服务器包或 sudo etctl。")
        import business

        if not business.run(HOME, repair=args.action == "repair-biz-key", as_json=args.json):
            raise SystemExit(1)
        return
    if args.action in ("online-update", "check-update"):
        # Do not hold the service lock during user input, downloads or the child install.
        if args.offline:
            raise Problem("联网检查不支持 --offline，可使用 rollback 或离线安装包。")
        system = "windows" if WIN else "linux"
        source = site_updates.Repository(HOME, system)
        upgrade.run(HOME, system, check_only=args.action == "check-update", source=source)
        return
    with host.mutex():
        if existing != host.owned_service():
            raise Problem("服务发生变化，请重新运行。")
        if conf is None:
            manage(args)
            return
        if existing:
            state = read(HOME / "data" / "settings.json")
            if state["role"] != args.action:
                raise Problem("该机器已安装其他角色。")
            if one_step:
                deploy_existing(args, state, source, conf)
                return
            if signup and state["network"]["mgmt_name"] != signup["site"]["network"]:
                raise Problem("本机已加入其他站点，未提交申请。")
            if not signup and args.action == "client" and state["device"] != conf["device"]:
                raise Problem("本机已绑定其他设备，不替换凭据。")
            if args.action == "server" and state["network"] != conf:
                raise Problem("已安装服务器的配置与模板不同，不自动覆盖。")
            print("同一节点已安装，保留原配置及凭据。要升级请执行 update。")
            sync_commands(state["role"])
            if state["role"] == "server" and (HOME / "app" / "admin_packages.py").is_file():
                sync_admin_packages()
            show_status()
            return
        if (HOME / "data").exists() or (HOME / "app").exists():
            raise Problem("安装目录存在未完成的部署，请先检查。")
        if not WIN and firewall.current():
            raise Problem("同名防火墙表已存在，请检查。")
        if signup:
            prior = join.previous_application(signup["site"], HOME)
            if prior and prior.get("bundle"):
                # A previously authorized, unexpired device can finish installing even if
                # the short-lived common installer has expired since delivery.
                conf = join.validate_delivery(signup["site"], prior["bundle"])
                print("检测到已领取的独立身份，继续本机安装，无需重复审批。")
        preflight(args.action, conf, False)
        install(args.action, conf, args.offline or offline, False, signup)


if __name__ == "__main__":
    try:
        main()
    except (Problem, Unrecovered) as err:
        print("操作未完成。" + str(err), file=sys.stderr)
        sys.exit(1)
    except Exception as err:
        print(f"操作失败（{type(err).__name__}），请核对输入、依赖及服务状态。", file=sys.stderr)
        sys.exit(1)
