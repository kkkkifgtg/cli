"""搜索等待截止与取消的离线红测试（不联网、不烧额度）。

跑法：python 搜索CLI/tests/test_search_deadline.py

钉住三个长尾阻塞点：
  1. run_parallel 的 as_completed + 逐个 fut.result(timeout) 是串行累计等待，
     不是整个并行组的统一截止时间；
  2. run_serial 与 run_explicit 对慢引擎没有任何截止，会一直等下去；
  3. 快引擎已经返回时不能还被慢引擎阻塞（应该陆续返回并标出超时原因）。
"""
from __future__ import annotations

import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "搜索CLI"))
sys.path.insert(0, str(ROOT / "webcore-pkg"))
sys.path.insert(0, str(ROOT / "tests"))
try:
    import certifi  # noqa: F401
except ImportError:
    import types
    _certifi = types.ModuleType("certifi")
    _certifi.where = lambda: ""
    sys.modules["certifi"] = _certifi

FAILS: list[str] = []


def check(name, cond, detail="") -> None:
    print(("  PASS  " if cond else "  FAIL  ") + name + ("  " + str(detail) if detail else ""))
    if not cond:
        FAILS.append(name)


def make_specs():
    from searchcli.models import EngineSpec
    return [EngineSpec(id="fast", group="parallel"),
            EngineSpec(id="slow", group="parallel"),
            EngineSpec(id="ai_slow", group="serial")]


def test_parallel_unified_deadline() -> None:
    print("[1] 并行组统一截止：慢引擎不得拖住整体")
    from searchcli import pipeline
    from searchcli.classify import CooldownBook
    from searchcli.models import Candidate, EngineResult

    fast, slow, _ = make_specs()
    release = threading.Event()

    def fake_fetch(spec, query, *, limit, tw, store, book, allow_browser=True, deadline=None):
        if spec.id == "fast":
            return EngineResult("fast", True, candidates=[Candidate(url="http://x/1", title="t")], status="ok")
        if deadline is not None:
            time.sleep(2.0)
        else:
            release.wait(3.0)
        return EngineResult("slow", True, candidates=[Candidate(url="http://x/2", title="t")], status="ok")

    orig = pipeline.fetch_one
    pipeline.fetch_one = fake_fetch
    try:
        t0 = time.monotonic()
        res = pipeline.run_parallel([fast, slow], "q", tw=None,
                                    store=None, book=CooldownBook(),
                                    deadline=time.monotonic() + 0.25)
        elapsed = time.monotonic() - t0
        check("整组在统一截止附近返回（< 1.5s）", elapsed < 1.5, f"{elapsed:.2f}s")
        check("快引擎结果保留", any(r.engine == "fast" and r.ok for r in res), str([r.engine for r in res]))
        slow_res = [r for r in res if r.engine == "slow"]
        check("慢引擎有明确失败/超时结果", slow_res and not slow_res[0].ok, str(slow_res))
        check("慢引擎结果标明超时", slow_res and "timeout" in (slow_res[0].detail or "").lower(),
              slow_res[0].detail if slow_res else "")
    finally:
        pipeline.fetch_one = orig
        release.set()


def test_serial_and_explicit_deadline() -> None:
    print("[2] 串行组与点名组也遵守统一截止")
    from searchcli import pipeline
    from searchcli.classify import CooldownBook
    from searchcli.models import EngineResult

    fast, slow, ai_slow = make_specs()
    calls = []

    def fake_fetch(spec, query, *, limit, tw, store, book, allow_browser=True, deadline=None):
        calls.append((spec.id, deadline))
        if deadline is not None:
            time.sleep(2.0)
        else:
            time.sleep(2.0)
        return EngineResult(spec.id, False, status="failed", failure="transient", detail="slow")

    orig = pipeline.fetch_one
    pipeline.fetch_one = fake_fetch
    try:
        t0 = time.monotonic()
        pipeline.run_serial([ai_slow, fast], "q", tw=None,
                            store=None, book=CooldownBook(),
                            deadline=time.monotonic() + 0.2)
        elapsed = time.monotonic() - t0
        check("串行组在截止附近返回（< 1.2s）", elapsed < 1.2, f"{elapsed:.2f}s")
        check("串行组传入了 deadline", bool(calls and calls[0][1] is not None), str(calls))
        check("超时后不再发下一个引擎", len(calls) <= 1, str(calls))

        calls.clear()
        t0 = time.monotonic()
        pipeline.run_explicit([slow, fast], "q", tw=None,
                              store=None, book=CooldownBook(),
                              deadline=time.monotonic() + 0.2)
        elapsed2 = time.monotonic() - t0
        check("点名组在截止附近返回（< 1.2s）", elapsed2 < 1.2, f"{elapsed2:.2f}s")
        check("点名组传入了 deadline", bool(calls and calls[0][1] is not None), str(calls))
        check("点名组超时后停止后续引擎", len(calls) <= 2, str(calls))
    finally:
        pipeline.fetch_one = orig


def test_groups_deadline() -> None:
    print("[3] run_groups 给并行与串行共享同一截止")
    from searchcli import pipeline
    from searchcli.classify import CooldownBook
    from searchcli.models import EngineResult

    fast, slow, ai_slow = make_specs()
    deadlines = []
    lock = threading.Lock()

    def fake_fetch(spec, query, *, limit, tw, store, book, allow_browser=True, deadline=None):
        with lock:
            deadlines.append((spec.id, deadline))
        if spec.id == "slow":
            time.sleep(0.45)
        return EngineResult(spec.id, False, status="failed", failure="transient", detail="x")

    orig = pipeline.fetch_one
    pipeline.fetch_one = fake_fetch
    try:
        t0 = time.monotonic()
        deadline = time.monotonic() + 0.2
        pipeline.run_groups([fast, slow], [ai_slow], "q", tw=None,
                            store=None, book=CooldownBook(), deadline=deadline)
        elapsed = time.monotonic() - t0
        check("两组共享截止且及时返回（< 1.2s）", elapsed < 1.2, f"{elapsed:.2f}s")
        check("两组 deadline 相同", len(deadlines) >= 2 and
              all(abs((d or 0) - deadline) < 1e-6 for _, d in deadlines), str(deadlines))
    finally:
        pipeline.fetch_one = orig


def main() -> int:
    test_parallel_unified_deadline()
    test_serial_and_explicit_deadline()
    test_groups_deadline()
    print()
    if FAILS:
        print("失败 %d 项：" % len(FAILS))
        for f in FAILS:
            print("  -", f)
        return 1
    print("结果：全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
