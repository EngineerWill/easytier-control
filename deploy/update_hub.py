"""Ubuntu site cache. Fetching bytes cannot authorize a rollout."""

import asyncio
import base64
import contextlib
import hashlib
import json
import os
import secrets
import shutil
import sys
import tempfile
import threading
import time
import zipfile
from pathlib import Path

import authority
import platform_ops as host
import release
import site_updates as site
import upgrade
from config import Problem, fingerprint, read, save

PERIOD = 6 * 3600
RETRY = 3600
SOURCES = {"local": "本站安装包", "github": "自动缓存", "imported": "手工导入"}
CONFIRM = {
    "trial": "TRIAL",
    "publish": "PUBLISH",
    "end-trial": "END",
    "withdraw": "STOP",
    "sync-on": "ONLINE",
    "sync-off": "OFFLINE",
}


def inspect_package(path, digest):
    """Validate a blank release and both embedded core distributions before advertising it."""
    if (
        not site.valid_hash(digest)
        or path.stat().st_size > release.LIMIT
        or upgrade.digest(path) != digest
    ):
        raise Problem("通用程序包摘要或长度不匹配。")
    with zipfile.ZipFile(path) as z:
        if (
            len(z.infolist()) > upgrade.MAX_FILES
            or z.getinfo(upgrade.CONTROL + "VERSION").file_size > 64
        ):
            raise Problem("版本文件或包结构异常。")
        tag = upgrade.tag(z.read(upgrade.CONTROL + "VERSION").decode("ascii").strip())
    ctl = upgrade.Control(tag, digest, path.stat().st_size)
    upgrade.validate_zip(path, ctl)
    cores = {}
    clients = {}
    with zipfile.ZipFile(path) as z, tempfile.TemporaryDirectory(dir=path.parent) as tmp:
        for system in site.SYSTEMS:
            small = Path(tmp) / (system + ".zip")
            name = f"{upgrade.CONTROL}updates/{system}.zip"
            if z.getinfo(name).file_size > 8 * 1024 * 1024:
                raise Problem("客户端程序包超过上限。")
            small.write_bytes(z.read(name))
            client = upgrade.Control(tag, upgrade.digest(small), small.stat().st_size)
            upgrade.validate_zip(small, client, client=system)
            with zipfile.ZipFile(small) as subset:
                if any(subset.read(n) != z.read(n) for n in subset.namelist()):
                    raise Problem("客户端升级文件与通用包不一致。")
            clients[system] = site.asset(client)
            baseline = release.baseline(system)
            name = f"{upgrade.CONTROL}vendor/easytier/{baseline.tag}/{baseline.name}"
            target = Path(tmp) / baseline.name
            with z.open(name) as src, target.open("xb") as dest:
                shutil.copyfileobj(src, dest)
            release.check_archive(baseline, target)
            cores[system] = dict(site.asset(baseline), size=target.stat().st_size)
    return dict(control=site.asset(ctl), cores=cores, clients=clients, baseline=cores.copy())


def install_seed(app, packager):
    """Build from the same allow-list as CI. Never cache an operator's server.conf."""
    with tempfile.TemporaryDirectory(dir=app) as folder:
        root = Path(folder)
        digest = packager.server_zip(root).split()[0]
        path = root / upgrade.ASSET
        bundle = inspect_package(path, digest)
        os.replace(path, app / "update-base.zip")
        save(app / "update-base.json", bundle)


def _release_metadata():
    with release.request(release.API) as response:
        raw = response.read(4 * 1024 * 1024 + 1)
    if len(raw) > 4 * 1024 * 1024:
        raise Problem("核心版本信息过大。")
    meta = json.loads(raw)
    return {system: release.parse_release(system, meta) for system in site.SYSTEMS}


def _bundle(offer):
    return offer["manifest"]["bundle"]


def publication_block(bundle, current):
    if not current:
        return ""
    old, before = site.packages(_bundle(current))
    new, after = site.packages(bundle)
    for first, second in [(old, new)] + [(before[s], after[s]) for s in site.SYSTEMS]:
        if release.version(second.tag) < release.version(first.tag):
            return "低于当前发布版本。需要回退时请在设备本机使用菜单 7。"
        if first.tag == second.tag and first.digest != second.digest:
            return "同一版本的摘要发生变化，拒绝发布。"
    return ""


def _card(bundle, source, current=None):
    ctl, cores = site.packages(bundle)
    core = cores["linux"]
    return {
        "id": site.identifier(bundle),
        "source": source,
        "control": ctl.tag,
        "core": core.tag,
        "digest": ctl.digest,
        "size": ctl.size,
        "blocked": publication_block(bundle, current),
        "clientDigests": {s: item["digest"] for s, item in bundle["clients"].items()},
        "clientSizes": {s: item["size"] for s, item in bundle["clients"].items()},
        "coreDigests": {s: item.digest for s, item in cores.items()},
    }


class Hub:
    def __init__(self, home):
        self.home = Path(home)
        self.data = self.home / "data"
        self.app = self.home / "app"
        self.cache = self.home / "updates"
        self.path = self.data / "updates.json"
        self._working = threading.Lock()
        self.transfers = asyncio.Semaphore(4)

    def _state(self):
        if not self.path.exists():
            return {"revision": "initial"}
        state = read(self.path)
        if not isinstance(state, dict) or not site.valid_hash(state.get("revision")):
            raise Problem("更新中心记录异常，请先检查备份。")
        return state

    def _commit(self, state):
        state["revision"] = secrets.token_hex(32)
        save(self.path, state)

    def _local(self):
        return read(self.app / "update-base.json")

    @property
    def offline(self):
        state = self._state()
        if "sync_enabled" in state:
            return state["sync_enabled"] is not True
        return read(self.data / "settings.json")["network"].get("OFFLINE") is True

    def _choices(self, state):
        choices = {}
        for source, label in SOURCES.items():
            bundle = self._local() if source == "local" else state.get(source)
            if bundle:
                choices.setdefault(site.identifier(bundle), (bundle, label))
        for key, label in (
            ("trial", "管理员试用"),
            ("current", "当前发布"),
            ("previous", "上次发布"),
        ):
            if state.get(key):
                bundle = _bundle(state[key])
                choices.setdefault(site.identifier(bundle), (bundle, label))
        return choices

    def snapshot(self, control=None):
        state = self._state()
        info = {
            "revision": state["revision"],
            "offline": self.offline,
            "syncing": self._working.locked(),
            "checked": state.get("checked"),
            "next": state.get("next"),
            "message": state.get("message", "尚未同步 GitHub 正式版"),
            "choices": [_card(*row, state.get("current")) for row in self._choices(state).values()],
        }
        for key in ("current", "trial", "previous"):
            offer = state.get(key)
            info[key] = (
                dict(id=site.identifier(_bundle(offer)), issued=offer["manifest"]["issued"])
                if offer
                else None
            )
        info["linkDigest"] = self.link_info()
        info["devices"] = []
        if control is not None:
            for uid, name, admin in control.records():
                report = control.fleet.state(uid)
                info["devices"].append(
                    dict(
                        name=name,
                        admin=admin,
                        fresh=report["fresh"],
                        age=report["age"],
                        control=report.get("version"),
                        core=report.get("core"),
                    )
                )
        return info

    def link_info(self):
        path = self.app / "update-link.sha256"
        if not path.is_file():
            return None
        digest = path.read_text(encoding="ascii").strip()
        return digest if site.valid_hash(digest) else None

    def link_download(self):
        path = self.app / "update-link.zip"
        if path.resolve() != path or not path.is_file() or path.stat().st_size > 4 * 1024 * 1024:
            raise Problem("客户端接入工具不可用。")
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() != self.link_info():
            raise Problem("客户端接入工具校验失败。")
        return data

    def _storage(self):
        if self.cache.resolve() != self.cache:
            raise Problem("更新缓存目录包含重定向路径。")
        self.cache.mkdir(exist_ok=True, mode=0o700)
        if self.cache.stat().st_mode & 0o077:
            raise Problem("请检查更新缓存目录权限。")

    def _path(self, item):
        if not site.valid_hash(item.digest):
            raise Problem("更新摘要无效。")
        path = self.cache / (item.digest + ".zip")
        if path.resolve() != path or (
            path.exists()
            and (not path.is_file() or path.stat().st_nlink != 1 or path.stat().st_mode & 0o077)
        ):
            raise Problem("更新文件路径或权限异常。")
        return path

    @contextlib.contextmanager
    def _sync_lock(self):
        import fcntl

        self._storage()
        with (self.cache / "fetch.lock").open("a+b") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise Problem("另一项缓存操作正在进行，请稍后刷新。") from None
            yield

    def _cache(self, item, *, local=None):
        path = self._path(item)
        if (
            path.is_file()
            and path.stat().st_size == item.size
            and upgrade.digest(path) == item.digest
        ):
            return path
        with tempfile.TemporaryDirectory(dir=self.cache) as folder:
            tmp = Path(folder) / "package.zip"
            if local is None:
                release.download_file(item.url, item.size, tmp)
            else:
                if (
                    local.resolve() != local
                    or not local.is_file()
                    or local.stat().st_size != item.size
                ):
                    raise Problem("本地程序包路径无效。")
                with local.open("rb") as source, tmp.open("xb") as dest:
                    shutil.copyfileobj(source, dest, site.BLOCK)
            tmp.chmod(0o600)
            if isinstance(item, upgrade.Control):
                upgrade.validate_zip(tmp, item)
            else:
                release.check_archive(item, tmp)
            os.replace(tmp, path)
        return path

    def _validate(self, bundle):
        ctl, cores = site.packages(bundle)
        base = inspect_package(self._path(ctl), ctl.digest)
        if any(base[k] != bundle[k] for k in ("control", "clients", "baseline")):
            raise Problem("程序包版本或大小与候选记录不符。")
        for system, core in cores.items():
            if core.tag == release.BASE:
                if base["cores"][system] != bundle["cores"][system]:
                    raise Problem("随附核心与候选记录不符。")
            else:
                release.check_archive(core, self._path(core))

    def _assets(self, state):
        assets = set()
        for bundle, _ in self._choices(state).values():
            ctl, cores = site.packages(bundle)
            assets.add(ctl.digest)
            assets.update(item.digest for item in cores.values() if item.tag != release.BASE)
        return assets

    def _prune(self, before, state):
        """Forget only dropped catalogue entries, not arbitrary files in this folder."""
        for digest in before - self._assets(state):
            path = self.cache / (digest + ".zip")
            if path.resolve() == path and path.is_file() and path.stat().st_nlink == 1:
                with contextlib.suppress(OSError):
                    if upgrade.digest(path) == digest:
                        path.unlink()

    def import_zip(self, source, sha256):
        """Only an explicit server-local operation accepts a file, never a Web request."""
        source = Path(source).absolute()
        if not site.valid_hash(sha256) or source.suffix.lower() != ".zip":
            raise Problem("请指定通用 ZIP 和独立核对的 SHA-256。")
        if (
            source.resolve() != source
            or not source.is_file()
            or not 0 < source.stat().st_size <= release.LIMIT
        ):
            raise Problem("请检查通用 ZIP 的路径和大小。")
        with self._sync_lock(), tempfile.TemporaryDirectory(dir=self.cache) as folder:
            tmp = Path(folder) / "import.zip"
            with source.open("rb") as src, tmp.open("xb") as dest:
                shutil.copyfileobj(src, dest, site.BLOCK)
            tmp.chmod(0o600)
            bundle = inspect_package(tmp, sha256)
            ctl, _ = site.packages(bundle)
            with host.mutex(self.home):
                state = self._state()
                before = self._assets(state)
                os.replace(tmp, self._path(ctl))
                state["imported"] = bundle
                self._commit(state)
                self._prune(before, state)
        return _card(bundle, SOURCES["imported"])

    def _download(self):
        local = self._local()
        base, _ = site.packages(local)
        latest = upgrade._metadata("EasyTier Control", upgrade.latest_control, "linux")
        cores = upgrade._metadata("EasyTier", _release_metadata, "linux")
        if release.version(latest.tag) < release.version(base.tag):
            # A tested local preview can be newer than the public channel.
            ctl = base
            message = f"GitHub {latest.tag} 早于本站 {base.tag}，保留本站程序。"
        else:
            ctl = latest
            if ctl.tag == base.tag and ctl.digest != base.digest:
                raise Problem("GitHub 同版本包与本站的摘要不同，请核对来源。")
            message = f"已核验 GitHub 正式版 {ctl.tag}。"
        path = self._cache(ctl, local=self.app / "update-base.zip" if ctl == base else None)
        bundle = inspect_package(path, ctl.digest)
        if bundle["control"] != site.asset(ctl):
            raise Problem("程序包与版本声明不一致。")
        for item in cores.values():
            if item.tag != release.BASE:
                self._cache(item)
        bundle["cores"] = {s: site.asset(core) for s, core in cores.items()}
        self._validate(bundle)
        return bundle, message + "核心 " + cores["linux"].tag + "。"

    def refresh(self, *, automatic=False):
        with self._sync_lock():
            if self.offline:
                raise Problem("本站已暂停同步。可在更新中心启用同步，或在服务器手工导入。")
            initial = self._state()
            if automatic and initial.get("next", 0) > time.time():
                return
            bundle = None
            try:
                bundle, message = self._download()
            except Problem as exc:
                message = str(exc).splitlines()[0]
            except Exception:
                message = "下载或校验没有完成，请检查网络、磁盘空间和正式版文件。"
            now = int(time.time())
            with host.mutex(self.home):
                state = self._state()
                before = self._assets(state)
                state.update(checked=now, next=now + (PERIOD if bundle else RETRY), message=message)
                if bundle:
                    state["github"] = bundle
                self._commit(state)
                self._prune(before, state)
            if not bundle:
                raise Problem(message)

    def schedule(self, *, automatic=False):
        if self.offline:
            if automatic:
                return
            raise Problem("本站已暂停同步。请先启用同步或在服务器本地导入通用包。")
        if automatic and self._state().get("next", 0) > time.time():
            return
        if not self._working.acquire(blocking=False):
            if automatic:
                return
            raise Problem("正在同步，请稍后刷新。")

        def work():
            try:
                self.refresh(automatic=automatic)
            except Exception:
                # Failure details live in the admin-only snapshot. Never stop management.
                pass
            finally:
                self._working.release()

        threading.Thread(target=work, name="site-package-cache", daemon=True).start()

    def _sign(self, bundle, scope):
        pki = self.data / "pki"
        authority.make_pki(pki, site.SIGNER, "codeSigning")
        manifest = dict(
            protocol=site.PROTOCOL,
            site=fingerprint((pki / "ca.crt").read_text(encoding="ascii")),
            scope=scope,
            issued=int(time.time()),
            serial=secrets.token_hex(32),
            bundle=bundle,
        )
        sig = site.openssl(
            "dgst", "-sha256", "-sign", pki / (site.SIGNER + ".key"), data=site.canonical(manifest)
        )
        offer = dict(
            manifest=manifest,
            signature=base64.b64encode(sig).decode("ascii"),
            cert=(pki / (site.SIGNER + ".crt")).read_text(encoding="ascii"),
        )
        site.verify_offer(self.home, offer, True)
        return offer

    def change(self, msg):
        action = msg.get("action")
        if action == "refresh":
            self.schedule()
            return
        if action not in CONFIRM or msg.get("confirm") != CONFIRM[action]:
            raise Problem("请确认更新操作。")
        with host.mutex(self.home):
            state = self._state()
            if msg.get("revision") != state["revision"]:
                raise Problem("版本列表已变化，请刷新后重新确认。")
            if action in ("sync-on", "sync-off"):
                with self._sync_lock():
                    state["sync_enabled"] = action == "sync-on"
                    if state["sync_enabled"]:
                        state["next"] = 0
                        state["message"] = "已开启自动同步，等待服务器检查。"
                    self._commit(state)
                return
            before = self._assets(state)
            if action in ("trial", "publish"):
                row = self._choices(state).get(msg.get("id"))
                if not row:
                    raise Problem("候选版本已失效。")
                bundle = row[0]
                reason = publication_block(bundle, state.get("current"))
                if reason:
                    raise Problem(reason)
                if state.get("current") and bundle == _bundle(state["current"]):
                    raise Problem("该版本已经向全部设备发布。")
                self._storage()
                if bundle == self._local():
                    ctl, _ = site.packages(bundle)
                    self._cache(ctl, local=self.app / "update-base.zip")
                self._validate(bundle)
                if action == "trial":
                    state["trial"] = self._sign(bundle, "trial")
                else:
                    if state.get("current"):
                        state["previous"] = state["current"]
                    state["current"] = self._sign(bundle, "all")
                    state.pop("trial", None)
            elif action == "end-trial":
                if not state.pop("trial", None):
                    raise Problem("没有进行中的试用。")
            else:
                if not state.get("current") and not state.get("trial"):
                    raise Problem("没有可撤回的发布或试用。")
                if state.get("current"):
                    state["previous"] = state.pop("current")
                state.pop("trial", None)
            self._commit(state)
            self._prune(before, state)

    def offered(self, admin):
        state = self._state()
        return (state.get("trial") if admin else None) or state.get("current")

    def open_part(self, admin, serial, system, part, *, local=False):
        offer = self.offered(admin)
        if (
            not offer
            or not site.valid_hash(serial)
            or offer["manifest"]["serial"] != serial
            or system not in site.SYSTEMS
            or part not in ("control", "core", "baseline")
        ):
            raise Problem("没有可下载的发布。")
        bundle = _bundle(offer)
        ctl, cores = site.packages(bundle)
        item = ctl if part == "control" else cores[system]
        if (
            (part == "control" and not local)
            or part == "baseline"
            or item.tag == release.BASE
            and part == "core"
        ):
            if part == "control":
                name = f"{upgrade.CONTROL}updates/{system}.zip"
                size = bundle["clients"][system]["size"]
            else:
                base = release.baseline(system)
                name = f"{upgrade.CONTROL}vendor/easytier/{base.tag}/{base.name}"
                size = bundle["baseline"][system]["size"]
            with zipfile.ZipFile(self._path(ctl)) as z:
                if z.getinfo(name).file_size != size:
                    raise Problem("缓存文件大小异常。")
                return z.open(name), size
        path = self._path(item)
        if path.stat().st_size != item.size:
            raise Problem("缓存包大小异常。")
        return path.open("rb"), item.size

    async def deliver(self, writer, admin, request):
        """Called after the ordinary renewal channel verifies device identity and live grant."""

        async def reply(state, **kwargs):
            writer.write(site.canonical(dict(state=state, **kwargs)) + b"\n")
            await asyncio.wait_for(writer.drain(), 12)

        if (
            set(request) != {"action", "claimed", "system", "part", "serial"}
            or request["system"] not in site.SYSTEMS
        ):
            await reply("denied")
            return
        if request["part"] == "index":
            offer = self.offered(admin)
            if offer:
                await reply("offer", offer=offer)
            else:
                await reply("empty")
            return
        if self.transfers.locked():
            await reply("busy")
            return
        async with self.transfers:
            try:
                stream, size = self.open_part(
                    admin, request["serial"], request["system"], request["part"]
                )
            except (Problem, OSError, KeyError, ValueError, zipfile.BadZipFile):
                await reply("changed")
                return
            with stream:
                await reply("stream", size=size)
                started = time.monotonic()
                while block := await asyncio.to_thread(stream.read, site.BLOCK):
                    if time.monotonic() - started > site.TRANSFER_TIMEOUT:
                        return
                    writer.write(block)
                    await asyncio.wait_for(writer.drain(), 25)


def console(home, args):
    """Use the same revision check and signing operation as the private admin page."""
    hub = Hub(home)
    action = args.operation
    if action == "import":
        if not args.target or not args.sha256:
            raise Problem("用法：sudo etctl updates import 通用包.zip --sha256 已核对的摘要")
        card = hub.import_zip(args.target, args.sha256.lower())
        print("已导入候选版本", card["control"], card["id"][:12], "尚未发布。")
        return
    if args.sha256 or (args.target and action not in ("publish", "trial")):
        raise Problem("参数不适用于当前操作，请查看 sudo etctl updates --help。")
    if action == "refresh":
        hub.refresh()
        action = "list"
    view = hub.snapshot()
    rows = view["choices"]
    print("本站更新中心 · 只缓存，管理员确认后才发布")
    print("已设置离线模式" if view["offline"] else view["message"])
    for i, row in enumerate(rows, 1):
        flags = [
            label
            for key, label in (("current", "已发布"), ("trial", "试用中"), ("previous", "曾发布"))
            if view[key] and view[key]["id"] == row["id"]
        ]
        print(
            i, row["id"][:12], row["source"], row["control"], "核心", row["core"], " ".join(flags)
        )
    if action == "list" or (not action and not sys.stdin.isatty()):
        return
    if not sys.stdin.isatty():
        raise Problem("试用和发布需要在交互终端中确认。")
    if not action:
        switch = "启用自动同步" if view["offline"] else "暂停自动同步"
        print(
            f"1 同步正式版   2 管理员试用   3 向全体发布   4 结束试用   5 撤回分发   6 {switch}   0 返回"
        )
        choice = input("请选择 › ").strip()
        if choice in ("", "0", "q", "Q"):
            return
        if choice == "1":
            hub.refresh()
            print(hub.snapshot()["message"])
            return
        action = {
            "2": "trial",
            "3": "publish",
            "4": "end-trial",
            "5": "withdraw",
            "6": "sync-on" if view["offline"] else "sync-off",
        }.get(choice)
        if not action:
            raise Problem("无效选项。")
    target = None
    if action in ("trial", "publish"):
        if args.target:
            matches = [
                r for r in rows if len(args.target) >= 12 and r["id"].startswith(args.target)
            ]
        else:
            selected = input("请选择上方版本序号 › ").strip()
            matches = [r for i, r in enumerate(rows, 1) if selected == str(i)]
        if len(matches) != 1:
            raise Problem("请选择唯一的候选版本。")
        row = matches[0]
        target = row["id"]
        print("Control", row["control"], "核心", row["core"], "SHA-256", row["digest"])
    label = {
        "trial": "仅管理员设备试用",
        "publish": "向所有已授权的管理网设备发布并结束试用",
        "end-trial": "结束管理员试用",
        "withdraw": "撤回当前发布并结束试用",
        "sync-on": "允许此服务器自动从 GitHub 下载正式版本",
        "sync-off": "暂停更新中心访问 GitHub，保留当前发布",
    }[action]
    print("本操作不会强制安装或回退任何设备。")
    word = CONFIRM[action]
    if input(f"{label}，输入 {word} 确认 › ") != word:
        print("已取消。")
        return
    hub.change(dict(action=action, id=target, revision=view["revision"], confirm=word))
    print("操作完成。")
