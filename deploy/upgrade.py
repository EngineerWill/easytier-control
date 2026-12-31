"""On-demand release checks, verified staging and protected local maintenance files."""

import hashlib
import json
import math
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import zipfile
from dataclasses import dataclass
from http.client import HTTPException
from pathlib import Path, PurePosixPath
from urllib.error import HTTPError

from config import Problem, read, save

import release

REPO = "EngineerWill/easytier-control"
API = f"https://api.github.com/repos/{REPO}/releases/latest"
ASSET = "EasyTier-Server.zip"
CONTROL = "EasyTier-Server/app/"
ENTRY = "deploy/setup.py"
RUNNER = "maintenance"
MAX_FILES = 512
MAX_UNPACKED = 512 * 1024 * 1024
DOWNLOAD_ERRORS = (OSError, HTTPException, ValueError, KeyError, zipfile.BadZipFile, RuntimeError)
RUN_FILES = (
    "VERSION",
    "release.py",
    "lab/renewal.py",
    ENTRY,
    "deploy/upgrade.py",
    "deploy/site_updates.py",
    "deploy/config.py",
    "deploy/platform_ops.py",
    "deploy/agent.py",
    "deploy/management.py",
    "deploy/authority.py",
    "deploy/firewall.py",
    "deploy/winservice.py",
    "deploy/join.py",
)
WIN_FILES = (
    "deploy/windows_commands.py",
    "deploy/windows_etctl.ps1",
    "deploy/windows_preflight.py",
    "deploy/verify_update.ps1",
)
LINUX_FILES = ("deploy/linux_commands.py", "deploy/linux_etctl.sh")
SERVER_MAINTENANCE = ("deploy/admin_packages.py", "deploy/business.py", "deploy/update_hub.py")
SERVER_FILES = (
    "tools/package.py",
    "tools/server-install.sh",
    "deploy/desk.py",
    "deploy/controller.py",
    "deploy/admission.py",
    *SERVER_MAINTENANCE,
    "deploy/local_admin.py",
    "deploy/inventory.py",
    "deploy/etctl.py",
    "deploy/terminal.py",
    "deploy/desk/index.html",
    "deploy/desk/style.css",
    "deploy/desk/desk.js",
    "deploy/desk/network.html",
    "deploy/desk/network.css",
    "deploy/desk/network.js",
    "deploy/desk/updates.html",
    "deploy/desk/updates.css",
    "deploy/desk/updates.js",
)


@dataclass(frozen=True)
class Control:
    tag: str
    digest: str
    size: int

    @property
    def url(self):
        return f"https://github.com/{REPO}/releases/download/{self.tag}/{ASSET}"


def tag(value):
    try:
        release.version(value)
    except ValueError:
        raise Problem("无效的正式版本号。") from None
    return value


def version(root):
    return tag((root / "VERSION").read_text(encoding="ascii").strip())


def digest(path):
    result = hashlib.sha256()
    with path.open("rb") as stream:
        while block := stream.read(1024 * 1024):
            result.update(block)
    return result.hexdigest()


def program_hash(folder):
    """Seal only program files. Never reactivate old site credentials or a stale database."""
    result = hashlib.sha256()
    for directory in ("app", "bin"):
        top = folder / directory
        if not top.is_dir() or top.resolve() != top:
            raise Problem("备份程序目录不完整或包含链接。")
        for item in sorted(top.rglob("*")):
            if item.is_symlink() or item.resolve() != item:
                raise Problem("程序备份包含重定向路径。")
            if item.is_dir():
                continue
            if not item.is_file():
                raise Problem("程序备份包含非常规文件。")
            result.update(item.relative_to(folder).as_posix().encode() + b"\0")
            result.update(bytes.fromhex(digest(item)))
    meta = folder / "version.json"
    if not meta.is_file() or meta.resolve() != meta:
        raise Problem("备份缺少版本记录。")
    result.update(bytes.fromhex(digest(meta)))
    return result.hexdigest()


def previous(home, current):
    item = current.get("previous")
    if item is None:
        return None
    if not isinstance(item, dict) or not re.fullmatch(
        r"[0-9]{8}-[0-9]{6}-[0-9a-f]{8}", str(item.get("folder", ""))
    ):
        raise Problem("上一版备份记录异常，已停止。")
    folder = home / "backups" / item["folder"]
    if folder.resolve() != folder or program_hash(folder) != item.get("sha256"):
        raise Problem("上一版程序备份校验失败，未停止服务。")
    meta = read(folder / "version.json")
    if meta["role"] != current["role"]:
        raise Problem("备份角色不匹配。")
    return folder


def install_runner(root, app, server, win):
    """Keep a small, fixed allow-list so etctl works after the operator removes the ZIP."""
    target = app / RUNNER
    if target.resolve() != target:
        raise Problem("维护目录含重定向路径。")
    if target.exists():
        if not (target / "VERSION").is_file() or not (target / ENTRY).is_file():
            raise Problem("维护目录不属于本项目。")
        if release.version(version(target)) > release.version(version(root)):
            raise Problem("请使用不早于本机维护程序的安装包。")
    files = RUN_FILES + (WIN_FILES if win else LINUX_FILES)
    if server:
        files += SERVER_MAINTENANCE
    with tempfile.TemporaryDirectory(prefix=".et-runner-", dir=app) as scratch:
        staging = Path(scratch) / "new"
        old = Path(scratch) / "previous"
        for name in files:
            src, dest = root / name, staging / name
            if src.resolve() != src or not src.is_file():
                raise Problem("安装包缺少维护文件，请重新完整解压。")
            dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            shutil.copyfile(src, dest)
        version(staging)
        if target.exists():
            target.rename(old)
        try:
            staging.rename(target)
        except BaseException:
            if old.exists():
                old.rename(target)
            raise


def parse_control(meta):
    if meta["draft"] is not False or meta["prerelease"] is not False:
        raise Problem("跳过草稿或预发布版。")
    name = tag(meta["tag_name"])
    items = [a for a in meta["assets"] if a.get("name") == ASSET]
    if len(items) != 1:
        raise Problem("正式版缺少唯一的通用安装包。")
    item = items[0]
    try:
        digest, size = release.asset_info(item)
    except ValueError:
        raise Problem("正式版文件不完整或缺少 SHA-256。") from None
    control = Control(name, digest, size)
    if item.get("browser_download_url") != control.url:
        raise Problem("正式版下载地址与项目仓库不匹配。")
    return control


def latest_control():
    limit = 4 * 1024 * 1024
    with release.request(API) as response:
        blob = response.read(limit + 1)
    if len(blob) > limit:
        raise Problem("GitHub 版本信息过大。")
    return parse_control(json.loads(blob))


def _retry_hint(exc):
    """Use GitHub's timing headers without echoing server text or retrying the request."""
    headers = {k.lower(): str(v).strip() for k, v in (exc.headers or {}).items()}
    exhausted = headers.get("x-ratelimit-remaining") == "0"
    delay = headers.get("retry-after", "")
    reset = headers.get("x-ratelimit-reset", "")
    if exc.code == 403 and not exhausted and not delay:
        return "访问被拒绝，请检查仓库权限和网络。"
    reason = "匿名查询额度已用完。" if exhausted else "查询受限。"
    now = time.time()
    retry = 0
    if exhausted and re.fullmatch(r"[0-9]{1,10}", reset):
        retry = int(reset)
    if re.fullmatch(r"[0-9]{1,10}", delay):
        retry = max(retry, math.ceil(now) + int(delay))
    if retry > now:
        try:
            when = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(retry))
            return f"{reason}请在本机时间 {when} 后重试。"
        except (ValueError, OverflowError, OSError):
            pass
    return reason + "请至少等待一分钟再重试。"


def _metadata(label, fetch, system):
    try:
        return fetch()
    except HTTPError as exc:
        exc.close()
        if exc.code in (403, 404, 429):
            reason = (
                "正式版不可见，仓库可能是私有的，或尚未发布正式版。"
                if exc.code == 404
                else _retry_hint(exc)
            )
            command = (
                r".\app\install.cmd update -Offline"
                if system == "windows"
                else "sudo bash install.sh update --offline"
            )
            raise Problem(
                f"{label} 查询失败（GitHub HTTP {exc.code}）。{reason}未更改本机。\n"
                f"如需使用随包核心 {release.BASE}，核验通用安装包后在解压的 EasyTier-Server 目录执行\n"
                f"  {command}"
            ) from None
        raise Problem(f"{label} 查询失败，GitHub HTTP {exc.code}。未更改本机。") from None
    except (OSError, HTTPException, ValueError, KeyError, TypeError, AttributeError):
        raise Problem(
            f"无法读取或验证 {label} 正式版，请检查网络和发布信息。未更改本机。"
        ) from None


def plan(state, system):
    """Resolve both versions before any download. Never downgrade from latest implicitly."""
    print("正在查询两个 GitHub 仓库的正式版。测试分支请用本地安装包。", flush=True)
    app = _metadata("EasyTier Control", latest_control, system)
    core = _metadata("EasyTier", lambda: release.latest(system), system)
    return compare(state, app, core, "GitHub")


def compare(state, app, core, source):
    changes = False
    for label, old, new in (
        ("EasyTier Control", state.get("control"), app.tag),
        ("EasyTier 核心", state["version"], core.tag),
    ):
        print(f"{label}    本机 {old or '旧版（无版本记录）'}    {source} {new}", flush=True)
        if old and release.version(tag(old)) > release.version(tag(new)):
            raise Problem(f"本机 {label} 高于{source}版本，已阻止自动降级。")
        changes |= old != new
    if core.tag == state["version"] and state.get("digest") != core.digest:
        raise Problem("同版本核心摘要发生变化，已停止。")
    if not changes:
        print(f"两个组件均与{source}版本一致，无需重启。")
        return None
    return app, core


def client_files(system):
    if system not in ("linux", "windows"):
        raise ValueError("unsupported client")
    return RUN_FILES + (WIN_FILES if system == "windows" else LINUX_FILES)


def validate_zip(bundle, expected, *, client=None):
    """Validate the archive before extracting any file or starting the staged installer."""
    if bundle.stat().st_size != expected.size or digest(bundle) != expected.digest:
        raise Problem("通用程序包 SHA-256 或长度校验失败。")
    with zipfile.ZipFile(bundle) as z:
        entries = z.infolist()
        if len(entries) > MAX_FILES or sum(e.file_size for e in entries) > MAX_UNPACKED:
            raise Problem("程序包超过允许的解压大小或文件数量。")
        seen = set()
        for item in entries:
            name = item.filename
            path = PurePosixPath(name)
            mode = stat.S_IFMT(item.external_attr >> 16)
            if (
                name != item.orig_filename
                or len(name) > 220
                or not re.fullmatch("[a-zA-Z0-9._/-]+", name)
                or path.as_posix() != name
                or path.is_absolute()
                or any(
                    p in (".", "..")
                    or p.endswith(".")
                    or re.fullmatch(r"(?i)(?:con|prn|aux|nul|com[0-9]|lpt[0-9])(?:\..*)?", p)
                    for p in path.parts
                )
                or name.casefold() in seen
                or mode not in (0, stat.S_IFREG)
                or item.flag_bits & 1
                or item.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                or (
                    name not in ("EasyTier-Server/server.conf", "EasyTier-Server/install.sh")
                    and not name.startswith(CONTROL)
                )
            ):
                raise Problem("程序包包含重复、异常或越界路径。")
            if name.startswith(CONTROL) and _site_file(path):
                raise Problem("通用程序包混入站点配置或凭据。")
            seen.add(name.casefold())
        if client:
            required = {CONTROL + f for f in client_files(client)}
            names = {item.filename for item in entries if item.file_size}
            if names != required or len(names) != len(entries):
                raise Problem("客户端升级包平台不符或文件清单异常。")
            if z.read(CONTROL + "VERSION").decode("ascii").strip() != expected.tag or z.testzip():
                raise Problem("客户端升级包版本或内容不符。")
            return
        required = {
            CONTROL + f
            for f in (
                *RUN_FILES,
                *WIN_FILES,
                *LINUX_FILES,
                *SERVER_FILES,
                "install.cmd",
                "install.ps1",
                "install.sh",
            )
        }
        required.update(("EasyTier-Server/install.sh", "EasyTier-Server/server.conf"))
        if not required.issubset(item.filename for item in entries if item.file_size):
            raise Problem("通用程序包缺少安装或维护文件，或文件为空。")
        if z.read(CONTROL + "VERSION").decode("ascii").strip() != expected.tag:
            raise Problem("安装包版本与 GitHub 标签不一致。")
        config = z.read("EasyTier-Server/server.conf").decode("utf-8-sig")
        if [
            line.strip()
            for line in config.splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        ] != ["PUBLIC_HOST="]:
            raise Problem("公开程序包的服务器配置必须为空白模板。")
        if z.testzip() is not None:
            raise Problem("程序包损坏。")


def _site_file(path):
    """Reject site exports and runtime files, including nested client ZIPs."""
    name = path.name.casefold()
    return (
        name in {"admin-login.txt", "password.txt"}
        or name.startswith((".env", "easytier-join.", "easytier-admin-"))
        or ".db-" in name
        or name.endswith(
            (".conf", ".json", ".key", ".pem", ".crt", ".p12", ".pfx", ".db", ".env", ".toml")
        )
    )


def download_control(package, folder):
    path = folder / ASSET
    release.download_file(package.url, package.size, path)
    return extract_control(package, folder)


def extract_control(package, folder, *, client=None):
    path = folder / ASSET
    validate_zip(path, package, client=client)
    with zipfile.ZipFile(path) as z:
        for entry in z.infolist():
            # Only install application files. Never use the template as site configuration.
            if not entry.filename.startswith(CONTROL):
                continue
            target = folder.joinpath(*PurePosixPath(entry.filename).parts)
            target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            with z.open(entry) as source, target.open("xb") as dest:
                shutil.copyfileobj(source, dest)
    return folder / CONTROL


def approved(home, root, system):
    """Only accept a pinned handoff from the root-owned, temporary staging directory."""
    stage = root.parent.parent
    if (
        root != stage / CONTROL
        or stage.parent != home
        or stage.resolve() != stage
        or not stage.name.startswith("release-")
    ):
        raise Problem("请通过 etctl update 发起升级。")
    receipt = read(stage / "approved.json")
    if digest(home / "version.json") != receipt["state"] or version(root) != receipt["control"]:
        raise Problem("确认后安装状态发生变化，请重新检查。")
    core = release.Package(system, tag(receipt["core"]), receipt["digest"], receipt["size"])
    if (
        release.version(core.tag) < release.version(release.BASE)
        or not re.fullmatch("[0-9a-f]{64}", core.digest)
        or type(core.size) is not int
        or not 0 < core.size <= release.LIMIT
        or (core.tag == release.BASE and core.digest != release.DIGEST[system])
    ):
        raise Problem("无效的核心程序版本或摘要。")
    return core


def run(home, system, check_only=False, *, prompt=input, source=None):
    file = home / "version.json"
    stamp = digest(file)
    current = read(file)
    remote = source.plan(current) if source else plan(current, system)
    if remote is None:
        return
    if check_only:
        print("有新版本可用。运行 etctl update（Ubuntu 加 sudo）或在菜单按 6。未下载程序。")
        return
    control, core = remote
    size = (
        source.transfer_size(control, core)
        if source
        else control.size + (core.size if core.tag != release.BASE else 0)
    )
    print(f"将获取并核验安装文件（{size / 1048576:.1f} MiB），备份并短暂重启本机双网。")
    if prompt("输入 UPDATE 确认升级，回车取消 ") != "UPDATE":
        print("已取消，未修改本机。")
        return
    if digest(file) != stamp:
        raise Problem("安装状态已变化，请重新检查。")
    print("下载并校验程序包…", flush=True)
    with tempfile.TemporaryDirectory(dir=home, prefix="release-") as tmp:
        folder = Path(tmp)
        try:
            package = (
                source.stage(control, core, folder) if source else download_control(control, folder)
            )
        except DOWNLOAD_ERRORS as exc:
            raise Problem(f"未能下载或验证通用包（{type(exc).__name__}），保留原服务。") from None
        save(
            folder / "approved.json",
            dict(
                site=bool(source),
                state=stamp,
                control=control.tag,
                core=core.tag,
                digest=core.digest,
                size=core.size,
            ),
        )
        result = run_installer(package, folder)
        if result.returncode:
            raise Problem("升级未完全成功，请查看上方信息并用 etctl status 核实。")


def run_installer(package, folder):
    return subprocess.run(
        [sys.executable, "-I", "-B", "-u", "-X", "utf8", str(package / ENTRY), "apply-release"],
        cwd=folder,
        stdin=subprocess.DEVNULL,
        check=False,
    )
