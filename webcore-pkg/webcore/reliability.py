"""可靠性层：主机级限速、断点续爬、URL 指纹去重、原始响应可重放。

融合来源：Python-200-days day-131（令牌桶/Checkpoint 原子替换）、
spider-flow（URL 去重思想）、xhs-data-engineering（原始响应先落盘可重放）。
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from pathlib import Path

from urllib.parse import urlsplit

_min_interval: float = 3.0
_last_hit: dict[str, float] = {}
_rate_lock = threading.Lock()


def configure_rate(interval: float) -> None:
    global _min_interval
    _min_interval = max(0.0, interval)


def rate_limit(url: str) -> None:
    """同主机请求间隔服从泊松过程（指数分布），均值=_min_interval。

    固定 sleep 压得住速率、压不掉分布——等间隔本身就是机器人特征。
    线程安全：锁内只做「预约槽位」（把计划发出时刻写进 _last_hit），sleep 在锁外——
    并行组的不同主机互不等待，同主机的并发请求自动排队到各自的槽位。
    """
    import random
    host = urlsplit(url).netloc
    now = time.monotonic()
    with _rate_lock:
        interval = random.expovariate(1.0 / _min_interval) if _min_interval > 0 else 0.0
        slot = max(_last_hit.get(host, 0.0) + interval, now)
        _last_hit[host] = slot
    wait = slot - time.monotonic()
    if wait > 0:
        time.sleep(wait)


def backoff_sleep(attempt: int, base: float = 1.5) -> None:
    """指数退避 + 抖动。"""
    import random
    time.sleep(base ** attempt + random.random())


class Checkpoint:
    """批量任务的断点续爬：临时文件写入 + os.replace 原子替换，中断可恢复。"""

    def __init__(self, path: Path):
        self.path = path
        self.done: set[str] = set()
        if path.exists():
            try:
                self.done = set(json.loads(path.read_text(encoding="utf-8")))
            except (json.JSONDecodeError, OSError):
                self.done = set()

    def mark(self, key: str) -> None:
        self.done.add(key)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(sorted(self.done), ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.path)

    def is_done(self, key: str) -> bool:
        return key in self.done


class FingerprintStore:
    """全局 URL 指纹去重（MD5），落盘持久。"""

    def __init__(self, path: Path):
        self.path = path
        self.seen: set[str] = set()
        if path.exists():
            try:
                self.seen = set(json.loads(path.read_text(encoding="utf-8")))
            except (json.JSONDecodeError, OSError):
                self.seen = set()

    @staticmethod
    def key(url: str) -> str:
        return hashlib.md5(urlsplit(url)._replace(fragment="").geturl().encode()).hexdigest()

    def seen_url(self, url: str) -> bool:
        return self.key(url) in self.seen

    def add(self, url: str) -> None:
        self.seen.add(self.key(url))
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(sorted(self.seen)), encoding="utf-8")
        os.replace(tmp, self.path)


def save_raw(root: Path, url: str, html: str) -> Path:
    """原始响应先落盘（--keep-raw），解析失败可重放。"""
    day = time.strftime("%Y-%m-%d")
    d = root / "原始响应" / day
    d.mkdir(parents=True, exist_ok=True)
    name = f"{time.strftime('%H%M%S')}-{FingerprintStore.key(url)[:12]}.html"
    p = d / name
    p.write_text(html, encoding="utf-8", errors="replace")
    return p
