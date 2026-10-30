# -*- coding: utf-8 -*-
"""站点档案执行器：登录 / 检索 / 抓取详情。

三条边界：

1. **本模块不含站点知识**。站点名、接口路径、请求体常量、字段映射、选择器，
   全部来自 `config/site-profiles/<slug>.yaml`。凭据只从档案声明的文件读取。
   `tests/no_site_literals.py` 会扫这条线（本文件必须保持零站点字面量）。
2. **档案不是规则**。规则是"命中条件 + 类型参数"（RULE/<类型>/），站点档案是
   "这个站怎么登录 / 怎么检索 / 怎么取详情"的整体描述，放在 config/ 下，
   因此不会污染 RULE/ 的"目录名必须是已注册类型"契约。
3. **失败要如实**。登录墙、验证码、接口变更各自给出可操作的报错，
   绝不把"没登上"记成"登上了"。
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any

import yaml
from loguru import logger

from . import authflow
from webcore import browser

PROFILE_DIR = Path(__file__).parent.parent / "config" / "site-profiles"
STATE_DIR = Path(__file__).parent.parent / ".state"


# ---------------------------------------------------------------- 档案装载 --

def load_profile(slug: str) -> dict:
    path = PROFILE_DIR / f"{slug}.yaml"
    if not path.exists():
        raise FileNotFoundError(f"站点档案不存在：{path}")
    with open(path, encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    data.setdefault("slug", slug)
    return data


def load_credentials(profile: dict) -> dict:
    """凭据只从档案声明的文件读取，登记为敏感串供日志脱敏使用。"""
    rel = profile.get("credentials")
    if not rel:
        return {}
    p = Path(rel)
    if not p.is_absolute():
        p = PROFILE_DIR.parent.parent / rel
    if not p.exists():
        return {}
    with open(p, encoding="utf-8") as f:
        cred = json.load(f) or {}
    for key in ("password", "passwd", "pwd", "token", "secret"):
        if cred.get(key):
            authflow.register_secret(str(cred[key]))
    if cred.get("account"):
        authflow.register_secret(str(cred["account"]))
    return cred


def session_path(profile: dict) -> Path:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    return STATE_DIR / f"{profile['slug']}_session.json"


# ---------------------------------------------------------------- 登录 --

def login(profile: dict, *, manual: bool = False, timeout_s: int = 300,
          force: bool = False) -> dict:
    """建立登录态并落盘。

    正常路径：接管（或起）一个可见 Edge → 打开登录入口 → 填表 → 自动过验证码 →
    按档案声明的成功判据轮询 → 成功后把 storage_state 原子落盘。

    验证码识别不出来时抛 `CaptchaError`，转成明确的"需要人工"结论返回，
    并在已打开的可见窗口里等人（manual 模式），人过完之后自动续跑。
    """
    spec = profile.get("login") or {}
    if not spec:
        return {"ok": False, "error": "档案里没有 login 段"}

    if not force and not manual:
        age = authflow.state_age_seconds(profile["slug"])
        state = authflow.load_session_state(profile["slug"])
        if state and age is not None and age < float(spec.get("reuse_seconds", 0) or 0):
            return {"ok": True, "reused": True, "age_seconds": round(age),
                    "path": str(authflow.state_path(profile["slug"]))}

    cred = load_credentials(profile)
    entry = str(spec["entry"])
    fields = dict(spec.get("fields") or {})
    values = {}
    for sel, key in fields.items():
        if key in cred:
            values[sel] = str(cred[key])
    if not values and not manual:
        return {"ok": False,
                "error": f"缺少凭据：档案声明 credentials={profile.get('credentials')}，"
                         f"但文件里没有 {sorted(set(fields.values()))}"}

    started = time.time()
    page = _open_page(entry)
    try:
        if values:
            frame = authflow.wait_login_frame(
                page, spec.get("form_selectors") or list(values),
                timeout_s=float(spec.get("frame_timeout_s", 45)),
                tab_selectors=spec.get("tab_selectors"))
            if frame is None:
                return {"ok": False, "elapsed_s": round(time.time() - started, 1),
                        "error": "在限定时间内没找到登录表单（站点表单结构可能已变更，需更新档案选择器）",
                        "site": profile["slug"]}
            logger.info("[登录] 找到登录表单，开始填入凭据")
            authflow.fill_login_form(frame, values)
            if not authflow.submit_login(frame, spec.get("submit_selectors") or []):
                return {"ok": False, "elapsed_s": round(time.time() - started, 1),
                        "error": "找不到登录提交按钮（选择器与站点不符）"}
            page.wait_for_timeout(int(spec.get("after_submit_ms", 2500)))

        # 验证码：档案声明了 captcha 才处理；识别不出来就是明确的人工结论
        cap = spec.get("captcha")
        captcha_note = ""
        if cap:
            try:
                res = authflow.solve_word_click(
                    page, _current_login_frame(page, spec) or page.main_frame,
                    template_count=int(cap.get("template_count", 4)))
                captcha_note = f"验证码自动通过（{res.get('clicked')} 点）"
                logger.info("[登录] {}", captcha_note)
                # 点完之后按站点要求确认
                _confirm_captcha(page, spec)
            except authflow.CaptchaError as e:
                captcha_note = str(e)
                logger.warning("[登录] 验证码未能自动通过：{}", captcha_note)
                if not manual:
                    return {"ok": False, "elapsed_s": round(time.time() - started, 1),
                            "needs_human": True, "captcha": captcha_note,
                            "error": "需要人工过验证码",
                            "hint": ("验证码无法自动识别。请在 --manual 模式下于打开的 Edge 窗口里"
                                     "手动完成一次验证码，程序会继续等待并自动落盘登录态。")}

        # manual：把窗口留给人，延长等待至总超时，期间持续轮询登录判据
        succ = dict(spec.get("success") or {})
        if manual:
            remain = max(30.0, timeout_s - (time.time() - started))
            succ["timeout_s"] = remain
            logger.info("[登录] 人工模式：请在可见的 Edge 窗口里完成点选验证码，"
                        "程序会持续等待（剩余约 {} 秒）", int(remain))
            _bring_edge_foreground()
        ok, why = authflow.detect_login_success(page, succ, entry)
        elapsed = round(time.time() - started, 1)
        if not ok:
            return {"ok": False, "elapsed_s": elapsed, "needs_human": True,
                    "captcha": captcha_note,
                    "error": f"登录未成功：{why}",
                    "hint": "窗口可能在后台或已被关闭；请确认在 Edge 里完成点选后再试"} 
        path = authflow.save_session_state(page.context, profile["slug"])
        cookies = authflow.cookies_from_state(
            authflow.load_session_state(profile["slug"]) or {})
        logger.info("[登录成功] 耗时 {} 秒，登录态已落盘：{}（{} 条 Cookie）",
                    elapsed, path, len(cookies))
        return {"ok": True, "elapsed_s": elapsed, "path": str(path),
                "cookies": len(cookies), "captcha": captcha_note, "reason": why}
    finally:
        try:
            page.close()
        except Exception:
            pass


def _open_page(entry: str):
    """打开一个可见浏览器页（优先接管真实 Edge，失败则 channel 启动）。"""
    _pw = browser._start_pw()  # noqa: SLF001 - 复用仓库既有的浏览器生命周期管理
    try:
        b = browser._launch_channel()  # noqa: SLF001
        ctx = browser._new_context(b)  # noqa: SLF001
        page = ctx.new_page()
        page.goto(entry, wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(2500)
        return page
    except Exception as e:
        raise authflow.AuthError(f"无法启动浏览器：{type(e).__name__}: {e}") from e


def _current_login_frame(page, spec: dict):
    for f in page.frames:
        for sel in (spec.get("form_selectors") or []):
            try:
                if f.query_selector(sel):
                    return f
            except Exception:
                continue
    return None


def _confirm_captcha(page, spec: dict) -> None:
    sels = spec.get("captcha", {}).get("confirm_selectors") or []
    fr = _current_login_frame(page, spec) or page.main_frame
    for sel in sels:
        el = fr.query_selector(sel)
        if el:
            try:
                el.click()
            except Exception:
                fr.evaluate("(s)=>{const e=document.querySelector(s); if(e)e.click();}", sel)
            page.wait_for_timeout(1800)
            return


# ---------------------------------------------------------------- 检索 --

def search(profile: dict, keyword: str, limit_n: int = 20,
           *, page_size: int | None = None) -> dict:
    """按档案声明的检索接口检索；返回 {items, raw_count, total}。

    登录态来自 `.state/<slug>_session.json`（login 的产物）。
    """
    spec = profile.get("search") or {}
    if not spec:
        raise RuntimeError("档案里没有 search 段")
    state = authflow.load_session_state(profile["slug"])
    if not state:
        raise RuntimeError("还没有登录态：请先执行 site <slug> login")

    size = int(page_size or spec.get("page_size", limit_n) or limit_n)
    body_tpl = dict(spec.get("body") or {})
    payload = []
    field = spec.get("keyword_field", "s21")
    body = {k: str(v) for k, v in body_tpl.items()}
    body[field] = keyword
    body[spec.get("page_size_field", "pageSize")] = str(size)
    body[spec.get("page_num_field", "pageNum")] = "1"

    deadline = max(1, (limit_n + size - 1) // size) if size else 1
    collected: list[dict] = []
    total = None
    for page_no in range(1, deadline + 1):
        body[spec.get("page_num_field", "pageNum")] = str(page_no)
        data = _call_api(profile, spec, body)
        rows = _dig(data, spec.get("result_path") or [])
        if rows is None:
            raise RuntimeError(f"检索响应里取不到结果数组（result_path={spec.get('result_path')}），"
                               f"原始响应片段：{str(data)[:300]}")
        if isinstance(rows, dict):
            rows = [rows]
        total = total if total is not None else _dig(data, spec.get("total_path") or [])
        mapping = spec.get("field_map") or {}
        for it in rows:
            collected.append({k: _dig(it, str(src).split(".")) for k, src in mapping.items()})
        if len(collected) >= limit_n or len(rows) < size:
            break
    return {"items": collected[:limit_n], "fetched": len(collected), "total": total,
            "keyword": keyword}


def doc(profile: dict, doc_ref: str) -> dict:
    """抓单篇文书：doc_ref 可以是文书 ID 或完整 URL。

    返回结构里带 `markdown` 与 `fields`，由调用方走 output.py 的三轨落盘。
    详情接口字段路径尚未实测确认时，接口失败会被记录（api_error）而不是伪装成成功。
    """
    spec = profile.get("doc") or {}
    if not spec:
        raise RuntimeError("档案里没有 doc 段")
    doc_id = _doc_id_from(doc_ref, spec)
    body = {}
    for k, v in (spec.get("body") or {}).items():
        body[str(k)] = doc_id if str(v).strip() == "{id}" else str(v)

    data: Any = {}
    api_err = ""
    if spec.get("body"):
        try:
            data = _call_api(profile, spec, body)
        except Exception as e:  # 接口路径未验证时不阻断，如实记录
            api_err = f"{type(e).__name__}: {str(e)[:200]}"
            logger.warning("[详情] 接口路径失败（{}），改走页面外取", api_err)

    fields = {}
    if data:
        for key, path in (spec.get("field_map") or {}).items():
            fields[key] = _dig(data, str(path).split("."))

    return {"id": doc_id, "url": _doc_url(spec, doc_id), "raw": data,
            "fields": fields, "api_error": api_err,
            "markdown": render_doc_markdown(doc_id, fields, data)}


def render_doc_markdown(doc_id: str, fields: dict, raw: Any) -> str:
    """把文书结构渲染成结构化 Markdown（案号/当事人/法院/裁判日期/正文）。

    字段名由档案的 field_map 决定；缺失字段留空而不是编造。
    """
    title = fields.get("title") or ("文书 " + str(doc_id))
    lines = ["# " + str(title), ""]
    for label, key in (("案号", "caseNo"), ("法院", "court"),
                       ("裁判日期", "judgmentDate"), ("文书类型", "docType"),
                       ("案由", "cause")):
        val = fields.get(key)
        if val:
            lines.append("- " + label + "：" + str(val))
    if fields.get("parties"):
        lines.append("- 当事人：" + str(fields["parties"]))
    lines.append("")
    lines.append("## 正文")
    lines.append("")
    body = fields.get("content")
    if body:
        lines.append(str(body))
    else:
        lines.append("（正文未取到：详情接口字段路径尚未实测确认，见站点档案 doc 段待办）")
        if raw:
            lines.append("")
            lines.append("### 原始响应")
            lines.append("")
            lines.append("```json")
            lines.append(json.dumps(raw, ensure_ascii=False, indent=2)[:8000])
            lines.append("```")
    return "\n".join(lines)


def save_doc(profile: dict, result: dict, raw_html: str | None = None):
    """走 output.py 的三轨落盘：md（全文）+ json（元数据）+ html（原始响应）。"""
    from .extract import Article
    from .output import ensure_root, save

    fields = result.get("fields") or {}
    md = result.get("markdown") or ""
    art = Article(
        url=result.get("url") or "",
        site_name=profile.get("name") or profile["slug"],
        title=str(fields.get("title") or ("文书 " + str(result.get("id")))),
        publish_time=str(fields.get("judgmentDate") or ""),
        text=md,
        method="site-api",
        total_len=len(md),
        kept_len=len(md),
        canonical=result.get("url") or "",
    )
    return save(art, ensure_root(), raw_html=raw_html)


def _doc_id_from(ref: str, spec: dict) -> str:
    ref = str(ref or "").strip()
    if ref.startswith("http"):
        pat = spec.get("id_from_url") or r"[?&](?:docId|id)=([^&]+)"
        m = re.search(pat, ref)
        if not m:
            raise RuntimeError(f"从 URL 里取不到文书 ID：{ref}")
        return m.group(1)
    return ref


def _doc_url(spec: dict, doc_id: str) -> str:
    tpl = spec.get("url_template")
    return tpl.format(id=doc_id) if tpl else ""


def _call_api(profile: dict, spec: dict, body: dict) -> Any:
    """在已登录的浏览器上下文里发一次 rest 类接口请求并解析 JSON。

    为什么在页面里发：视口垫片（wh/ww）、__RequestVerificationToken、
    SameSite Cookie 都要求请求真的来自同源页面；外部客户端拼这些字段易被拦。
    """
    api_url = spec.get("url")
    if not api_url:
        raise RuntimeError(
            "档案的 doc 段还没有声明接口 url（详情接口尚未实测确认）。"
            "已侦察到检索接口；详情接口需先登录抓一次真实响应后再补进档案。")
    entry = str(spec.get("entry") or profile["login"]["entry"])
    js = _build_post_js(str(api_url), body, dict(spec.get("headers") or {}),
                        str(spec.get("token_selector") or ""))

    # 复用登录态：先注入 storage_state 的 Cookie，再在页面里发请求
    state = authflow.load_session_state(profile["slug"]) or {}
    cookies = authflow.cookies_from_state(state)
    raw = browser.page_eval_any(entry, js, cookies=cookies or None, timeout_ms=60000)
    text = raw if isinstance(raw, str) else json.dumps(raw, ensure_ascii=False)
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        raise RuntimeError(f"检索接口返回的不是 JSON（可能又跳了登录页）：{text[:300]}")
    if isinstance(data, dict) and data.get("code") not in (None, 0, "0", 1, "1", "000000", 200):
        msg = data.get("description") or data.get("message") or ""
        raise RuntimeError(f"接口拒绝访问：code={data.get('code')} {msg}"
                           "（多半是登录态失效，请重新 login）")
    return data


def _build_post_js(url: str, body: dict, headers: dict, token_selector: str) -> str:
    parts = [
        "async () => {",
        "const fd = new FormData();",
    ]
    for k, v in body.items():
        parts.append(f"fd.append({json.dumps(str(k), ensure_ascii=False)}, "
                     f"{json.dumps(str(v), ensure_ascii=False)});")
    if token_selector:
        parts.append(
            f"const tok = document.querySelector({json.dumps(token_selector)});"
            "if (tok && tok.value) fd.append('__RequestVerificationToken', tok.value);")
    parts.append(f"const r = await fetch({json.dumps(url)}, {{method:'POST', body:fd, "
                 f"headers:{json.dumps({str(k): str(v) for k, v in headers.items()}, ensure_ascii=False)}, "
                 "credentials:'include'});")
    parts.append("return await r.text();")
    parts.append("}")
    return "".join(parts)


def _dig(obj: Any, path) -> Any:
    cur = obj
    for seg in (path or []):
        if cur is None:
            return None
        if isinstance(cur, dict):
            cur = cur.get(seg)
        elif isinstance(cur, list):
            try:
                cur = cur[int(seg)]
            except (ValueError, IndexError):
                return None
        else:
            return None
    return cur

def _bring_edge_foreground() -> None:
    """把已启动的 Edge 窗口切到前台，确保人能看见验证码。失败不致命。"""
    import subprocess, sys
    if sys.platform != "win32":
        return
    try:
        ps = (
            "Add-Type -AssemblyName Microsoft.VisualBasic;"
            "$p = Get-Process msedge -ErrorAction SilentlyContinue | "
            "Where-Object {$_.MainWindowHandle -ne 0} | Select-Object -First 1;"
            "if ($p) { [Microsoft.VisualBasic.Interaction]::AppActivate($p.Id) }"
        )
        subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                       capture_output=True, timeout=10)
        logger.info("[登录] 已尝试将 Edge 窗口切到前台")
    except Exception as e:
        logger.debug("前台切换失败（不影响登录）：{}", type(e).__name__)
