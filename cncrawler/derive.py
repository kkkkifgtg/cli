"""外部算法执行器：把"站点自己的签名/加密 JS"当作**数据**调用，代码层保持通用。

真实抓取里最常见的一类针对性需求不是选择器，而是"请求要带一个算不出来的参数"：
签名由站点前端 JS 生成。本模块提供通用调度——给脚本路径 + 函数名 + 参数，
拿回结果。脚本本身放在 RULE/ 里（与 YAML 规则同级的数据），代码里不出现任何站点知识。

驱动脚本 jsenv/sign_driver.js 负责在 Node 沙箱里补一套浏览器环境桩，
使混淆脚本（顶层就访问 window/navigator/document 的那种）能直接被调用。
"""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

from .rules import RULE_ROOT

_HERE = Path(__file__).parent
DRIVERS = {".js": _HERE / "jsenv" / "sign_driver.js", ".cjs": _HERE / "jsenv" / "sign_driver.js",
           ".mjs": _HERE / "jsenv" / "sign_driver.js"}
RUNTIMES = {".js": "node", ".cjs": "node", ".mjs": "node"}


class DeriveError(RuntimeError):
    pass


def resolve_script(spec: str | Path) -> Path:
    """脚本路径解析：绝对路径直用；相对路径先按当前目录、再按 RULE/ 找。"""
    p = Path(spec)
    if p.is_absolute():
        if p.exists():
            return p
        raise DeriveError("算法脚本不存在：" + str(p))
    for cand in (Path.cwd() / p, RULE_ROOT / p, _HERE.parent / p):
        if cand.exists():
            return cand.resolve()
    raise DeriveError("找不到算法脚本：" + str(spec) + "（可写绝对路径，或相对 RULE/ 的路径）")


def run_in_browser(page_url: str, function: str, args: list | None = None,
                   timeout: int = 30, cookies: dict | None = None,
                   extra_headers: dict | None = None) -> object:
    """执行后端之二：在她原生环境里调用页面上的全局函数。

    混淆脚本常按宿主特征走不同分支，本地沙箱靠桩件模拟永远追不全
    （实测同一算法在沙箱里 9e3c…、在真实 Edge 页面里 c5d7…，服务端只认后者）。
    这里把算法交回真实页面执行，输出与服务端期望天然一致。
    """
    from webcore.browser import js_call
    return js_call(page_url, function, args, timeout_ms=max(5000, int(timeout) * 1000),
                   cookies=cookies, extra_headers=extra_headers)


def run_script(spec: str | Path, function: str, args: list | None = None,
               timeout: int = 30) -> object:
    """执行脚本里的全局函数并返回结果（JSON 可序列化值）。"""
    script = resolve_script(spec)
    ext = script.suffix.lower()
    driver = DRIVERS.get(ext)
    exe = shutil.which(RUNTIMES.get(ext, ""))
    if driver is None:
        raise DeriveError("暂不支持该脚本类型的算法执行：" + str(script) +
                          "（当前支持：" + "、".join(sorted(DRIVERS)) + "）")
    if exe is None:
        raise DeriveError("未找到运行时 " + RUNTIMES[ext] + "，无法执行算法脚本 " + str(script))
    proc = subprocess.run(
        [exe, str(driver), str(script), str(function), json.dumps(list(args or []), ensure_ascii=False)],
        capture_output=True, text=True, timeout=timeout, encoding="utf-8", errors="replace",
    )
    out = (proc.stdout or "").strip()
    if proc.returncode != 0 or not out:
        raise DeriveError("算法执行失败 " + script.name + " · " + str(function) + "：" +
                          (proc.stderr or out or ("退出码 " + str(proc.returncode)))[:400])
    try:
        payload = json.loads(out)
    except ValueError:
        raise DeriveError("算法输出不是 JSON：" + out[:300]) from None
    if not payload.get("ok"):
        raise DeriveError("算法返回失败信封：" + str(payload)[:300])
    return payload.get("value")
