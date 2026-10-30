"""Edge Cookie 同步：CDP 读取实时 Cookie → 明文域名清单 + 常用网站加密存档。

用户指定流程（2026-10-05）：
  1. 检索 Edge 中已保存 Cookie 的网站，明文记录域名清单；
  2. 常用网站的 Cookie 以 DPAPI 加密保存到 H 盘（仅本机当前用户可解密）；
  3. 其他命中的网站不落盘，需要时用 --pull 从 Edge 现取。

Edge 运行中独占锁定 Cookie 库，故采用用户选定的方案：短暂关闭 Edge →
带调试端口重启 → CDP 读取实时 Cookie → 恢复正常 Edge。全程几秒钟。
"""
from __future__ import annotations

import ctypes
import json
import subprocess
import time
from collections import Counter
from datetime import datetime
from pathlib import Path

# 常用网站（加密保存的范围），--add-domain 可扩展
COMMON_DOMAINS = [
    "baidu.com", "feishu.cn", "qq.com", "weixin.qq.com", "163.com",
    "thepaper.cn", "un.org", "people.com.cn",
]

OUT_DIR = Path(r"H:\date\Cookie同步")
BLOB_NAME = "常用网站Cookies.bin"      # DPAPI 加密，仅本机当前用户可解
MANIFEST_NAME = "Cookie域名清单.txt"    # 明文：Edge 中有 Cookie 的全部域名


# ---------- DPAPI 加密（ctypes，免第三方依赖，按当前 Windows 用户绑定） ----------

class _BLOB(ctypes.Structure):
    _fields_ = [("cbData", ctypes.c_ulong), ("pbData", ctypes.c_char_p)]


def dpapi_protect(data: bytes) -> bytes:
    buf = ctypes.create_string_buffer(data, len(data))
    src = _BLOB(len(data), ctypes.cast(buf, ctypes.c_char_p))
    out = _BLOB()
    if not ctypes.windll.crypt32.CryptProtectData(ctypes.byref(src), None, None, None, None, 0, ctypes.byref(out)):
        raise OSError("CryptProtectData 失败")
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(out.pbData)


def dpapi_unprotect(data: bytes) -> bytes:
    buf = ctypes.create_string_buffer(data, len(data))
    src = _BLOB(len(data), ctypes.cast(buf, ctypes.c_char_p))
    out = _BLOB()
    if not ctypes.windll.crypt32.CryptUnprotectData(ctypes.byref(src), None, None, None, None, 0, ctypes.byref(out)):
        raise OSError("CryptUnprotectData 失败（须在本机同一用户下解密）")
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(out.pbData)


# ---------- CDP 读取实时 Cookie ----------

def _edge_exe() -> str | None:
    from webcore.browser import EDGE_PATHS
    return next((p for p in EDGE_PATHS if Path(p).exists()), None)


def edge_running() -> bool:
    r = subprocess.run(["tasklist", "/FI", "IMAGENAME eq msedge.exe"], capture_output=True)
    out = (r.stdout or b"").decode("gbk", errors="replace")  # tasklist 输出为 GBK
    return "msedge.exe" in out


def dump_cookies_via_cdp() -> list[dict]:
    """Edge 已关闭的前提下，带调试端口启动并读取实时 Cookie，用完即关。

    零干扰原则（2026-10-05 用户确认）：绝不强制关闭正在运行的 Edge；
    调用方须先检查 edge_running()，运行中则跳过本次同步。
    """
    from webcore.browser import _free_port, _start_pw

    exe = _edge_exe()
    if not exe:
        raise RuntimeError("未找到本机 Edge")
    port = _free_port()
    proc = subprocess.Popen(
        [exe, f"--remote-debugging-port={port}", "--restore-last-session"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    cookies: list[dict] = []
    pw = _start_pw()
    try:
        browser = None
        for _ in range(10):  # 等调试端点与用户配置就绪
            time.sleep(1.5)
            try:
                browser = pw.chromium.connect_over_cdp(f"http://127.0.0.1:{port}")
                if browser.contexts:
                    break
            except Exception:
                continue
        if browser is None or not browser.contexts:
            raise RuntimeError("CDP 连接失败：未取到浏览器上下文")
        time.sleep(2)  # 等 Cookie 随会话载入
        for ctx in browser.contexts:
            cookies.extend(ctx.cookies())
    finally:
        try:
            proc.terminate()  # 只关闭本脚本拉起的调试实例，且 Edge 原本就是关闭状态
            proc.wait(timeout=10)
        except Exception:
            pass
    return cookies


# ---------- 同步主流程 ----------

def _match(cookie_domain: str, domains: list[str]) -> str | None:
    key = "." + cookie_domain.lstrip(".").lower()
    for d in domains:
        if key.endswith("." + d):
            return d
    return None


def run_sync(out_dir: Path = OUT_DIR, common_domains: list[str] | None = None,
             extra_domain: str | None = None) -> dict:
    if edge_running():
        return {"skipped": True,
                "reason": "Edge 正在运行，按零干扰策略跳过本次同步（等 Edge 关闭后的下一轮）"}
    common = list(common_domains if common_domains is not None else COMMON_DOMAINS)
    if extra_domain and extra_domain not in common:
        common.append(extra_domain)
    out_dir.mkdir(parents=True, exist_ok=True)

    cookies = dump_cookies_via_cdp()
    if not cookies:
        raise RuntimeError("未取到任何 Cookie（Edge 会话可能为空）")

    # 第一步：明文域名清单（全部命中站点）
    counter = Counter("." + c["domain"].lstrip(".").lower() for c in cookies)
    manifest = [f"# Edge Cookie 域名清单（明文，共 {len(counter)} 个域名）",
                f"# 同步时间：{datetime.now():%Y-%m-%d %H:%M:%S}"]
    manifest += [f"{d}  ({n} 条)" for d, n in sorted(counter.items())]
    (out_dir / MANIFEST_NAME).write_text("\n".join(manifest), encoding="utf-8")

    # 第二步：常用网站（+ 本次 --pull 指定域）加密存档
    picked = [c for c in cookies if _match(c["domain"], common)]
    payload = {
        "synced_at": datetime.now().isoformat(timespec="seconds"),
        "domains": sorted({_match(c["domain"], common) for c in picked if c["domain"]}),
        "cookies": [
            {k: c.get(k) for k in ("name", "value", "domain", "path", "expires", "secure", "httpOnly")}
            for c in picked
        ],
    }
    blob = dpapi_protect(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
    (out_dir / BLOB_NAME).write_bytes(blob)

    return {"total_domains": len(counter), "common_cookies": len(picked),
            "blob": str(out_dir / BLOB_NAME), "manifest": str(out_dir / MANIFEST_NAME)}


def load_synced(out_dir: Path = OUT_DIR) -> dict:
    """解密存档（须在本机同一 Windows 用户下）。"""
    return json.loads(dpapi_unprotect((out_dir / BLOB_NAME).read_bytes()))


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Edge Cookie 定时同步（CDP 方案）")
    parser.add_argument("--pull", metavar="域名", help="额外把该域名的 Cookie 纳入加密存档（按需获取）")
    args = parser.parse_args()
    result = run_sync(extra_domain=args.pull)
    if result.get("skipped"):
        print(f"[跳过] {result['reason']}")
        raise SystemExit(0)
    print(f"[完成] 域名清单：{result['manifest']}")
    print(f"[完成] 加密存档：{result['blob']}（{result['common_cookies']} 条常用 Cookie，"
          f"覆盖 {result['total_domains']} 个域名已记录在清单）")
