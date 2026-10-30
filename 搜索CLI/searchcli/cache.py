"""查询结果缓存：按「查询+参数」哈希落盘，TTL 默认 300 秒（5 分钟）。

键必须含所有影响结果的参数（query/engines/time/limit），否则 --time week
会命中无过滤的缓存（串味）。坏文件顺手删；--no-cache 绕过读但仍写。
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path
from typing import Any

from .paths import CACHE_DIR

DEFAULT_TTL = 300.0


def cache_key(kind: str, params: dict) -> str:
    payload = json.dumps({"k": kind, "p": params}, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]


def _path(key: str, cache_dir: Path | None = None) -> Path:
    return Path(cache_dir or CACHE_DIR) / f"{key}.json"


def get(key: str, *, ttl: float = DEFAULT_TTL, cache_dir: Path | None = None) -> Any | None:
    p = _path(key, cache_dir)
    if not p.exists():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        try:
            p.unlink()
        except OSError:
            pass
        return None
    if ttl > 0 and time.time() - float(data.get("ts", 0)) > ttl:
        return None
    return data.get("payload")


def put(key: str, payload: Any, *, cache_dir: Path | None = None) -> None:
    p = _path(key, cache_dir)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps({"ts": time.time(), "payload": payload},
                                  ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, p)
    except OSError:
        pass  # 缓存写不进去不致命


def prune(max_age: float = 86400.0, cache_dir: Path | None = None) -> int:
    d = Path(cache_dir or CACHE_DIR)
    if not d.is_dir():
        return 0
    n = 0
    now = time.time()
    for p in d.glob("*.json"):
        try:
            if now - p.stat().st_mtime > max_age:
                p.unlink()
                n += 1
        except OSError:
            pass
    return n
