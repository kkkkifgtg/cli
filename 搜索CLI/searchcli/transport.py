"""传输层：模板求值 / HTTP 出口 / MCP JSON-RPC 客户端（exa/keenable/parallel 共用）。

本模块零站点字面量：端点与参数全部来自 EngineSpec（YAML）。
HTTP 出口统一走 webcore.http（searchcli 不接钩子 = 纯直连 + 无规则 + 无池）。
"""
from __future__ import annotations

import json
import re
import uuid as _uuid
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

from webcore.http import (DEFAULT_UA, NET_ERRORS, generic_request, header_lookup)

from .models import EngineSpec


class EngineError(Exception):
    """引擎调用失败：kind ∈ 六分类；status/body 供 classify 复核。"""

    def __init__(self, kind: str, message: str, *, status: int = 0, body: str = ""):
        super().__init__(message)
        self.kind = kind
        self.status = status
        self.body = body


def merge_params(url: str, params: dict) -> str:
    """把参数并入 URL 查询串（同名键覆盖）。"""
    if not params:
        return url
    parts = urlsplit(url)
    q = parse_qs(parts.query)
    for k, v in params.items():
        q[k] = [str(x) for x in v] if isinstance(v, list) else [str(v)]
    merged = {k: (vv[0] if len(vv) == 1 else vv) for k, vv in q.items()}
    return urlunsplit((parts.scheme, parts.netloc, parts.path,
                       urlencode(merged, doseq=True), parts.fragment))


_PLACEHOLDER = re.compile(r"\{\{\s*([\w.]+)\s*\}\}|\{(query|limit|key|session_id|start_epoch|iso|start_date|end_date|uuid)\}")


def render_template(value: Any, vars: dict) -> Any:
    """YAML 模板求值：{{ name }} 与 {query}/{limit}/{key}/{session_id}/{start_epoch}/
    {iso}/{start_date}/{end_date}/{uuid} 占位符；整串恰为单个占位符时保留原类型。"""
    if isinstance(value, dict):
        return {str(k): render_template(v, vars) for k, v in value.items()}
    if isinstance(value, list):
        return [render_template(v, vars) for v in value]
    if not isinstance(value, str):
        return value
    s = value.strip()
    m = _PLACEHOLDER.fullmatch(s)
    if m:
        name = m.group(1) or m.group(2)
        return _lookup(name, vars)
    def _sub(mm):
        name = mm.group(1) or mm.group(2)
        got = _lookup(name, vars)
        return "" if got is None else str(got)
    return _PLACEHOLDER.sub(_sub, value)


def _lookup(name: str, vars: dict):
    if name == "uuid" or name == "session_id":
        return vars.get("session_id") or str(_uuid.uuid4())
    cur: Any = vars
    for seg in name.split("."):
        if isinstance(cur, dict) and seg in cur:
            cur = cur[seg]
        elif isinstance(cur, list):
            try:
                cur = cur[int(seg)]
            except (ValueError, IndexError):
                return None
        else:
            return None
    return cur


# ---------------------------------------------------------------- MCP 客户端 --

def _parse_sse_or_json(raw: str) -> dict:
    """SSE（event: message / data: {json}）与纯 JSON 都能吃。"""
    raw = (raw or "").strip()
    if not raw:
        raise EngineError("invalid-response", "MCP 返回空响应")
    if raw.startswith("{"):
        try:
            return json.loads(raw)
        except ValueError:
            pass
    for line in raw.splitlines():
        line = line.strip()
        if line.startswith("data:"):
            chunk = line[5:].strip()
            if not chunk:
                continue
            try:
                return json.loads(chunk)
            except ValueError:
                continue
    raise EngineError("invalid-response", "MCP 响应无法解析为 JSON", body=raw[:400])


def mcp_tool_call(spec: EngineSpec, arguments: dict, *, key: str | None = None,
                  timeout: int | None = None) -> str:
    """调用 MCP tools/call，返回 result.content[0].text。

    实测契约：必须带浏览器 UA（否则 Cloudflare 403）与双 Accept；
    响应 SSE/JSON 两形态；result.isError → invalid-response。
    """
    headers = {
        "Accept": "application/json, text/event-stream",
        "User-Agent": DEFAULT_UA,
    }
    headers.update(spec.headers or {})
    if key and spec.key_name:
        headers[spec.key_name] = spec.key_scheme.replace("{key}", key)
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": spec.mcp_tool, "arguments": arguments}}
    try:
        status, text, _hdrs, _ck = generic_request(
            "POST", spec.endpoint, headers=headers, json_body=body,
            kind="api", timeout=int(timeout or spec.timeout or 45))
    except NET_ERRORS as e:
        raise EngineError("transient", f"{type(e).__name__}: {e}") from e
    if status != 200:
        raise EngineError("", f"HTTP {status}", status=status, body=text[:600])
    payload = _parse_sse_or_json(text)
    if "error" in payload:
        raise EngineError("", str(payload["error"])[:300], status=status, body=text[:600])
    result = payload.get("result") or {}
    if result.get("isError"):
        content = (result.get("content") or [{}])
        msg = str(content[0].get("text") if content else result)[:300]
        raise EngineError("invalid-response", "MCP isError: " + msg, status=200, body=msg)
    content = result.get("content") or []
    if content and isinstance(content[0], dict):
        return str(content[0].get("text") or "")
    if result.get("structuredContent") is not None:
        return json.dumps(result["structuredContent"], ensure_ascii=False)
    return ""


# ---------------------------------------------------------------- HTTP 出口 --

def http_send(spec: EngineSpec, url: str, *, headers: dict | None = None,
              json_body: Any = None, form_data: dict | None = None,
              key: str | None = None,
              timeout: int | None = None) -> tuple[int, str, dict]:
    """REST/JSON 引擎唯一出口。key 按 key_in 注入 header/query/body；form_data 走表单编码。"""
    h = dict(spec.headers or {})
    h.update(headers or {})
    if spec.browser_ua and not any(k.lower() == "user-agent" for k in h):
        h["User-Agent"] = DEFAULT_UA
    params: dict = {}
    body = json_body
    if key:
        if spec.key_in == "header":
            # key_name 缺省时用 Authorization（多数 JSON API 的惯例）
            h[spec.key_name or "Authorization"] = spec.key_scheme.replace("{key}", key)
        elif spec.key_in == "query" and spec.key_name:
            params[spec.key_name] = key
        elif spec.key_in == "body" and spec.key_name and isinstance(body, dict):
            body = {**body, spec.key_name: key}
    if not any(k.lower() == "user-agent" for k in h):
        h["User-Agent"] = DEFAULT_UA
    full = merge_params(url, params)
    try:
        if form_data is not None:
            status, text, hdrs, _ck = generic_request(
                spec.method, full, headers=h, data=form_data, kind="api",
                timeout=int(timeout or spec.timeout or 20))
        else:
            status, text, hdrs, _ck = generic_request(
                spec.method, full, headers=h, json_body=body, kind="api",
                timeout=int(timeout or spec.timeout or 20))
    except NET_ERRORS as e:
        raise EngineError("transient", f"{type(e).__name__}: {e}") from e
    return status, text, hdrs


def fetch_html(spec: EngineSpec, url: str, *, referer: str | None = None,
               allow_browser: bool = True) -> tuple[int, str]:
    """HTML 引擎取页：webcore.fetch_page（直连→壳页→Edge 兜底）。

    browser_render=true 的引擎（360 实测直连必被反爬）直接走渲染。
    """
    from webcore.http import fetch_page
    headers = dict(spec.headers or {})
    if spec.browser_ua and not any(k.lower() == "user-agent" for k in headers):
        headers["User-Agent"] = DEFAULT_UA
    fetched = fetch_page(
        url, allow_browser=allow_browser, force_browser=spec.browser_render,
        referer=referer, accept_language=headers.pop("Accept-Language", None),
        scroll=spec.browser_render,   # 360 实测懒加载：滚动到底才渲染出全部结果块
        browser_timeout_ms=spec.render_timeout_ms,
        ctx={"searchcli_headers": headers} if headers else None)
    return fetched.status, fetched.html
