"""通用 JSON 路径解析：items_path + paths 映射全在 YAML（垂直源零代码接入）。

paths:
  items: data.results     结果数组的点路径（可缺省=顶层数组）
  url: url                每条内字段名（可带点路径）
  title: title
  snippet: snippet|content
  published: publishedDate
"""
from __future__ import annotations

import json
from typing import Any

from ..models import Candidate
from . import register


def dig(obj: Any, dotted: str) -> Any:
    cur = obj
    for seg in str(dotted or "").split("."):
        if not seg:
            continue
        if isinstance(cur, dict):
            cur = cur.get(seg)
        elif isinstance(cur, list):
            try:
                cur = cur[int(seg)]
            except (ValueError, IndexError):
                return None
        else:
            return None
    return cur


def parse_json_obj(payload: Any, *, spec, limit: int) -> list[Candidate]:
    paths = spec.paths or {}
    items = dig(payload, paths.get("items", "")) if paths.get("items") else payload
    if not isinstance(items, list):
        return []
    out: list[Candidate] = []
    for it in items:
        if not isinstance(it, dict):
            continue
        url = str(dig(it, paths.get("url", "url")) or "").strip()
        if not url.startswith("http"):
            continue
        title = str(dig(it, paths.get("title", "title")) or "").strip()
        sn_key = paths.get("snippet", "snippet")
        snippet = str(dig(it, sn_key) or "")
        if not snippet and "|" in str(sn_key):
            for alt in str(sn_key).split("|"):
                snippet = str(dig(it, alt.strip()) or "")
                if snippet:
                    break
        published = str(dig(it, paths.get("published", "")) or "") if paths.get("published") else ""
        out.append(Candidate(url=url, title=title[:300] or url,
                             snippet=snippet[:400], engine=spec.id,
                             published=published))
        if len(out) >= limit:
            break
    return out


@register("json_paths")
def parse_json_paths(payload, *, spec, query: str = "", limit: int = 20,
                     ctx: dict | None = None) -> list[Candidate]:
    """payload 可以是 dict（已解析）或 str（原始 JSON 文本）。"""
    if isinstance(payload, (str, bytes)):
        try:
            payload = json.loads(payload)
        except ValueError:
            return []
    # parallel 的双层结构：text 里套 JSON 字符串
    if isinstance(payload, dict) and isinstance(payload.get("__text__"), str):
        try:
            payload = json.loads(payload["__text__"])
        except ValueError:
            return []
    return parse_json_obj(payload, spec=spec, limit=limit)
