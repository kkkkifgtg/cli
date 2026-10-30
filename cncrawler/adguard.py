"""AdGuard/EasyList 广告过滤规则接入（节点级确定性清洗）。

解析 EasyList China 等 ADBlock 语法过滤表的 Cosmetic 规则：
  example.com##.ad-class        → 域名限定的元素隐藏选择器
  ##.ad-class                   → 全局元素隐藏选择器
  example.com#@#.keep           → 例外（白名单），命中则保留
选择器直接交给 BeautifulSoup (soupsieve) 执行；不支持的 CSS4 伪类自动跳过。
规则表缓存在 .state/filters/，7 天过期。
"""
from __future__ import annotations

import re
import time
from pathlib import Path
from urllib.parse import urlsplit

import requests
from loguru import logger

FILTER_URLS = [
    "https://easylist-downloads.adblockplus.org/easylistchina.txt",  # EasyList China
]

STATE = Path(__file__).parent.parent / ".state" / "filters"
TTL = 7 * 24 * 3600
_cosmetic_cache: tuple[float, list] | None = None  # (loaded_at, [(domains|None, selector, neg_domains)])

_RULE_RE = re.compile(r"^(?:(?P<domains>[^#$!@][^#]*?)#@?#(?P<sel>.+))?$")


def _fetch_filters() -> list[str]:
    STATE.mkdir(parents=True, exist_ok=True)
    lines: list[str] = []
    for url in FILTER_URLS:
        cache = STATE / (urlsplit(url).netloc + urlsplit(url).path.replace("/", "_"))
        if cache.exists() and time.time() - cache.stat().st_mtime < TTL:
            text = cache.read_text(encoding="utf-8", errors="replace")
        else:
            try:
                text = requests.get(url, timeout=(3, 30)).text
                cache.write_text(text, encoding="utf-8")
                logger.info("[过滤器] 已更新 {}（{} 行）", cache.name, text.count("\n"))
            except requests.RequestException as e:
                logger.warning("[过滤器] {} 下载失败：{}", url, e)
                text = cache.read_text(encoding="utf-8", errors="replace") if cache.exists() else ""
        lines.extend(text.splitlines())
    return lines


def load_cosmetic_rules() -> list[tuple[set[str] | None, str, set[str]]]:
    """返回 [(限定域集合或 None(全局), 选择器, 例外域集合)]，按选择器长度升序。"""
    global _cosmetic_cache
    if _cosmetic_cache is not None:
        return _cosmetic_cache[1]
    rules: list[tuple[set[str] | None, str, set[str]]] = []
    positives: dict[str, tuple[set[str] | None, set[str]]] = {}
    for line in _fetch_filters():
        line = line.strip()
        if not line or line.startswith(("!", "[Adblock")):
            continue
        m = re.match(r"^(?P<dom>[^#]*?)#@?#(?P<sel>.+)$", line)
        if not m:
            continue
        dom_part, sel = m.group("dom").strip(), m.group("sel").strip()
        domains = ({d.lstrip("~").strip().lower()
                    for d in dom_part.split(",") if d.strip() and not d.startswith("~")}
                   if dom_part else None)
        if "#@#" in line:  # 例外规则
            if sel in positives:
                old_dom, neg = positives[sel]
                neg = neg | domains if domains else neg
                positives[sel] = (old_dom, neg)
            else:
                positives[sel] = (None, domains or set())
        else:
            old_dom, neg = positives.get(sel, (None, set()))
            merged = (domains if (domains and old_dom is None) else (old_dom | domains if old_dom and domains else old_dom))
            positives[sel] = (merged, neg)
            rules.append((merged, sel, neg))
    rules.sort(key=lambda r: len(r[1]))
    _cosmetic_cache = (time.time(), rules)
    return rules


def clean_by_rules(soup, url: str, max_rules: int = 0) -> int:
    """按 Cosmetic 规则剔除广告节点，返回剔除数。选择器批量合并执行以降开销。"""
    host = urlsplit(url).netloc.lower()
    rules = load_cosmetic_rules()
    if max_rules:
        rules = rules[:max_rules]
    batch: list[str] = []
    removed = 0

    def _flush():
        nonlocal removed, batch
        if not batch:
            return
        try:
            for node in soup.select(", ".join(batch)):
                node.decompose()
                removed += 1
        except Exception:
            pass  # soupsieve 不支持的伪类整批跳过
        batch = []

    for domains, sel, neg in rules:
        if domains and host not in domains and not any(host.endswith(d) for d in domains):
            continue
        if neg and (host in neg or any(host.endswith(d) for d in neg)):
            continue
        if not sel or "/" in sel or "{" in sel:  # 非 CSS 内容（regex 规则等）不适用
            continue
        batch.append(sel)
        if len(batch) >= 50:
            _flush()
    _flush()
    return removed
