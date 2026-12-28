"""Publish Windows shell commands without putting service code or DLLs on PATH."""

import ctypes
import hashlib
import ntpath
import os
import subprocess
from pathlib import Path

from config import LOOPBACK, VERSION, Problem, read, save, write

ENVIRONMENT = r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"
TOOLS = (
    "easytier-core.exe",
    "easytier-cli.exe",
    "easytier-web.exe",
    "easytier-web-embed.exe",
    "Packet.dll",
    "wintun.dll",
    "WinDivert64.sys",
)
CONTROL_SCRIPT = "windows_etctl.ps1"


def _machine_path(replace=None):
    import winreg

    access = winreg.KEY_READ | (winreg.KEY_SET_VALUE if replace else 0)
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, ENVIRONMENT, 0, access) as key:
        value, kind = winreg.QueryValueEx(key, "Path")
        if kind not in (winreg.REG_SZ, winreg.REG_EXPAND_SZ):
            raise Problem("系统 Path 类型不受支持。")
        if replace:
            before, after = replace
            if value != before:
                raise Problem("系统 Path 已被其他程序修改，请重试。")
            if len(after) > 32766:
                raise Problem("添加后系统 Path 过长。")
            # Preserve REG_EXPAND_SZ and literal %SystemRoot% etc. Never use setx.
            winreg.SetValueEx(key, "Path", 0, kind, after)
    if replace:
        ctypes.windll.user32.SendMessageTimeoutW(0xFFFF, 0x001A, 0, "Environment", 2, 2000, None)
    return value


def _normalize(value):
    return ntpath.normcase(ntpath.normpath(ntpath.expandvars(value.strip().strip('"'))))


def _conflict(name, paths, own):
    for entry in paths:
        folder = Path(os.path.expandvars(entry.strip().strip('"')))
        if (
            not folder.is_absolute()
            or str(folder).startswith("\\\\")
            or _normalize(str(folder)) == _normalize(str(own))
        ):
            continue
        # Check names only. Never run commands from the caller's PATH.
        if any(
            os.path.lexists(folder / (name + ext))
            for ext in (".exe", ".com", ".cmd", ".bat", ".ps1")
        ):
            return True
    return False


def _allow_execution(folder):
    # Private installation files, including the service's own bin/, retain their ACL.
    # Only this separate copy of public upstream utilities is user-readable.
    exe = Path(os.environ["SystemRoot"]) / "System32" / "icacls.exe"
    subprocess.run(
        [str(exe), str(folder), "/grant:r", "*S-1-5-32-545:(OI)(CI)(RX)"],
        capture_output=True,
        check=True,
        timeout=15,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def _wrappers():
    yield (
        "etctl",
        (
            '@echo off\r\nsetlocal DisableDelayedExpansion\r\nset "PSModulePath="\r\n'
            'set "ET_PS=%SystemRoot%\\System32\\WindowsPowerShell\\v1.0\\powershell.exe"\r\n'
            'if exist "%SystemRoot%\\Sysnative\\WindowsPowerShell\\v1.0\\powershell.exe" '
            'set "ET_PS=%SystemRoot%\\Sysnative\\WindowsPowerShell\\v1.0\\powershell.exe"\r\n'
            '"%ET_PS%" -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%~dp0windows_etctl.ps1" %*\r\n'
            "exit /b %errorlevel%\r\n"
        ).encode("ascii"),
    )
    for name, exe, args in (
        ("easytier-cli", "easytier-cli", ""),
        ("easytier-core", "easytier-core", ""),
        ("easytier-web", "easytier-web", ""),
        ("easytier-web-embed", "easytier-web-embed", ""),
        ("et-biz", "easytier-cli", f"-p 127.0.0.1:{LOOPBACK['BIZ']} "),
        ("et-mgmt", "easytier-cli", f"-p 127.0.0.1:{LOOPBACK['MGMT']} "),
    ):
        yield (
            name,
            (
                "@echo off\r\nsetlocal DisableDelayedExpansion\r\n"
                f'"%~dp0tools\\{exe}.exe" {args}%*\r\nexit /b %errorlevel%\r\n'
            ).encode("ascii"),
        )


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def sync(home: Path, *, remove=False):
    """Operate under the installer lock. No changes to user profiles or credentials."""
    folder = home / "commands"
    tools = folder / "tools"
    manifest = home / "windows-commands.json"
    for path in (manifest, folder, tools):
        if path.is_symlink() or path.resolve() != path:
            raise Problem("系统命令目录包含重定向路径，拒绝修改。")
    if manifest.exists():
        record = read(manifest)
        if record.get("owner") != VERSION or not isinstance(record.get("files"), dict):
            raise Problem("系统命令记录不属于本项目。")
    elif remove:
        return []
    elif folder.exists():
        raise Problem("已有同名 commands 目录，不接管。")
    else:
        record = dict(owner=VERSION, files={}, added=False)
    original = _machine_path()
    entries = original.split(";")
    own = _normalize(str(folder))
    exists = any(_normalize(p) == own for p in entries)
    notices = []
    wrappers = dict(_wrappers())
    files = {name + ".cmd": data for name, data in wrappers.items()}
    files.update({"tools/" + name: None for name in TOOLS})
    files[CONTROL_SCRIPT] = (
        Path(__file__).with_name(CONTROL_SCRIPT).read_bytes() if not remove else False
    )
    # Never replace another tool's command or publish unknown content on PATH.
    expected = {folder / f for f in files} | {tools}
    for directory in (folder, tools):
        if (
            directory.exists()
            and any(p not in expected for p in directory.iterdir())
            and not remove
        ):
            raise Problem("系统命令目录含未知文件，已停止注册。")
    owned = record["files"]
    if not remove:
        paths = entries + os.environ.get("PATH", "").split(";")
        legacy = ("Packet.dll", "WinDivert64.sys")
        if not any((home / "bin" / name).exists() for name in legacy):
            for name in legacy:
                files["tools/" + name] = False
        for name in wrappers:
            if _conflict(name, paths, folder):
                files[name + ".cmd"] = False
                notices.append("保留已有命令 " + name + "。")
        # Older installs omitted one or both web utilities. Keep all other commands usable.
        for name in ("easytier-web", "easytier-web-embed"):
            if not (home / "bin" / (name + ".exe")).is_file():
                files[name + ".cmd"] = False
                files["tools/" + name + ".exe"] = False
                notices.append("旧安装缺少 " + name + "，更新后即可使用。")
        tools.mkdir(parents=True, exist_ok=True)
        save(manifest, record)
    if remove and record["added"] and str(folder) in entries:
        entries.remove(str(folder))
        _machine_path((original, ";".join(entries)))
        record["added"] = False
        save(manifest, record)
    ready = []
    for rel, content in files.items():
        path = folder / rel
        if os.path.lexists(path):
            if (
                path.is_symlink()
                or path.resolve() != path
                or not path.is_file()
                or _digest(path.read_bytes()) != owned.get(rel)
            ):
                if not remove:
                    raise Problem("命令文件已被替换，已停止注册 " + path.name)
                notices.append("保留已替换的文件 " + path.name)
                continue
        if remove or content is False:
            path.unlink(missing_ok=True)
            owned.pop(rel, None)
            continue
        if content is None:
            content = (home / "bin" / path.name).read_bytes()
        elif rel.endswith(".cmd"):
            ready.append(path.stem)
        digest = _digest(content)
        if not path.exists() or digest != owned.get(rel):
            write(path, content)
            owned[rel] = digest
            save(manifest, record)
    if remove:
        for directory in (tools, folder):
            if directory.is_dir() and not any(directory.iterdir()):
                directory.rmdir()
        manifest.unlink(missing_ok=True)
        return notices
    _allow_execution(folder)
    if not exists:
        # The installer's own path is always a single literal entry appended last.
        modified = original + (";" if original else "") + str(folder)
        _machine_path((original, modified))
        record["added"] = True
        save(manifest, record)
    if ready:
        notices.append("请重新打开终端使用 " + "、".join(ready))
        if "etctl" in ready:
            notices.append("输入 etctl 打开中文菜单，1 业务网，2 管理网，6 更新，7 回退，8 卸载。")
    return notices
