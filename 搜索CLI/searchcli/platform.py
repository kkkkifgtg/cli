"""site 子命令：平台源检索（8 个），输出与 search 同形的候选 JSON。

平台源走与 web 引擎完全同一条候选管线（fetch_one → merge），
只是引擎表来自 config/platform/、组语义为单引擎直查。
"""
from __future__ import annotations

import time

from .classify import BOOK
from .credentials import CredentialStore
from .merge import merge
from .models import EngineResult
from .output import build_payload, emit
from .registry import load_platforms
from .runner import fetch_one
from .timefilter import parse_time


def run_site(platform: str, query: str, *, limit: int = 0, tw=None,
             no_cache: bool = False, save: bool = False) -> int:
    t0 = time.monotonic()
    specs, bad = load_platforms()
    if platform not in specs:
        known = ", ".join(sorted(specs)) or "(空)"
        payload = build_payload("site", query, "", [], [],
                                extra={"error": f"未知平台；可用：{known}"})
        return emit(payload, save=False)
    spec = specs[platform]
    store = CredentialStore()

    from . import cache as _cache
    ckey = _cache.cache_key("site", {"platform": platform, "q": query,
                                     "limit": limit,
                                     "time": tw.raw if tw else ""})
    if not no_cache:
        hit = _cache.get(ckey)
        if hit is not None:
            hit = _cache.mark_hit(hit)
            return emit(hit, save=save)

    n = int(limit or spec.default_limit or 20)
    res: EngineResult = fetch_one(spec, query, limit=n, tw=tw, store=store,
                                  book=BOOK)
    # 平台源不传 engine_sites：Web 引擎的"自家站点过滤"是为了剔除搜索引擎自己的
    # 导航/聚合/跳转页；平台源（GitHub / HN / StackOverflow…）的结果本来就全在
    # 该平台域名下，套用同一规则会把全部候选当成自家页剔除（实测 count 恒 0）。
    merged = merge([res], limit=limit, tw=tw)
    elapsed = int((time.monotonic() - t0) * 1000)
    payload = build_payload("site", query, tw.raw if tw else "", [res], merged,
                            elapsed_ms=elapsed,
                            extra={"platform": platform})
    if not no_cache:
        _cache.put(ckey, payload)
    return emit(payload, save=save)


def list_platforms() -> list[str]:
    specs, _ = load_platforms()
    return sorted(specs)
