"""Optional Ubuntu command aliases. Called under the installer's exclusive lock."""

import os
import shlex
import stat
from pathlib import Path

from config import LOOPBACK, VERSION, Problem, read, save

BIN = Path("/usr/local/bin")


def _commands(home, role):
    cli = home / "bin/easytier-cli"
    yield "easytier-cli", cli, None
    yield "easytier-core", home / "bin/easytier-core", None
    for name, rpc in (("et-biz", "BIZ"), ("et-mgmt", "MGMT")):
        command = shlex.join([str(cli), "-p", f"127.0.0.1:{LOOPBACK[rpc]}"])
        yield name, cli, f'#!/bin/sh\n# EasyTier Control\nexec {command} "$@"\n'.encode()
    if role == "server":
        yield "etctl", home / "app/etctl.py", None


def _search_dirs(search, directory):
    if search is None:
        # The original PATH is only consulted for conflicts, never for execution.
        search = "/usr/local/sbin:/usr/sbin:/usr/bin:/sbin:/bin:/snap/bin".split(":")
        for var in ("PATH", "ETCTL_INSTALL_PATH"):
            search.extend(os.environ.get(var, "").split(os.pathsep))
    return {p.resolve() for p in map(Path, search) if p.is_absolute()} - {directory}


def _stamp(path, target, body):
    # Content alone does not establish ownership: a replacement may point to the same file.
    info = path.lstat()
    if body is None:
        if not stat.S_ISLNK(info.st_mode) or path.readlink() != target:
            return None
    elif not stat.S_ISREG(info.st_mode) or info.st_size != len(body) or path.read_bytes() != body:
        return None
    return [str(path), info.st_dev, info.st_ino, info.st_ctime_ns]


def _create(path, target, body):
    if body is None:
        path.symlink_to(target)
    else:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "wb") as out:
            out.write(body)
            out.flush()
            os.fchmod(fd, 0o700)


def sync(home: Path, role: str, *, remove=False, directory=BIN, search=None) -> list[str]:
    """Never claim existing entries, including dangling links and non-executable files."""
    if directory == BIN and home != Path("/opt/easytier-control"):
        return []
    manifest = home / "linux-commands.json"
    try:
        if manifest.is_symlink() or directory.resolve() != directory:
            return ["命令目录或归属记录路径含重定向，已跳过系统命令。"]
        if manifest.exists():
            record = read(manifest)
            if record.get("owner") != VERSION or not isinstance(record.get("entries"), dict):
                return ["命令归属记录不属于本项目，已跳过系统命令。"]
            entries = record["entries"]
        elif remove:
            return []
        else:
            entries = {}
        if not directory.exists() and not remove:
            directory.mkdir(mode=0o755)
        info = directory.stat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o022:
            return ["命令目录权限或所有者不符合要求，已跳过系统命令。"]
        others = () if remove else _search_dirs(search, directory)
    except (OSError, ValueError, RuntimeError, AttributeError):
        return ["无法检查命令目录或归属记录，已跳过系统命令。"]

    notices = []
    ready = []
    for name, target, body in _commands(home, role):
        path = directory / name
        try:
            exists = os.path.lexists(path)
            if exists:
                stamp = _stamp(path, target, body) if name in entries else None
                if not stamp or stamp != entries.get(name):
                    if not remove or name in entries:
                        notices.append(f"保留已有或已替换的命令 {path}。")
                    entries.pop(name, None)
                    continue
            conflict = next((p / name for p in others if os.path.lexists(p / name)), None)
            if remove or conflict or not target.is_file() or not os.access(target, os.X_OK):
                if exists:
                    path.unlink()
                entries.pop(name, None)
                if not remove:
                    detail = f"已有 {str(conflict)!r}" if conflict else f"缺少可执行文件 {target}"
                    notices.append(f"跳过 {name}，{detail}。")
                continue
            if not exists:
                _create(path, target, body)
                stamp = _stamp(path, target, body)
            if stamp:
                entries[name] = stamp
                ready.append(name)
        except OSError:
            notices.append(f"无法处理命令 {name}，请检查 {path}。")
    try:
        if entries:
            save(manifest, dict(owner=VERSION, entries=entries))
        else:
            manifest.unlink(missing_ok=True)
    except (OSError, Problem):
        notices.append("无法保存命令归属记录，卸载时请核对命令目录。")
    if ready:
        notices.append("系统命令已就绪，请用 sudo 运行 " + "、".join(ready))
    return notices
