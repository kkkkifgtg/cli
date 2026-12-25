"""RSS/OPML URL 发现通道：feed 直连解析 + OPML 批量展开。

用户的澎湃订阅走局域网 RSSHub（如 http://192.168.2.105:1200/thepaper/featured），
微信类订阅走 anyfeeder 代理源——feed 解析出的链接交给统一抓取管线处理。
"""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from urllib.parse import unquote

from .fetch import fetch_url

TAG_RE = re.compile(r"<[^>]+>")


def parse_feed(xml_text: str, limit: int = 20) -> list[dict]:
    """解析 RSS/Atom，返回 [{title, link}]。RSSHub 输出兼容两者，正则兜底 CDATA。"""
    items: list[dict] = []
    try:
        root = ET.fromstring(xml_text)
        entries = root.findall(".//item") or root.findall(".//{http://www.w3.org/2005/Atom}entry")
        for it in entries:
            title = link = None
            for child in it:
                tag = child.tag.rsplit("}", 1)[-1]
                if tag == "title":
                    title = (child.text or "").strip()
                elif tag == "link":
                    link = (child.text or "").strip() or child.get("href") or ""
            if link:
                items.append({"title": title or "(无标题)", "link": unquote(link)})
            if len(items) >= limit:
                return items
    except ET.ParseError:
        pass
    if not items:  # 半残 feed 的正则兜底
        for m in re.finditer(r"<item>[\s\S]*?</item>", xml_text):
            block = m.group(0)
            lm = re.search(r"<link>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</link>", block)
            tm = re.search(r"<title>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</title>", block)
            if lm and lm.group(1).startswith("http"):
                items.append({"title": (tm.group(1) if tm else "(无标题)").strip(),
                              "link": unquote(lm.group(1).strip())})
            if len(items) >= limit:
                break
    return items


def fetch_feed(feed_url: str, limit: int = 20) -> list[dict]:
    # RSS/Atom 是 XML：浏览器渲染出来的 HTML 对 parse_feed 没用，403 时直接失败
    # 比"等 Edge 起浏览器 3 秒+ 再失败"快得多
    fetched = fetch_url(feed_url, allow_browser=False)
    if fetched.status != 200:
        raise RuntimeError(f"feed HTTP {fetched.status}")
    return parse_feed(fetched.html, limit)


def parse_opml(path: str) -> list[dict]:
    """展开 OPML 订阅文件，返回 [{title, xml_url, category}]。"""
    root = ET.parse(path).getroot()
    feeds: list[dict] = []

    def walk(node, category: str = ""):
        for outline in node.findall("outline"):
            xml_url = outline.get("xmlUrl") or ""
            title = outline.get("text") or outline.get("title") or ""
            if xml_url:
                feeds.append({"title": title, "xml_url": xml_url,
                              "category": category or outline.get("category", "")})
            if outline.findall("outline"):
                walk(outline, category or title)

    walk(root.find("body"))
    return feeds


def clean_feed_title(title: str) -> str:
    return TAG_RE.sub("", title).strip()
