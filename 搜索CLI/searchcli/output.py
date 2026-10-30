"""输出层：stdout 只放 JSON（供 agent 直接 parse），日志一律 stderr。

payload 外层结构（search/site 同形）：
  {kind, query, time, generated_at, cache, engines{used,skipped,failed}, count, candidates[]}
find 输出 {kind:"find", source, label, query, data}（各源自己的结构化 JSON）。
--save 落盘 .state/search-results/<日期>/HHMMSS-<hash>.json。
"""
from __future__ import annotations

import hashlib
import json
import sys
import time
from pathlib import Path

from .models import Candidate, EngineResult
from .paths import RESULTS_DIR


def build_payload(kind: str, query: str, time_label: str,
                  results: list[EngineResult], candidates: list[Candidate],
                  *, cache_state: str = "miss", elapsed_ms: int = 0,
                  extra: dict | None = None) -> dict:
    used = [r.engine for r in results if r.ok]
    skipped = [{"engine": r.engine, "reason": r.detail}
               for r in results if r.status == "skipped"]
    failed = [{"engine": r.engine, "kind": r.failure, "detail": r.detail}
              for r in results if r.status == "failed"]
    payload = {
        "kind": kind,
        "query": query,
        "time": time_label or "",
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "elapsed_ms": elapsed_ms,
        "cache": cache_state,
        "engines": {
            "used": used,
            "skipped": skipped,
            "failed": failed,
            "detail": [r.to_dict() for r in results],
        },
        "count": len(candidates),
        "candidates": [c.to_dict() for c in candidates],
    }
    if extra:
        payload.update(extra)
    return payload


def build_find_payload(source: str, label: str, query: str, data,
                       *, cache_state: str = "miss", elapsed_ms: int = 0,
                       error: str = "") -> dict:
    p = {"kind": "find", "source": source, "label": label, "query": query,
         "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
         "elapsed_ms": elapsed_ms, "cache": cache_state}
    if error:
        p["error"] = error
    else:
        p["data"] = data
    return p


def emit(payload: dict, *, save: bool = False) -> int:
    """stdout 打 JSON；--save 另落盘。返回 exit code（恒 0；参数错在 CLI 层报 2）。"""
    text = json.dumps(payload, ensure_ascii=False, indent=1)
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    sys.stdout.write(text + "\n")
    sys.stdout.flush()
    if save:
        save_payload(payload)
    return 0


def save_payload(payload: dict) -> Path | None:
    try:
        day = time.strftime("%Y-%m-%d")
        d = RESULTS_DIR / day
        d.mkdir(parents=True, exist_ok=True)
        h = hashlib.md5(json.dumps(payload.get("query", ""),
                                   ensure_ascii=False).encode()).hexdigest()[:10]
        p = d / f"{time.strftime('%H%M%S')}-{h}.json"
        p.write_text(json.dumps(payload, ensure_ascii=False, indent=1),
                     encoding="utf-8")
        return p
    except OSError:
        return None
