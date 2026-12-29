"""Optional Ubuntu command aliases. Called under the installer's exclusive lock."""

import hashlib
import os
import shlex
import stat
import tempfile
from pathlib import Path

from config import LOOPBACK, VERSION, Problem, read, save

BIN = Path("/usr/local/bin")


def _commands(home):
    cli = home / "bin/easytier-cli"
    yield "easytier-cli", cli, ()
    yield "easytier-core", home / "bin/easytier-core", ()
    for name, rpc in (("et-biz", "BIZ"), ("et-mgmt", "MGMT")):
        yield name, cli, ("-p", f"127.0.0.1:{LOOPBACK[rpc]}")
    yield "etctl", cli, ()


def _launcher(home, role, name, target, args):
    if name == "etctl":
        admin = str(home / "app/etctl.py") if role == "server" else ""
        template = Path(__file__).with_name("linux_etctl.sh").read_text(encoding="utf-8")
        return (
            template.replace("@BUSINESS@", f"127.0.0.1:{LOOPBACK['BIZ']}")
            .replace("@MANAGEMENT@", f"127.0.0.1:{LOOPBACK['MGMT']}")
            .replace("@RUNNER@", shlex.quote(str(home / "app/maintenance/deploy/setup.py")))
            .replace("@CLI@", shlex.quote(str(target)))
            .replace("@ADMIN@", shlex.quote(admin))
        ).encode()
    command = shlex.join([str(target), *args])
    return (
        "#!/bin/sh\n# EasyTier Control\n"
        f"if [ ! -x {shlex.quote(str(target))} ]; then\n"
        f"    echo '请用 sudo {name} 运行，并确认 EasyTier Control 已安装。' >&2\n"
        "    exit 126\nfi\n"
        f'exec {command} "$@"\n'
    ).encode()


def _search_dirs(search, directory):
    if search is None:
        # The original PATH is only consulted for conflicts, never for execution.
        search = "/usr/local/sbin:/usr/sbin:/usr/bin:/sbin:/bin:/snap/bin".split(":")
        for var in ("PATH", "ETCTL_INSTALL_PATH"):
            search.extend(os.environ.get(var, "").split(os.pathsep))
    return {p.resolve() for p in map(Path, search) if p.is_absolute()} - {directory}


def _stamp(path, home, target, args):
    # Original releases used 0700 scripts for et-{biz,mgmt} and symlinks otherwise.
    # Only migrate an exact match with its old inode/ctime in our private manifest.
    info = path.lstat()
    stamp = [str(path), info.st_dev, info.st_ino, info.st_ctime_ns]
    if stat.S_ISLNK(info.st_mode):
        old_target = home / "app/etctl.py" if path.name == "etctl" else target
        return stamp if not args and path.readlink() == old_target else None
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 65536:
        return None
    body = path.read_bytes()
    if args:
        command = shlex.join([str(target), *args])
        if body == f'#!/bin/sh\n# EasyTier Control\nexec {command} "$@"\n'.encode():
            return stamp
    return stamp + [hashlib.sha256(body).hexdigest()]


def _publish(path, body, replacing):
    # A shell completes "sudo <name>" before privilege elevation. Publish only the
    # small launcher, never chmod or dereference the private installation target.
    with tempfile.TemporaryDirectory(dir=path.parent, prefix=".et-command-") as tmp:
        staged = Path(tmp) / "launcher"
        staged.write_bytes(body)
        staged.chmod(0o755)
        if replacing:
            os.replace(staged, path)
        else:
            os.link(staged, path)  # Refuse a concurrently created, unowned entry.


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
            directory.chmod(0o755)  # The installation umask is 077.
        info = directory.stat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o022:
            return ["命令目录权限或所有者不符合要求，已跳过系统命令。"]
        others = () if remove else _search_dirs(search, directory)
    except (OSError, ValueError, RuntimeError, AttributeError):
        return ["无法检查命令目录或归属记录，已跳过系统命令。"]

    notices = []
    ready = []
    for name, target, args in _commands(home):
        path = directory / name
        try:
            stamp = None
            exists = os.path.lexists(path)
            if exists:
                stamp = _stamp(path, home, target, args) if name in entries else None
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
            body = _launcher(home, role, name, target, args)
            if not stamp or stamp[-1] != hashlib.sha256(body).hexdigest():
                _publish(path, body, replacing=exists)
                stamp = _stamp(path, home, target, args)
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
    if "etctl" in ready:
        notices.append("运行 sudo etctl 打开菜单，1 业务网，2 管理网，6 更新，7 回退，8 卸载。")
        if role == "server":
            notices.append("服务器菜单 9 可检查业务网配置，密钥不一致时按提示确认修复。")
    if (
        ready
        and directory == BIN
        and not Path("/usr/share/bash-completion/completions/sudo").is_file()
    ):
        notices.append("如需 sudo 后按 Tab 补全，请安装 bash-completion 并重新登录终端。")
    return notices
