"""Build private bootstrap ZIPs from the installed client base and existing grants only."""

import base64
import hashlib
import os
import re
import shutil
import ssl
import stat
import subprocess
import tempfile
import time
import zipfile
import zlib
from pathlib import Path, PurePosixPath

import config
from config import Problem

CLIENT = "easytier-control/client.conf"
ERRORS = (
    OSError,
    ValueError,
    KeyError,
    TypeError,
    AttributeError,
    RuntimeError,
    subprocess.SubprocessError,
    zipfile.BadZipFile,
    zipfile.LargeZipFile,
    zlib.error,
)


def _file(path):
    if path.resolve() != path.absolute() or (
        path.exists() and (not path.is_file() or path.stat().st_nlink != 1)
    ):
        raise Problem("专属包路径含链接或非常规文件。")
    return path.is_file()


def _digest(path):
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def _base(path):
    if not _file(path):
        raise Problem("缺少客户端基础包，请先更新服务器程序。")
    with zipfile.ZipFile(path) as z:
        seen = set()
        for item in z.infolist():
            name = item.filename.casefold()
            p = PurePosixPath(name)
            if (
                name in seen
                or "\\" in name
                or ":" in name
                or p.is_absolute()
                or ".." in p.parts
                or str(p) != name
                or stat.S_ISLNK(item.external_attr >> 16)
                or p.suffix in {".conf", ".json", ".key", ".pem", ".crt", ".p12", ".pfx"}
            ):
                raise Problem("客户端基础包混入配置或异常路径。")
            seen.add(name)
        if not all(
            "easytier-control/" + f in seen for f in ("install.cmd", "install.ps1", "install.sh")
        ):
            raise Problem("客户端基础包缺少安装入口。")
        if z.testzip() is not None:
            raise Problem("客户端基础包校验失败，请重新更新服务端。")
    return _digest(path)


def _verify_certs(bundle, browser, ca, stage):
    # Never put the password on the command line or print OpenSSL's output.
    pfx = stage / "browser.p12"
    config.write(pfx, base64.b64decode(bundle["browser"]["pfx"], validate=True))
    pem = subprocess.run(
        ["openssl", "pkcs12", "-in", str(pfx), "-clcerts", "-nodes", "-passin", "stdin"],
        input=(bundle["browser"]["password"] + "\n").encode(),
        check=True,
        capture_output=True,
        timeout=15,
    ).stdout.decode()
    cert = re.findall(r"-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----", pem, re.S)
    if len(cert) != 1 or config.fingerprint(cert[0]) != browser:
        raise Problem("管理员浏览器证书与设备登记不匹配。")
    tls = bundle["tls"]
    for content in (tls["client.crt"] + "\n" + tls["client.key"], pem):
        pair = stage / "pair.pem"
        config.write(pair, content)
        ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT).load_cert_chain(pair, password="")
        subprocess.run(
            ["openssl", "verify", "-purpose", "sslclient", "-CAfile", str(ca), str(pair)],
            check=True,
            capture_output=True,
            timeout=15,
        )


def _enrollment(data, folder):
    device = data / "devices" / folder.name
    conf = folder / "client.conf"
    if (
        not _file(conf)
        or not _file(device / "identity.json")
        or not _file(device / "authority.json")
    ):
        return None
    identity = config.read(device / "identity.json")
    auth = config.read(device / "authority.json")
    if identity["admin"] is not True or auth["enabled"] is not True:
        return None
    bundle, _ = config.client(conf)
    grant = bundle["grant"]
    if grant["expiry_unix"] <= time.time() or grant["credential_id"] != auth["active"]:
        return None  # Rotation invalidates the original one-device bootstrap.
    ca = data / "pki" / "ca.crt"
    if not (
        bundle["admin"]
        and auth["group"] == "admins"
        and identity["name"] == folder.name == bundle["name"]
        and identity["id"] == bundle["device"]
        and identity["ip"] == auth["address"] == bundle["ip"]
        and config.fingerprint(bundle["tls"]["client.crt"]) == auth["identity"]
        and _file(ca)
        and bundle["tls"]["ca.crt"] == ca.read_text(encoding="ascii")
    ):
        raise Problem("管理员专属配置与本站设备登记不匹配。")
    return bundle, identity["browser"], ca


def _owned(path, marker):
    if not _file(path):
        return b""
    with zipfile.ZipFile(path) as z:
        if z.comment.startswith(marker) and CLIENT in z.namelist():
            return z.comment
    raise Problem("已有同名文件不属于本项目，拒绝覆盖。")


def _packages(home, build):
    data = home / "data"
    exports = data / "exports"
    base = home / "app" / "join-base.zip"
    if exports.resolve() != exports.absolute():
        raise Problem("拒绝使用链接导出专属包。")
    if not exports.exists():
        return
    base_hash = None
    for folder in sorted(exports.iterdir()):
        if not folder.is_dir():
            continue
        path = folder / f"EasyTier-Admin-{folder.name}.zip"
        conf = folder / "client.conf"
        if not os.path.lexists(path) and not os.path.lexists(conf):
            continue
        name = config.device_name(folder.name)
        checksum = path.with_suffix(".zip.sha256")
        marker = f"et-control-admin-v1/{name}/".encode()
        enrollment = _enrollment(data, folder)
        current = _owned(path, marker)
        digest = ""
        if _file(checksum):
            with checksum.open("r", encoding="ascii") as f:
                text = f.read(200)
            if not re.fullmatch(r"[0-9a-f]{64}  " + re.escape(path.name) + r"\n", text):
                raise Problem("已有同名校验文件格式异常，请先检查。")
            digest = text[:64]
        if not enrollment:
            if current and build:
                path.unlink()
                checksum.unlink(missing_ok=True)
            continue
        raw = conf.read_bytes()
        # The browser fingerprint is independent of the service's client certificate.
        prefix = marker + hashlib.sha256(raw + enrollment[1].encode()).hexdigest().encode() + b"/"
        if not build:
            if current.startswith(prefix) and digest:
                yield path
            continue
        if base_hash is None:
            base_hash = _base(base)
        tag = prefix + base_hash.encode()
        if current == tag and digest and digest == _digest(path):
            path.chmod(0o600)
            checksum.chmod(0o600)
            yield path
            continue
        with tempfile.TemporaryDirectory(dir=folder, prefix=".admin-") as tmp:
            stage = Path(tmp)
            _verify_certs(*enrollment, stage)
            target = stage / path.name
            shutil.copyfile(base, target)
            target.chmod(0o600)
            with zipfile.ZipFile(target, "a") as z:
                z.writestr(CLIENT, raw, compress_type=zipfile.ZIP_DEFLATED)
                z.comment = tag
            digest = _digest(target)
            os.replace(target, path)
            config.write(checksum, f"{digest}  {path.name}\n")
        yield path


def sync(home: Path) -> list[Path]:
    """Call under the server's grant lock. Never issue or renew credentials here."""
    try:
        return list(_packages(home, True))
    except ERRORS:
        raise Problem(
            "管理员部署包生成失败，请检查基础包、设备证书、目录权限及可用空间。"
        ) from None


def available(home: Path) -> list[Path]:
    """Status only. Consult small enrollment records and ZIP directories, never rebuild."""
    try:
        return list(_packages(home, False))
    except (Problem, *ERRORS):
        return []
