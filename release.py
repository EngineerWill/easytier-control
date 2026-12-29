"""Select a verified release and run a fresh, bounded test; never touch host services."""

import argparse
import hashlib
import io
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parent
BASE = "v2.7.2"
REPO = "EasyTier/EasyTier"
API = f"https://api.github.com/repos/{REPO}/releases/latest"
DIGEST = {
    "linux": "5778924eea15fc83f5019cbc26f578bb7d20e9e597c9306244d3561304b1329f",
    "windows": "db80fa6721df18cd2a11df9a9ee5061fc39d6ce2ffca005f213eb2b5d9c8bc95",
}
LIMIT = 256 * 1024 * 1024
WINDOWS_LEGACY = ("Packet.dll", "WinDivert64.sys")
CACHE = ROOT / "cache" / "releases"
RUNTIME = ROOT / "runtime"


@dataclass(frozen=True)
class Package:
    system: str
    tag: str
    digest: str
    size: int = 0

    @property
    def name(self):
        return f"easytier-{self.system}-x86_64-{self.tag}.zip"

    @property
    def url(self):
        return f"https://github.com/{REPO}/releases/download/{self.tag}/{self.name}"

    @property
    def members(self):
        suffix = ".exe" if self.system == "windows" else ""
        names = [name + suffix for name in ("easytier-core", "easytier-cli", "easytier-web-embed")]
        if suffix:
            names += ["easytier-web.exe", "wintun.dll", *WINDOWS_LEGACY]
        return {f"easytier-{self.system}-x86_64/{name}": name for name in names}

    def archive_members(self, z):
        """Newer Windows releases may omit the entire legacy capture pair."""
        members = self.members
        if self.system == "windows" and version(self.tag) > version(BASE):
            legacy = {path for path, name in members.items() if name in WINDOWS_LEGACY}
            if legacy.isdisjoint(z.namelist()):
                return {path: name for path, name in members.items() if path not in legacy}
        return members


def baseline(system):
    return Package(system, BASE, DIGEST[system])


def version(tag):
    # A version must have a single spelling, including the pinned baseline tag.
    if not isinstance(tag, str) or not re.fullmatch(
        r"v(?:0|[1-9][0-9]{0,8})(?:\.(?:0|[1-9][0-9]{0,8})){2}", tag
    ):
        raise ValueError("invalid stable version")
    return tuple(map(int, tag[1:].split(".")))


class GithubRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        parsed = urlsplit(newurl)
        if parsed.scheme != "https" or parsed.netloc not in {
            "github.com",
            "api.github.com",
            "objects.githubusercontent.com",
            "release-assets.githubusercontent.com",
        }:
            raise ValueError("unexpected release redirect")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def request(url):
    req = Request(
        url,
        headers={
            "User-Agent": "easytier-control-release-check",
            "Accept": "application/json"
            if url.startswith("https://api.github.com/")
            else "application/octet-stream",
        },
    )
    return build_opener(GithubRedirects()).open(req, timeout=20)


def asset_info(item):
    """Use the same GitHub upload and digest requirements for both components."""
    digest, size = item.get("digest"), item.get("size")
    if (
        item.get("state") != "uploaded"
        or not isinstance(digest, str)
        or not re.fullmatch("sha256:[a-f0-9]{64}", digest)
        or type(size) is not int
        or not 0 < size <= LIMIT
    ):
        raise ValueError("missing or invalid release metadata")
    return digest[7:], size


def parse_release(system, meta):
    if meta["draft"] is not False or meta["prerelease"] is not False:
        raise ValueError("unpublished release")
    tag = meta["tag_name"]
    if version(tag) < version(BASE):
        raise ValueError("release older than supported baseline")
    filename = f"easytier-{system}-x86_64-{tag}.zip"
    matches = [item for item in meta["assets"] if item.get("name") == filename]
    if len(matches) != 1:
        raise ValueError("expected exactly one official archive")
    item = matches[0]
    digest, size = asset_info(item)
    pkg = Package(system, tag, digest, size)
    if item.get("browser_download_url") != pkg.url:
        raise ValueError("unexpected download URL")
    if tag == BASE and pkg.digest != DIGEST[system]:
        raise ValueError("pinned asset changed")
    return pkg


def release_metadata(system, url=API):
    with request(url) as response:
        raw = response.read(4 * 1024 * 1024 + 1)
        if len(raw) > 4 * 1024 * 1024:
            raise ValueError("oversized metadata")
    return parse_release(system, json.loads(raw))


def latest(system):
    return release_metadata(system)


def read_archive(pkg, path):
    if not path.is_file() or path.is_symlink() or not 0 < path.stat().st_size <= LIMIT:
        raise ValueError("missing or oversized archive")
    if pkg.size and path.stat().st_size != pkg.size:
        raise ValueError("wrong archive length")
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != pkg.digest:
        raise ValueError("archive digest mismatch")
    with ZipFile(io.BytesIO(raw)) as z:
        names = z.namelist()
        for name in pkg.archive_members(z):
            if names.count(name) != 1 or not 0 < z.getinfo(name).file_size <= LIMIT:
                raise ValueError("archive layout changed")
        if sum(i.file_size for i in z.infolist()) > 4 * LIMIT or z.testzip() is not None:
            raise ValueError("archive integrity failure")

    return raw


def check_archive(pkg, path):
    read_archive(pkg, path)


def download_file(url, size, path):
    """Bound both component downloads and report progress on slower connections."""
    started = last_report = time.monotonic()
    total = 0
    with request(url) as response, path.open("xb") as out:
        while data := response.read1(1024 * 1024):
            total += len(data)
            now = time.monotonic()
            if total > size or now - started > 180:
                raise ValueError("download exceeds release bounds")
            out.write(data)
            if now - last_report >= 5:
                print(f"已下载 {total / 1048576:.1f} / {size / 1048576:.1f} MiB", flush=True)
                last_report = now
    if total != size:
        raise ValueError("incomplete release download")


def download(pkg):
    folder = CACHE / pkg.digest
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / pkg.name
    if target.exists():
        try:
            check_archive(pkg, target)
            return target
        except (ValueError, OSError):
            pass
    with tempfile.TemporaryDirectory(dir=folder, prefix="download-") as scratch:
        part = Path(scratch) / pkg.name
        download_file(pkg.url, pkg.size, part)
        check_archive(pkg, part)
        os.replace(part, target)
    return target


def select_and_run(system, operation, *, offline=False, stop_on=()):
    """Never run an unverified fallback. Do not retry a user cancellation."""
    if not offline:
        phase = "查询稳定版"
        try:
            selected = latest(system)
            phase = f"获取并校验 {selected.tag}"
            archive = download(selected)
            check_archive(selected, archive)
            phase = f"使用 {selected.tag}"
            print(f"官方稳定版 {selected.tag} / {system} x86_64", flush=True)
            return operation(selected, archive)
        except stop_on:
            raise
        except Exception as exc:
            detail = getattr(exc, "code", None) or type(exc).__name__
            print(f"{phase} 失败（{detail}），改用仓库基线 {BASE}。", file=sys.stderr, flush=True)
    pkg = baseline(system)
    archive = ROOT / "vendor" / "easytier" / BASE / pkg.name
    check_archive(pkg, archive)
    print(f"已验证仓库基线 {BASE} / {system} x86_64", flush=True)
    return operation(pkg, archive)


def matches_install(pkg, raw, target):
    if target.is_symlink() or not target.is_dir():
        return False
    with ZipFile(io.BytesIO(raw)) as z:
        members = pkg.archive_members(z)
        if set(p.name for p in target.iterdir()) != set(members.values()):
            return False
        for member, name in members.items():
            path = target / name
            if (
                path.is_symlink()
                or not path.is_file()
                or path.stat().st_size != z.getinfo(member).file_size
            ):
                return False
            if pkg.system == "linux" and not os.access(path, os.X_OK):
                return False
            if path.read_bytes() != z.read(member):
                return False
    return True


def prepare(pkg, archive):
    raw = read_archive(pkg, archive)
    # Prepare side by side, without registering a service.
    parent = RUNTIME / pkg.system
    parent.mkdir(parents=True, exist_ok=True)
    target = parent / (pkg.tag + "-" + pkg.digest[:16])
    with tempfile.TemporaryDirectory(dir=parent, prefix="stage-") as temp:
        folder = Path(temp)
        stage = folder / "bin"
        stage.mkdir(mode=0o700)
        with ZipFile(io.BytesIO(raw)) as z:
            for member, name in pkg.archive_members(z).items():
                path = stage / name
                with z.open(member) as src, path.open("xb") as dest:
                    shutil.copyfileobj(src, dest)
                path.chmod(0o700)
        if not matches_install(pkg, raw, stage):
            raise ValueError("extracted package mismatch")
        if not matches_install(pkg, raw, target):
            if target.exists() or target.is_symlink():
                # A previous version or a damaged installation is preserved.
                target = parent / (target.name + "-" + uuid.uuid4().hex)
            stage.rename(target)
        pointer = folder / "current.json"
        pointer.write_text(
            json.dumps(
                {"version": pkg.tag, "sha256": pkg.digest, "directory": target.name}, indent=2
            )
            + "\n",
            encoding="utf-8",
        )
        os.replace(pointer, parent / "current.json")
    print(f"已在项目内准备文件 {target}，未修改系统服务。", flush=True)
    return target


def test_release(pkg, archive):
    # The child rechecks the digest before extracting inside its own isolated scratch directory.
    if pkg.system == "windows":
        cmd = [sys.executable, "-I", "-B", str(ROOT / "lab" / "wincheck.py"), str(archive)]
    else:
        cmd = ["bash", str(ROOT / "lab" / "run-linux.sh"), str(archive)]
    env = {**os.environ, "ET_LAB_VERIFIED_SHA256": pkg.digest}
    result = subprocess.run(cmd, cwd=ROOT, env=env)
    if result.returncode in (-2, 130, -1073741510, 3221225786):
        raise KeyboardInterrupt
    if result.returncode:
        raise RuntimeError(f"test failed with code {result.returncode}")


def install(pkg, archive):
    test_release(pkg, archive)
    return prepare(pkg, archive)


def verify_current(system):
    """Verify the selected files and run a fresh smoke test, falling back once."""
    parent = RUNTIME / system
    try:
        current = json.loads((parent / "current.json").read_text(encoding="utf-8"))
        tag = current["version"]
        version(tag)
        if tag == BASE:
            pkg = baseline(system)
            archive = ROOT / "vendor" / "easytier" / BASE / pkg.name
        else:
            # Do not run a cached binary solely on the strength of a local pointer.
            pkg = release_metadata(
                system, f"https://api.github.com/repos/{REPO}/releases/tags/{tag}"
            )
            if pkg.tag != tag:
                raise ValueError("release tag does not match active version")
            archive = CACHE / pkg.digest / pkg.name
        folder = current["directory"]
        if current["sha256"] != pkg.digest or not re.fullmatch(
            re.escape(pkg.tag + "-" + pkg.digest[:16]) + r"(?:-[a-f0-9]{32})?", folder
        ):
            raise ValueError("invalid version pointer")
        if not matches_install(pkg, read_archive(pkg, archive), parent / folder):
            raise ValueError("local files no longer match")
        test_release(pkg, archive)
        print(f"当前项目版本 {pkg.tag} 校验通过。", flush=True)
        return parent / folder
    except Exception as exc:
        print(
            f"当前项目版本检查失败（{type(exc).__name__}），尝试仓库回退包。",
            file=sys.stderr,
            flush=True,
        )
        return select_and_run(system, install, offline=True)


def main():
    ap = argparse.ArgumentParser(description="EasyTier 双网版本管理和隔离验证")
    ap.add_argument(
        "action",
        choices=("test", "install", "verify"),
        help="test 仅测试，install 验证后在项目内安装，verify 校验项目版本并在失败时回退",
    )
    ap.add_argument("--offline", action="store_true", help="跳过网络，仅使用仓库回退包")
    args = ap.parse_args()
    system = {"linux": "linux", "win32": "windows"}.get(sys.platform)
    if not system or platform.machine().lower() not in ("x86_64", "amd64"):
        ap.error("请在 Linux x86_64 或 Windows x64 上执行对应测试。")
    if args.action == "verify" and args.offline:
        ap.error("手动切换仓库版本请使用 install --offline")
    try:
        if args.action == "verify":
            verify_current(system)
        else:
            select_and_run(
                system, install if args.action == "install" else test_release, offline=args.offline
            )
    except Exception as exc:
        print(
            f"仓库基线也未能完成操作（{type(exc).__name__}）。已停止，未切换系统服务。",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
