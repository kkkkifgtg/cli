"""失败六分类 + 进程内冷却表（GLOSSARY「回退链」「额度轮换」的判据实现）。

分类顺序（先状态码后文本；额度优先于反爬——429 常同时带两类字样）：
  quota / auth / bot-wall / transient / invalid-response / unknown
冷却策略：quota、auth → 本进程会话冷却；bot-wall → 60 秒；
transient → 同引擎重试一次（由执行器实施）；invalid-response/unknown → 不冷却。
冷却不落盘：进程结束即忘。
"""
from __future__ import annotations

import threading
import time

QUOTA = "quota"
AUTH = "auth"
BOT_WALL = "bot-wall"
TRANSIENT = "transient"
INVALID_RESPONSE = "invalid-response"
UNKNOWN = "unknown"

FAILURE_CLASSES = (QUOTA, AUTH, BOT_WALL, TRANSIENT, INVALID_RESPONSE, UNKNOWN)

QUOTA_HINTS = ("rate limit", "too many requests", "quota", "no_more_credits",
               "insufficient", "usage limit", "exceeds your plan", "额度", "每日上限")
AUTH_HINTS = ("invalid api key", "invalid_api_key", "unauthorized", "authentication",
              "api key", "access denied", "forbidden")
BOTWALL_HINTS = ("captcha", "验证码", "访问异常", "verify your account",
                 "unusual traffic", "datadome", "cf-challenge",
                 "checking your browser", "antispider", "安全验证")

SESSION = float("inf")
BOTWALL_SECONDS = 60.0


def classify(*, status: int = 0, body: str = "",
             exc: BaseException | None = None,
             quota_markers: tuple | list = ()) -> str:
    text = (body or "")[:4000].lower()
    markers = [str(m).lower() for m in (quota_markers or ())]
    # 网络异常（超时/连接失败）
    if exc is not None:
        name = type(exc).__name__.lower()
        msg = str(exc).lower()
        if any(k in name for k in ("timeout", "connection", "network")) or \
           any(k in msg for k in ("timed out", "timeout", "connection")):
            return TRANSIENT
    # 引擎自带的额度标记最优先（如 432 exceeds your plan）
    if markers and any(m in text for m in markers):
        return QUOTA
    if status == 402:
        return QUOTA
    if status == 429:
        return QUOTA if any(m in text for m in QUOTA_HINTS) else TRANSIENT
    if status in (401, 407):
        return AUTH
    if status in (403, 412, 418):
        return AUTH if any(m in text for m in AUTH_HINTS) else BOT_WALL
    if status in (404, 405, 414, 422):
        return INVALID_RESPONSE
    if status >= 500:
        return TRANSIENT
    if exc is not None:
        return TRANSIENT
    if status and 200 <= status < 300:
        if any(m in text for m in BOTWALL_HINTS):
            return BOT_WALL
        # 2xx 但解析 0 条由执行器判 INVALID_RESPONSE（这里看不到解析结果）
    return UNKNOWN


class CooldownBook:
    """进程内冷却表：引擎 id → 冷却截止（monotonic）。"""

    def __init__(self):
        self._until: dict[str, float] = {}
        self._lock = threading.Lock()

    def penalize(self, engine_id: str, kind: str) -> None:
        if kind in (QUOTA, AUTH):
            seconds = SESSION
        elif kind == BOT_WALL:
            seconds = BOTWALL_SECONDS
        else:
            return
        with self._lock:
            self._until[engine_id] = time.monotonic() + seconds

    def blocked(self, engine_id: str) -> bool:
        with self._lock:
            until = self._until.get(engine_id, 0.0)
            if until == SESSION or until > time.monotonic():
                return until == SESSION or until > time.monotonic()
            self._until.pop(engine_id, None)
            return False

    def remaining(self, engine_id: str) -> float:
        with self._lock:
            until = self._until.get(engine_id, 0.0)
            if until == SESSION:
                return SESSION
            return max(0.0, until - time.monotonic())

    def reason(self, engine_id: str) -> str | None:
        return "cooling" if self.blocked(engine_id) else None

    def clear(self) -> None:
        with self._lock:
            self._until.clear()


BOOK = CooldownBook()
