"""MCP 文本块解析（exa / keenable 共用）与 parallel 的双层 JSON。

实测格式：
  exa：      Title: …\nURL: …\nPublished: …\nAuthor: …\nHighlights:\n…（多条以 \n\n 或 --- 分隔）
  keenable： Title: …\nURL: …\nAcquired: YYYY-MM-DD\nSnippets:\n…
  parallel： result.content[0].text 是一段 JSON 字符串（二次 json.loads，走 json_paths）
"""
from __future__ import annotations

import json
import re

from ..models import Candidate
from . import register

_BLOCK_SPLIT = re.compile(r"\n\s*(?:---+|={3,})\s*\n|\n\n(?=Title:)")
_TITLE = re.compile(r"^Title:\s*(.+)$", re.M)
_URL = re.compile(r"^URL:\s*(\S+)\s*$", re.M)
_PUBLISHED = re.compile(r"^(?:Published|Acquired|Date):\s*(.+)$", re.M)


@register("mcp_text")
def parse_mcp_text(text: str, *, spec, query: str = "", limit: int = 20,
                   ctx: dict | None = None) -> list[Candidate]:
    out: list[Candidate] = []
    seen: set[str] = set()
    for block in _BLOCK_SPLIT.split(text or ""):
        mu = _URL.search(block)
        if not mu:
            # 兜底：块内任意 http URL
            any_url = re.search(r'https?://[^\s\)\]"\'<>]+', block)
            if not any_url:
                continue
            url = any_url.group(0).rstrip(".,;")
        else:
            url = mu.group(1).strip()
        if url in seen:
            continue
        seen.add(url)
        mt = _TITLE.search(block)
        title = mt.group(1).strip() if mt else ""
        mp = _PUBLISHED.search(block)
        published = mp.group(1).strip() if mp else ""
        if published.lower() in ("n/a", "none", ""):
            published = ""
        # 摘要 = 块里去掉 Title/URL/Published/Author/Highlights/Snippets 行后的正文
        body_lines = [ln for ln in block.splitlines()
                      if ln.strip() and not re.match(
                          r"^(Title|URL|Published|Acquired|Date|Author|Highlights|Snippets):",
                          ln.strip())]
        snippet = " ".join(body_lines).strip()
        out.append(Candidate(url=url, title=title[:300] or url,
                             snippet=re.sub(r"\s+", " ", snippet)[:400],
                             engine=spec.id, published=published))
        if len(out) >= limit:
            break
    return out


@register("parallel_json")
def parse_parallel(text: str, *, spec, query: str = "", limit: int = 20,
                   ctx: dict | None = None) -> list[Candidate]:
    """parallel MCP：text 是 JSON 字符串，results[]{url,title,publish_date,excerpts[]}。"""
    from .json_paths import parse_json_obj
    try:
        payload = json.loads(text) if isinstance(text, str) else (text or {})
    except ValueError:
        return []
    results = payload.get("results") or []
    out: list[Candidate] = []
    for r in results[:limit]:
        if not isinstance(r, dict):
            continue
        url = str(r.get("url") or "").strip()
        if not url.startswith("http"):
            continue
        exc = r.get("excerpts") or []
        snippet = " ".join(str(x) for x in exc) if isinstance(exc, list) else str(exc)
        out.append(Candidate(url=url, title=str(r.get("title") or url)[:300],
                             snippet=re.sub(r"\s+", " ", snippet)[:400],
                             engine=spec.id,
                             published=str(r.get("publish_date") or "")))
    return out
