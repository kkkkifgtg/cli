"""通用登录流程（浏览器内驱动）：跨域 iframe 表单 / 验证码识别 / 登录态落盘。

三条不变式（与 ADR-0008 一致）：

1. **本模块不含站点知识**：登录入口、表单选择器、验证码节点、成功判据全部来自
   `login` 规则的参数（RULE/login/*.yaml）。代码里出现站点名即违反通用性闸门。
2. **验证码识别是可插拔的通用能力**：图片字符码走 OCR；点选码走"字形分割 + 文字对齐"，
   识别置信度不足时**明确报错并给人工路径**，绝不静默降级、绝不伪造成功。
3. **登录成功的判据由规则声明**（URL 正则 / Cookie 名 / 页面文本），不由代码猜。

凭据只从调用方传入的内存变量经过，本模块不读凭据文件、不打印密码、
异常消息里也不拼入密码（`_scrub` 在抛出前做最后一道脱敏）。
"""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any

from loguru import logger

STATE_DIR = Path(__file__).parent.parent / ".state"


class AuthError(RuntimeError):
    """登录失败。消息文本绝不含凭据；调用方应捕获后原样上报。"""


class CaptchaError(AuthError):
    """验证码无法自动通过：调用方应据此给出人工介入路径，不得当作普通失败吞掉。"""


# ---------------------------------------------------------------- 脱敏 --

_SECRETS: list[str] = []


def register_secret(value: str | None) -> None:
    """登记敏感串（密码等），之后所有 [1:] 类日志都会被替换为 ***。"""
    if value:
        _SECRETS.append(str(value))


def _scrub(text: str) -> str:
    out = str(text)
    for s in _SECRETS:
        if s:
            out = out.replace(s, "***")
    return out


def _warn(msg: str, *args) -> None:
    logger.warning(_scrub(msg.format(*args)) if args else _scrub(msg))


# ---------------------------------------------------------------- 登录态落盘 --

def state_path(site: str) -> Path:
    return STATE_DIR / f"{site}_session.json"


def save_session_state(context, site: str) -> Path:
    """把浏览器上下文的 storage_state（cookies + localStorage）原子落盘。"""
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    target = state_path(site)
    data = context.storage_state()
    tmp = target.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, target)
    return target


def load_session_state(site: str) -> dict | None:
    target = state_path(site)
    if not target.exists():
        return None
    try:
        return json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def state_age_seconds(site: str) -> float | None:
    """登录态文件距今多少秒（越久越可能失效，供调用方决定是否强制重登）。"""
    target = state_path(site)
    if not target.exists():
        return None
    return max(0.0, time.time() - target.stat().st_mtime)


def cookies_from_state(state: dict) -> dict[str, str]:
    """storage_state → 扁平 {name: value}（供轻量 HTTP 客户端复用）。"""
    return {c["name"]: c["value"] for c in (state or {}).get("cookies", []) if c.get("name")}


# ---------------------------------------------------------------- 验证码识别 --
# 两类码型共用一套入口：`solve_captcha(node, kind, hints)`。
# 识别不出来就抛 CaptchaError（明确告诉上层"需要人工过码"），不返回空值。

def _lazy_ddddocr(beta: bool = False):
    try:
        from ddddocr import DdddOcr
    except ImportError as e:
        raise CaptchaError("验证码识别不可用：未安装 ddddocr（pip install ddddocr）") from e
    try:
        return DdddOcr(beta=True if beta else False, show_ad=False)
    except TypeError:  # 旧版 ddddocr 没有 beta 参数
        return DdddOcr(show_ad=False)


def _decode_data_url(data_url: str):
    import base64

    import cv2
    import numpy as np

    raw = data_url.split(",", 1)[1] if "," in str(data_url) else str(data_url)
    buf = np.frombuffer(base64.b64decode(raw), np.uint8)
    return cv2.imdecode(buf, cv2.IMREAD_COLOR)


def _prep_for_ocr(mask, scale: int = 6, pad: int = 26):
    """掩码（白底黑笔画）放大留边，喂给 OCR。"""
    import cv2

    big = cv2.resize(mask, (mask.shape[1] * scale, mask.shape[0] * scale),
                     interpolation=cv2.INTER_CUBIC)
    return cv2.copyMakeBorder(255 - big, pad, pad, pad, pad,
                              cv2.BORDER_CONSTANT, value=255)


def isolate_glyphs(bg, min_chroma: int = 55, min_area: int = 300, window: int = 31,
                   diff_thr: int = 28, det_boxes=None):
    """从彩色照片背景里分割出叠加字形的笔画掩码（点选码通用形态）。

    优先用**检测框**（`det_boxes`，由 ddddocr 检测器给出）：字形是"彩色平涂字"，
    检测器比阈值更稳；没有检测框时回落到"中值背景减除 + 饱和度门槛"的纯阈值法。
    返回 [{mask, box, cx, cy}]；mask 为原图像素坐标下的二值笔画，按阅读顺序排列。
    """
    import cv2
    import numpy as np

    hsv = cv2.cvtColor(bg, cv2.COLOR_BGR2HSV)
    sat = hsv[:, :, 1]

    def stroke_of(box, pad: int = 6):
        x1, y1, x2, y2 = box
        y1 = max(0, y1 - pad); x1 = max(0, x1 - pad)
        y2 = min(bg.shape[0], y2 + pad); x2 = min(bg.shape[1], x2 + pad)
        crop = bg[y1:y2, x1:x2]
        med = cv2.medianBlur(crop, 21).astype(np.float32)
        diff = np.abs(crop.astype(np.float32) - med).max(2)
        m = ((diff > diff_thr) & (sat[y1:y2, x1:x2] > 55)).astype(np.uint8) * 255
        m = cv2.morphologyEx(m, cv2.MORPH_CLOSE, np.ones((7, 7), np.uint8))
        ys, xs = np.where(m > 0)
        if len(xs) == 0:
            return None
        return m[ys.min():ys.max() + 1, xs.min():xs.max() + 1]

    out = []
    if det_boxes:
        for box in det_boxes:
            x1, y1, x2, y2 = box
            if (x2 - x1) < 25 or (y2 - y1) < 25:
                continue
            mask = stroke_of((x1, y1, x2, y2))
            if mask is None:
                continue
            out.append({"mask": mask, "box": (x1, y1, x2 - x1, y2 - y1),
                        "cx": (x1 + x2) // 2, "cy": (y1 + y2) // 2})
    else:
        bgf = bg.astype(np.float32)
        med = cv2.medianBlur(bg, window if window % 2 else window + 1).astype(np.float32)
        diff = np.abs(bgf - med).max(2)
        m = ((diff > diff_thr) & (sat > 60)).astype(np.uint8) * 255
        m = cv2.morphologyEx(m, cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8))
        m = cv2.morphologyEx(m, cv2.MORPH_OPEN, np.ones((2, 2), np.uint8))
        n, lb, st, _ = cv2.connectedComponentsWithStats(m, 8)
        comps = [[int(x), int(y), int(w), int(h), int(a)] for x, y, w, h, a in st[1:] if a >= 30]
        merged: list[list[int]] = []
        for x, y, w, h, a in comps:
            hit = False
            for mm in merged:
                if (x < mm[0] + mm[2] + 16 and x + w > mm[0] - 16 and
                        y < mm[1] + mm[3] + 16 and y + h > mm[1] - 16):
                    nx, ny = min(x, mm[0]), min(y, mm[1])
                    nx2, ny2 = max(x + w, mm[0] + mm[2]), max(y + h, mm[1] + mm[3])
                    mm[0], mm[1], mm[2], mm[3] = nx, ny, nx2 - nx, ny2 - ny
                    mm[4] += a
                    hit = True
                    break
            if not hit:
                merged.append([x, y, w, h, a])
        for x, y, w, h, a in merged:
            if a < min_area or w < 22 or h < 22 or w > 220 or h > 220:
                continue
            out.append({"mask": m[y:y + h, x:x + w], "box": (x, y, w, h),
                        "cx": x + w // 2, "cy": y + h // 2})
    # 阅读顺序：先按行（行高容差 90px），行内按 x
    out.sort(key=lambda g: (round(g["cy"] / 90.0), g["cx"]))
    return out


def detect_glyph_boxes(bg) -> list[tuple[int, int, int, int]]:
    """用通用 OCR 检测器找"字块"外接框（不认字，只定位）。失败返回 []。"""
    try:
        from ddddocr import DdddOcr
    except Exception:
        return []
    import cv2
    try:
        detector = DdddOcr(det=True, show_ad=False)
        ok, buf = cv2.imencode(".png", bg)
        if not ok:
            return []
        return [tuple(int(v) for v in bb) for bb in (detector.detection(buf.tobytes()) or [])]
    except Exception:
        return []


def split_template_strip(tip, count: int):
    """把"请依次点击"的模板条等分成 count 个字，返回每格的灰度高对比切图。"""
    import cv2
    import numpy as np

    h, w = tip.shape[:2]
    tiles = []
    for i in range(count):
        cell = tip[:, int(w * i / count):int(w * (i + 1) / count)]
        gray = cv2.cvtColor(cell, cv2.COLOR_BGR2GRAY)
        chroma = cell.astype(np.int16).max(2) - cell.astype(np.int16).min(2)
        cleaned = gray.copy()
        cleaned[chroma > 35] = 255          # 模板条上的彩色装饰线剔除
        tiles.append(cleaned)
    return tiles


def read_template_text(tip, count: int) -> list[str]:
    """读模板条上的字：整条 OCR + 逐格兜底，取字数最接近 count 的一版。"""
    ocr = _lazy_ddddocr()
    whole = "".join(ch for ch in ocr.classification(_clean_template_image(tip)) if ch.strip())
    if len(whole) == count:
        return list(whole)

    cells = []
    for cell in split_template_strip(tip, count):
        pad = cv2_pad(cell)
        cells.append("".join(ch for ch in ocr.classification(pad) if ch.strip()))
    joined = [c[:1] if c else "" for c in cells]
    if sum(1 for c in joined if c) >= count - 1:
        return joined
    if len(whole) > count:
        return list(whole[:count])
    return list(whole) if whole else joined


def cv2_pad(gray, scale: int = 4, pad: int = 18):
    import cv2

    big = cv2.resize(gray, (gray.shape[1] * scale, gray.shape[0] * scale),
                     interpolation=cv2.INTER_CUBIC)
    return cv2.copyMakeBorder(big, pad, pad, pad, pad, cv2.BORDER_CONSTANT, value=255)


def _clean_template_image(tip):
    import cv2
    import numpy as np

    gray = cv2.cvtColor(tip, cv2.COLOR_BGR2GRAY)
    chroma = tip.astype(np.int16).max(2) - tip.astype(np.int16).min(2)
    out = gray.copy()
    out[chroma > 35] = 255
    return cv2_pad(out, scale=3, pad=30)


def glyph_char_candidates(mask) -> list[str]:
    """对一个字形掩码给出 OCR 候选（default + beta 两模型，去重）。"""
    seen: list[str] = []
    img = _prep_for_ocr(mask)
    for beta in (False, True):
        try:
            got = "".join(ch for ch in _lazy_ddddocr(beta).classification(img) if ch.strip())
        except CaptchaError:
            raise
        except Exception:
            got = ""
        if got and got not in seen:
            seen.append(got)
    return seen

# ---------------------------------------------------------------- 浏览器驱动 --

def _page_offset(page, frame) -> tuple[float, float]:
    """iframe 内元素坐标 → 主页面坐标的偏移量。

    踩过的坑：`frame.evaluate` 里的 getBoundingClientRect 返回的是 **iframe 局部坐标**，
    直接拿去 `page.mouse.click` 会点到页面别处（实测点击全部落空、验证码 0 命中）。
    """
    try:
        rect = frame.frame_element().bounding_box()
    except Exception:
        return 0.0, 0.0
    if not rect:
        return 0.0, 0.0
    return float(rect.get("x") or 0), float(rect.get("y") or 0)


def click_in_frame(page, frame, x: float, y: float, *, jitter: bool = True) -> None:
    """在（可能位于跨域 iframe 内的）坐标上做真实鼠标点击。"""
    import random

    ox, oy = _page_offset(page, frame)
    X, Y = ox + float(x), oy + float(y)
    if jitter:
        X += random.uniform(-1.5, 1.5)
        Y += random.uniform(-1.5, 1.5)
    page.mouse.move(X, Y, steps=random.randint(3, 7))
    page.wait_for_timeout(random.randint(60, 110))
    page.mouse.click(X, Y)


def wait_login_frame(page, selectors: list[str], timeout_s: float = 40.0,
                     tab_selectors: list[str] | None = None,
                     tab_retry_after_s: float = 4.0):
    """等出现含指定选择器的子 frame（跨域 iframe 里的登录表单）。

    顺序很讲究：**先按兵不动地等**（很多站默认就是密码页签，乱点会把表单切没），
    超过 `tab_retry_after_s` 仍没有表单，才去点"密码登录"页签，然后继续等。
    """
    started = time.time()
    deadline = started + timeout_s
    switched = False
    while time.time() < deadline:
        for f in page.frames:
            for sel in selectors:
                try:
                    if f.query_selector(sel):
                        return f
                except Exception:
                    continue
        if not switched and tab_selectors and (time.time() - started) >= tab_retry_after_s:
            switched = True
            for f in page.frames:
                for sel in tab_selectors:
                    try:
                        el = f.query_selector(sel)
                        if el is None:
                            continue
                        el.click()
                        _warn("[登录] 已切换到密码登录页签（{}）", sel)
                        page.wait_for_timeout(1200)
                        break
                    except Exception:
                        continue
                else:
                    continue
                break
        page.wait_for_timeout(600)
    return None


def fill_login_form(frame, fields: dict[str, str], *, typing_delay: int = 40,
                    retry_s: float = 20.0) -> None:
    """按 {选择器: 值} 填表（逐字符输入，避免一次性粘贴触发风控）。

    站点前端会在切页签/懒加载时**重建表单 DOM**，刚拿到的元素句柄随即失效；
    因此每个字段都重新等一次元素（`frame.wait_for_selector`），失败时才放弃。
    """
    for sel, value in fields.items():
        try:
            frame.wait_for_selector(sel, timeout=int(retry_s * 1000), state="visible")
        except Exception as e:
            raise AuthError(f"登录表单里找不到可见元素 {sel}（前端可能已重建表单）") from e
        handle = frame.query_selector(sel)
        if handle is None:
            raise AuthError(f"登录表单里找不到元素：{sel}")
        try:
            handle.scroll_into_view_if_needed()
            handle.click()
        except Exception:
            handle.focus()
        frame.page.wait_for_timeout(140)
        handle.fill("")
        for chv in str(value):
            frame.page.keyboard.type(chv, delay=typing_delay)
        frame.page.wait_for_timeout(90)


def submit_login(frame, selectors: list[str]) -> bool:
    """点登录按钮：优先真实点击，失败退化为 JS click（覆盖被浮层遮挡的情况）。"""
    for sel in selectors:
        el = frame.query_selector(sel)
        if el is None:
            continue
        try:
            el.click(timeout=5000)
            return True
        except Exception:
            try:
                frame.evaluate("(s) => { const e = document.querySelector(s); if (e) e.click(); }", sel)
                return True
            except Exception:
                continue
    return False


def detect_login_success(page, spec: dict, start_url: str) -> tuple[bool, str]:
    """按规则声明判断登录是否成功。spec: {url_regex, cookie, text, timeout_s}。"""
    deadline = time.time() + float(spec.get("timeout_s") or 30)
    url_re = spec.get("url_regex")
    cookie_name = spec.get("cookie")
    text_spec = spec.get("text")
    probe_js = spec.get("probe_js")
    last = ""
    while time.time() < deadline:
        page.wait_for_timeout(1000)
        cur_url = page.url or ""
        if probe_js:
            # 探针是最可信的判据：直接问站点"我现在是谁"。
            # 一旦声明了探针，就**只用探针**——URL 与 Cookie 名都不足以说明登录态
            # （实测：未登录时 SESSION Cookie 与 HOLDONKEY 就已存在）。
            try:
                val = page.evaluate(str(probe_js))
            except Exception:
                val = None
            if val is True:
                return True, "登录探针返回已登录"
            if isinstance(val, dict) and (val.get("loggedIn") is True or val.get("ok") is True):
                return True, "登录探针返回已登录"
            if isinstance(val, str) and val.strip().lower() in ("true", "1", "yes"):
                return True, "登录探针返回已登录"
            continue
        if url_re and re.search(str(url_re), cur_url):
            return True, "URL 已离开登录入口"
        if cookie_name:
            try:
                names = {c.get("name") for c in page.context.cookies()}
            except Exception:
                names = set()
            if cookie_name in names and cur_url != start_url:
                return True, f"已下发 Cookie {cookie_name}"
        if text_spec:
            try:
                body = page.evaluate("() => document.body ? document.body.innerText : ''") or ""
            except Exception:
                body = ""
            last = body
            if re.search(str(text_spec), body):
                return True, "页面文本命中成功判据"
    return False, (f"超时未满足成功判据（最后页面文本：{last[:120]}）" if last else "超时未满足成功判据")


# ------------------------------------------------------------ 点选验证码求解 --

def solve_word_click(page, frame, *, template_count: int = 4,
                     check_url: str | None = None, gen_url: str | None = None,
                     timeout_s: float = 30.0) -> dict:
    """点选验证码（"请依次点击"）的通用求解流程。

    站点提供 `gen`（取题）与 `check`（校验）两个接口时走接口路径；
    只有 DOM 时走"点完再按确定"的页面路径（由规则用 check_selector 声明）。

    识别不出字 → 抛 CaptchaError（上层据此报"需要人工过验证码"，不伪造成功）。
    """
    import cv2

    info = frame.evaluate("""() => {
        const bg = document.querySelector('#tianai-captcha-slider-bg-img');
        const tip = document.querySelector('#tianai-captcha-tip-img');
        const mask = document.querySelector('#bg-img-click-mask');
        if (!bg || !mask) return null;
        const rb = bg.getBoundingClientRect(), rm = mask.getBoundingClientRect();
        return {bgSrc: bg.src, tipSrc: tip ? tip.src : '', natW: bg.naturalWidth,
                natH: bg.naturalHeight, dispW: rb.width, dispH: rb.height,
                maskX: rm.x, maskY: rm.y, maskW: rm.width, maskH: rm.height};
    }""")
    if not info:
        raise CaptchaError("页面上找不到点选验证码节点（选择器与站点不符，需更新规则）")

    bg = _decode_data_url(info["bgSrc"])
    tip = _decode_data_url(info["tipSrc"]) if info.get("tipSrc") else None
    if bg is None:
        raise CaptchaError("验证码背景图解码失败")

    scale_x = float(info["dispW"]) / float(info["natW"] or bg.shape[1] or 1)
    scale_y = float(info["dispH"]) / float(info["natH"] or bg.shape[0] or 1)

    want: list[str] = []
    # 先用通用检测器定位字块（只定位不认字），拿不到框再回落纯阈值分割
    boxes = detect_glyph_boxes(bg)
    glyphs = isolate_glyphs(bg, det_boxes=boxes or None)
    if tip is not None:
        want = read_template_text(tip, template_count)

    picked = _pick_clicks(glyphs, want, template_count, tip)
    if not picked:
        raise CaptchaError(
            "点选验证码文字识别失败（模板字未能与背景字形对齐）。"
            f"识别到模板字={want}，候选字形={len(glyphs)} 个。"
            "需要人工过验证码：在 --cdp 接管的可见 Edge 里手动点选一次，"
            "随后用 site <名称> login --reuse 复用已登录会话。")

    # 真实点击（含 iframe 偏移）
    for gx, gy in picked:
        click_in_frame(page, frame, info["maskX"] + gx * scale_x,
                      info["maskY"] + gy * scale_y)
        page.wait_for_timeout(320)

    return {"clicked": len(picked), "template": want,
            "points": [[round(x, 1), round(y, 1)] for x, y in picked],
            "scale": [round(scale_x, 3), round(scale_y, 3)]}


def _pick_clicks(glyphs: list[dict], want: list[str], count: int, tip) -> list[tuple[float, float]]:
    """把模板字与背景字形对齐，返回按模板顺序的点击坐标（原图坐标系）。

    两条路：① OCR 文字相等直接配；② 文字不可靠时用形状相似度（chamfer）按顺序配。
    任何一步配不上就返回空列表 —— 宁可报"需要人工"，也不乱点。
    """
    if not glyphs:
        return []
    ocr_chars = []
    for g in glyphs:
        cands = glyph_char_candidates(g["mask"])
        ocr_chars.append(cands[0] if cands else "")

    used: set[int] = set()
    picks: list[tuple[float, float]] = []
    for idx, ch in enumerate(want if want else []):
        if not ch:
            return []
        pick = None
        for gi, got in enumerate(ocr_chars):
            if gi in used:
                continue
            if got == ch or (got and ch and (got in ch or ch in got)):
                pick = gi
                break
        if pick is None:
            tm = split_template_strip(tip, count) if tip is not None else []
            ref = None
            if idx < len(tm):
                import cv2
                import numpy as np
                ref_gray = tm[idx]
                _, ref = cv2.threshold(ref_gray, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)
                ref = (ref > 100).astype(np.uint8)
            if ref is None or ref.sum() == 0:
                return []
            best, best_v = None, 1e9
            for gi, g in enumerate(glyphs):
                if gi in used:
                    continue
                v = shape_distance(ref, g["mask"])
                if v < best_v:
                    best_v, best = v, gi
            if best is None or best_v > 1.05:
                return []
            pick = best
        used.add(pick)
        picks.append((float(glyphs[pick]["cx"]), float(glyphs[pick]["cy"])))
    return picks


def shape_distance(a, b, size: int = 64) -> float:
    """双向 chamfer 距离：两个字形掩码的形状差异（越小越像，>1 基本不相干）。"""
    import cv2
    import numpy as np

    def binz(m):
        if m is None:
            return np.zeros((size, size), np.uint8)
        if m.ndim == 3:
            m = cv2.cvtColor(m, cv2.COLOR_BGR2GRAY)
        if m.shape[:2] != (size, size):
            m = cv2.resize(m, (size, size), interpolation=cv2.INTER_AREA)
        return (m > 100).astype(np.uint8)

    A, B = binz(a), binz(b)
    if A.sum() == 0 or B.sum() == 0:
        return 99.0
    Da = cv2.distanceTransform((1 - A).astype(np.uint8), cv2.DIST_L2, 3)
    Db = cv2.distanceTransform((1 - B).astype(np.uint8), cv2.DIST_L2, 3)
    return (float(Db[A > 0].mean()) + float(Da[B > 0].mean())) / 2.0