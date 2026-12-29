"""Build a self-contained, fictional demonstration of the management page."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DESK = ROOT / "deploy" / "desk"
OUTPUT = ROOT / "dist" / "preview" / "EasyTier-Control-Demo.html"


def render():
    html = (DESK / "network.html").read_text(encoding="utf8")
    html = html.replace("__NATIVE_PORT__", "12443").replace(
        "<title>业务管理", "<title>离线演示 · 业务管理"
    )
    html = html.replace('<script defer src="/network.js"></script>', "")
    for name in ("style.css", "network.css"):
        css = (DESK / name).read_text(encoding="utf8")
        html = html.replace(
            f'<link rel="stylesheet" href="/{name}" />', "<style>" + css + "</style>"
        )
    html = re.sub(
        r'<div class="control-nav">.*?</div>',
        '<div class="control-nav"><strong>离线演示</strong><button id="reset">重置</button></div>',
        html,
        flags=re.S,
    )
    html = html.replace(
        "<head>",
        """<head>
    <meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; connect-src 'none'; base-uri 'none'; form-action 'none'">""",
    )
    html = html.replace(
        "<main>",
        """<main>
      <section class="demo-box"><div><strong>模拟站点 · 所有操作只影响本页</strong>
      <p>可模拟密钥不一致，或用 10.126.126.0/24 测试路由冲突。切换网段可试 10.88.20.0/24。</p></div>
      <button id="break">模拟密钥不一致</button></section>
      <style>
        .demo-box {padding:14px 18px;margin:0 0 24px;background:#e3f2ef;color:#06554e;border:1px solid #c4e3dc;border-radius:12px;display:flex;gap:10px;align-items:center;justify-content:space-between;flex-wrap:wrap}
        .demo-box p {font-size:13px;color:#37655d}.demo-box button{font-weight:600;color:#06554e}
      </style>""",
    )
    script = (ROOT / "tools/demo.js").read_text(encoding="utf8")
    source = (DESK / "network.js").read_text(encoding="utf8")
    return html.replace(
        "</body>", "<script>\n(()=>{\n" + script + "\n" + source + "\n})();\n</script></body>"
    )


if __name__ == "__main__":
    OUTPUT.parent.mkdir(exist_ok=True, parents=True)
    if OUTPUT.resolve() != OUTPUT:
        raise SystemExit("Unexpected output path")
    OUTPUT.write_text(render(), encoding="utf8", newline="\n")
    print(OUTPUT)
