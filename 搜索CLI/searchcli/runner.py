"""单引擎执行器：缓存 → no-key 跳过 → 执行 → 失败分类 → 重试/轮换 → 冷却。

共识全落在这一个函数里：
- 缺 key 且不可匿名 → skipped(no-key)，不算失败；
- 冷却中 → skipped(cooling)；
- transient → 同引擎重试一次（backoff 后）；
- quota/auth → 先引擎内换 key（KeyRing 拉黑），全部耗尽才引擎级冷却+换引擎；
- bot-wall → 60 秒冷却；
- invalid-response / unknown → 换引擎不冷却。
"""
from __future__ import annotations

import json as _json
import time
from urllib.parse import quote

from webcore.http import is_shell

from . import classify
from .classify import (AUTH, BOT_WALL, INVALID_RESPONSE, QUOTA,
                       TRANSIENT, UNKNOWN)
from .credentials import CredentialStore, KeyRing
from .models import Candidate, EngineResult, EngineSpec
from .parsers import parse as run_parser
from .timefilter import TimeWindow, engine_time_vars
from .transport import (EngineError, fetch_html, http_send, mcp_tool_call,
                        merge_params, render_template)


def build_vars(spec: EngineSpec, query: str, limit: int,
               tw: TimeWindow | None, key: str | None) -> dict:
    vars: dict = {
        "query": query,
        "query_quoted": quote(query),
        "limit": limit,
        "key": key or "",
    }
    if tw is not None and not tw.is_empty():
        vars.update({
            "tier": tw.tier(),
            "days": tw.days,
            "start_epoch": tw.start_epoch(),
            "start_date": tw.start_date(),
            "iso": tw.iso(),
        })
    return vars


def execute_once(spec: EngineSpec, query: str, *, limit: int,
                 tw: TimeWindow | None, key: str | None,
                 allow_browser: bool = True) -> tuple[list[Candidate], bool]:
    """执行一次引擎请求并解析；返回 (候选, time_applied)。失败抛 EngineError。"""
    vars = build_vars(spec, query, limit, tw, key)
    tparams, tbody, time_applied = (engine_time_vars(spec.time_filter, tw)
                                    if tw is not None else ({}, {}, False))

    if spec.transport == "html":
        params = render_template(spec.params, vars) or {}
        params.update(tparams)
        url = merge_params(render_template(spec.endpoint, vars), params)
        status, html = fetch_html(spec, url, allow_browser=allow_browser)
        if status != 200:
            raise EngineError("", f"HTTP {status}", status=status,
                              body=(html or "")[:600])
        if is_shell(status, html):
            raise EngineError(BOT_WALL, "壳页/反爬", status=status,
                              body=(html or "")[:600])
        cands = run_parser(spec.parser, html, spec=spec, query=query, limit=limit)
        return cands, time_applied

    if spec.transport == "json":
        # 未声明 json 段的引擎（GET 型 JSON API）绝不能发 {} 请求体：
        # requests 会把它序列化成 "{}" 并在 GET 上带 Content-Length，
        # 不少 API（hn algolia 等）据此直接回 400。
        body = render_template(spec.json_body, vars) if spec.json_body is not None else None
        if isinstance(body, dict):
            body.update(tbody)
        elif tbody:
            body = dict(tbody)
        params = render_template(spec.params, vars) or {}
        params.update(tparams)
        url = merge_params(render_template(spec.endpoint, vars), params)
        status, text, _hdrs = http_send(spec, url, json_body=body, key=key)
        if status != 200:
            raise EngineError("", f"HTTP {status}", status=status, body=text[:600])
        try:
            payload = _json.loads(text)
        except ValueError:
            raise EngineError(INVALID_RESPONSE, "响应不是合法 JSON",
                              status=status, body=text[:400])
        cands = run_parser(spec.parser, payload, spec=spec, query=query, limit=limit)
        return cands, time_applied

    if spec.transport == "mcp":
        args = render_template(spec.json_body or {}, vars) or {}
        args.update(tbody)
        args.update(tparams)
        text = mcp_tool_call(spec, args, key=key)
        cands = run_parser(spec.parser, text, spec=spec, query=query, limit=limit)
        return cands, time_applied

    raise EngineError(INVALID_RESPONSE, f"未知 transport {spec.transport!r}")


def fetch_one(spec: EngineSpec, query: str, *, limit: int,
              tw: TimeWindow | None, store: CredentialStore,
              book: classify.CooldownBook, allow_browser: bool = True,
              deadline: float | None = None) -> EngineResult:
    """单引擎全语义（见模块 docstring）；deadline 为统一截止的单调时刻。"""
    t0 = time.monotonic()

    def _elapsed() -> int:
        return int((time.monotonic() - t0) * 1000)

    def _remaining() -> float:
        """距统一截止剩余秒数；None 表示不限时。"""
        return 0.0 if deadline is None else max(0.0, deadline - time.monotonic())

    def _timed_out() -> bool:
        return deadline is not None and _remaining() <= 0

    def _timeout() -> EngineResult:
        """截止到点时如实返回超时结果，不再重试或换 key。"""
        return EngineResult(spec.id, False, status="failed", failure="transient",
                            detail="timeout: deadline exceeded", elapsed_ms=_elapsed(),
                            keys_used=keys_used, retried=attempt > 0)

    if deadline is not None and _remaining() <= 0:
        return EngineResult(spec.id, False, status="failed", failure="transient",
                            detail="timeout: deadline exceeded", elapsed_ms=0)

    if book.blocked(spec.id):
        return EngineResult(spec.id, False, status="skipped", detail="cooling",
                            elapsed_ms=_elapsed())

    has_keys = store.has(spec.id, spec.key_env)
    ring: KeyRing | None = store.ring(spec.id, spec.key_env) if has_keys else None
    need_key = spec.requires_key and not spec.anonymous_ok
    if need_key and ring is None:
        return EngineResult(spec.id, False, status="skipped", detail="no-key",
                            elapsed_ms=_elapsed())
    # 三种凭证模式：
    #   none            —— 无 key 可用，纯匿名
    #   anonymous_first —— 免 key 档优先（共识：免费匿名额度优先，用尽再切 Key）
    #   key_only        —— 必须带 key
    if ring is None:
        mode = "none"
    elif spec.anonymous_ok:
        mode = "anonymous_first"
    else:
        mode = "key_only"

    key_index = 0        # 用第几把 key（拉黑后自动跳到下一把）
    keys_used = 0
    attempt = 0          # transient 同引擎重试计数
    last_kind = UNKNOWN
    last_detail = ""
    anonymous_used = False
    stall = 0
    while True:
        if _timed_out():
            return _timeout()
        if mode == "none":
            key = None
        elif mode == "key_only":
            key = ring.peek(key_index) if ring is not None else None
        else:
            # anonymous_first：先匿名，匿名报额度后才切 key
            key = None if not anonymous_used else (ring.peek(key_index) if ring else None)
        try:
            cands, time_applied = execute_once(spec, query, limit=limit, tw=tw,
                                               key=key, allow_browser=allow_browser)
            if not cands:
                last_kind, last_detail = INVALID_RESPONSE, "解析出 0 条"
                break
            for c in cands:
                c.engine = c.engine or spec.id
            return EngineResult(spec.id, True, candidates=cands, status="ok",
                                elapsed_ms=_elapsed(),
                                keys_used=keys_used + (1 if key else 0),
                                retried=attempt > 0, time_applied=time_applied)
        except EngineError as e:
            kind = e.kind or classify.classify(status=e.status, body=e.body,
                                               quota_markers=spec.quota_markers)
            last_kind, last_detail = kind, str(e)[:200]
            if kind in (QUOTA, AUTH) and key is None and mode == "anonymous_first":
                # 匿名额度用尽 → 切到 Key 模式（共识：额度耗尽换 Key/引擎，匿名先试）
                if anonymous_used:
                    # 已经从匿名切到 key 模式过一次了，仍然无 key 可用 → 引擎级冷却并退出
                    book.penalize(spec.id, kind)
                    break
                anonymous_used = True
                attempt = 0
                if ring is not None and ring.remaining > 0:
                    key_index = 0
                    continue
                book.penalize(spec.id, kind)
                break
            if kind in (QUOTA, AUTH) and ring is not None and key is not None:
                ring.burn(key)
                keys_used += 1
                key_index += 1
                if ring.remaining > 0:
                    attempt = 0
                    continue          # 引擎内换下一把 key
                book.penalize(spec.id, kind)
                break
            if kind in (QUOTA, AUTH):
                book.penalize(spec.id, kind)
                break
            if kind == BOT_WALL:
                book.penalize(spec.id, BOT_WALL)
                break
            if kind == TRANSIENT and attempt == 0:
                attempt += 1
                if _timed_out():
                    return _timeout()
                time.sleep(min(1.2 + 1.0, _remaining()) if deadline is not None else 1.2 + 1.0)
                if _timed_out():
                    return _timeout()
                continue              # 同引擎重试一次
            break
        except Exception as e:
            last_kind = classify.classify(exc=e)
            last_detail = f"{type(e).__name__}: {e}"[:200]
            if last_kind == TRANSIENT and attempt == 0:
                attempt += 1
                if _timed_out():
                    return _timeout()
                time.sleep(min(1.2 + 1.0, _remaining()) if deadline is not None else 1.2 + 1.0)
                if _timed_out():
                    return _timeout()
                continue
            break
    return EngineResult(spec.id, False, status="failed", failure=last_kind,
                        detail=last_detail, elapsed_ms=_elapsed(),
                        keys_used=keys_used, retried=attempt > 0)
