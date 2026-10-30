"""还原验证：把抓回的 Markdown 还原成新闻样式网页，与原站并排对照。

- 还原度评分：保留正文的分块在原站纯文本中的命中率（客观指标）
- 对照页：左栏我们的渲染稿，右栏原站整页截图（Playwright/Edge）
"""
from __future__ import annotations

import base64
import html as html_mod
import json
import re
import time
from pathlib import Path

PAGE_CSS = """
body{font-family:"Microsoft YaHei","PingFang SC",serif;margin:0;background:#f5f5f5}
.wrap{display:flex;gap:8px;height:100vh}
.col{flex:1;background:#fff;overflow:auto;border:1px solid #ddd}
.bar{background:#1a73e8;color:#fff;padding:8px 14px;font-size:14px;position:sticky;top:0}
article{max-width:680px;margin:24px auto;padding:0 16px;line-height:1.9;color:#222}
article h1{font-size:24px;line-height:1.5}article h2{font-size:19px;border-left:4px solid #1a73e8;padding-left:8px}
.meta{color:#777;font-size:13px;border-bottom:1px solid #eee;padding-bottom:12px}
.meta li{list-style:none}ul.meta{padding-left:0}
p{text-align:justify}img{max-width:100%}
.right img{width:100%}
.score{padding:10px 16px;background:#fffbe6;border-bottom:1px solid #f0e6a0;font-size:14px}
"""

def _md_to_body(md_text: str) -> str:
    """极简 Markdown→HTML：标题/元信息列表/## 小节/段落，足够还原校对用。"""
    if "\n---\n" in md_text:
        head, body = md_text.split("\n---\n", 1)
    else:
        head, body = "", md_text
    out = ["<h1>" + html_mod.escape(head.splitlines()[0].lstrip("# ")) + "</h1>"]
    meta_lines = [ln for ln in head.splitlines()[1:] if ln.strip().startswith("- ")]
    if meta_lines:
        out.append('<ul class="meta">' + "".join(f"<li>{html_mod.escape(l.lstrip('- '))}</li>" for l in meta_lines) + "</ul>")
    para: list[str] = []
    for block in body.split("\n\n"):
        block = block.strip()
        if not block:
            continue
        if block.startswith("## "):
            if para:
                out.append("<p>" + html_mod.escape("\n".join(para)).replace("\n", "<br>") + "</p>")
                para = []
            out.append("<h2>" + html_mod.escape(block[3:].splitlines()[0]) + "</h2>")
            rest = "\n".join(block.splitlines()[1:]).strip()
            if rest:
                para.append(rest)
        else:
            para.append(block)
    if para:
        out.append("<p>" + html_mod.escape("\n".join(para)).replace("\n", "<br>") + "</p>")
    return "\n".join(out)


def _plain_text(html_str: str) -> str:
    t = re.sub(r"<(script|style)[\s\S]*?</\1>", " ", html_str, flags=re.I)
    t = re.sub(r"<[^>]+>", " ", t)
    return re.sub(r"\s+", "", t.replace("&nbsp;", " "))


def fidelity(kept_text: str, original_html: str) -> dict:
    """还原度：正文 5 个分块在原站纯文本中的命中率 + 长度比。"""
    orig = _plain_text(original_html)
    kept = re.sub(r"\s+", "", kept_text)
    n = max(1, len(kept) // 5)
    chunks = [kept[i * n:(i + 1) * n] for i in range(5) if kept[i * n:(i + 1) * n]]
    hits = sum(1 for c in chunks if len(c) >= 30 and c in orig)
    return {"chunks": len(chunks), "hits": hits, "ratio": len(kept) / max(1, len(orig)),
            "score": hits / max(1, len(chunks))}


def _screenshot(url: str) -> str:
    from webcore import browser
    pw = browser._start_pw()
    b = browser._launch_channel()
    page = b.new_page(locale="zh-CN", viewport={"width": 900, "height": 1400})
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=30000)
        page.wait_for_timeout(3000)
        return base64.b64encode(page.screenshot(full_page=False)).decode()
    finally:
        page.close()
        b.close()


def verify(md_path: str, out_dir: Path | None = None) -> dict:
    md = Path(md_path)
    meta_path = md.with_suffix(".json")
    meta = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.exists() else {}
    url = meta.get("url", "")
    md_text = md.read_text(encoding="utf-8")
    body = md_text.split("\n---\n", 1)[-1]

    from .fetch import fetch_url
    fetched = fetch_url(url)
    fid = fidelity(body, fetched.html)

    try:
        shot = _screenshot(url)
        right = f'<img src="data:image/png;base64,{shot}" alt="原站截图">'
    except Exception as e:
        right = f'<p>原站截图失败：{e}（可改用浏览器打开原站人工比对）</p>'

    page = f"""<!doctype html><html lang=zh><head><meta charset=utf-8>
<title>还原验证 - {html_mod.escape(meta.get('title', md.stem))}</title><style>{PAGE_CSS}</style></head>
<body><div class=wrap><div class=col>
<div class=bar>我们的还原稿（{meta.get('site','?')}）｜还原度：{fid['hits']}/{fid['chunks']} 块命中，长度比 {fid['ratio']:.0%}</div>
<div class=score>对照方法：左栏为抓取内容渲染稿，右栏为原站实时截图。逐屏比对标题、段落顺序、小节层级是否一致。</div>
<article>{_md_to_body(md_text)}</article></div>
<div class="col right"><div class=bar>原站实时截图（{html_mod.escape(url)}）</div>{right}</div></div></body></html>"""

    target_dir = out_dir or md.parent
    out = target_dir / f"还原验证-{md.stem}.html"
    out.write_text(page, encoding="utf-8")
    return {"file": str(out), "fidelity": fid}
