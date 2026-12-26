"""规则驱动流水线：按阶段编排 typed rules，产出聚合结果与（受闸门控制的）写回动作。

阶段（rules.STAGES）：session → sequence → request → field → assert → aggregate → action。
其中 request 阶段在 fetch 层生效（rules.apply_request_rules 是单一入口），其余阶段在这里编排。

流水线与站点无关：输入只是一个 URL 加 RULE/ 里的针对性规则；
落盘沿用三轨结构（md 汇总 + json 结构化），根目录与站点名沿用 output 与 sources 注册表。
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from loguru import logger

from . import rules as R
from .extract import site_cfg_for
from webcore.reliability import Checkpoint, backoff_sleep, save_raw
from .rules import Rule, base_context, render, rule_type

WORKDIR = Path(__file__).parent.parent / ".state"


class FlowStore:
    """条目级结果缓存（URL → 已采字段）。

    断点续爬只记"做过了"，聚合却要全部条目：没有这份结果缓存，续跑就会
    把已完成条目的字段丢掉，求和静默缺页。临时文件 + os.replace 原子落盘。
    """

    _FLUSH_EVERY = 20

    def __init__(self, path: Path):
        self.path = path
        self.data: dict[str, Any] = {}
        self._lock = threading.RLock()
        self._flush_lock = threading.Lock()
        self._dirty = 0
        if path.exists():
            try:
                self.data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                self.data = {}

    def get(self, url: str) -> Any:
        with self._lock:
            return self.data.get(url)

    def put(self, url: str, fields: dict) -> None:
        with self._lock:
            self.data[url] = fields
            self._dirty += 1
            due = self._dirty >= self._FLUSH_EVERY
        if due:
            self.flush()

    def flush(self) -> None:
        """批量落盘（同 Checkpoint）：每 20 条或收尾时写一次，避免 n 条 O(n²) 全量重写。"""
        with self._lock:
            if not self._dirty:
                return
            snapshot = dict(self.data)
            self._dirty = 0
        with self._flush_lock:
            tmp = self.path.with_name(
                f"{self.path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
            tmp.write_text(json.dumps(snapshot, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, self.path)


# ------------------------------------------------------------ 通用取值工具 --

def json_get(obj: Any, path: str) -> Any:
    """点号路径取 JSON 字段，支持 `a.b[*].c` 通配与 `a.b.0` 下标。"""
    cur: list[Any] = [obj]
    for part in [p for p in re.split(r"\.", path or "") if p]:
        nxt: list[Any] = []
        wildcard = part.endswith("[*]")
        key = part[:-3] if wildcard else part
        for node in cur:
            if isinstance(node, dict):
                v = node.get(key)
                if v is None:
                    continue
                nxt.extend(v if wildcard and isinstance(v, list) else [v])
            elif isinstance(node, list):
                if wildcard:
                    nxt.extend(node)
                else:
                    try:
                        nxt.append(node[int(key)])
                    except (ValueError, IndexError):
                        continue
        cur = nxt
        if not cur:
            return [] if wildcard else None
    if not cur:
        return None
    return cur if len(cur) != 1 else cur[0]


def _cast(value: Any, spec: str | None) -> Any:
    """按规则声明做类型收敛（接口里常拿字符串承载数字，聚合前必须数字化）。"""
    if spec in ("int", "float") and value is not None:
        try:
            if isinstance(value, list):
                return [int(float(x)) for x in R.flatten_numbers(value)] if spec == "int" \
                    else [float(x) for x in R.flatten_numbers(value)]
            return int(float(value)) if spec == "int" else float(value)
        except (TypeError, ValueError):
            return None
    if spec == "str" and value is not None:
        return str(value)
    return value


def _soup(text: str):
    from bs4 import BeautifulSoup
    return BeautifulSoup(text, "html.parser")


def _group(m, spec: Any) -> str:
    """正则命中后取组：命名组用字符串名，位置组用整数（缺省第 1 组，无分组取整串）。"""
    if isinstance(spec, str):
        return m.group(spec)
    idx = int(spec or 1)
    return m.group(idx) if m.groups() and idx <= len(m.groups()) else m.group(0)


# ---------------------------------------------------------------- 阶段处理器 --

@rule_type("login", "session",
           "会话引导：向认证接口发一次请求，成功后按域保存会话 Cookie 供后续请求使用",
           ("url", "method", "json", "data", "headers", "kind", "success", "cookie_required", "store"))
def _h_login(rule: Rule, ctx: dict) -> dict:
    from webcore.http import NET_ERRORS, generic_request

    p = rule.params
    url = str(render(p.get("url") or ctx["url"], ctx))
    method = str(p.get("method", "POST")).upper()
    body_json = render(p.get("json"), ctx) if p.get("json") is not None else None
    body_data = render(p.get("data"), ctx) if p.get("data") is not None else None
    headers = dict(render(p.get("headers") or {}, ctx))
    try:
        status, text, _rh, cookies = generic_request(
            method, url, headers=headers, json_body=body_json, data=body_data,
            kind=str(p.get("kind", "api")), referer=ctx.get("referer") or ctx.get("entry_url"))
    except NET_ERRORS as e:
        raise RuntimeError(f"会话规则 {rule.rid} 请求失败：{type(e).__name__}: {e}") from e
    try:
        payload: Any = json.loads(text)
    except (ValueError, TypeError):
        payload = {"_raw": (text or "")[:2000]}
    ok = status < 400
    spec = p.get("success") or {}
    if spec:
        if spec.get("regex"):
            ok = bool(re.search(str(spec["regex"]), text or "", re.S))
        elif spec.get("json"):
            got = json_get(payload, str(spec["json"]))
            if "equals" in spec:
                ok = got == render(spec["equals"], ctx)
            else:
                ok = bool(got)
    need = str(p.get("cookie_required", "") or "")
    if ok and need and need not in (cookies or {}):
        ok = False
        logger.warning("[会话] {}：响应里没有出现要求的 Cookie {}", rule.rid, need)
    if not ok:
        raise RuntimeError(f"会话规则 {rule.rid} 未通过：HTTP {status}，响应 {str(payload)[:300]}")
    host = urlsplit(url).netloc.lower()
    jar = R.SESSION_COOKIES.setdefault(host, {})
    jar.update({str(k): str(v) for k, v in (cookies or {}).items()})
    if isinstance(payload, dict):
        ctx["session"].update(payload)
    logger.info("[会话] {}：成功，取得 Cookie {} 项（域 {}）", rule.rid, len(cookies or {}), host)
    return {"rule": rule.rid, "url": url, "status": status, "cookies": len(cookies or {}),
            "response": payload}


@rule_type("bootstrap", "session",
           "会话预热：按顺序调用一个引导/初始化接口（服务端常在此登记会话状态），响应存入上下文，顺带收下服务器下发的 Cookie",
           ("url", "method", "json", "data", "headers", "kind", "referer", "expect", "store",
            "response_proto"))
def _h_bootstrap(rule: Rule, ctx: dict) -> dict:
    from webcore.http import NET_ERRORS, generic_request

    p = rule.params
    url = str(render(p.get("url") or ctx["url"], ctx))
    method = str(p.get("method", "GET")).upper()
    body_json = render(p.get("json"), ctx) if p.get("json") is not None else None
    body_data = render(p.get("data"), ctx) if p.get("data") is not None else None
    headers = dict(render(p.get("headers") or {}, ctx))
    referer = str(render(p.get("referer"), ctx)) if p.get("referer") else (ctx.get("entry_url") or ctx.get("referer"))
    try:
        status, text, _rh, cookies = generic_request(
            method, url, headers=headers, json_body=body_json, data=body_data,
            kind=str(p.get("kind", "api")), referer=referer)
    except NET_ERRORS as e:
        raise RuntimeError("预热规则 " + rule.rid + " 请求失败：" + repr(e)) from e
    host = urlsplit(url).netloc.lower()
    if cookies:
        R.SESSION_COOKIES.setdefault(host, {}).update({str(k): str(v) for k, v in cookies.items()})
    payload = _parse_body(text, p.get("response_proto"))
    ok = status < 400
    exp = p.get("expect") or {}
    if exp.get("json") is not None and "equals" in exp:
        ok = json_get(payload, str(exp["json"])) == render(exp["equals"], ctx)
    elif exp.get("json"):
        ok = bool(json_get(payload, str(exp["json"])))
    elif exp.get("regex"):
        ok = bool(re.search(str(exp["regex"]), text or "", re.S))
    if not ok:
        raise RuntimeError("预热规则 " + rule.rid + " 未达期望 " + str(exp) +
                           "：HTTP " + str(status) + "，响应 " + str(payload)[:300])
    store = str(p.get("store", rule.rid))
    ctx.setdefault("boot", {})[store] = payload
    if isinstance(payload, dict):
        ctx["session"].update(payload)
    logger.info("[预热] {}：HTTP {}，响应存于 session.{}", rule.rid, status, store)
    return {"rule": rule.rid, "url": url, "status": status, "cookies": len(cookies or {}),
            "response": payload}

@rule_type("pagination", "sequence",
           "序号展开：把区间展开成待抓条目；总数来自固定值或另一个接口的字段",
           ("template", "var", "start", "step", "end", "count", "max", "total_from", "referer"))
def _h_pagination(rule: Rule, ctx: dict) -> list[dict]:
    p = rule.params
    var = str(p.get("var", "page"))
    start = int(render(p.get("start", 1), ctx))
    step = int(render(p.get("step", 1), ctx)) or 1
    total: int | None = None
    tf = p.get("total_from") or {}
    if tf.get("url"):
        from .fetch import fetch_url
        target = str(render(tf["url"], ctx))
        ref = str(render(tf.get("referer", ctx.get("entry_url") or ctx["url"]), ctx))
        # total_from 的请求也要带上可声明的循环变量：签名类规则依赖页码算 sign
        tctx = dict(ctx)
        tctx["vars"] = {**(ctx.get("vars") or {}), **(tf.get("vars") or {})}
        tctx.update(tctx["vars"])
        f = _with_retries(lambda: fetch_url(target, referer=ref, ctx=tctx),
                          int(ctx.get("retries", 0) or 0), "总数探测 " + target)
        text = f.html or ""
        val: Any = None
        if tf.get("json"):
            try:
                val = json_get(json.loads(text), str(tf["json"]))
            except (ValueError, TypeError):
                val = None
        if val is None and tf.get("regex"):
            m = re.search(str(tf["regex"]), text, re.S)
            val = _group(m, tf.get("group")) if m else None
        if val is None:
            raise RuntimeError(f"分页规则 {rule.rid}：total_from 未取到总数（{target}）")
        total = int(float(val))
    elif p.get("end") is not None:
        total = int(render(p["end"], ctx)) - start + 1
    elif p.get("count") is not None:
        total = int(render(p["count"], ctx))
    if total is None:
        raise RuntimeError(f"分页规则 {rule.rid}：需要 end / count / total_from 三者之一")
    cap = int(p.get("max", 200))
    if total > cap:
        raise RuntimeError(f"分页规则 {rule.rid}：展开 {total} 条超过 max={cap} 安全上限，"
                           "确有其事请在规则里显式抬高 max")
    tpl = str(p.get("template") or ctx["url"])
    items: list[dict] = []
    seen: set[str] = set()
    for i in range(total):
        n = start + i * step
        item_ctx = dict(ctx)
        item_ctx["vars"] = {var: n, "index": i + 1, "seq": i + 1}
        url = str(render(tpl, item_ctx))
        if url in seen:
            continue
        seen.add(url)
        items.append({"url": url, "vars": item_ctx["vars"],
                      "referer": str(p.get("referer") or ctx.get("entry_url") or ctx["url"])})
    logger.info("[展开] {}：{} 个条目（起始 {}，步长 {}）", rule.rid, len(items), start, step)
    return items


@rule_type("sign", "request",
           "外部算法签名：调用规则指定的算法脚本里的函数，把结果按需写进查询串/请求头/Cookie",
           ("backend", "script", "page", "function", "args", "as", "timeout", "bind",
            "headers", "set_query", "set_headers", "set_cookies"))
def _h_sign(rule: Rule, url: str, headers: dict, cookies: dict, params: dict,
            ctx: dict) -> tuple[str, dict, dict, dict]:
    from .derive import DeriveError, run_in_browser, run_script

    p = rule.params
    args = [render(a, {**ctx, "url": url}) for a in R._as_list(p.get("args") or [])]
    backend = str(p.get("backend") or "local").lower()
    try:
        if backend == "browser":
            # 算法在她原生环境里跑：page 由规则给出（通常是同站的挑战页），
            # cookie/UA 复用当前会话，页面实例按 URL 复用，循环里不会反复启动浏览器
            page = str(render(p.get("page") or ctx.get("entry_url") or ctx["url"], {**ctx, "url": url}))
            value = run_in_browser(page, str(p.get("function") or "sign"), args,
                                   timeout=int(p.get("timeout", 30)),
                                   cookies=R.session_cookies_for(page),
                                   extra_headers={str(k): str(v) for k, v in
                                                 render(p.get("headers") or {}, {**ctx, "url": url}).items()})
        else:
            value = run_script(p["script"], str(p.get("function") or "sign"), args,
                               timeout=int(p.get("timeout", 30)))
    except (DeriveError, KeyError, OSError) as e:
        raise RuntimeError("签名规则 " + rule.rid + " 执行失败：" + str(e)) from e
    ctx.setdefault("sign", {})[str(p.get("as") or "value")] = value
    sctx = {**ctx, "url": url}
    for k, v in (p.get("set_query") or {}).items():
        params[str(k)] = render(v, sctx)
    for k, v in (p.get("set_headers") or {}).items():
        headers[str(k)] = str(render(v, sctx))
    for k, v in (p.get("set_cookies") or {}).items():
        cookies[str(k)] = str(render(v, sctx))
    return url, headers, cookies, params

@rule_type("body", "request",
           "条目请求的请求体与方法：很多接口不是 GET，而是 POST + JSON/protobuf 二进制",
           ("method", "json", "proto", "engine", "page", "function", "args", "warmup", "as"))
def _h_body(rule: Rule, url: str, headers: dict, cookies: dict, params: dict,
            ctx: dict) -> tuple[str, dict, dict, dict]:
    p = rule.params
    method = str(render(p.get("method") or "POST", {**ctx, "url": url})).upper()
    ctx["req_method"] = method
    if p.get("engine"):
        ctx["req_engine"] = str(p["engine"])   # browser = 请求在浏览器里发；page = 由页面自己的函数发
    if p.get("page"):
        ctx["req_page"] = str(render(p["page"], {**ctx, "url": url}))
    if p.get("function"):
        ctx["req_page_function"] = str(p["function"])
    if p.get("args"):
        ctx["req_page_args"] = list(p["args"])
    if p.get("warmup"):
        ctx["req_warmup"] = str(render(p["warmup"], {**ctx, "url": url}))
    if p.get("proto"):
        raw = _encode_proto_body(p["proto"], {**ctx, "url": url})
        ctx["req_body"] = raw
        headers.setdefault("Content-Type", "application/x-protobuf")
    elif "json" in p:
        ctx["req_json"] = render(p["json"], {**ctx, "url": url})
        headers.setdefault("Content-Type", "application/json")
    elif "data" in p:
        ctx["req_data"] = render(p["data"], {**ctx, "url": url})
    if p.get("set_headers"):
        for k, v in (p["set_headers"] or {}).items():
            headers[str(k)] = str(render(v, {**ctx, "url": url}))
    return url, headers, cookies, params


@rule_type("json", "field",
           "从响应 JSON 按路径取字段（支持 a.b[*].c 通配与下标）",
           ("as", "path", "paths", "cast", "default"))
def _h_json(rule: Rule, item: dict) -> Any:
    p = rule.params
    try:
        obj = json.loads(item["text"])
    except (ValueError, TypeError):
        return p.get("default")
    # path 可以是单个路径，也可以是候选列表（取第一个非空）——同一字段在不同响应形态下
    # 位置不同时（JSON / protobuf / 页面转 JSON）不必写多条规则。
    paths = p.get("paths") or [p.get("path", "")]
    val = None
    for cand in R._as_list(paths):
        val = json_get(obj, str(render(cand, item)))
        if val is not None:
            break
    if val is None:
        return p.get("default")
    return _cast(val, p.get("cast"))


@rule_type("regex", "field",
           "正则匹配取值：命名组或组号，multi 时全量收集；接口与纯文本比选择器更稳",
           ("as", "pattern", "group", "multi", "flags", "cast", "default"))
def _h_regex(rule: Rule, item: dict) -> Any:
    p = rule.params
    flags = 0
    for fl in R._as_list(p.get("flags") or []):
        flags |= {"i": re.I, "m": re.M, "s": re.S, "x": re.X}.get(str(fl).lower(), 0)
    pat = str(render(p.get("pattern", ""), item))
    src = item["text"] or ""
    if p.get("multi"):
        vals: list[Any] = []
        for m in re.finditer(pat, src, flags):
            try:
                vals.append(_group(m, p.get("group")))
            except (IndexError, TypeError):
                continue
        return _cast(vals, p.get("cast"))
    m = re.search(pat, src, flags)
    if not m:
        return p.get("default")
    try:
        return _cast(_group(m, p.get("group")), p.get("cast"))
    except (IndexError, TypeError):
        return _cast(m.group(0), p.get("cast"))


@rule_type("css", "field",
           "CSS 选择器取值：文本或指定属性，multi 时返回元素列表；HTML 结构化匹配",
           ("as", "selector", "attr", "join", "multi", "cast", "default"))
def _h_css(rule: Rule, item: dict) -> Any:
    p = rule.params
    sel = str(render(p.get("selector", ""), item))
    try:
        # 同一 item 的多条 css 字段规则复用一份 soup（早先每条规则重解析整篇 HTML）
        soup = item.get("_soup")
        if soup is None:
            soup = item["_soup"] = _soup(item["text"])
        nodes = soup.select(sel)
    except Exception as e:  # 用户写的选择器可能非法
        logger.warning("[字段] {}：选择器 {} 无效：{}", rule.rid, sel, e)
        return p.get("default")
    if not nodes:
        return p.get("default")
    sep = str(p.get("join", " "))
    vals = [(n.get(p["attr"]) if p.get("attr") else n.get_text(sep, strip=True)) for n in nodes]
    vals = [v for v in vals if v]
    if not vals:
        return p.get("default")
    out: Any = vals if p.get("multi") else (vals[0] if len(vals) == 1 else sep.join(vals))
    return _cast(out, p.get("cast"))


@rule_type("proto", "field",
           "按 schema 解 protobuf 二进制响应（.proto 作为规则数据；支持嵌套/repeated）",
           ("as", "schema", "message", "path", "cast", "default"))
def _h_proto(rule: Rule, item: dict) -> Any:
    from webcore.http import text_to_body
    from .protobuf import ProtoError, decode

    p = rule.params
    text = item["text"] or ""
    data: Any = None
    # 响应可能是真 protobuf 二进制，也可能是被页面后端转成 JSON 的对象（page 引擎）。
    # 先按 JSON 试一次——能解就用，省得把 JSON 文本硬当 protobuf 解出一堆乱码。
    try:
        maybe = json.loads(text)
        if isinstance(maybe, (dict, list)):
            data = maybe
    except (ValueError, TypeError):
        data = None
    if data is None:
        try:
            schema = _resolve_schema(p.get("schema"))
            raw = text_to_body(text)
            data = decode(schema, str(p.get("message") or "Response"), raw)
        except (ProtoError, OSError, ValueError) as e:
            logger.warning("[proto] {} 解码失败：{}", rule.rid, e)
            return p.get("default")
    val = json_get(data, str(p["path"])) if p.get("path") else data
    if val is None:
        return p.get("default")
    return _cast(val, p.get("cast"))


def _resolve_schema(spec: Any) -> str:
    """schema 既可以是 .proto 文本，也可以是相对 RULE/ 的 .proto 路径。"""
    if spec is None:
        raise ValueError("proto 规则必须给 schema（.proto 文本或相对 RULE/ 的路径）")
    s = str(spec)
    if "\n" in s or s.strip().startswith("syntax"):
        return s
    return str(R.resolve_data(s))


@rule_type("pdf", "field",
           "从 PDF 提取正文（本地文件或 http 直链）；正文挂在附件上的站点用这个",
           ("as", "source", "pages", "password", "join", "max_chars"))
def _h_pdf(rule: Rule, item: dict) -> Any:
    from .pdfdoc import PdfError, extract
    from .rules import resolve_data

    p = rule.params
    src = str(render(p.get("source") or item["url"], item))
    try:
        if src.startswith(("http://", "https://")):
            got = extract(src, pages=p.get("pages"), password=p.get("password"))
        else:
            got = extract(resolve_data(src), pages=p.get("pages"), password=p.get("password"))
    except (PdfError, OSError) as e:
        logger.warning("[pdf] {} 提取失败：{}", rule.rid, e)
        return p.get("default")
    text = got.get("text") or ""
    cap = p.get("max_chars")
    if cap:
        text = text[: int(cap)]
    return text


@rule_type("link", "field",
           "从页面 HTML 里抽取符合模式的链接（如附件 PDF、下一页），可多选",
           ("as", "pattern", "attr", "multi", "base", "default"))
def _h_link(rule: Rule, item: dict) -> Any:
    from urllib.parse import urljoin

    p = rule.params
    pat = str(render(p.get("pattern") or r"\\.pdf$", item))
    base = str(render(p.get("base") or item["url"], item))
    html = item["text"] or ""
    hrefs: list[str] = []
    for m in re.finditer(r"""href=["']([^"']+)["']""", html, re.I):
        raw = m.group(1)
        if re.search(pat, raw, re.I):
            u = urljoin(base, raw)
            if u not in hrefs:
                hrefs.append(u)
    if not hrefs:
        return p.get("default") if p.get("default") is not None else ([] if p.get("multi") else None)
    return hrefs if p.get("multi") else hrefs[0]


@rule_type("assert", "assert",
           "条目级断言：字段非空 / 取值个数 / JSON 等值 / 文本正则，不成立即跳过该条目",
           ("fields", "count_of", "eq", "gte", "lte", "json", "equals", "text_regex", "must_match"))
def _h_assert(rule: Rule, item: dict) -> tuple[bool, str]:
    p = rule.params
    fields = item.get("fields") or {}
    for name in R._as_list(p.get("fields") or []):
        if not fields.get(str(name)):
            return False, "字段 " + str(name) + " 为空"
    if p.get("count_of"):
        n = len(R.flatten_numbers(fields.get(str(p["count_of"]))))
        if "eq" in p and n != int(p["eq"]):
            return False, str(p["count_of"]) + " 数量 " + str(n) + " != " + str(p["eq"])
        if "gte" in p and n < int(p["gte"]):
            return False, str(p["count_of"]) + " 数量 " + str(n) + " < " + str(p["gte"])
        if "lte" in p and n > int(p["lte"]):
            return False, str(p["count_of"]) + " 数量 " + str(n) + " > " + str(p["lte"])
    if p.get("json") and "equals" in p:
        try:
            got = json_get(json.loads(item["text"]), str(p["json"]))
        except (ValueError, TypeError):
            got = None
        want = render(p["equals"], item)
        if got != want:
            return False, "JSON " + str(p["json"]) + " = " + repr(got) + "，期望 " + repr(want)
    if p.get("text_regex") is not None:
        hit = bool(re.search(str(p["text_regex"]), item["text"] or "", re.S))
        want_hit = bool(p.get("must_match", True))
        if hit != want_hit:
            return False, "文本正则" + ("应命中而未命中" if want_hit else "不该命中却命中")
    return True, ""


_OPS: dict[str, Any] = {
    "sum": lambda xs: sum(xs),
    "count": lambda xs: len(xs),
    "avg": lambda xs: (sum(xs) / len(xs)) if xs else 0,
    "min": lambda xs: min(xs) if xs else 0,
    "max": lambda xs: max(xs) if xs else 0,
    "product": lambda xs: _product(xs),
    "join": lambda xs: ",".join(str(x) for x in xs),
    "first": lambda xs: xs[0] if xs else None,
    "last": lambda xs: xs[-1] if xs else None,
    "unique_count": lambda xs: len(set(str(x) for x in xs)),
}


def _product(xs: list[float]) -> float:
    out = 1.0
    for x in xs:
        out *= x
    return out


@rule_type("reduce", "aggregate",
           "跨条目聚合：把某字段全部取值摊平后求 sum/count/avg/min/max/product/join/first/last/unique_count",
           ("as", "of", "op", "round", "cast"))
def _h_reduce(rule: Rule, ctx: dict) -> Any:
    p = rule.params
    op = str(p.get("op", "sum"))
    if op not in _OPS:
        raise RuntimeError("聚合规则 " + rule.rid + "：未知 op " + repr(op)
                           + "（可用：" + "、".join(_OPS) + "）")
    of = str(p.get("of", ""))
    values: list[Any] = []
    if of.startswith("@vars."):
        # 从循环变量聚合（如页数）：响应里没有回显字段时，展开时已知的页码才是权威
        key = of[len("@vars."):]
        for it in ctx.get("items") or []:
            v = (it.get("vars") or {}).get(key) if isinstance(it, dict) else None
            if v is not None:
                values.append(v)
    else:
        for item in ctx.get("items") or []:
            if not isinstance(item, dict):
                continue
            fields = item.get("fields") if isinstance(item.get("fields"), dict) else item
            values.extend(R._as_list(fields.get(of)))
    numeric = op in ("sum", "avg", "min", "max", "product")
    if numeric:
        nums = R.flatten_numbers(values)
        out: Any = _OPS[op](nums)
        if "round" in p:
            out = round(float(out), int(p["round"]))
        elif op in ("sum", "product", "min", "max") and all(float(v).is_integer() for v in nums):
            out = int(round(float(out)))  # 全整数输入不给出的 .0 尾巴
    else:
        out = _OPS[op](values)
    if p.get("cast") == "int" and out is not None:
        out = int(float(out))
    name = str(p.get("as") or (op + "_" + of))
    ctx.setdefault("agg", {})[name] = out
    return out


@rule_type("submit", "action",
           "写回动作：向接口提交载荷。默认拒绝——须 CLI --allow-write 且规则里 allow: true",
           ("url", "method", "json", "data", "headers", "kind", "allow", "expect", "store",
            "proto", "response_proto"))
def _h_submit(rule: Rule, ctx: dict, allow_write: bool) -> dict:
    from webcore.http import NET_ERRORS, generic_request

    p = rule.params
    if not allow_write:
        logger.warning("[闸门] {}：未加 --allow-write，写回已跳过（只算不提）", rule.rid)
        return {"rule": rule.rid, "skipped": "缺少 --allow-write"}
    if not p.get("allow"):
        logger.warning("[闸门] {}：规则 allow 非 true，写回已跳过", rule.rid)
        return {"rule": rule.rid, "skipped": "规则未声明 allow: true"}
    url = str(render(p.get("url", ctx["url"]), ctx))
    method = str(p.get("method", "POST")).upper()
    body = render(p.get("json"), ctx) if p.get("json") is not None else None
    form = render(p.get("data"), ctx) if p.get("data") is not None else None
    headers = dict(render(p.get("headers") or {}, ctx))
    raw_body = _encode_proto_body(p.get("proto"), ctx) if p.get("proto") else None
    try:
        status, text, _rh, _ck = generic_request(
            method, url, headers=headers, json_body=body, data=form, body_bytes=raw_body,
            kind=str(p.get("kind", "api")), referer=ctx.get("referer") or ctx.get("entry_url"))
    except NET_ERRORS as e:
        raise RuntimeError("写回规则 " + rule.rid + " 请求失败：" + repr(e)) from e
    try:
        payload: Any = json.loads(text)
    except (ValueError, TypeError):
        payload = {"_raw": (text or "")[:2000]}
    ok = status < 400
    exp = p.get("expect") or {}
    if exp.get("json") is not None and "equals" in exp:
        ok = json_get(payload, str(exp["json"])) == render(exp["equals"], ctx)
    elif exp.get("json"):
        ok = bool(json_get(payload, str(exp["json"])))
    elif exp.get("regex"):
        ok = bool(re.search(str(exp["regex"]), text or "", re.S))
    out = {"rule": rule.rid, "url": url, "method": method,
           "payload": body if body is not None else form, "status": status,
           "response": payload, "ok": ok}
    ctx.setdefault("actions", {})[str(p.get("store") or rule.rid)] = out
    logger.info("[写回] {}：HTTP {}，判定 {}", rule.rid, status, "通过" if ok else "未通过")
    return out


# -------------------------------------------------------------------- 编排 --

# 单步重试预算上限：传输层已有连接/状态重试，flow 再无上限叠加会放大卡顿。
_MAX_RETRY_ATTEMPTS = 3
_MAX_BACKOFF_STEP = 3


def _with_retries(fn, retries: int, what: str):
    """通用重试包装：偶发 TLS/连接抖动不该让整条流水线崩掉或静默缺页。
    只用于读侧（会话预热、探测总数、条目抓取）；写回动作一律不重试。"""
    last: Exception | None = None
    budget = min(max(0, int(retries)), _MAX_RETRY_ATTEMPTS - 1)
    for attempt in range(budget + 1):
        try:
            return fn()
        except Exception as e:
            last = e
            if attempt < budget:
                logger.warning("[重试·预算] {} 第 {} 次失败（{}：{}），退避后再试",
                               what, attempt + 1, type(e).__name__, str(e)[:90])
                backoff_sleep(min(attempt + 1, _MAX_BACKOFF_STEP))

            if attempt < retries:
                logger.warning("[重试·预算] {} 第 {} 次失败（{}：{}），退避后再试",
                               what, attempt + 1, type(e).__name__, str(e)[:90])

    raise last if last else RuntimeError(what + " 未知失败")




def _encode_proto_body(spec: Any, ctx: dict) -> bytes:
    """把规则里的 proto 声明编成二进制请求体：{schema, message, fields}。"""
    from .protobuf import encode

    if not isinstance(spec, dict):
        raise RuntimeError("proto 请求体必须是 {schema, message, fields} 映射")
    schema = _resolve_schema(spec.get("schema"))
    message = str(spec.get("message") or "Request")
    return encode(schema, message, render(spec.get("fields") or {}, ctx))


def _parse_body(text: str, spec: Any) -> Any:
    """响应解析：给了 protobuf schema 就按它解，否则按 JSON 解（失败保留原文）。"""
    if spec:
        from webcore.http import text_to_body
        from .protobuf import decode
        try:
            return decode(_resolve_schema(spec.get("schema")),
                          str(spec.get("message") or "Response"), text_to_body(text))
        except Exception as e:
            logger.warning("[proto] 响应解码失败：{}", e)
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        return {"_raw": (text or "")[:2000]}


def _warmup_page(ctx: dict) -> None:
    """在同一页面里补一次 init（由规则 req_warmup 声明），保证页面会话已初始化。

    只在首次进入 page 引擎时做一次；页面实例按 URL 复用，所以后续条目不会重复 init。
    """
    from . import rules as _R
    from webcore.browser import fetch_in_page

    url = ctx.get("req_warmup")
    page = ctx.get("req_page")
    if not url or not page:
        return
    if ctx.get("_warmed") is None:
        ctx["_warmed"] = set()
    done = ctx["_warmed"]
    key = str(page)
    if key in done:
        return
    done.add(key)
    try:
        status, text, _h = fetch_in_page(str(page), str(url), method="GET",
                                         headers={}, body=None, is_binary=False,
                                         cookies=_R.session_cookies_for(str(page)))
        logger.info("[预热·页面] {} → HTTP {}", url, status)
    except Exception as e:
        logger.warning("[预热·页面] {} 失败：{}", url, e)


def render_page(value: Any) -> str:
    """页面地址归一化：规则里可能是模板，也可能已求值。"""
    return str(value)


def _ckpt_key(url: str) -> str:
    import hashlib
    return hashlib.md5(url.encode()).hexdigest()[:12]


def run_flow(entry_url: str, *, allow_write: bool = False, dry_run: bool = False,
             no_browser: bool = False, keep_raw: bool = False,
             task_name: str = "", resume: bool = True, retries: int = 2) -> dict:
    """按阶段跑一条规则驱动流水线，返回汇总（同时三轨落盘）。"""
    retries = min(max(0, int(retries)), _MAX_RETRY_ATTEMPTS - 1)
    base_retries = retries
    cfg = site_cfg_for(entry_url)
    site_name = str(cfg.get("name") or "未知来源")
    base = base_context(entry_url, kind="detail", referer=entry_url, entry_url=entry_url)
    base["retries"] = retries
    summary: dict[str, Any] = {"entry": entry_url, "site": site_name, "sessions": [],
                               "items": [], "aggregates": {}, "actions": {},
                               "skipped": [], "dry_run": dry_run,
                               "rules": [r.rid for r in R.load_rules()]}

    # 1) session 阶段：会话引导
    for rule in R.rules_for(entry_url, stage="session"):
        handler = R.RULE_TYPES[rule.type].handler
        summary["sessions"].append(_with_retries(lambda rule=rule, handler=handler: handler(rule, base),
                                                 retries, "会话规则 " + rule.rid))

    # 2) sequence 阶段：条目展开（无展开规则时就是入口这一条）
    items: list[dict] = []
    seq_rules = R.rules_for(entry_url, stage="sequence")
    for rule in seq_rules:
        items.extend(R.RULE_TYPES[rule.type].handler(rule, base) or [])
    if not items:
        items = [{"url": entry_url, "vars": {}, "referer": entry_url}]
    summary["planned"] = len(items)

    if dry_run:
        logger.info("[演练] 计划 {} 个条目；未发起条目级请求，不聚合、不写回", len(items))
        summary["preview"] = [it["url"] for it in items[:20]]
        summary["collected"] = 0
        return summary

    # 3) 逐条目：抓取 → request（在 fetch 层生效）→ field → assert
    from .fetch import fetch_url
    key = _ckpt_key(entry_url)
    cp = Checkpoint(WORKDIR / ("checkpoint-flow-" + key + ".json"))
    store = FlowStore(WORKDIR / ("flow-items-" + key + ".json"))
    root = _out_root()
    for idx, item in enumerate(items, 1):
        url = item["url"]
        if resume and cp.is_done(url):
            prev = store.get(url)
            # 缓存有效性：条目必须带"非空字段"。历史上出现过只写了旗标、没写数字的残条，
            # 续跑会把它当已完成而静默少一页；这里按字段非空判断，不可信就重采。
            if isinstance(prev, dict) and not any(
                    v not in (None, "", [], {}) for v in prev.values()):
                prev = None
            if prev is not None:  # 续跑也要把已采字段带回聚合，否则求和会静默缺页
                summary["items"].append({"url": url, "vars": item.get("vars", {}),
                                         "fields": prev, "status": 200, "method": "cache",
                                         "resumed": True})
                logger.info("[断点] 复用已采结果：{}", url)
                continue
            logger.warning("[断点] {} 标记已完成但结果不可用，重采", url)
        ctx = _item_ctx(base, item)
        f = None
        last_err: Exception | None = None
        for attempt in range(retries + 1):  # 条目级重试：已在 run_flow 收口到统一预算
            try:
                f = fetch_item(url, ctx, no_browser=no_browser)
                break
            except Exception as e:  # 单条目网络异常不拖垮整条流水线
                last_err = e
                if attempt < retries:
                    logger.warning("[条目 {}/{}] {} 第 {} 次失败（{}），退避重试",
                                   idx, len(items), url, attempt + 1, type(e).__name__)
                    backoff_sleep(min(attempt + 1, _MAX_BACKOFF_STEP))
        if f is None:
            logger.warning("[条目 {}/{}] {} 请求异常：{}", idx, len(items), url, last_err)
            summary["skipped"].append({"url": url,
                                       "reason": type(last_err).__name__ + ": " + str(last_err)})
            continue
        ctx["text"] = f.html or ""
        ctx["resp_headers"] = f.resp_meta or {}
        ctx["status"] = f.status
        if keep_raw:
            save_raw(root, url, ctx["text"])
        if f.status >= 400:
            summary["skipped"].append({"url": url, "reason": "HTTP " + str(f.status),
                                       "effective_url": (f.resp_meta or {}).get("_final_url") or "",
                                       "text": ctx["text"][:200]})
            logger.warning("[条目 {}/{}] {} HTTP {}，跳过", idx, len(items), url, f.status)
            continue
        for rule in R.rules_for(url, stage="field"):
            name = str(rule.params.get("as") or rule.rid.rsplit("/", 1)[-1])
            try:
                ctx["fields"][name] = R.RULE_TYPES[rule.type].handler(rule, ctx)
            except Exception as e:
                logger.warning("[字段] {} 在 {} 上失败：{}", rule.rid, url, e)
                ctx["fields"][name] = None
        ok, why = True, ""
        for rule in R.rules_for(url, stage="assert"):
            ok, why = R.RULE_TYPES[rule.type].handler(rule, ctx)
            if not ok:
                break
        if not ok:
            logger.warning("[断言] {} 未过（{}）→ 跳过该条目", url, why)
            summary["skipped"].append({"url": url, "reason": why})
            continue
        cp.mark(url)
        store.put(url, ctx["fields"])
        summary["items"].append({"url": url, "vars": item.get("vars", {}),
                                 "fields": ctx["fields"], "status": f.status,
                                 "method": f.method,
                                 "effective_url": (f.resp_meta or {}).get("_final_url") or ""})
        logger.info("[条目 {}/{}] {} → {}", idx, len(items), url,
                    {k: (len(v) if isinstance(v, list) else v)
                     for k, v in ctx["fields"].items()} or "无字段规则")
    cp.flush()   # 断点按批落盘（Checkpoint 内部每 20 条刷一次），收尾必须显式刷
    store.flush()

    # 4) aggregate 阶段
    # 聚合同时需要"字段值"和"展开时的循环变量"（如页数），因此传完整条目而不是只传 fields
    base["items"] = summary["items"]
    for rule in R.rules_for(entry_url, stage="aggregate"):
        try:
            summary["aggregates"][str(rule.params.get("as") or rule.rid)] = \
                R.RULE_TYPES[rule.type].handler(rule, base)
        except Exception as e:
            logger.error("[聚合] {}：{}", rule.rid, e)
    base["agg"] = summary["aggregates"]

    # 5) action 阶段（受双闸门控制）
    for rule in R.rules_for(entry_url, stage="action"):
        try:
            summary["actions"][rule.rid] = R.RULE_TYPES[rule.type].handler(rule, base, allow_write)
        except Exception as e:
            logger.error("[写回] {}：{}", rule.rid, e)
            summary["actions"][rule.rid] = {"rule": rule.rid, "error": str(e)}

    summary["collected"] = len(summary["items"])
    summary["saved"] = str(save_flow(summary, site_name,
                                    task_name or Path(urlsplit(entry_url).hostname or "flow").stem))
    return summary


def fetch_item(url: str, ctx: dict, *, no_browser: bool):
    """条目级抓取：先把请求阶段规则**求值一次**得到完整规格，再决定怎么发。

    规则可能声明方法（POST）、请求体（JSON/protobuf 二进制）与签名——这些只在
    规格里出现一次，不存在"先按 GET 发一遍、规则再补一次"的双重求值问题。
    """
    from . import rules as R2
    from webcore.http import Fetched, generic_request
    from .fetch import fetch_url

    base_headers = {}
    spec = R2.build_request_spec(url, base_headers, kind="detail", ctx=ctx, caller=ctx)
    has_body = (spec.body_bytes is not None or spec.json_body is not None
                or spec.data_body is not None)
    if str(ctx.get("req_engine") or "").lower() == "page":
        # 页面会话与直连会话是两套：页面里没有 init 记录时，服务端会判"未初始化/时间戳不符"。
        # 因此首次进 page 引擎前，先在**同一个页面**里执行规则声明的预热（若有）。
        _warmup_page(ctx)
        # 站点要求的参数由它自己的前端函数生成，外部无法复刻（签名读宿主特征、加密带会话态）。
        # 通用解：让页面里那个函数自己去发请求，我们只取回结果。
        from . import rules as _R2
        from webcore.browser import call_page_fetcher
        from webcore.http import Fetched
        page = str(render_page(ctx.get("req_page") or ctx.get("referer") or url))
        func = str(ctx["req_page_function"])
        raw_args = ctx.get("req_page_args") or [url, (ctx.get("vars") or {}).get("page")]
        args = [_R2.render(a, ctx) for a in raw_args]
        import json as _json
        status, text, headers = call_page_fetcher(
            page, func, args, decode_json=True,
            cookies=_R2.session_cookies_for(page), timeout_ms=45000)
        meta = {"_final_url": page}
        meta.update({k: v for k, v in (headers or {}).items() if str(k).lower() == "content-type"})
        return Fetched(url, text, status, "page-fetch", resp_meta=meta)
    if str(ctx.get("req_engine") or "").lower() == "browser":
        # 站点在传输层（TLS/HTTP2 指纹）判爬虫时，只有"请求真的从浏览器里发出"才算数：
        # 用页面内的 fetch 发同一份规格，响应体（含二进制）原样带回。
        from webcore.http import Fetched
        from webcore.browser import fetch_in_page
        status, text, headers = fetch_in_page(
            ctx.get("referer") or url, spec.url, method=spec.method,
            headers=spec.headers, body=spec.body_bytes or spec.json_body or spec.data_body,
            is_binary=spec.body_bytes is not None or True,
            cookies=R2.session_cookies_for(url), timeout_ms=45000)
        meta = {"_final_url": spec.url}
        meta.update({k: v for k, v in (headers or {}).items()
                     if str(k).lower() in ("content-type", "content-length")})
        return Fetched(url, text, status, "browser-fetch", resp_meta=meta)
    if not has_body and spec.method.upper() == "GET":
        return fetch_url(url, allow_browser=not no_browser, referer=ctx.get("referer"), ctx=ctx)
    logger.info("[请求] {} {} | 请求体 {} 字节 {}",
                spec.method, spec.url,
                len(spec.body_bytes or b""),
                (spec.body_bytes or b"")[:64].hex())
    status, text, headers, _cookies = generic_request(
        spec.method, spec.url, headers=base_headers,
        json_body=spec.json_body, data=spec.data_body, body_bytes=spec.body_bytes,
        kind="api", referer=ctx.get("referer"))
    meta = {"_final_url": spec.url}
    meta.update({k: v for k, v in headers.items()
                 if k.lower() in ("content-type", "content-length", "etag", "last-modified")})
    return Fetched(url, text, status, "api", resp_meta=meta)


def _item_ctx(base: dict, item: dict) -> dict:
    """条目上下文：继承全局上下文，替换 URL/循环变量，并清空上一轮的响应槽位。"""
    ctx = dict(base)
    ctx["vars"] = item.get("vars", {})
    ctx.update(item.get("vars", {}))
    ctx.update({"url": item["url"], "referer": item.get("referer") or base.get("entry_url"),
                "text": "", "fields": {}, "resp_headers": {}, "status": 0,
                "req_method": "", "req_body": None, "req_json": None, "req_data": None,
                "req_engine": "", "req_page": "", "req_page_function": "",
                "_warmed": base.get("_warmed") if isinstance(base, dict) else set()})
    return ctx


def _out_root() -> Path:
    from .output import ensure_root
    return ensure_root()


def save_flow(summary: dict, site_name: str, task: str) -> Path:
    """流水线产物三轨落盘：md 汇总（人读）+ json 结构化（机读）。"""
    from .output import sanitize_filename
    root = _out_root()
    d = root / site_name / time.strftime("%Y-%m-%d")
    d.mkdir(parents=True, exist_ok=True)
    stem = time.strftime("%H%M%S") + "-" + sanitize_filename(task)
    md, js = d / (stem + ".md"), d / (stem + ".json")

    items = summary.get("items") or []
    agg = summary.get("aggregates") or {}
    skipped = summary.get("skipped") or []
    lines: list[str] = ["# " + task, ""]
    lines.append("- 入口：" + str(summary.get("entry")))
    lines.append("- 来源：" + site_name)
    lines.append("- 采集时间：" + time.strftime("%Y-%m-%d %H:%M:%S"))
    lines.append("- 计划条目：" + str(summary.get("planned")) + "  成功："
                 + str(summary.get("collected")) + "  跳过：" + str(len(skipped)))
    lines += ["", "## 汇总", ""]
    if agg:
        for k, v in agg.items():
            lines.append("- **" + k + "** = " + str(v))
    else:
        lines.append("- （无聚合结果）")
    if summary.get("sessions"):
        lines += ["", "## 会话引导", ""]
        for s in summary["sessions"]:
            lines.append("- " + str(s.get("rule")) + "：HTTP " + str(s.get("status"))
                         + "，Cookie " + str(s.get("cookies")) + " 项")
    lines += ["", "## 逐条目采集", ""]
    if items:
        keys: list[str] = []
        for it in items:
            for k in it["fields"]:
                if k not in keys:
                    keys.append(k)
        lines.append("| 变量 | " + " | ".join(keys) + " | 实际请求 |")
        lines.append("|" + "|".join(["---"] * (len(keys) + 2)) + "|")
        for it in items:
            cells = [json.dumps(it.get("vars", {}), ensure_ascii=False)]
            for k in keys:
                v = it["fields"].get(k)
                cells.append(json.dumps(v, ensure_ascii=False))
            cells.append(str(it.get("effective_url") or ""))
            lines.append("| " + " | ".join(cells) + " |")
    else:
        lines.append("（无成功条目）")
    if skipped:
        lines += ["", "## 跳过条目（断言未过 / 请求异常）", ""]
        for s in skipped:
            lines.append("- " + str(s.get("url")) + " → " + str(s.get("reason")))
    actions = summary.get("actions") or {}
    if actions:
        lines += ["", "## 写回动作", ""]
        for rid, a in actions.items():
            lines.append("- " + str(rid) + " → " + str(a.get("method")) + " " + str(a.get("url")))
            lines.append("  - 请求体：" + json.dumps(a.get("payload"), ensure_ascii=False))
            lines.append("  - HTTP " + str(a.get("status")) + "，判定："
                         + ("通过" if a.get("ok") else "未通过/跳过"))
            lines.append("  - 响应：" + json.dumps(a.get("response"), ensure_ascii=False)[:800])
    md.write_text("\n".join(lines) + "\n", encoding="utf-8")
    js.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    logger.info("[落盘] {} / {}", md, js)
    return md
