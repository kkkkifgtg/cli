"""编排层：并行组（传统引擎同时发）+ 串行组（AI 引擎一次只发一个，首成即止）。

共识：两组都跑，结果合并。并行组每引擎 20 条；串行组每引擎 1 次请求取默认条数。
搜索永不因单个引擎故障而失败——所有异常都收进 EngineResult。
统一截止时间：一次搜索的所有组/引擎共享同一个单调时刻 deadline；
到点后不再启动新引擎、不再继续等待慢引擎，陆续返回已拿到的结果。
"""
from __future__ import annotations

import concurrent.futures as cf
import threading
import time

from .classify import BOOK, CooldownBook
from .credentials import CredentialStore
from .models import EngineResult, EngineSpec
from .runner import fetch_one
from .timefilter import TimeWindow

PARALLEL_LIMIT = 20          # 传统引擎每引擎条数（共识）
FUTURE_TIMEOUT = 90          # 并行组单引擎硬超时（含 Edge 渲染的 360）
DEFAULT_SEARCH_TIMEOUT = 120  # 一次搜索的统一截止（秒），覆盖并行+串行两组


def _remaining(deadline: float | None) -> float:
    if deadline is None:
        return FUTURE_TIMEOUT
    return max(0.0, deadline - time.monotonic())


def _timeout_result(spec: EngineSpec, detail: str = "deadline exceeded") -> EngineResult:
    return EngineResult(spec.id, False, status="failed", failure="transient",
                        detail="timeout: " + detail)



def _call_fetch(spec: EngineSpec, query: str, *, limit: int,
                tw: TimeWindow | None, store: CredentialStore,
                book: CooldownBook, allow_browser: bool,
                deadline: float | None) -> EngineResult:
    """把统一截止传给 fetch_one；截止到点立即放弃等待慢引擎。"""
    if deadline is not None and _remaining(deadline) <= 0:
        return _timeout_result(spec)
    box: list[EngineResult] = []
    err: list[BaseException] = []

    def _run() -> None:
        try:
            box.append(fetch_one(spec, query, limit=limit, tw=tw, store=store,
                                 book=book, allow_browser=allow_browser, deadline=deadline))
        except BaseException as e:
            err.append(e)

    if deadline is None:
        _run()
        if err:
            raise err[0]
        return box[0]
    th = threading.Thread(target=_run, daemon=True)
    th.start()
    th.join(timeout=_remaining(deadline))
    if box:
        return box[0]
    if err:
        raise err[0]
    return _timeout_result(spec)



def _resolve_deadline(deadline: float | None, timeout: float | None) -> float | None:
    if deadline is not None:
        return deadline
    if timeout is None:
        return None
    timeout = float(timeout)
    if timeout <= 0:  # 0 表示关闭统一截止
        return None
    return time.monotonic() + timeout


def run_parallel(specs: list[EngineSpec], query: str, *, tw: TimeWindow | None,
                 store: CredentialStore, book: CooldownBook,
                 allow_browser: bool = True, deadline: float | None = None) -> list[EngineResult]:
    """并行组：同时发全部传统引擎；结果按 spec 顺序返回。

    统一截止到点时未完成的引擎直接记 timeout，不再逐个 fut.result 串行累加等待。
    """
    if not specs:
        return []
    out: list[EngineResult | None] = [None] * len(specs)
    ex = cf.ThreadPoolExecutor(max_workers=max(1, len(specs)))
    try:
        futs = {ex.submit(_call_fetch, s, query, limit=PARALLEL_LIMIT, tw=tw,
                          store=store, book=book, allow_browser=allow_browser,
                          deadline=deadline): i
                for i, s in enumerate(specs)}
        if deadline is None:
            # 无统一截止时保留单引擎硬超时，按 as_completed 陆续收取，不串行累加
            for fut in cf.as_completed(futs):
                i = futs[fut]
                try:
                    out[i] = fut.result(timeout=FUTURE_TIMEOUT)
                except Exception as e:
                    out[i] = EngineResult(specs[i].id, False, status="failed",
                                          failure="transient",
                                          detail=f"{type(e).__name__}: {e}"[:200])
        else:
            # 按提交顺序等统一截止：任一时刻剩余时间 = deadline - now，绝不累加
            for fut, i in ((f, futs[f]) for f in futs):
                wait = _remaining(deadline)
                try:
                    out[i] = fut.result(timeout=wait)
                except cf.TimeoutError:
                    fut.cancel()
                    out[i] = _timeout_result(specs[i])
                except Exception as e:
                    out[i] = EngineResult(specs[i].id, False, status="failed",
                                          failure="transient",
                                          detail=f"{type(e).__name__}: {e}"[:200])
    finally:
        ex.shutdown(wait=False, cancel_futures=True)
    return [r for r in out if r is not None]


def run_serial(specs: list[EngineSpec], query: str, *, tw: TimeWindow | None,
               store: CredentialStore, book: CooldownBook,
               allow_browser: bool = True, deadline: float | None = None) -> list[EngineResult]:
    """串行组：一次只发一个请求，第一个成功即止（每次搜索固定烧 1 次 AI 额度）。

    skipped(no-key/cooling) 与 failed 都继续下一台；到统一截止立即停止。
    """
    results: list[EngineResult] = []
    for spec in specs:
        if deadline is not None and _remaining(deadline) <= 0:
            results.append(_timeout_result(spec))
            break
        res = _call_fetch(spec, query, limit=spec.default_limit or 10, tw=tw,
                          store=store, book=book, allow_browser=allow_browser,
                          deadline=deadline)
        results.append(res)
        if res.ok:
            break
    return results


def run_groups(parallel: list[EngineSpec], serial: list[EngineSpec], query: str,
               *, tw: TimeWindow | None, store: CredentialStore,
               book: CooldownBook | None = None,
               allow_browser: bool = True, deadline: float | None = None,
               timeout: float | None = None) -> list[EngineResult]:
    """两组都跑：串行组放后台线程（它与并行组无依赖），并行组在主线程。

    两组共享同一个 deadline；某组先完成不必等另一组，到点时立即返回已有结果。
    """
    book = book or BOOK
    deadline = _resolve_deadline(deadline, timeout)
    serial_results: list[EngineResult] = []
    serial_fut = None
    if serial:
        def _run_serial():
            return run_serial(serial, query, tw=tw, store=store, book=book,
                              allow_browser=allow_browser, deadline=deadline)
        serial_fut = cf.ThreadPoolExecutor(max_workers=1).submit(_run_serial)
    par = run_parallel(parallel, query, tw=tw, store=store, book=book,
                       allow_browser=allow_browser, deadline=deadline)
    if serial_fut is not None:
        try:
            wait = _remaining(deadline) if deadline is not None else 180
            serial_results = serial_fut.result(timeout=wait)
        except cf.TimeoutError:
            serial_fut.cancel()
            serial_results = [_timeout_result(s) for s in serial[:1]]
        except Exception:
            serial_results = []
    return par + serial_results


def run_explicit(specs: list[EngineSpec], query: str, *, tw: TimeWindow | None,
                 store: CredentialStore, book: CooldownBook,
                 allow_browser: bool = True, deadline: float | None = None,
                 timeout: float | None = None) -> list[EngineResult]:
    """--engine 点名：parallel 组名的并行跑，serial/explicit 组名的串行跑。"""
    deadline = _resolve_deadline(deadline, timeout)
    par = [s for s in specs if s.group == "parallel"]
    ser = [s for s in specs if s.group != "parallel"]
    results = run_parallel(par, query, tw=tw, store=store, book=book,
                           allow_browser=allow_browser, deadline=deadline)
    for spec in ser:
        if deadline is not None and _remaining(deadline) <= 0:
            results.append(_timeout_result(spec))
            break
        res = _call_fetch(spec, query, limit=spec.default_limit or 20, tw=tw,
                          store=store, book=book, allow_browser=allow_browser,
                          deadline=deadline)
        results.append(res)
    return results
