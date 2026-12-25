"""find 子命令：垂直源直查（31 个），输出各源自己的结构化 JSON（不折成候选）。

垂直源全部免 key；多数是纯 JSON API（parser=json_paths 之外的直通模式：
paths 为空时原样返回响应 JSON）。两步源（pubmed esearch→esummary）用 chain 段。
"""
from __future__ import annotations

import json as _json
import time

from .credentials import CredentialStore
from .models import EngineSpec
from .output import build_find_payload, emit
from .registry import load_vertical
from .timefilter import parse_time
from .transport import EngineError, http_send, merge_params, render_template


def _resolve_chain(spec: EngineSpec, query: str, store: CredentialStore) -> object:
    """chain 段：steps 依次执行，前步输出注入后步变量 {prev.<路径>}。"""
    steps = (spec.time_filter or {}).get("chain") or []
    prev: object = None
    for step in steps:
        vars = {"query": query, "limit": spec.default_limit}
        if prev is not None:
            vars["prev"] = prev
        params = render_template(step.get("params") or {}, vars) or {}
        body = render_template(step.get("json"), vars) if step.get("json") is not None else None
        form = render_template(step.get("form_body") or {}, vars) or None
        url = merge_params(render_template(str(step.get("url") or spec.endpoint), vars), params)
        method = str(step.get("method") or spec.method or "GET").upper()
        one = EngineSpec(**{**spec.__dict__, "method": method})
        status, text, _h = http_send(one, url, json_body=body,
                                     form_data=form if isinstance(form, dict) else None)
        if status != 200:
            raise EngineError("", f"HTTP {status}", status=status, body=text[:400])
        try:
            prev = _json.loads(text)
        except ValueError:
            prev = text
    return prev


def run_find(source: str, query: str, *, limit: int = 10, no_cache: bool = False,
             save: bool = False, delay_note: str = "") -> int:
    t0 = time.monotonic()
    specs, bad = load_vertical()
    if source not in specs:
        known = ", ".join(sorted(specs)) or "(空)"
        payload = build_find_payload(source, source, query, None,
                                     error=f"未知垂直源；可用：{known}")
        return emit(payload, save=False)
    spec = specs[source]
    if not spec.enabled:
        # enabled:false = 本机实测不可达/已停用（配置里写明原因）。仍然照打外网
        # 既浪费配额也把"已知不能用"伪装成随机失败，这里如实拒绝并指出配置。
        payload = build_find_payload(source, spec.label or source, query, None,
                                     error=f"该源已停用（enabled: false）：{spec.notes or '配置标记为不可用'}")
        return emit(payload, save=False)
    store = CredentialStore()

    # 缓存（find 也走同一套 TTL 缓存）
    from . import cache as _cache
    ckey = _cache.cache_key("find", {"source": source, "q": query, "limit": limit})
    if not no_cache:
        hit = _cache.get(ckey)
        if hit is not None:
            hit = _cache.mark_hit(hit)
            return emit(hit, save=save)

    error = ""
    data: object = None
    try:
        vars = {"query": query, "limit": limit, "query_parts": query.split()}
        if (spec.time_filter or {}).get("chain"):
            data = _resolve_chain(spec, query, store)
        else:
            params = render_template(spec.params, vars) or {}
            body = render_template(spec.json_body, vars) if spec.json_body is not None else None
            form = render_template(spec.form_body, vars) if spec.form_body else None
            url = merge_params(render_template(spec.endpoint, vars), params)
            status, text, _h = http_send(spec, url, json_body=body,
                                         form_data=form if isinstance(form, dict) else None)
            if status != 200:
                error = f"HTTP {status}: {text[:200]}"
            else:
                try:
                    data = _json.loads(text)
                except ValueError:
                    data = text[:4000]
                # paths 声明了裁剪时按 items_path 提取
                items_path = (spec.paths or {}).get("items")
                if items_path and isinstance(data, (dict, list)):
                    from .parsers.json_paths import dig
                    got = dig(data, items_path)
                    if got is not None:
                        data = got
                        if isinstance(data, list) and limit:
                            data = data[:limit]
    except EngineError as e:
        error = str(e)[:300]
    except Exception as e:
        error = f"{type(e).__name__}: {e}"[:300]

    elapsed = int((time.monotonic() - t0) * 1000)
    payload = build_find_payload(source, spec.label or source, query, data,
                                 elapsed_ms=elapsed, error=error)
    if not no_cache and not error:
        _cache.put(ckey, payload)
    return emit(payload, save=save)


def list_sources() -> list[str]:
    specs, _ = load_vertical()
    return sorted(specs)
