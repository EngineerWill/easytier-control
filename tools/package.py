"""Build allow-listed release packages. Never include a real device enrollment."""

import argparse
import hashlib
import io
import os
import sys
import tarfile
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "deploy")]
import config  # noqa: E402
import upgrade  # noqa: E402

import release  # noqa: E402

PYZIP = "vendor/python/python-3.14.11-embed-amd64.zip"
PYHASH = "52b9775fe08eb7344068fb2ea161482cd78fdccbbe921603271cd60aaaec5964"
PREFIX = "easytier-control/"
SERVER_NAME = "EasyTier-Server.zip"
START = f"""# 填好后，在同一目录运行 sudo bash install.sh
# 必填：服务器公网 IPv4 或域名，不带协议、端口或空格。
PUBLIC_HOST=
# 可选：首次部署的管理员设备名。每台设备会得到独立 ZIP。
# ADMIN_DEVICES={config.SERVER_DEFAULTS["ADMIN_DEVICES"]}
# 仅在首次部署前自定义网段。两张网须互不重叠，并避开本机、局域网和旧网路由。
# MGMT_CIDR={config.SERVER_DEFAULTS["MGMT_CIDR"]}
# BUSINESS_CIDR={config.SERVER_DEFAULTS["BUSINESS_CIDR"]}
# 已有站点用 sudo bash install.sh update 更新程序，保留原网段和设备身份。
# 只使用随包版本时去掉下一行的注释。
# OFFLINE=true
# 更多选项见 app/server.conf.example。
"""
H11 = "vendor/h11/h11-0.16.0-py3-none-any.whl"
CLIENT_FILES = [
    "vendor/easytier/windows/official.ps1",
    "vendor/easytier/windows/standalone.py",
    "vendor/easytier/windows/README.md",
    *upgrade.WIN_FILES,
    "skills/easytier-status/SKILL.md",
    "skills/easytier-status/scripts/check.cmd",
    "install.cmd",
    "install.ps1",
    PYZIP,
    "vendor/python/LICENSE.txt",
    "vendor/python/README.md",
    "lab/wincheck.py",
]
COMMON = [
    *upgrade.RUN_FILES,
    "client.conf.example",
    "docs/deploy.md",
    "vendor/easytier/LICENSE",
    "vendor/easytier/README.md",
    f"vendor/easytier/{release.BASE}/SHA256SUMS",
]
EXAMPLES = {
    "server.conf.example": {"PUBLIC_HOST": "", **config.SERVER_DEFAULTS},
    "client.conf.example": {
        "SERVER_HOST": "",
        "DEVICE_NAME": "",
        "OFFLINE": "false",
        "ENROLLMENT_B64": "",
    },
}


def check_example(name, data):
    """A renamed or edited enrollment must never travel inside a generic bundle."""
    defaults = EXAMPLES[name]
    seen = set()
    for line in data.decode("utf-8-sig").splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        key, sep, value = line.partition("=")
        if not sep or key in seen or value.strip() != defaults.get(key):
            raise config.Problem(f"{name} 必须保留默认示例。请将站点配置另存到 .conf 文件。")
        seen.add(key)
    if seen != defaults.keys():
        raise config.Problem(f"{name} 缺少示例字段，请从项目中恢复完整模板。")


def server_profile(path):
    """Keep optional fields omitted. Only serialize values from the validated profile."""
    checked = config.server(path)
    fields = {}
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        key = line.partition("=")[0]
        if key not in config.SERVER_FIELDS:
            continue
        value = checked[key]
        if isinstance(value, list):
            value = ",".join(value)
        elif isinstance(value, bool):
            value = str(value).lower()
        fields[key] = value
    return "".join(f"{key}={value}\n" for key, value in fields.items()).encode()


def payload(osname, prefill, server=True):
    pkg = release.baseline(osname)
    binary = f"vendor/easytier/{pkg.tag}/{pkg.name}"
    names = COMMON + [binary]
    if osname == "linux":
        names += [
            *upgrade.LINUX_FILES,
            "install.sh",
            "server.conf.example",
            "lab/linux.py",
            "lab/gate.py",
            "lab/run-linux.sh",
        ]
        if server:
            names += [
                "lab/deployment.py",
                "lab/onboarding.py",
                "lab/managed.py",
                "lab/updates.py",
                H11,
                "vendor/h11/LICENSE.txt",
                "vendor/h11/README.md",
                *upgrade.SERVER_FILES,
            ]
    else:
        names += CLIENT_FILES
    entries = {}
    for name in names:
        p = ROOT / name
        if p.is_symlink() or p.resolve() != p:
            raise ValueError("unexpected link " + name)
        # Package exactly the bytes that passed verification.
        data = release.read_archive(pkg, p) if name == binary else p.read_bytes()
        if name in EXAMPLES:
            check_example(name, data)
        if name == PYZIP and hashlib.sha256(data).hexdigest() != PYHASH:
            raise ValueError("Python archive mismatch")
        if name == H11 and hashlib.sha256(data).hexdigest() != config.H11_SHA256:
            raise ValueError("h11 wheel mismatch")
        if name == "VERSION" or name.endswith(
            (".sh", ".py", ".example", ".md", ".html", ".css", ".js")
        ):
            data = data.replace(b"\r\n", b"\n")
        if name.endswith((".cmd", ".ps1")):
            data = data.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
        entries[PREFIX + name] = data
    if server and osname == "linux":
        entries.update(payload("windows", None, server=False))
    if prefill and osname == "linux":
        entries[PREFIX + "server.conf"] = server_profile(prefill)
    return entries


def write_zip_item(archive, name, value):
    # The large embedded archives are already compressed. Store the remaining
    # files verbatim too so zlib and zlib-ng generate byte-identical packages.
    item = zipfile.ZipInfo(name)
    item.create_system = 3
    item.external_attr = (0o100700 if name.endswith(".sh") else 0o100600) << 16
    item.compress_type = zipfile.ZIP_STORED
    archive.writestr(item, value)


def server_build():
    """Hash only the allow-listed sources, never operator settings or untracked files."""
    digest = hashlib.sha256()
    for key, value in sorted(payload("linux", None).items()):
        digest.update(key.encode() + b"\0" + hashlib.sha256(value).digest())
    return digest.hexdigest()


def server_zip(out, prefill=None):
    files = payload("linux", prefill)
    profile = files.pop(PREFIX + "server.conf", START.encode())
    contents = {
        "server.conf": profile,
        "install.sh": files[PREFIX + "tools/server-install.sh"],
        **{"app/" + k.removeprefix(PREFIX): v for k, v in files.items()},
    }
    # Existing clients already have a runtime. A normal control-only update sends
    # only these exact, platform-specific program bytes, never site information.
    for system in ("linux", "windows"):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as small:
            for name in upgrade.client_files(system):
                write_zip_item(small, upgrade.CONTROL + name, contents["app/" + name])
        contents["app/updates/" + system + ".zip"] = buf.getvalue()
    with tempfile.TemporaryDirectory(dir=out, prefix="stage-") as t:
        path = Path(t) / SERVER_NAME
        with zipfile.ZipFile(path, "w") as z:
            for key, value in contents.items():
                write_zip_item(z, "EasyTier-Server/" + key, value)
        with zipfile.ZipFile(path) as z:
            if len(z.namelist()) != len(contents) or any(
                z.read("EasyTier-Server/" + k) != data for k, data in contents.items()
            ):
                raise ValueError("server ZIP validation failed")
        digest = upgrade.digest(path)
        if prefill is None:
            # Exercise the same validation the installed updater runs before staging.
            upgrade.validate_zip(
                path, upgrade.Control(upgrade.version(ROOT), digest, path.stat().st_size)
            )
        os.replace(path, out / SERVER_NAME)
    line = f"{digest}  {SERVER_NAME}"
    config.write(out / (SERVER_NAME + ".sha256"), line + "\n")
    return line


def update_link(path):
    """One small, unpersonalized bootstrap for already-installed Windows/Linux clients."""
    files = {
        "Enable-Updates.cmd": (
            "@echo off\r\nsetlocal DisableDelayedExpansion\r\n"
            'if not exist "%~dp0app\\UPDATE-LINK" (\r\n'
            "  echo Please extract the entire package first.\r\n  pause\r\n  exit /b 2\r\n)\r\n"
            '"%~dp0app\\install.cmd" register-cli -Pause\r\n'
        ).encode("ascii"),
        "enable-updates.sh": (
            "#!/usr/bin/env bash\nset -euo pipefail\n"
            'root=$(cd -- "$(dirname -- "$0")" && pwd -P)\n'
            'test -f "$root/app/UPDATE-LINK"\n'
            'exec /bin/bash "$root/app/install.sh" register-cli\n'
        ).encode("ascii"),
        "app/UPDATE-LINK": b"1\n",
    }
    for name in (
        *upgrade.RUN_FILES,
        *upgrade.WIN_FILES,
        *upgrade.LINUX_FILES,
        "install.cmd",
        "install.ps1",
        "install.sh",
    ):
        src = ROOT / name
        if src.resolve() != src or not src.is_file():
            raise ValueError("unsafe link package source")
        raw = src.read_bytes().replace(b"\r\n", b"\n")
        if name.endswith((".cmd", ".ps1")):
            raw = raw.replace(b"\n", b"\r\n")
        files["app/" + name] = raw
    with zipfile.ZipFile(path, "w") as archive:
        for name, data in files.items():
            write_zip_item(archive, "EasyTier-Update-Setup/" + name, data)
    return upgrade.digest(path)


def client_base(path):
    # No server configuration, site grant, private keys or state files in the base ZIP.
    items = payload("windows", None, server=False)
    linux = payload("linux", None, server=False)
    items.update(linux)
    with zipfile.ZipFile(path, "w") as archive:
        for name, value in items.items():
            relative = name.removeprefix(PREFIX)
            if relative.endswith(".example") or (
                relative.startswith("lab/") and relative != "lab/renewal.py"
            ):
                continue
            if relative not in ("install.sh", "install.cmd", "install.ps1"):
                name = PREFIX + "payload/" + relative
            write_zip_item(archive, name, value)


def pack(out, osname, prefill=None):
    items = payload(osname, prefill)
    name = (
        "EasyTier-Control-Ubuntu-x64.tar.gz"
        if osname == "linux"
        else "EasyTier-Control-Windows-x64.zip"
    )
    with tempfile.TemporaryDirectory(dir=out, prefix="stage-") as t:
        if Path(t).resolve().parent != out.resolve() or not Path(t).name.startswith("stage-"):
            raise ValueError("unexpected staging path")
        dst = Path(t) / name
        if osname == "linux":
            with tarfile.open(dst, "w:gz", compresslevel=1) as archive:
                for f, data in items.items():
                    obj = tarfile.TarInfo(f)
                    obj.size = len(data)
                    obj.mode = 0o700 if f.endswith(".sh") else 0o600
                    archive.addfile(obj, io.BytesIO(data))
            with tarfile.open(dst, "r:gz") as archive:
                if archive.getnames() != list(items) or any(
                    archive.extractfile(k).read() != v for k, v in items.items()
                ):
                    raise ValueError("incorrect tarball contents")
        else:
            with zipfile.ZipFile(dst, "w") as archive:
                for k, v in items.items():
                    write_zip_item(archive, k, v)
            with zipfile.ZipFile(dst) as archive:
                if archive.namelist() != list(items) or any(
                    archive.read(k) != v for k, v in items.items()
                ):
                    raise ValueError("incorrect ZIP contents")
        digest = upgrade.digest(dst)
        os.replace(dst, out / name)
    return f"{digest}  {name}"


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--server-only", action="store_true", help="Build the one-step server ZIP only"
    )
    parser.add_argument("--prefill", type=Path, help="Validated server.conf for this server only")
    options = parser.parse_args()
    out = ROOT / "dist"
    out.mkdir(exist_ok=True)
    if out.resolve() != out:
        raise ValueError("unexpected dist path")
    checks = [server_zip(out, options.prefill)]
    if not options.server_only:
        checks.extend(pack(out, osname, options.prefill) for osname in ("linux", "windows"))
    config.write(out / "SHA256SUMS", "\n".join(checks) + "\n")
    print("\n".join(checks))
