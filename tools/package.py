"""Build allow-listed Ubuntu and Windows trial packages. Never include a device enrollment."""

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

import release  # noqa: E402

PYZIP = "vendor/python/python-3.14.11-embed-amd64.zip"
PYHASH = "52b9775fe08eb7344068fb2ea161482cd78fdccbbe921603271cd60aaaec5964"
PREFIX = "easytier-control/"
COMMON = [
    "release.py",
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


def payload(osname, prefill):
    pkg = release.baseline(osname)
    binary = f"vendor/easytier/{pkg.tag}/{pkg.name}"
    release.check_archive(pkg, ROOT / binary)
    names = COMMON + [binary]
    if osname == "linux":
        names += [
            "install.sh",
            "server.conf.example",
            "lab/linux.py",
            "lab/gate.py",
            "lab/run-linux.sh",
            "lab/deployment.py",
        ]
    else:
        if hashlib.sha256((ROOT / PYZIP).read_bytes()).hexdigest() != PYHASH:
            raise ValueError("Python archive mismatch")
        names += [
            "install.cmd",
            "install.ps1",
            PYZIP,
            "vendor/python/LICENSE.txt",
            "vendor/python/README.md",
            "lab/wincheck.py",
        ]
    entries = {}
    for name in names:
        p = ROOT / name
        if p.is_symlink() or p.resolve() != p:
            raise ValueError("unexpected link " + name)
        data = p.read_bytes()
        if name.endswith((".sh", ".py", ".example")):
            data = data.replace(b"\r\n", b"\n")
        if name.endswith((".cmd", ".ps1")):
            data = data.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
        entries[PREFIX + name] = data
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
    parser.add_argument("--prefill", type=Path, help="Validated server.conf for this server only")
    options = parser.parse_args()
    out = ROOT / "dist"
    out.mkdir(exist_ok=True)
    if out.resolve() != out:
        raise ValueError("unexpected dist path")
    checks = [pack(out, osname, options.prefill) for osname in ("linux", "windows")]
    config.write(out / "SHA256SUMS", "\n".join(checks) + "\n")
    print("\n".join(checks))
