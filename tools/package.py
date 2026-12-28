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
START = """# 填好后，在同一目录运行 sudo bash install.sh
# 必填：服务器公网 IPv4 或域名，不带协议、端口或空格。
PUBLIC_HOST=
# 可选：首次部署的管理员设备名。每台设备会得到独立 ZIP。
# ADMIN_DEVICES=admin-pc
# 只使用随包版本时去掉下一行的注释。
# OFFLINE=true
# 更多选项见 app/server.conf.example。已有站点保留当前配置和身份。
"""
H11 = "vendor/h11/h11-0.16.0-py3-none-any.whl"
CLIENT_FILES = [
    "vendor/easytier/windows/official.ps1",
    "vendor/easytier/windows/standalone.py",
    "vendor/easytier/windows/README.md",
    "deploy/windows_commands.py",
    "deploy/windows_etctl.ps1",
    "skills/easytier-status/SKILL.md",
    "skills/easytier-status/scripts/check.cmd",
    "deploy/windows_preflight.py",
    "install.cmd",
    "install.ps1",
    PYZIP,
    "vendor/python/LICENSE.txt",
    "vendor/python/README.md",
    "lab/wincheck.py",
]
COMMON = [
    "VERSION",
    "deploy/upgrade.py",
    "release.py",
    "deploy/join.py",
    "client.conf.example",
    "docs/deploy.md",
    "lab/renewal.py",
    "vendor/easytier/LICENSE",
    "vendor/easytier/README.md",
    "vendor/easytier/v2.7.2/SHA256SUMS",
    "deploy/agent.py",
    "deploy/authority.py",
    "deploy/config.py",
    "deploy/firewall.py",
    "deploy/platform_ops.py",
    "deploy/setup.py",
    "deploy/winservice.py",
]


def payload(osname, prefill, server=True):
    pkg = release.baseline(osname)
    binary = f"vendor/easytier/{pkg.tag}/{pkg.name}"
    release.check_archive(pkg, ROOT / binary)
    names = COMMON + [binary]
    if osname == "linux":
        names += [
            "deploy/linux_commands.py",
            "deploy/linux_etctl.sh",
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
                H11,
                "vendor/h11/LICENSE.txt",
                "vendor/h11/README.md",
                "tools/package.py",
                "tools/server-install.sh",
                "deploy/desk.py",
                "deploy/admission.py",
                "deploy/admin_packages.py",
                "deploy/local_admin.py",
                "deploy/inventory.py",
                "deploy/etctl.py",
                "deploy/terminal.py",
                "deploy/desk/index.html",
                "deploy/desk/style.css",
                "deploy/desk/desk.js",
            ]
    else:
        if hashlib.sha256((ROOT / PYZIP).read_bytes()).hexdigest() != PYHASH:
            raise ValueError("Python archive mismatch")
        names += CLIENT_FILES
    entries = {}
    for name in names:
        p = ROOT / name
        if p.is_symlink() or p.resolve() != p:
            raise ValueError("unexpected link " + name)
        data = p.read_bytes()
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
        config.server(prefill)
        # Use only known, validated parameters; never copy comments or unrelated files.
        cleaned = "\n".join(
            line
            for line in prefill.read_text(encoding="utf-8-sig").splitlines()
            if line and line.partition("=")[0] in config.SERVER_FIELDS
        )
        entries[PREFIX + "server.conf"] = (cleaned + "\n").encode()
    return entries


def write_zip_item(archive, name, value):
    # A timestamp-only change must not invalidate every deployed site ZIP.
    item = zipfile.ZipInfo(name)
    item.create_system = 3
    item.external_attr = (0o100700 if name.endswith(".sh") else 0o100600) << 16
    item.compress_type = zipfile.ZIP_STORED if name.endswith(".zip") else zipfile.ZIP_DEFLATED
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
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        if prefill is None:
            # Exercise the same validation the installed updater runs before staging.
            upgrade.validate_zip(
                path, upgrade.Control(upgrade.version(ROOT), digest, path.stat().st_size)
            )
        os.replace(path, out / SERVER_NAME)
    line = f"{digest}  {SERVER_NAME}"
    config.write(out / (SERVER_NAME + ".sha256"), line + "\n")
    return line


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
                    obj = zipfile.ZipInfo(k)
                    obj.compress_type = (
                        zipfile.ZIP_STORED if k.endswith(".zip") else zipfile.ZIP_DEFLATED
                    )
                    archive.writestr(obj, v)
            with zipfile.ZipFile(dst) as archive:
                if archive.namelist() != list(items) or any(
                    archive.read(k) != v for k, v in items.items()
                ):
                    raise ValueError("incorrect ZIP contents")
        digest = hashlib.sha256(dst.read_bytes()).hexdigest()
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
