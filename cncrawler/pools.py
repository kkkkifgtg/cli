"""代理池与 Cookie 池。

融合来源：MediaCrawler proxy_ip_pool（代理池 mixin）、Python-200-days day-132
（代理验证三坑）、day-133（Cookie 池状态机 + UA 绑定持久化）。
"""
from __future__ import annotations

import itertools
import json
import os
import threading
from pathlib import Path

from webcore.reliability import rate_limit


class ProxyPool:
    """可插拔代理池：文件每行一条 `协议://host:port`，测活剔除，轮询分发。

    三坑规避：验证必设 timeout；proxies 字典 key 用目标协议；
    导入本模块时清理 HTTP(S)_PROXY 环境变量防止意外全局代理。
    """

    def __init__(self, entries: list[str]):
        self._lock = threading.Lock()
        self._alive: list[str] = []
        self._cycle = itertools.cycle([])
        for entry in entries:
            proxy = entry.strip()
            if not proxy or proxy.startswith("#"):
                continue
            if self._validate(proxy):
                self._alive.append(proxy)
        self._cycle = itertools.cycle(self._alive)

    @staticmethod
    def _validate(proxy: str) -> bool:
        import requests  # 延迟导入：只有真的配了代理池要测活时才需要它

        scheme = proxy.split("://", 1)[0] or "http"
        proxies = {scheme: proxy, "https": proxy}
        try:
            rate_limit("https://www.baidu.com/__proxy_probe__")
            r = requests.get("https://www.baidu.com", proxies=proxies, timeout=5)
            return r.status_code == 200
        except requests.RequestException:
            return False

    def next(self) -> dict | None:
        with self._lock:
            if not self._alive:
                return None
            url = next(self._cycle)
            scheme = url.split("://", 1)[0]
            return {scheme: url, "https": url}


def load_proxy_pool(path: str | None) -> ProxyPool | None:
    if not path:
        return None
    p = Path(path)
    if not p.exists():
        raise SystemExit(f"[错误] 代理文件不存在：{path}")
    return ProxyPool(p.read_text(encoding="utf-8").splitlines())


class CookiePool:
    """按域管理的 Cookie 池：fresh→active→dead 状态机，UA 绑定，JSON 持久化。

    文件格式：{"域名": {"cookie": "k=v; k2=v2", "ua": " UA 标识", "state": "fresh"}}
    连续失效 3 次标记 dead 并从分发中剔除。
    """

    def __init__(self, path: str | None):
        self.path = Path(path) if path else None
        self.data: dict = {}
        self._lock = threading.RLock()
        self._persist_lock = threading.Lock()
        if self.path and self.path.exists():
            try:
                self.data = json.loads(self.path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                self.data = {}

    @classmethod
    def from_edge_blob(cls, path: str | Path) -> "CookiePool":
        """从 edge_cookies 的 DPAPI 加密存档构建 Cookie 池（无明文落盘）。"""
        from .edge_cookies import dpapi_unprotect, OUT_DIR
        p = Path(path)
        payload = json.loads(dpapi_unprotect(p.read_bytes()))
        data: dict = {}
        for c in payload.get("cookies", []):
            d = c.get("domain", "").lstrip(".")
            if not d:
                continue
            entry = data.setdefault(d, {"cookie": "", "state": "fresh"})
            pair = f"{c['name']}={c['value']}"
            entry["cookie"] = pair if not entry["cookie"] else f"{entry['cookie']}; {pair}"
        pool = cls(None)
        pool.data = data
        pool.path = None  # 加密存档是只读源，池本身不持久化
        return pool

    def get_for(self, domain: str) -> dict | None:
        with self._lock:
            entry = self.data.get(domain)
            if not entry or entry.get("state") == "dead":
                return None
            changed = entry.get("state") != "active"
            entry["state"] = "active"
        if changed:  # 状态没变就不重写整份 Cookie 池（早先每个请求都写一次盘）
            self._persist()
        jar = {}
        for pair in entry.get("cookie", "").split(";"):
            if "=" in pair:
                k, v = pair.split("=", 1)
                jar[k.strip()] = v.strip()
        return jar

    def report_fail(self, domain: str) -> None:
        with self._lock:
            entry = self.data.get(domain)
            if not entry:
                return
            entry["fails"] = entry.get("fails", 0) + 1
            if entry["fails"] >= 3:
                entry["state"] = "dead"
        self._persist()

    def _persist(self) -> None:
        if not self.path:
            return
        with self._lock:
            snapshot = json.dumps(self.data, ensure_ascii=False, indent=2)
        with self._persist_lock:
            tmp = self.path.with_name(
                f"{self.path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
            tmp.write_text(snapshot, encoding="utf-8")
            os.replace(tmp, self.path)


proxy_pool: ProxyPool | None = None
cookie_pool: CookiePool | None = None

for _k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
    os.environ.pop(_k, None)  # 防止系统级代理静默劫持请求
