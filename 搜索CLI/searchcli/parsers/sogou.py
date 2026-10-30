"""搜狗解析：a[linkurl] 属性白送真实 URL（实测多数条目有）；
缺失时走 /link?url= 加密跳转链二次解析（实测 200B 小页含 location.replace("真实URL")）。

二次解析是网络往返：串行 + 进程内 memo + resolve_max 上限，
超限/失败的条目保留原链并标 degraded=True（merge 降权，不阻塞主流程）。
"""
from __future__ import annotations

import re
from urllib.parse import urljoin

from bs4 import BeautifulSoup

from ..models import Candidate
from . import register

_REPLACE_RE = re.compile(r'(?:location\.replace\(|URL=)\s*[\x22\x27]?\s*(https?://[^\x22\x27\s>]+)')
_memo: dict[str, str] = {}


def resolve_sogou_link(link_url: str, *, referer: str) -> str:
    """请求搜狗 /link 跳转小页，提取真实 URL；memo 缓存同链不重复请求。"""
    if link_url in _memo:
        return _memo[link_url]
    real = ""
    try:
        from webcore.http import direct_html
        status, body, _meta = direct_html(link_url, referer=referer)
        if status == 200:
            m = _REPLACE_RE.search(body or "")
            if m:
                real = m.group(1).rstrip('\x22\x27')
    except Exception:
        real = ""
    _memo[link_url] = real
    return real


@register("sogou")
def parse_sogou(html: str, *, spec, query: str = "", limit: int = 20,
                ctx: dict | None = None) -> list[Candidate]:
    soup = BeautifulSoup(html or "", "lxml")
    base = spec.endpoint
    out: list[Candidate] = []
    resolved = 0
    resolve_max = int(spec.resolve_max or 10)
    for blk in soup.select("div.vrwrap, div.rb"):
        a = blk.select_one("h3 a[href]")
        if a is None:
            continue
        title = a.get_text(" ", strip=True)
        href = (a.get("href") or "").strip()
        url = (a.get("linkurl") or "").strip()      # 白送的真实 URL 优先
        degraded = False
        if not url:
            if href.startswith("/link"):
                if resolved < resolve_max:
                    url = resolve_sogou_link(urljoin(base, href),
                                             referer=base + "/")
                    resolved += 1
                if not url:
                    url = urljoin(base, href)
                    degraded = True
            elif href.startswith("http"):
                url = href
            else:
                continue
        if not url.startswith("http"):
            continue
        sn = (blk.select_one(".space-txt, .str-text-info, .str_info, p.str_info")
              or blk.select_one("p"))
        out.append(Candidate(url=url, title=re.sub(r"\s+", " ", title)[:300],
                             snippet=(sn.get_text(" ", strip=True) if sn else "")[:400],
                             engine=spec.id, degraded=degraded))
        if len(out) >= limit:
            break
    return out
