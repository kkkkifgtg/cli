"""360 搜索解析（实测结构，2026-10-31）：

- 结果容器：div.res-list（带 data-index/data-pcurl 属性）
- 真实 URL 三形态：
  1. data-pcurl 属性直给（最干净，零额外请求）
  2. a[href] 是 https://m.so.com/jump?u=<urlencoded>&m=…&from=… → u= 参数 unquote 即真实 URL
  3. 两者皆无 → 丢弃该块
- 标题：h3.res-title a（部分块无 h3，回退用 URL 主机名）
- 摘要：div.summary（部分块无，允许为空）
"""
from __future__ import annotations

import re
from urllib.parse import unquote, urlsplit

from bs4 import BeautifulSoup

from ..models import Candidate
from . import register

_JUMP_U = re.compile(r"[?&]u=([^&]+)")


def _real_url(block, a) -> str:
    pcurl = (block.get("data-pcurl") or "").strip()
    if pcurl.startswith("http"):
        return pcurl
    if a is not None:
        href = (a.get("href") or "").strip()
        m = _JUMP_U.search(href)
        if m:
            got = unquote(m.group(1))
            if got.startswith("http"):
                return got
        if href.startswith("http") and "/jump?" not in href:
            return href
    return ""


@register("so360")
def parse_so360(html: str, *, spec, query: str = "", limit: int = 20,
                ctx: dict | None = None) -> list[Candidate]:
    soup = BeautifulSoup(html or "", "lxml")
    out: list[Candidate] = []
    seen: set[str] = set()
    for blk in soup.select("div.res-list"):
        a = blk.select_one("h3.res-title a[href]") or blk.select_one("h3 a[href]") or blk.select_one("a[href]")
        url = _real_url(blk, a)
        if not url or url in seen:
            continue
        # 过滤 360 自家页面（搜索结果跳转/聚合页）
        host = (urlsplit(url).hostname or "").lower()
        if host.endswith("so.com"):
            continue
        seen.add(url)
        title = ""
        if a is not None:
            title = a.get_text(" ", strip=True)
        if not title:
            h3 = blk.select_one("h3")
            title = h3.get_text(" ", strip=True) if h3 else ""
        if not title:
            title = host or url
        sn = blk.select_one("div.summary") or blk.select_one("p")
        site_span = blk.select_one("span.res-site-url")
        out.append(Candidate(
            url=url,
            title=re.sub(r"\s+", " ", title)[:300],
            snippet=(sn.get_text(" ", strip=True) if sn else "")[:400],
            engine=spec.id,
            extras={"site": site_span.get_text(strip=True)} if site_span else {},
        ))
        if len(out) >= limit:
            break
    return out
