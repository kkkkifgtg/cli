"""合并去重排序器：URL 归一 → 多源命中优先（seenIn）→ eTLD+1 站点轮转防刷屏。

只重排、绝不丢弃（共识：合并去重后全部输出，不截断；--limit 由调用方决定）。
"""
from __future__ import annotations

from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .models import Candidate

TRACKING_KEYS = {
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content", "utm_id",
    "gclid", "fbclid", "msclkid", "yclid", "spm", "spm_id_from", "from", "from_source",
    "ref", "referer", "referrer", "_hsenc", "_hsmi", "mc_cid", "mc_eid",
    "scene", "clickid", "campaign_id", "trk", "tt_from", "wxshare_count",
    "share_token", "sharefrom", "share_from", "wxshare", "isappinstalled",
    "vd_source", "vd_medium", "vd_campaign", "vd_term", "vd_content",
}
TRACKING_PREFIXES = ("utm_", "mc_", "pk_", "spm-")

MULTI_SUFFIX = ("com.cn", "net.cn", "org.cn", "gov.cn", "edu.cn", "ac.cn",
                "com.hk", "com.tw", "com.sg", "com.my", "co.uk", "com.au", "co.jp")


def normalize_url(url: str) -> str:
    """scheme+netloc 小写；去 fragment；去跟踪参数；非根路径去末尾斜杠；参数按键排序。"""
    u = (url or "").strip()
    if not u:
        return ""
    try:
        parts = urlsplit(u)
    except ValueError:
        return u
    host = parts.netloc.lower()
    q = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
         if k.lower() not in TRACKING_KEYS
         and not any(k.lower().startswith(p) for p in TRACKING_PREFIXES)]
    q.sort()
    path = parts.path or "/"
    if len(path) > 1 and path.endswith("/"):
        path = path.rstrip("/")
    return urlunsplit((parts.scheme.lower(), host, path, urlencode(q), ""))


def site_of(url: str) -> str:
    """eTLD+1（与 cncrawler.__main__.site_root 同表同算法）。"""
    host = (urlsplit(url).hostname or "").lower()
    parts = [p for p in host.split(".") if p]
    if len(parts) >= 3 and ".".join(parts[-2:]) in MULTI_SUFFIX:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:]) if len(parts) >= 2 else host


def dedupe(results, engine_sites: dict[str, str] | None = None) -> list[Candidate]:
    """跨引擎结果按归一 URL 合并：seen_in 并集、title/snippet 取最长非空、rank 取最优。

    engine_sites：{引擎id: 该引擎自家站点(eTLD+1)}——搜索引擎的导航/聚合/跳转页
    不该进候选（如 360 的自家视频聚合页）。这是通用规则，不含任何站点字面量。
    """
    engine_sites = engine_sites or {}
    buckets: dict[str, Candidate] = {}
    order: list[str] = []
    for res in results:
        if not res.ok:
            continue
        own_site = engine_sites.get(res.engine, "")
        for rank, c in enumerate(res.candidates, 1):
            key = c.normalized or normalize_url(c.url)
            if not key:
                continue
            if own_site and (c.site or site_of(key)) == own_site:
                continue  # 引擎自家页面：导航/聚合/跳转，剔除
            if key not in buckets:
                c.normalized = key
                c.site = c.site or site_of(key)
                c.engine = c.engine or res.engine
                c.rank = rank
                c.seen_in = [res.engine] if res.engine not in c.seen_in else list(c.seen_in)
                buckets[key] = c
                order.append(key)
                continue
            b = buckets[key]
            if res.engine and res.engine not in b.seen_in:
                b.seen_in.append(res.engine)
            if len(c.title or "") > len(b.title or ""):
                b.title = c.title
            if len(c.snippet or "") > len(b.snippet or ""):
                b.snippet = c.snippet
            if not b.published and c.published:
                b.published = c.published
            b.rank = min(b.rank or rank, rank)
            b.degraded = b.degraded and c.degraded
    return [buckets[k] for k in order]


def rank_sort(cands: list[Candidate]) -> list[Candidate]:
    """多源命中优先 → 引擎内名次 → 降级条目靠后。"""
    return sorted(cands, key=lambda c: (-len(c.seen_in), 1 if c.degraded else 0,
                                        c.rank or 999))


def rotate_by_site(items: list[Candidate]) -> list[Candidate]:
    """eTLD+1 分桶轮转：每轮每站最多取一条，防单一站点霸屏。只重排不丢弃。"""
    buckets: dict[str, list[Candidate]] = {}
    for c in items:
        buckets.setdefault(c.site or "?", []).append(c)
    out: list[Candidate] = []
    idx = 0
    while len(out) < len(items):
        progressed = False
        for site in list(buckets):
            lst = buckets[site]
            if idx < len(lst):
                out.append(lst[idx])
                progressed = True
        if not progressed:
            break
        idx += 1
    return out


def filter_by_time(cands: list[Candidate], tw) -> list[Candidate]:
    """候选级二次过滤：有 published 且早于窗口 → 丢；缺 published → 保留。"""
    from .timefilter import within
    if tw is None or tw.is_empty():
        return cands
    out = []
    for c in cands:
        w = within(tw, c.published)
        if w is False:
            continue
        out.append(c)
    return out


def merge(results, *, limit: int = 0, tw=None,
          engine_sites: dict[str, str] | None = None) -> list[Candidate]:
    """完整管线：去重 → 时间过滤 → 排序 → 站点轮转 →（limit>0 才截断）。"""
    cands = dedupe(results, engine_sites=engine_sites)
    cands = filter_by_time(cands, tw)
    cands = rank_sort(cands)
    cands = rotate_by_site(cands)
    if limit and limit > 0:
        cands = cands[:limit]
    return cands
