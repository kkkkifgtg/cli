"""YAML 解析缓存：sources.yaml / RULE/*.yaml 每次进程启动都要重新解析。

实测（本机）：sources.yaml + sources.user.yaml 约 155ms，81 条 RULE 约 320ms，
合计约占 CLI 启动的四成；而这些文件几乎不变。这里按「文件内容 sha1」做
进程间缓存，命中直接返回上次解析好的 JSON 结构，未命中才走 YAML。

正确性边界：
- 缓存键是文件内容哈希，不是 mtime —— 同秒内改文件、touch 不改内容都不会误用旧值；
- 只缓存能无损 JSON 往返的结构（YAML 的 tuple / 非字符串键 / 日期一律不缓存）；
- 缓存文件损坏、目录不可写都静默降级为「照常解析」，不影响功能；
- 写入用进程/线程唯一临时文件 + os.replace，多进程并发不会写坏。
"""
from __future__ import annotations

import atexit
import copy
import hashlib
import json
import os
import threading
from pathlib import Path

import yaml

_ROOT = Path(__file__).resolve().parent.parent
_CACHE_PATH = _ROOT / ".state" / "yaml-cache.json"
_VERSION = 1
_lock = threading.RLock()
_flush_lock = threading.Lock()
_dirty = False
_entries: dict[str, list] = {}


def _load_cache() -> dict[str, list]:
    try:
        raw = json.loads(_CACHE_PATH.read_text(encoding="utf-8"))
        if raw.get("version") == _VERSION and isinstance(raw.get("entries"), dict):
            # 只保留项目内文件：测试/临时 --rules 文件不该长期占缓存
            prefix = str(_ROOT).lower()
            return {k: v for k, v in raw["entries"].items() if k.startswith(prefix)}
    except (OSError, ValueError, TypeError):
        pass
    return {}


def _flush() -> None:
    global _dirty
    with _lock:
        if not _dirty:
            return
        payload = {"version": _VERSION, "entries": _entries}
        _dirty = False
    with _flush_lock:
        try:
            _CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
            tmp = _CACHE_PATH.with_name(
                f"{_CACHE_PATH.name}.{os.getpid()}.{threading.get_ident()}.tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, _CACHE_PATH)
        except OSError:
            pass  # 状态目录不可写：下次照常解析，只是没省下时间


_entries = _load_cache()
atexit.register(_flush)


def _cacheable(data) -> bool:
    try:
        roundtrip = json.loads(json.dumps(data, ensure_ascii=False))
    except (TypeError, ValueError):
        return False
    return roundtrip == data


def load_yaml(path: str | Path, loader=yaml.SafeLoader):
    """解析 YAML（带内容哈希缓存）；文件不存在时返回 {}（与旧调用方一致）。"""
    global _dirty
    p = Path(path)
    try:
        raw = p.read_bytes()
    except OSError:
        return {}
    resolved = p.resolve()
    key = str(resolved).lower()
    in_project = key.startswith(str(_ROOT).lower())
    sig = hashlib.sha1(raw).hexdigest()
    with _lock:
        hit = _entries.get(key) if in_project else None
        if hit and hit[0] == sig:
            return copy.deepcopy(hit[1])
    data = yaml.load(raw.decode("utf-8-sig"), Loader=loader)
    if data is None:
        data = {}
    if in_project and _cacheable(data):
        with _lock:
            _entries[key] = [sig, copy.deepcopy(data)]
            _dirty = True
    return data
