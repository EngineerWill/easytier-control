"""Opt-in Windows standalone installer. Does not load control-network profiles."""

# ruff: noqa: E402
import argparse
import ctypes
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import uuid
import zipfile
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, Request, build_opener

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT), str(ROOT / "deploy")]
import windows_commands as commands
from config import Problem, read, save, write

import release

OWNER = "easytier-standalone-1"
DEFAULT_SERVICE = "EasyTierService"


def parse(raw):
    # A trailing dry-run flag must never become a service option.
    safe = [arg.lower() for arg in raw if arg.lower() in ("-check", "-nopause")]
    raw = safe + [arg for arg in raw if arg.lower() not in safe]
    # Keep all arguments after the first native long option byte-for-byte.
    split = next((i for i, arg in enumerate(raw) if arg.startswith("--")), len(raw))
    rest = raw[split:]
    if rest[:1] == ["--"]:
        rest = rest[1:]
    parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False, exit_on_error=False)
    parser.add_argument("-c", "-configtype", type=str.lower, choices=("file", "remote", "cli"))
    parser.add_argument("-n", "-servicename")
    parser.add_argument("-config")
    parser.add_argument("-server")
    parser.add_argument("-version", default="stable")
    parser.add_argument("-installdir")
    parser.add_argument("-proxy", "-p")
    parser.add_argument("-githubproxy", "-ghp")
    for name, short in (
        ("update", "u"),
        ("uninstall", "x"),
        ("useproxy", "up"),
        ("usegithubproxy", "ughp"),
    ):
        parser.add_argument("-" + name, "-" + short, action="store_true")
    for name in ("check", "offline", "nopause"):
        parser.add_argument("-" + name, action="store_true")
    args, unknown = parser.parse_known_args(
        [arg.lower() if arg.startswith("-") else arg for arg in raw[:split]]
    )
    if unknown and args.c != "cli":
        raise Problem("无法识别独立安装选项，请执行 install.cmd official -Help。")
    args.native = unknown + rest
    if args.n is not None and (
        not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,63}", args.n)
        or args.n.casefold() == "easytiercontrol"
        or re.fullmatch(r"(?:con|aux|prn|nul|com\d|lpt\d)", args.n, re.I)
    ):
        raise Problem("请指定独立服务名，禁止操作 EasyTierControl。")
    args.service = args.n or (DEFAULT_SERVICE if args.c or args.uninstall or args.update else None)
    if sum(map(bool, (args.c, args.uninstall, args.update))) > 1 or (
        args.n and not (args.c or args.uninstall or args.update)
    ):
        raise Problem("请只选择安装、更新或卸载其中一个操作。")
    if (
        args.native
        and args.c != "cli"
        or args.config
        and args.c != "file"
        or args.server
        and args.c != "remote"
    ):
        raise Problem("配置参数与 File、Remote 或 CLI 类型不符。")
    if args.useproxy and not args.proxy:
        args.proxy = "http://127.0.0.1:7890"
    if args.usegithubproxy and not args.githubproxy:
        args.githubproxy = "https://ghfast.top/"
    if args.proxy and args.githubproxy:
        raise Problem("仅能选择一种代理。")
    for value in (args.proxy, args.githubproxy):
        if value:
            uri = urlsplit(value)
            if (
                uri.scheme not in ("http", "https")
                or not uri.hostname
                or uri.username
                or uri.query
                or uri.fragment
            ):
                raise Problem("代理地址无效，须为 HTTP(S) URL 且不含账号。")
    args.version = args.version.lower()
    if args.version not in ("stable", "latest"):
        if args.version[:1].isdigit():
            args.version = "v" + args.version
        if release.version(args.version) < release.version(release.BASE):
            raise Problem("版本低于项目支持的基线。")
        if args.offline and args.version != release.BASE:
            raise Problem("离线安装只支持随附版本。")
    return args


def target(args, programs):
    default = (
        programs / "EasyTierStandalone" / args.service if args.service else programs / "EasyTier"
    )
    path = Path(args.installdir or default)
    control = programs / "EasyTierControl"
    if (
        not path.is_absolute()
        or path.parent == path
        or any(ch in str(path) for ch in ";%")
        or str(path).startswith("\\")
        or path.resolve() != path
        or path.is_relative_to(control)
        or control.is_relative_to(path)
        or (args.service and path != default)
        or (not args.service and path.is_relative_to(programs / "EasyTierStandalone"))
    ):
        raise Problem("安装目录冲突。自定义目录仅适用于独立二进制安装。")
    return path


def options(args):
    if args.c == "file":
        if not args.config and args.check:
            raise Problem("File 预检需要 -Config 指定 .toml 文件。")
        value = args.config or input("本机 TOML 文件路径 ").strip('"')
        source = Path(value).resolve()
        if source.suffix.lower() != ".toml" or not source.is_file():
            raise Problem("请选择现有的 EasyTier .toml 文件。")
        return ["--config-file", str(source)]
    if args.c == "remote":
        if not args.server and args.check:
            raise Problem("Remote 预检需要 -Server 指定配置服务器。")
        value = args.server or input("管理服务器 URL 或用户名 ").strip()
        if not value or value.startswith("-") or any(c.isspace() for c in value):
            raise Problem("请输入有效的配置服务器地址或用户名。")
        return ["--config-server", value]
    if args.c == "cli":
        if not args.native:
            raise Problem("请在 CLI 后提供原生参数，例如 --ipv4 10.9.0.2。")
        for token in args.native:
            if token.startswith("-c") or token.partition("=")[0] in (
                "--config-file",
                "--config-dir",
                "--credential-file",
                "--state-dir",
                "--file-log-dir",
            ):
                raise Problem("服务文件参数请使用 File 配置模式。")
    return args.native


def archive(args, temp):
    if args.offline or args.version == release.BASE:
        pkg = release.baseline("windows")
        return pkg, ROOT / "vendor" / "easytier" / pkg.tag / pkg.name
    opener = build_opener(
        ProxyHandler({"https": args.proxy}) if args.proxy else ProxyHandler(),
        release.GithubRedirects(),
    )

    # Metadata and SHA-256 always come from GitHub, even with a mirror.
    url = release.API
    if args.version not in ("latest", "stable"):
        url = url.removesuffix("latest") + "tags/" + args.version
    with opener.open(
        Request(url, headers={"User-Agent": "EasyTierControl"}), timeout=20
    ) as response:
        pkg = release.parse_release("windows", json.loads(response.read(4 * 1024 * 1024)))
    if args.version not in ("latest", "stable") and pkg.tag != args.version:
        raise Problem("官方版本响应与请求不一致。")
    url = (args.githubproxy.rstrip("/") + "/" if args.githubproxy else "") + pkg.url
    path = temp / pkg.name
    with (
        opener.open(Request(url, headers={"User-Agent": "EasyTierControl"}), timeout=20) as src,
        path.open("xb") as out,
    ):
        deadline = time.monotonic() + 180
        for data in iter(lambda: src.read(1024 * 1024), b""):
            if out.tell() + len(data) > pkg.size or time.monotonic() > deadline:
                raise Problem("下载超过预期大小或超时。")
            out.write(data)
    return pkg, path


def service_image(name):
    import winreg

    try:
        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE, "SYSTEM\\CurrentControlSet\\Services\\" + name
        ) as k:
            return winreg.QueryValueEx(k, "ImagePath")[0]
    except FileNotFoundError:
        return None


def service(command, name, *extra, check=True):
    exe = Path(os.environ["SystemRoot"]) / "System32/sc.exe"
    return subprocess.run(
        [str(exe), command, name, *extra], capture_output=True, timeout=30, check=check
    ).stdout


def wait_service(name, state):
    for _ in range(100):
        if re.search(
            rb":\s+" + str(state).encode() + rb"\s+(?:RUNNING|STOPPED)\b", service("query", name)
        ):
            return
        time.sleep(0.2)
    raise Problem("服务状态等待超时，请检查服务配置。")


def stop(name):
    if re.search(rb":\s+1\s+STOPPED\b", service("query", name)):
        return False
    service("stop", name)
    wait_service(name, 1)
    return True


def register_path(home, custom):
    if not custom:
        original = commands._machine_path()
        if commands._normalize(str(home)) not in {
            commands._normalize(s) for s in original.split(";")
        }:
            commands._machine_path((original, original.rstrip(";") + ";" + str(home)))
        return
    # Custom folders may be writable by the user. Never expose one on the machine PATH.
    import winreg

    with winreg.OpenKey(
        winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_READ | winreg.KEY_SET_VALUE
    ) as key:
        try:
            original, kind = winreg.QueryValueEx(key, "Path")
        except FileNotFoundError:
            original, kind = "", winreg.REG_EXPAND_SZ
        if kind not in (winreg.REG_SZ, winreg.REG_EXPAND_SZ):
            raise Problem("用户 Path 类型不受支持。")
        new = (original + ";" if original else "") + str(home)
        if len(new) > 32766:
            raise Problem("用户 Path 过长。")
        if commands._normalize(str(home)) not in {
            commands._normalize(s) for s in original.split(";")
        }:
            winreg.SetValueEx(key, "Path", 0, kind, new)
            ctypes.windll.user32.SendMessageTimeoutW(
                0xFFFF, 0x001A, 0, "Environment", 2, 2000, None
            )


def private_config(home, source):
    folder = home / ("config-" + uuid.uuid4().hex)
    folder.mkdir()
    exe = Path(os.environ["SystemRoot"]) / "System32/icacls.exe"
    subprocess.run(
        [
            str(exe),
            str(folder),
            "/inheritance:r",
            "/grant:r",
            "*S-1-5-18:(OI)(CI)(F)",
            "*S-1-5-32-544:(OI)(CI)(F)",
        ],
        capture_output=True,
        timeout=15,
        check=True,
    )
    path = folder / "network.toml"
    write(path, Path(source).read_bytes())
    return path


def install(args, home, opts):
    name = args.service
    marker = home / ".easytier-standalone"
    exe = home / "easytier-core.exe"
    image = service_image(name) if name else None
    if marker.is_symlink():
        raise Problem("拒绝链接目录。")
    previous = read(marker) if marker.is_file() else {}
    if home.exists() and (previous.get("owner") != OWNER or previous.get("service") != name):
        raise Problem("已有同名目录，不接管。")
    if name and (args.update or args.uninstall):
        if (
            not image
            or not previous
            or not image.startswith(f'"{exe}" ')
            or (hashlib.sha256(image.encode()).hexdigest() != previous.get("image"))
        ):
            raise Problem("未找到本入口创建的匹配服务。")
    elif image is not None:
        raise Problem("已存在同名服务，请选择其他名称。")
    if args.uninstall:
        running = stop(name)
        try:
            service("delete", name)
        except (OSError, subprocess.SubprocessError):
            if running:
                service("start", name)
            raise
        print("已移除独立服务，保留原文件", home)
        return
    with tempfile.TemporaryDirectory(prefix="et-binaries-") as folder:
        pkg, source = archive(args, Path(folder))
        raw = release.read_archive(pkg, source)
        with zipfile.ZipFile(io.BytesIO(raw)) as z:
            files = {filename: z.read(key) for key, filename in pkg.archive_members(z).items()}
        retired = [
            name
            for name in release.WINDOWS_LEGACY
            if name not in files and name in previous.get("files", {})
        ]
        for filename in [*files, *retired]:
            saved = home / filename
            if (
                saved.is_symlink()
                or saved.exists()
                and (
                    saved.resolve() != saved
                    or saved.stat().st_nlink != 1
                    or hashlib.sha256(saved.read_bytes()).hexdigest()
                    != previous.get("files", {}).get(filename)
                )
            ):
                raise Problem("发现非本工具创建的程序文件，已停止。")
        if not previous:
            home.mkdir(parents=True)
            save(marker, {"owner": OWNER, "service": name, "files": {}})
        started = False
        created = False
        replaced = []
        with tempfile.TemporaryDirectory(dir=home) as scratch:
            backup = Path(scratch)
            running = args.update and stop(name)
            try:
                for filename in [*files, *retired]:
                    dest = home / filename
                    old = backup / filename
                    if dest.exists():
                        dest.rename(old)
                    replaced.append((dest, old))
                    if filename in files:
                        with dest.open("xb") as output:
                            output.write(files[filename])
                if args.c:
                    if args.c == "file":
                        opts = ["--config-file", str(private_config(home, opts[1]))]
                    image = f'"{exe}" ' + subprocess.list2cmdline(opts)
                    service("create", name, "binPath=", image, "start=", "auto")
                    created = True
                    # Scope recovery to this exact service instead of a global scheduled task.
                    service(
                        "failure", name, "reset=", "86400", "actions=", "restart/5000/restart/30000"
                    )
                if created or running:
                    service("start", name)
                    started = True
                    wait_service(name, 4)
                if not name:
                    register_path(home, bool(args.installdir))
                save(
                    marker,
                    {
                        "owner": OWNER,
                        "service": name,
                        "version": pkg.tag,
                        "files": {k: hashlib.sha256(v).hexdigest() for k, v in files.items()},
                        "image": hashlib.sha256((image or "").encode()).hexdigest(),
                    },
                )
            except Exception:
                if started:
                    stop(name)
                if created:
                    service("delete", name)
                for dest, old in reversed(replaced):
                    dest.unlink(missing_ok=True)
                    if old.exists():
                        old.rename(dest)
                if running:
                    service("start", name)
                raise
        print("独立安装完成", pkg.tag, home)
        if args.c == "file":
            print("服务使用受保护的配置副本", opts[1])


def main(argv):
    args = parse(argv)
    home = target(args, Path(os.environ["ProgramFiles"]))
    opts = options(args)
    if args.check:
        base = release.baseline("windows")
        release.check_archive(base, ROOT / "vendor" / "easytier" / base.tag / base.name)
        print("独立模式预检通过", args.service or "二进制", args.c or "", home)
        return
    if not ctypes.windll.shell32.IsUserAnAdmin():
        raise Problem("独立模式安装需要管理员权限。")
    install(args, home, opts)


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except Problem as exc:
        sys.exit(str(exc))
    except (
        OSError,
        ValueError,
        subprocess.SubprocessError,
        argparse.ArgumentError,
        EOFError,
        KeyError,
        zipfile.BadZipFile,
    ):
        sys.exit("操作未完成，请检查参数、版本、网络、服务和目录权限。")
