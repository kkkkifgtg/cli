"""搜索 CLI 统一截止参数接通的离线红测试（不联网、不烧额度）。

跑法：python 搜索CLI/tests/test_cli_deadline.py

钉住 reviewer 风险 R2：
  1. CLI 未把 --timeout 转成统一截止传给 run_explicit / run_groups；
  2. fetch_one 无 deadline 参数，pipeline 每次请求都先抛 TypeError；
  3. --timeout 0 关闭截止，stdout 仍恒为可解析 JSON。
"""
from __future__ import annotations

import inspect
import io
import json
import sys
import tempfile
import time
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "搜索CLI"))
sys.path.insert(0, str(ROOT / "webcore-pkg"))

FAILS: list[str] = []


def check(name, cond, detail="") -> None:
    print(("  PASS  " if cond else "  FAIL  ") + name + ("  " + str(detail) if detail else ""))
    if not cond:
        FAILS.append(name)


def test_fetch_one_accepts_deadline() -> None:
    print("[1] fetch_one 必须原生接受 deadline 参数")
    from searchcli.runner import fetch_one
    from searchcli.models import EngineResult

    sig = inspect.signature(fetch_one)
    check("fetch_one 声明 deadline 形参", "deadline" in sig.parameters, str(sig))
    if "deadline" in sig.parameters:
        check("deadline 默认 None", sig.parameters["deadline"].default is None,
              str(sig.parameters["deadline"]))
        from searchcli.classify import CooldownBook
        from searchcli.credentials import CredentialStore
        from searchcli.models import EngineSpec
        with tempfile.TemporaryDirectory() as td:
            res = fetch_one(EngineSpec(id="fake", group="explicit"), "q", limit=5,
                            tw=None, store=CredentialStore(Path(td) / "c.json"),
                            book=CooldownBook(), deadline=0.0)
            check("已过截止时直接返回 timeout 结果", not res.ok and "timeout" in res.detail,
                  res.detail)


def test_no_typeerror_in_call_fetch() -> None:
    print("[2] _call_fetch 不再依赖 TypeError 兼容分支")
    from searchcli import pipeline
    from searchcli.classify import CooldownBook
    from searchcli.models import EngineResult, EngineSpec

    src = inspect.getsource(pipeline._call_fetch)
    check("_call_fetch 无 TypeError 兼容分支", "TypeError" not in src,
          "found TypeError branch")

    seen = []
    def fake_fetch(spec, query, *, limit, tw, store, book, allow_browser=True, deadline=None):
        seen.append(deadline)
        return EngineResult(spec.id, True, status="ok")
    orig = pipeline.fetch_one
    pipeline.fetch_one = fake_fetch
    try:
        dl = time.monotonic() + 10
        pipeline._call_fetch(EngineSpec(id="e"), "q", limit=5, tw=None,
                             store=None, book=CooldownBook(),
                             allow_browser=True, deadline=dl)
        check("deadline 原样传给 fetch_one", seen == [dl], str(seen))
    finally:
        pipeline.fetch_one = orig


def test_cli_timeout_wiring() -> None:
    print("[3] CLI --timeout 接通 run_explicit / run_groups，stdout 恒为 JSON")
    from searchcli import __main__ as cli
    from searchcli.classify import CooldownBook
    from searchcli import pipeline
    from searchcli.models import EngineResult, EngineSpec

    parser = cli.build_parser()
    ns_default = parser.parse_args(["search", "q"])
    check("--timeout 默认 DEFAULT_SEARCH_TIMEOUT",
          getattr(ns_default, "timeout", None) == pipeline.DEFAULT_SEARCH_TIMEOUT,
          getattr(ns_default, "timeout", None))
    ns_zero = parser.parse_args(["search", "q", "--timeout", "0"])
    check("--timeout 0 可关闭截止", ns_zero.timeout == 0, ns_zero.timeout)

    captured = []
    def spy_explicit(specs, query, **kw):
        captured.append(("explicit", kw.get("timeout"), kw.get("deadline")))
        return [EngineResult(s.id, False, status="skipped", detail="no-key") for s in specs]
    def spy_groups(parallel, serial, query, **kw):
        captured.append(("groups", kw.get("timeout"), kw.get("deadline")))
        return []
    orig_explicit, orig_groups = cli.run_explicit, cli.run_groups
    cli.run_explicit, cli.run_groups = spy_explicit, spy_groups
    orig_load = cli.load_engines
    orig_default = cli.default_chain
    orig_store = cli.CredentialStore
    cli.load_engines = lambda: ({"fake": EngineSpec(id="fake", group="explicit")}, [])
    cli.default_chain = lambda specs, store: ([EngineSpec(id="par", group="parallel")], [])
    cli.CredentialStore = lambda: object()
    try:
        for argv, label, want_timeout in (
            (["search", "q", "--engine", "fake", "--no-cache", "--timeout", "7"], "explicit", 7.0),
            (["search", "q", "--no-cache", "--timeout", "7"], "groups", 7.0),
            (["search", "q", "--no-cache", "--timeout", "0"], "groups", 0.0),
        ):
            captured.clear()
            buf = io.StringIO()
            with redirect_stdout(buf), redirect_stderr(io.StringIO()):
                code = cli.main(argv)
            payload = json.loads(buf.getvalue())
            check(label + " stdout JSON 可解析且 code=0", code == 0 and payload.get("kind") == "search",
                  (code, payload.get("kind")))
            check(label + " 传入 timeout=" + str(want_timeout),
                  bool(captured) and captured[0][0] == label and captured[0][1] == want_timeout,
                  str(captured))
    finally:
        cli.run_explicit, cli.run_groups = orig_explicit, orig_groups
        cli.load_engines, cli.default_chain, cli.CredentialStore = orig_load, orig_default, orig_store


def main() -> int:
    test_fetch_one_accepts_deadline()
    test_no_typeerror_in_call_fetch()
    test_cli_timeout_wiring()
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
