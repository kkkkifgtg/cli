"""编排层：并行组（传统引擎同时发）+ 串行组（AI 引擎一次只发一个，首成即止）。

共识：两组都跑，结果合并。并行组每引擎 20 条；串行组每引擎 1 次请求取默认条数。
搜索永不因单个引擎故障而失败——所有异常都收进 EngineResult。
"""
from __future__ import annotations

import concurrent.futures as cf
import time

from .classify import BOOK, CooldownBook
from .credentials import CredentialStore
from .models import EngineResult, EngineSpec
from .runner import fetch_one
from .timefilter import TimeWindow

PARALLEL_LIMIT = 20          # 传统引擎每引擎条数（共识）
FUTURE_TIMEOUT = 90          # 并行组单引擎硬超时（含 Edge 渲染的 360）


def run_parallel(specs: list[EngineSpec], query: str, *, tw: TimeWindow | None,
                 store: CredentialStore, book: CooldownBook,
                 allow_browser: bool = True) -> list[EngineResult]:
    """并行组：同时发全部传统引擎；结果按 spec 顺序返回。"""
    if not specs:
        return []
    out: list[EngineResult | None] = [None] * len(specs)
    with cf.ThreadPoolExecutor(max_workers=max(1, len(specs))) as ex:
        futs = {ex.submit(fetch_one, s, query, limit=PARALLEL_LIMIT, tw=tw,
                          store=store, book=book, allow_browser=allow_browser): i
                for i, s in enumerate(specs)}
        for fut in cf.as_completed(futs):
            i = futs[fut]
            try:
                out[i] = fut.result(timeout=FUTURE_TIMEOUT)
            except Exception as e:
                out[i] = EngineResult(specs[i].id, False, status="failed",
                                      failure="transient",
                                      detail=f"{type(e).__name__}: {e}"[:200])
    return [r for r in out if r is not None]


def run_serial(specs: list[EngineSpec], query: str, *, tw: TimeWindow | None,
               store: CredentialStore, book: CooldownBook,
               allow_browser: bool = True) -> list[EngineResult]:
    """串行组：一次只发一个请求，第一个成功即止（每次搜索固定烧 1 次 AI 额度）。

    skipped(no-key/cooling) 与 failed 都继续下一台；全部试过才返回。
    """
    results: list[EngineResult] = []
    for spec in specs:
        res = fetch_one(spec, query, limit=spec.default_limit or 10, tw=tw,
                        store=store, book=book, allow_browser=allow_browser)
        results.append(res)
        if res.ok:
            break
    return results


def run_groups(parallel: list[EngineSpec], serial: list[EngineSpec], query: str,
               *, tw: TimeWindow | None, store: CredentialStore,
               book: CooldownBook | None = None,
               allow_browser: bool = True) -> list[EngineResult]:
    """两组都跑：串行组放后台线程（它与并行组无依赖），并行组在主线程。"""
    book = book or BOOK
    serial_results: list[EngineResult] = []
    serial_exc = None
    if serial:
        def _run_serial():
            return run_serial(serial, query, tw=tw, store=store, book=book,
                              allow_browser=allow_browser)
        serial_exc = cf.ThreadPoolExecutor(max_workers=1).submit(_run_serial)
    par = run_parallel(parallel, query, tw=tw, store=store, book=book,
                       allow_browser=allow_browser)
    if serial_exc is not None:
        try:
            serial_results = serial_exc.result(timeout=180)
        except Exception:
            serial_results = []
    return par + serial_results


def run_explicit(specs: list[EngineSpec], query: str, *, tw: TimeWindow | None,
                 store: CredentialStore, book: CooldownBook,
                 allow_browser: bool = True) -> list[EngineResult]:
    """--engine 点名：parallel 组名的并行跑，serial/explicit 组名的串行跑。"""
    par = [s for s in specs if s.group == "parallel"]
    ser = [s for s in specs if s.group != "parallel"]
    results = run_parallel(par, query, tw=tw, store=store, book=book,
                           allow_browser=allow_browser)
    for spec in ser:
        res = fetch_one(spec, query, limit=spec.default_limit or 20, tw=tw,
                        store=store, book=book, allow_browser=allow_browser)
        results.append(res)
    return results
