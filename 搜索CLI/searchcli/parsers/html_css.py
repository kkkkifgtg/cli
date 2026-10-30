"""配置驱动的 HTML 解析：item 容器 + fields 选择器全在 YAML。

parse 段 schema：
  item: "li.b_algo"                结果容器 CSS
  fields:
    url:     {css: "h2 a", attr: href}     或 {attr: data-pcurl}（容器自身属性）
    title:   {css: "h2 a"}                 无 css = 容器自身文本
    snippet: {css: ".b_caption p"}
"""
from __future__ import annotations

from urllib.parse import urljoin

from bs4 import BeautifulSoup

from ..models import Candidate
from . import register


def _text(node) -> str:
    import re
    t = node.get_text(" ", strip=True) if node else ""
    return re.sub(r"\s+", " ", t).strip()


def _pick(block, fcfg: dict, base_url: str):
    """按字段配置取 (url, text)。fcfg: {css?, attr?}"""
    node = block.select_one(fcfg["css"]) if fcfg.get("css") else block
    if node is None:
        return "", ""
    attr = fcfg.get("attr")
    if attr:
        return (node.get(attr) or "").strip(), _text(node)
    return "", _text(node)


@register("html_css")
def parse_html_css(html: str, *, spec, query: str = "", limit: int = 20,
                   ctx: dict | None = None) -> list[Candidate]:
    cfg = spec.paths or {}
    item_sel = str(cfg.get("item") or "")
    fields = cfg.get("fields") or {}
    soup = BeautifulSoup(html or "", "lxml")
    blocks = soup.select(item_sel) if item_sel else []
    out: list[Candidate] = []
    for blk in blocks:
        url = ""
        ucfg = fields.get("url") or {}
        if ucfg:
            url, _ = _pick(blk, ucfg, spec.endpoint)
        title = ""
        tcfg = fields.get("title") or {}
        if tcfg:
            _, title = _pick(blk, tcfg, spec.endpoint)
        snippet = ""
        scfg = fields.get("snippet") or {}
        if scfg:
            _, snippet = _pick(blk, scfg, spec.endpoint)
        if not url:
            continue
        if not url.startswith("http"):
            url = urljoin(spec.endpoint, url)
        if not title:
            title = url
        out.append(Candidate(url=url, title=title[:300], snippet=snippet[:400],
                             engine=spec.id))
        if len(out) >= limit:
            break
    return out
