"""Interactive SSH console using only the Python standard library."""

import os
import sys
import time
import unicodedata

from config import Problem
from etctl import STATES, match, stamp, status


def fit(text, width):
    """Clip in terminal cells, replace controls, pad without splitting Chinese glyphs."""
    result = []
    for char in str(text):
        if not char.isprintable():
            char = " "
        cells = (
            0
            if unicodedata.combining(char)
            else 2
            if unicodedata.east_asian_width(char) in "FW"
            else 1
        )
        if cells > width:
            break
        result.append(char)
        width -= cells
    return "".join(result) + " " * max(0, width)


PAGES = ("待审批", "全部记录", "设备与业务网", "部署包")
KEYS = (
    "A 批准    D 拒绝    / 搜索设备名或核对码",
    "A 批准    D 拒绝    / 搜索设备名或核对码",
    "A 授权或改 IP   W 撤业务   X 吊销凭据   N 签发设备   / 搜索",
    "E 校验或另存成员包    B 检查并修复两类包    T 更换成员凭据",
)


class Screen:
    def __init__(self, win, console, curses):
        self.win, self.console, self.c = win, console, curses
        self.page = self.index = 0
        self.term = self.message = self.load_error = ""
        self.data = {}
        self.rows = []
        self.title = self.highlight = curses.A_REVERSE | curses.A_BOLD
        self.accent = curses.A_BOLD
        if curses.has_colors() and "NO_COLOR" not in os.environ:
            try:
                curses.start_color()
                curses.use_default_colors()
                curses.init_pair(1, curses.COLOR_BLACK, curses.COLOR_CYAN)
                curses.init_pair(2, curses.COLOR_CYAN, -1)
                curses.init_pair(3, curses.COLOR_BLACK, curses.COLOR_WHITE)
                self.title = curses.color_pair(1) | curses.A_BOLD
                self.accent = curses.color_pair(2) | curses.A_BOLD
                self.highlight = curses.color_pair(3)
            except curses.error:
                pass

    def line(self, y, value, attr=0):
        h, w = self.win.getmaxyx()
        if 0 <= y < h and w > 2:
            try:
                self.win.addstr(y, 0, fit(value, w - 1), attr)
            except self.c.error:
                pass  # The terminal can resize between measuring and drawing.

    def prompt(self, label, hint=""):
        """Read only the requested text. No shell, history, or command evaluation."""
        text = ""
        while True:
            h, w = self.win.getmaxyx()
            if h < 18 or w < 72:
                return None
            self.line(h - 3, hint, self.accent)
            self.line(h - 2, label + "    Esc 取消", self.c.A_BOLD)
            self.line(h - 1, " > " + text[-((w - 8) // 2) :] + "▏", self.highlight)
            key = self.win.get_wch()
            if key in ("\x1b", self.c.KEY_RESIZE):
                return None
            if key in ("\r", "\n", self.c.KEY_ENTER):
                return text.strip()
            if key in ("\b", "\x7f", self.c.KEY_BACKSPACE):
                text = text[:-1]
            elif key == "\x15":
                text = ""
            elif isinstance(key, str) and key.isprintable() and len(text) < 512:
                text += key

    def load(self, keep=True):
        selected = self.rows[self.index]["name"] if keep and self.rows else None
        self.updated = time.monotonic()
        self.rows, self.data, self.index = [], {}, 0
        self.load_error = ""
        try:
            if self.page == 2:
                data = self.console.devices()
                self.rows = [r for r in data["devices"] if match(r, self.term)]
            else:
                data = self.console.queue()
                if self.page != 3:
                    self.rows = [
                        r
                        for r in data["rows"]
                        if (self.page == 1 or r["state"] == "pending") and match(r, self.term)
                    ]
            if selected:
                self.index = next((i for i, r in enumerate(self.rows) if r["name"] == selected), 0)
            self.data = data
            self.synced = time.strftime("%H:%M:%S")
        except Problem as exc:
            self.load_error = str(exc)
        except Exception as exc:
            self.load_error = f"读取失败（{type(exc).__name__}），请按 R 重试。"

    def package_view(self):
        data = self.data
        self.line(3, "  普通成员共用 · 申请后须审批", self.accent)
        self.line(4, "  /opt/easytier-control/downloads/EasyTier-Join.zip")
        self.line(6, "  服务器  " + data["host"])
        self.line(7, "  有效至  " + stamp(data["expires"]))
        self.line(8, "  成员包 SHA-256")
        self.line(9, "  " + data["sha256"], self.c.A_BOLD)
        self.line(11, "  管理员专属 · 含私钥，按设备分别交付", self.accent)
        self.line(12, "  /opt/easytier-control/data/exports/<设备>/EasyTier-Admin-<设备>.zip")
        self.line(13, "  运行 sudo etctl packages 可查看所有有效包的完整路径。")
        if data["paused"]:
            self.line(5, "  接入凭据正在恢复，请稍后按 R 刷新。", self.c.A_BOLD)
        elif data["expires"] <= data["now"]:
            self.line(5, "  通用包已过期，按 T 更换凭据后重新分发。", self.c.A_BOLD)

    def table(self, h, w):
        devices = self.page == 2
        col = min(w - 51, 33)
        if devices:
            headings = fit("  设备标识", col + 2) + " 管理 IP           业务 IP           业务授权"
        else:
            headings = fit("  申请设备", col + 2) + " 核对码     申请时间      进度"
        self.line(3, headings, self.accent)
        count = h - 12
        start = self.index // count * count
        for i in range(start, min(start + count, len(self.rows))):
            row = self.rows[i]
            if devices:
                data = (
                    fit(row["name"], col)
                    + " "
                    + fit(row["ip"], 17)
                    + " "
                    + fit(row["business_ip"] or "—", 17)
                    + " "
                    + status(row["member"], "已授权", "未授权")
                )
            else:
                data = (
                    fit(row["label"], col)
                    + " "
                    + row["code"]
                    + "   "
                    + stamp(row["created"])[5:16]
                    + "   "
                    + STATES[row["state"]]
                )
            self.line(
                4 + i - start,
                ("› " if i == self.index else "  ") + data,
                self.highlight if i == self.index else 0,
            )
        if not self.rows:
            if self.term:
                self.line(5, "  没有匹配的记录。按 Esc 清空搜索。")
            elif devices:
                self.line(5, "  暂无已签发设备。按 N 签发专属配置。")
            else:
                self.line(5, "  暂无记录。专属配置设备请在「3 设备与业务网」查看。")
        else:
            r = self.rows[self.index]
            self.line(h - 8, " " + "─" * (w - 3), self.accent)
            if devices:
                identity = "管理员" if r["admin"] else "普通设备"
                grant = "启用" if r["enabled"] else "已停用"
                self.line(h - 7, f"  {r['name']}   {identity}   管理凭据 {grant}", self.c.A_BOLD)
                self.line(
                    h - 6,
                    "  管理网 "
                    + status(r["online"])
                    + "    控制台 "
                    + status(r["registered"], "已登记", "未登记")
                    + "    业务网 "
                    + (
                        "未授权"
                        if r["member"] is False
                        else status(r["business_online"], "中继可见", "中继未见")
                    ),
                )
                self.line(h - 5, f"  管理 IP {r['ip']}    业务 IP {r['business_ip'] or '—'}")
            else:
                self.line(
                    h - 7, f"  {r['name']}   {r['platform']}    {STATES[r['state']]}", self.c.A_BOLD
                )
                self.line(h - 6, f"  申请 {stamp(r['created'])}    更新 {stamp(r['updated'])}")
                self.line(
                    h - 5,
                    "  核对码 "
                    + r["code"]
                    + ("    到期 " + stamp(r["expires"]) if r["state"] == "pending" else ""),
                )
        if self.data.get("warnings"):
            self.line(h - 5, "  " + self.data["warnings"][0], self.accent)

    def draw(self):
        h, w = self.win.getmaxyx()
        self.win.erase()
        if h < 18 or w < 72:
            self.line(0, "请调整终端至 72×18 以上。Q 退出")
            return False
        net = self.console.network
        self.line(
            0,
            f"  EasyTier Control   管理 {net['MGMT_CIDR']}   业务 {net['BUSINESS_CIDR']}",
            self.title,
        )
        self.line(
            1,
            "  "
            + "   ".join(
                f"[{i} {page}]" if self.page == i - 1 else f" {i} {page} "
                for i, page in enumerate(PAGES, 1)
            ),
            self.c.A_BOLD,
        )
        if self.data:
            meta = f"  {self.synced} 更新"
            if self.page != 3:
                meta += f"    {self.index + 1 if self.rows else 0}/{len(self.rows)}"
                if self.page == 2:
                    other = len(self.data["unmatched"])
                    meta += f"    {other} 位未匹配成员，详见 devices" if other else "    R 刷新设备"
                elif self.page == 1 and not self.data["paused"]:
                    meta += "    当前权限和 IP 见 3 设备与业务网"
                else:
                    meta += "    审批暂停" if self.data["paused"] else "    每 5 秒刷新"
                if self.term:
                    meta += "    搜索 " + self.term
            self.line(2, meta)
            if self.page == 3:
                self.package_view()
            else:
                self.table(h, w)
        self.line(h - 4, " " + "─" * (w - 3), self.accent)
        self.line(h - 3, "  " + KEYS[self.page], self.c.A_BOLD)
        self.line(h - 2, "  1–4 切换   ↑↓ 选择   PgUp/PgDn 翻页   R 刷新   Esc 清空搜索   Q 退出")
        self.line(h - 1, "  " + (self.load_error or self.message), self.accent)
        return True

    def device_action(self, key, row):
        if key == "n":
            name = self.prompt("新设备标识（小写英文字母开头）")
            if not name:
                return
            role = self.prompt(
                "普通设备输入 USER，管理员输入 ADMIN", "将签发含私钥的专属文件给 " + name
            )
            if role in ("USER", "ADMIN"):
                self.message = self.console.device("issue", name, admin=role == "ADMIN")
            elif role:
                self.message = "角色须输入 USER 或 ADMIN，未签发设备。"
            return
        if not row or key not in ("a", "w", "x"):
            return
        name, ip = row["name"], None
        confirm = "输入完整设备标识以确认"
        if key == "a":
            ip = self.prompt(
                "指定业务 IPv4，回车自动分配或保留原地址",
                f"{name}   业务网 {self.console.network['BUSINESS_CIDR']}",
            )
            if ip is None:
                return
            hint = "批准业务访问  " + (ip or "自动分配或保留原地址")
        elif key == "w":
            hint = "撤销业务访问，离线设备重新同步后生效"
        else:
            hint = "吊销前须先撤销业务权限"
            confirm = "凭据吊销后无法恢复，输入完整设备标识以确认"
        answer = self.prompt(confirm, f"{name}   {hint}")
        if answer == name:
            action = {"a": "approve", "w": "withdraw", "x": "revoke"}[key]
            self.message = self.console.device(action, name, ip=ip or None)
        elif answer:
            self.message = "设备标识不匹配，未更改权限。"

    def act(self, key):
        row = self.rows[self.index] if self.rows else None
        self.message = "已取消。"
        if self.page != 3 and not row and key != "n":
            self.message = "没有可操作的设备，请按 R 刷新或清空搜索。"
            return
        if self.page < 2 and row and key in ("a", "d"):
            if self.data["paused"] or row["state"] != "pending":
                raise Problem("当前申请不可处理，请刷新。")
            label = "批准入网" if key == "a" else "拒绝入网"
            code = self.prompt(label + "，请输入申请人提供的 8 位核对码", row["name"])
            if code:
                self.message = self.console.decide(row, key == "a", code)
        elif self.page == 2:
            self.device_action(key, row)
        elif self.page == 3:
            if key == "b":
                _, admins = self.console.packages()
                self.message = f"已检查成员包和 {len(admins)} 个管理员包。"
            elif key == "e":
                path = self.prompt("另存到新 ZIP 的绝对路径，留空仅校验并显示路径")
                if path is not None:
                    info = self.console.package(path)
                    self.message = "校验通过  " + info["path"]
            elif key == "t":
                answer = self.prompt(
                    "确认更换请输入 ROTATE", "旧包和未领取的申请将失效，需重新分发。"
                )
                if answer:
                    self.message = self.console.rotate(answer)

    def loop(self):
        self.win.keypad(True)
        self.c.set_escdelay(50)
        try:
            self.c.curs_set(0)
        except self.c.error:
            pass
        self.load()
        while True:
            ready = self.draw()
            self.win.timeout(500)
            try:
                key = self.win.get_wch()
            except self.c.error:
                if self.page < 2 and time.monotonic() - self.updated >= 5:
                    self.load()
                continue
            finally:
                self.win.timeout(-1)
            if isinstance(key, str):
                key = key.lower()
            if key == "q":
                return
            if not ready:
                continue
            if key in ("1", "2", "3", "4", "\t"):
                self.page = (self.page + 1) % 4 if key == "\t" else int(key) - 1
                self.term = self.message = ""
                self.load(False)
            elif key in ("r", self.c.KEY_F5):
                self.message = ""
                self.load()
            elif key in ("/", "\x1b") and self.page != 3:
                value = "" if key == "\x1b" else self.prompt("搜索，留空清除")
                if value is not None:
                    self.term, self.message = value, ""
                    self.load(False)
            elif (
                key in (("a", "d"), ("a", "d"), ("a", "w", "x", "n"), ("e", "t", "b"))[self.page]
                and self.data
            ):
                try:
                    self.act(key)
                except Problem as exc:
                    self.message = str(exc)
                except Exception as exc:
                    self.message = f"操作未完成（{type(exc).__name__}），请刷新核对。"
                self.load()
                if (
                    self.message
                    and fit(self.message, self.win.getmaxyx()[1] - 3).rstrip() != self.message
                ):
                    self.show_result()
            elif self.rows:
                jump = self.win.getmaxyx()[0] - 12
                move = {
                    self.c.KEY_UP: -1,
                    self.c.KEY_DOWN: 1,
                    "k": -1,
                    "j": 1,
                    self.c.KEY_PPAGE: -jump,
                    self.c.KEY_NPAGE: jump,
                }
                self.index = min(len(self.rows) - 1, max(0, self.index + move.get(key, 0)))

    def show_result(self):
        """Keep long paths and error details readable even in narrow SSH windows."""
        h, w = self.win.getmaxyx()
        if w < 10 or h < 5:
            return
        self.win.erase()
        self.line(0, "  EasyTier Control    操作结果", self.title)
        chunk = (w - 4) // 2
        for y, pos in enumerate(range(0, len(self.message), chunk), 2):
            self.line(y, "  " + self.message[pos : pos + chunk])
        self.line(h - 1, "  按任意键返回", self.accent)
        self.win.get_wch()


def run(console):
    if not (sys.stdin.isatty() and sys.stdout.isatty()) or os.getenv("TERM", "dumb") == "dumb":
        raise Problem("需要交互终端。SSH 请用 -t，或使用 queue、devices 查询。")
    try:
        import curses
    except ImportError:
        raise Problem("终端管理台需要 Python curses。可先用 queue、devices 查询。") from None
    try:
        curses.wrapper(lambda win: Screen(win, console, curses).loop())
    except curses.error:
        raise Problem("无法初始化终端，请检查 TERM 与终端大小。") from None
