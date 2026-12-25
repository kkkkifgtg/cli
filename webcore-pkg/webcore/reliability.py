"""可靠性层：主机级限速、断点续爬、URL 指纹去重、原始响应可重放。

限速口径（2026-12-25 提速改造）：基础间隔由 `configure_rate` 设定，
**每个主机**再乘一个自适应惩罚因子——收到 429/403/412/503 就翻倍（上限 16×），
恢复期按 60s/级逐步回落。意思是：正常站点按基础间隔跑，被限流的站自动慢下来，
不用用户手动调 `--delay` 重跑。
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from pathlib import Path

from urllib.parse import urlsplit

_min_interval: float = 1.0
_last_hit: dict[str, float] = {}
_rate_lock = threading.Lock()

#: 自适应削峰：host → 惩罚级别（0=无，1..4 → 2/4/8/16 倍间隔）
_penalty: dict[str, int] = {}
_recover_at: dict[str, float] = {}
_MAX_LEVEL = 4
_RECOVER_SECONDS = 60.0
_PENALTY_STATUSES = frozenset({429, 403, 412, 503})


def configure_rate(interval: float) -> None:
    global _min_interval
    _min_interval = max(0.0, interval)
    # 重新配置即视为新一轮：清空主机惩罚与排队槽位，避免上一轮的慢速残留
    with _rate_lock:
        _penalty.clear()
        _recover_at.clear()
        _last_hit.clear()


def _decayed_level(host: str, now: float) -> int:
    """取当前惩罚级别；恢复期到一个就降一级（锁内调用）。"""
    level = _penalty.get(host, 0)
    if not level:
        return 0
    at = _recover_at.get(host, 0.0)
    if now < at:
        return level
    level = max(0, level - 1)
    if level:
        _penalty[host] = level
        _recover_at[host] = now + _RECOVER_SECONDS
    else:
        _penalty.pop(host, None)
        _recover_at.pop(host, None)
    return level


def note_response(url: str, status: int) -> None:
    """把响应码喂给限速器：被限流就加大该主机的间隔，成功不主动加速。"""
    host = urlsplit(url).netloc
    if not host:
        return
    now = time.monotonic()
    with _rate_lock:
        if status in _PENALTY_STATUSES:
            level = min(_penalty.get(host, 0) + 1, _MAX_LEVEL)
            _penalty[host] = level
            _recover_at[host] = now + _RECOVER_SECONDS * level
        else:
            _decayed_level(host, now)


def current_interval(url: str) -> float:
    """该 URL 所属主机当前的生效间隔（秒）；0 表示不限速。"""
    if _min_interval <= 0:
        return 0.0
    host = urlsplit(url).netloc
    with _rate_lock:
        level = _decayed_level(host, time.monotonic())
    return _min_interval * (2 ** level)


def rate_limit(url: str) -> None:
    """同主机请求间隔服从泊松过程（指数分布），均值=基础间隔×惩罚因子。

    固定 sleep 压得住速率、压不掉分布——等间隔本身就是机器人特征。
    线程安全：锁内只做「预约槽位」（把计划发出时刻写进 _last_hit），sleep 在锁外——
    并行组的不同主机互不等待，同主机的并发请求自动排队到各自的槽位。
    """
    import random
    host = urlsplit(url).netloc
    now = time.monotonic()
    with _rate_lock:
        interval = 0.0
        if _min_interval > 0:
            mean = _min_interval * (2 ** _decayed_level(host, now))
            interval = random.expovariate(1.0 / mean)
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
    """批量任务的断点续爬：临时文件写入 + os.replace 原子替换，中断可恢复。

    写入策略（提速）：内存集合是权威，`mark` 只标脏；每 20 条或显式 `flush()`
    落盘一次。崩溃最多丢 20 条进度，重跑会命中落盘去重索引，不会重复入库。
    """

    _FLUSH_EVERY = 20

    def __init__(self, path: Path):
        self.path = path
        self.done: set[str] = set()
        self._dirty = 0
        self._lock = threading.Lock()
        self._flush_lock = threading.Lock()
        if path.exists():
            try:
                self.done = set(json.loads(path.read_text(encoding="utf-8")))
            except (json.JSONDecodeError, OSError):
                self.done = set()

    def mark(self, key: str) -> None:
        with self._lock:
            self.done.add(key)
            self._dirty += 1
            due = self._dirty >= self._FLUSH_EVERY
        if due:
            self.flush()

    def flush(self) -> None:
        with self._lock:
            if not self._dirty:
                return
            snapshot = sorted(self.done)
            self._dirty = 0
        with self._flush_lock:  # 多线程同时到阈值时只让一个真正写盘，且不共用 .tmp
            tmp = self.path.with_name(
                f"{self.path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
            tmp.write_text(json.dumps(snapshot, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, self.path)

    def is_done(self, key: str) -> bool:
        return key in self.done


class FingerprintStore:
    """全局 URL 指纹去重（MD5），落盘持久；写入同样按批落盘（见 Checkpoint）。"""

    _FLUSH_EVERY = 50

    def __init__(self, path: Path):
        self.path = path
        self.seen: set[str] = set()
        self._dirty = 0
        self._lock = threading.Lock()
        self._flush_lock = threading.Lock()
        if path.exists():
            try:
                self.seen = set(json.loads(path.read_text(encoding="utf-8")))
            except (json.JSONDecodeError, OSError):
                self.seen = set()

    @staticmethod
    def key(url: str) -> str:
        return hashlib.md5(urlsplit(url)._replace(fragment="").geturl().encode()).hexdigest()

    def seen_url(self, url: str) -> bool:
        return self.seen_url_key(self.key(url))

    def seen_url_key(self, key: str) -> bool:
        return key in self.seen

    def add(self, url: str) -> None:
        self.add_key(self.key(url))

    def add_key(self, key: str) -> None:
        with self._lock:
            self.seen.add(key)
            self._dirty += 1
            due = self._dirty >= self._FLUSH_EVERY
        if due:
            self.flush()

    def flush(self) -> None:
        with self._lock:
            if not self._dirty:
                return
            snapshot = sorted(self.seen)
            self._dirty = 0
        with self._flush_lock:
            tmp = self.path.with_name(
                f"{self.path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
            tmp.write_text(json.dumps(snapshot), encoding="utf-8")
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
