"""Regenerate the self-contained Chinese SVGs in docs/figures with Python 3."""

import re
from html import escape
from pathlib import Path
from textwrap import dedent

OUT = Path(__file__).resolve().parents[1] / "docs" / "figures"
OUT.mkdir(parents=True, exist_ok=True)
INK = "#142b43"
MUTED = "#445b73"
FLOW = "#435f79"
GREEN = "#006957"
AMBER = "#92420a"
BLUE = "#1553a0"
PALETTE = {
    BLUE: ("#eff6ff", "#91b9ed"),
    GREEN: ("#e6f8f1", "#70c5ac"),
    AMBER: ("#fff4e4", "#efbb77"),
    INK: ("#f5f8fb", "#bdcddb"),
}
FONT = "'Microsoft YaHei','Noto Sans CJK SC','Noto Sans SC','PingFang SC','WenQuanYi Micro Hei',sans-serif"


class Diagram:
    def __init__(self, num, title, caption, h):
        self.top = [
            dedent(f'''\
<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1120 {h}" width="1120" height="{h}" role="img" aria-labelledby="name detail">
<title id="name">{escape(title)}</title><desc id="detail">{escape(caption)}</desc>
<rect width="1120" height="{h}" rx="18" fill="#fff" stroke="#d3dfeb" stroke-width="2"/>
<g font-family="{FONT}">''')
        ]
        self.text(36, 49, f"{num:02}", 25, BLUE, 700, "start")
        self.text(95, 49, title, 28, INK, 700, "start")
        self.text(1081, 47, caption, 19, MUTED, 400, "end")
        self.top.append('<path d="M36 74H1084" stroke="#d8e2ed" stroke-width="2"/>')

    def text(self, x, y, s, size=21, col=INK, weight=400, anchor="middle"):
        self.top.append(
            f'<text x="{x}" y="{y}" font-size="{size}" text-anchor="{anchor}" fill="{col}" font-weight="{weight}">{escape(s)}</text>'
        )

    def box(self, x, y, w, title, sub, col=INK, h=100):
        bg, bd = PALETTE[col]
        self.top.append(
            f'<rect x="{x}" y="{y}" width="{w}" height="{h}" fill="{bg}" stroke="{bd}" stroke-width="2" rx="13"/>'
        )
        self.text(x + w / 2, y + h / 2 - 5, title, 23, col, 700)
        self.text(x + w / 2, y + h / 2 + 26, sub, 19, MUTED)

    def decision(self, x, y, top, sub, w=278, h=130):
        self.top.append(
            f'<path d="M{x} {y - h / 2} L{x + w / 2} {y} L{x} {y + h / 2} L{x - w / 2} {y} Z" fill="#eef5ff" stroke="#81aade" stroke-width="2"/>'
        )
        self.text(x, y - 4, top, 21, BLUE, 700)
        self.text(x, y + 22, sub, 19, BLUE)

    def line(self, points, both=False, dash=False):
        # Draw explicit arrowheads to keep direction consistent in SVG thumbnail renderers.
        move, *commands = points.split(" ", 2)
        x, y = int(move[1:]), int(commands[0])
        path = [(x, y)]
        for axis, value in re.findall("([HV])([0-9]+)", commands[1]):
            if axis == "H":
                x = int(value)
            else:
                y = int(value)
            path.append((x, y))
        extra = ' stroke-dasharray="8 6"' if dash else ""
        self.top.append(
            f'<path d="{points}" fill="none" stroke="{FLOW}" stroke-width="2.7" stroke-linejoin="round"{extra}/>'
        )

        def tip(origin, point):
            x, y = point
            dx, dy = x - origin[0], y - origin[1]
            length = abs(dx) + abs(dy)
            dx, dy = dx // length, dy // length
            a, b = x - dx * 14, y - dy * 14
            self.top.append(
                f'<path d="M{x} {y} L{a + dy * 7} {b - dx * 7} L{a - dy * 7} {b + dx * 7} Z" fill="{FLOW}"/>'
            )

        tip(path[-2], path[-1])
        if both:
            tip(path[1], path[0])

    def save(self, stem):
        (OUT / (stem + ".svg")).write_text(
            "\n".join(self.top + ["</g></svg>", ""]), encoding="utf-8", newline="\n"
        )


d = Diagram(1, "一台云服务器，两张独立的虚拟网", "管理连接持续在线，业务流量优先直连", 534)
d.text(166, 118, "设备端", 21, MUTED, 700)
d.text(560, 118, "管理网  ·  10.240.61.0/24", 21, BLUE, 700)
d.text(953, 118, "云端", 21, MUTED, 700)
d.box(36, 144, 260, "管理实例", "独立凭据 · 自动重连", BLUE)
d.box(423, 144, 274, "管理网入口", "12120 · 设备接入", BLUE)
d.box(823, 144, 260, "控制中台", "配置下发 22120", BLUE)
d.line("M301 194 H417", True)
d.line("M702 194 H817", True)
d.text(359, 176, "加密", 18, BLUE)
d.text(760, 176, "管理内网", 18, BLUE)
d.text(
    560,
    289,
    "管理网内  ·  申请 19444  ·  续期 19443  ·  指定管理员登录 12443、审批 12445",
    20,
    MUTED,
)
d.top.append('<path d="M36 316H1084" stroke="#d8e2ed" stroke-width="2" stroke-dasharray="6 6"/>')
d.text(560, 358, "业务网  ·  10.240.62.0/24", 21, GREEN, 700)
d.box(36, 388, 260, "设备 A", "独立业务实例", GREEN)
d.box(423, 388, 274, "设备 B", "独立业务实例", GREEN)
d.box(823, 388, 260, "业务接入和中继", "12110 · 同一云服务器", INK)
d.line("M301 438 H417", True)
d.text(360, 421, "P2P", 19, GREEN, 700)
d.line("M702 438 H817", True, True)
d.text(760, 421, "备用", 18, MUTED)
d.line("M166 492 V510 H953 V492", True, True)
d.save("topology")

d = Diagram(
    2, "普通设备申请与审批", "共用安装包，逐台核准。管理网页和申请服务都只在管理网内开放", 447
)
d.box(36, 117, 252, "运行通用包", "共用受限接入凭据", BLUE)
d.box(374, 117, 255, "临时连接管理网", "提交申请并显示核对码", BLUE)
d.decision(862, 167, "核对设备后", "批准入网？", 286, 138)
d.line("M293 167 H368")
d.line("M634 167 H713")
d.line("M862 239 V253 H504 V299")
d.text(676, 244, "批准", 18, GREEN, 700)
d.line("M862 240 V299")
d.text(878, 281, "拒绝或超时", 18, AMBER, 700, "start")
d.box(36, 305, 252, "自动加入业务网", "分配 IP · 优先 P2P", GREEN)
d.box(374, 305, 255, "切换为独立身份", "确认上线后下发配置", GREEN)
d.box(736, 305, 252, "结束本次申请", "不签发独立凭据", AMBER)
d.line("M369 355 H294")
d.save("admission")

d = Diagram(3, "一年期管理凭据自动换发", "设备授权和业务成员资格分别管理", 572)
d.box(36, 115, 267, "定期检查", "凭据有效期 365 天", BLUE)
d.decision(555, 165, "进入到期前", "60 天窗口？", 290, 134)
d.box(805, 115, 278, "继续使用当前凭据", "未到窗口，稍后再检查")
d.line("M308 165 H404")
d.line("M705 165 H799")
d.text(752, 151, "否", 19)
d.line("M555 235 V260")
d.text(574, 252, "是", 18, BLUE, 700, "start")
d.box(416, 266, 278, "核验身份与授权", "已吊销或已过期则拒绝", BLUE)
d.box(36, 266, 267, "保留旧凭据并重试", "仅限旧凭据仍有效", AMBER)
d.box(805, 266, 278, "换发新凭据", "独立 ID，保留原分组", BLUE)
d.line("M699 316 H799")
d.text(750, 300, "通过", 19, GREEN)
d.line("M944 370 V399 H555 V414")
d.decision(555, 481, "新凭据已", "验证上线？", 272, 126)
d.line("M413 481 H169 V372")
d.text(304, 464, "切换失败", 19, AMBER)
d.line("M695 481 H799")
d.text(745, 464, "成功", 19, GREEN)
d.box(805, 431, 278, "吊销旧凭据", "下一周期 365 天", GREEN)
d.save("renewal")

d = Diagram(4, "稳定版优先与本地回退", "只在隔离验证通过后选择项目内的程序版本", 436)
d.box(36, 117, 267, "查询官方稳定版", "核对平台、版本和摘要", BLUE)
d.box(426, 117, 267, "下载并隔离验证", "检查程序、管理和业务连接", BLUE)
d.box(816, 117, 267, "选用稳定版", "保留独立版本目录", GREEN)
d.line("M308 167 H420")
d.line("M698 167 H810")
d.text(756, 150, "通过", 19, GREEN)
d.line("M169 221 V260 H500 V292")
d.line("M593 220 V292")
d.text(348, 247, "不可用、校验或运行失败", 18, AMBER, 700)
d.box(426, 298, 267, "重试仓库 v2.7.2", "核对原包并重新验证", AMBER)
d.line("M421 348 H309")
d.text(365, 332, "失败", 19, AMBER)
d.box(36, 298, 267, "停止并报错", "不使用未验证的程序", AMBER)
d.line("M698 348 H810")
d.text(756, 332, "通过", 19, GREEN)
d.box(816, 298, 267, "选用回退版", "保持原系统服务不变", GREEN)
d.save("fallback")

d = Diagram(5, "管理网失联时的撤权过程", "优先保留已批准设备的业务可用性", 433)
d.box(36, 114, 270, "管理连接中断", "设备暂时收不到变更", BLUE)
d.box(426, 114, 270, "管理员移除成员", "中台保存新的授权状态", AMBER)
d.box(816, 114, 270, "设备仍可使用缓存", "断联期间仍可能通信", AMBER)
d.line("M311 164 H420")
d.line("M701 164 H810")
d.line("M951 218 V291")
d.text(968, 258, "管理网恢复", 18, BLUE, 700, "start")
d.box(816, 297, 270, "重新同步权限", "移除业务接口和缓存", BLUE)
d.box(426, 297, 270, "业务访问终止", "管理凭据仍然独立有效", GREEN)
d.box(36, 297, 270, "设备退役时", "另行吊销管理凭据和证书")
d.line("M811 347 H702")
d.line("M421 347 H312", False, True)
d.save("offline")
