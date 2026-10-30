"""B 模式：关键词搜索（百度新闻 + 网易新闻），返回可抓取的文章 URL 列表。"""
from __future__ import annotations

import re
from urllib.parse import quote

from bs4 import BeautifulSoup

from .fetch import fetch_url

NETEASE_ARTICLE_RE = re.compile(r"https?://[\w.-]*163\.com/[\w/-]+/article/[\w-]+\.html")
# 百度自家跳转链与站内导航不算结果（百家号/澎湃号是真实文章宿主，保留）
BAIDU_INTERNAL = (
    "www.baidu.com", "news.baidu.com", "baike.baidu.com", "tieba.baidu.com",
    "zhidao.baidu.com", "image.baidu.com", "video.baidu.com", "map.baidu.com",
    "baidu.com/link", "baidu.com/s?", "haokan.baidu.com", "pan.baidu.com",
    "chat.baidu.com", "wenku.baidu.com", "top.baidu.com", "e.baidu.com",
    "passport.baidu.com",
)


def _is_result_url(url: str) -> bool:
    if not url.startswith("http") or url.count("/") < 3:
        return False
    return not any(b in url for b in BAIDU_INTERNAL)


def baidu_news_search(keyword: str, limit: int = 5) -> list[str]:
    """百度新闻结果页：result-op 容器的 mu 属性携带真实源站 URL。"""
    fetched = fetch_url(f"https://www.baidu.com/s?tn=news&word={quote(keyword)}")
    soup = BeautifulSoup(fetched.html, "html.parser")
    seen: list[str] = []
    for result in soup.select("[class*='result-op']"):
        url = (result.get("mu") or "").strip()
        if not url:
            a = result.select_one("a[href]")
            url = a["href"].strip() if a else ""
        if _is_result_url(url) and url not in seen:
            seen.append(url)
        if len(seen) >= limit:
            break
    return seen


def netease_search(keyword: str, limit: int = 5) -> list[str]:
    """网易站内搜索是 SPA，直连多半是壳页，fetch_url 会自动走浏览器兜底。"""
    fetched = fetch_url(f"https://www.163.com/search?keyword={quote(keyword)}")
    soup = BeautifulSoup(fetched.html, "html.parser")
    seen: list[str] = []
    for a in soup.find_all("a", href=True):
        url = a["href"].strip()
        if NETEASE_ARTICLE_RE.match(url) and url not in seen:
            seen.append(url)
        if len(seen) >= limit:
            break
    return seen


SEARCHERS = {"baidu": ("百度新闻", baidu_news_search), "netease": ("网易新闻", netease_search)}
