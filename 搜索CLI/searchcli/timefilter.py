"""--time 解析与引擎参数映射。

三种形式（与插件口径一致）：
  固定档 day/week/month/year；自定义相对 3d/12h/2mo/1y；绝对日期 2026-07-01。
YAML 的 time_filter 段决定怎么映射：
  kind: none → 不支持（time_applied=False，不假装过滤）
  kind: tier → tiers: {day: 值, week: 值, ...}，写进 param 或 body_field
  kind: date_param → 单参数日期（format  strftime）
  kind: date_range → after_param/before_param 区间
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

_TIER_DAYS = {"day": 1, "week": 7, "month": 30, "year": 365}
_REL = re.compile(r"^(\d+)\s*(h|d|w|mo|m|y)$")
_ABS = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")


@dataclass(frozen=True)
class TimeWindow:
    raw: str = ""
    days: int | None = None
    after: datetime | None = None     # UTC
    before: datetime | None = None

    def is_empty(self) -> bool:
        return self.after is None and self.days is None

    def tier(self) -> str:
        """就近档：<=2 天 → day，<=14 → week，<=90 → month，否则 year。"""
        if self.days is None:
            return "year"
        if self.days <= 2:
            return "day"
        if self.days <= 14:
            return "week"
        if self.days <= 90:
            return "month"
        return "year"

    def start(self) -> datetime:
        if self.after is not None:
            return self.after
        return datetime.now(timezone.utc) - timedelta(days=self.days or 1)

    def start_date(self) -> str:
        return self.start().strftime("%Y-%m-%d")

    def start_epoch(self) -> int:
        return int(self.start().timestamp())

    def iso(self) -> str:
        return self.start().strftime("%Y-%m-%dT%H:%M:%S.000Z")


def parse_time(spec: str | None) -> TimeWindow:
    s = (spec or "").strip().lower()
    if not s:
        return TimeWindow()
    now = datetime.now(timezone.utc)
    if s in _TIER_DAYS:
        return TimeWindow(raw=s, days=_TIER_DAYS[s],
                          after=now - timedelta(days=_TIER_DAYS[s]))
    m = _REL.match(s)
    if m:
        n = int(m.group(1))
        unit = m.group(2)
        days = {"h": max(1, n // 24) or 1, "d": n, "w": n * 7,
                "mo": n * 30, "m": n * 30, "y": n * 365}[unit]
        return TimeWindow(raw=s, days=days, after=now - timedelta(days=days))
    m = _ABS.match(s)
    if m:
        dt = datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)),
                      tzinfo=timezone.utc)
        return TimeWindow(raw=s, days=(now - dt).days, after=dt)
    raise ValueError(f"无法解析的时间过滤：{spec!r}（支持 day/week/month/year、3d/2mo/1y、2026-07-01）")


def engine_time_vars(spec_time_filter: dict, tw: TimeWindow) -> tuple[dict, dict, bool]:
    """返回 (查询参数增量, JSON 体增量, time_applied)。

    GET 引擎的档位/日期写进 params；POST 引擎写进 body（body_field 或 date_param）。
    """
    if tw.is_empty():
        return {}, {}, False
    tf = spec_time_filter or {}
    kind = str(tf.get("kind") or "none")
    if kind == "none" or not tf:
        return {}, {}, False
    fmt = str(tf.get("format") or "%Y-%m-%d")
    tier = tw.tier()
    if kind == "tier":
        tiers = tf.get("tiers") or {}
        if tier not in tiers:
            return {}, {}, False
        val = tiers[tier]
        param = str(tf.get("param") or "")
        body_field = str(tf.get("body_field") or "")
        if param:
            return {param: val}, {}, True
        if body_field:
            return {}, {body_field: val}, True
        return {}, {}, False
    if kind == "date_param":
        param = str(tf.get("param") or "")
        value = tw.start().strftime(fmt)
        if param:
            return {param: value}, {}, True
        body_field = str(tf.get("body_field") or "")
        if body_field:
            return {}, {body_field: value}, True
        return {}, {}, False
    if kind == "date_range":
        after_p = str(tf.get("after_param") or "")
        before_p = str(tf.get("before_param") or "")
        out = {}
        if after_p:
            out[after_p] = tw.start().strftime(fmt)
        if before_p and tw.before:
            out[before_p] = tw.before.strftime(fmt)
        return out, {}, bool(out)
    return {}, {}, False


def within(window: TimeWindow, published: str) -> bool | None:
    """候选级二次过滤：缺 published → None（保留，宁滥勿缺）。"""
    if window.is_empty() or not published:
        return None
    m = re.search(r"(\d{4})[-/](\d{1,2})[-/](\d{1,2})", str(published))
    if not m:
        return None
    try:
        d = datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)),
                     tzinfo=timezone.utc)
    except ValueError:
        return None
    return d >= window.start().replace(hour=0, minute=0, second=0, microsecond=0)
