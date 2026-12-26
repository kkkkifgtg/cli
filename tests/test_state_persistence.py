"""状态持久化可靠性回归：flush 异常丢标记、多实例覆盖、并发写盘（离线，无网络）。

跑法：python tests/test_state_persistence.py
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "webcore-pkg"))

from webcore.reliability import Checkpoint, FingerprintStore  # noqa: E402

FAILS: list[str] = []


def check(name: str, cond, detail="") -> None:
    print(("  PASS  " if cond else "  FAIL  ") + name + ("  " + str(detail) if detail and not cond else ""))
    if not cond:
        FAILS.append(name)


def _load(path: Path):
    return set(json.loads(path.read_text(encoding="utf-8")))


def test_checkpoint_flush_error_keeps_marks() -> None:
    print("[1] Checkpoint flush 写盘异常后标记不丢")
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "checkpoint.json"
        cp = Checkpoint(p)
        cp.mark("a")
        cp.flush()
        with mock.patch.object(os, "replace", side_effect=OSError("disk full")):
            try:
                cp.mark("b")
                cp.flush()
            except OSError:
                pass
        check("flush 异常后内存集合仍含新标记", cp.is_done("b"))
        cp.flush()
        check("恢复后重试 flush 能补齐标记", _load(p) == {"a", "b"}, _load(p))


def test_fingerprint_flush_error_keeps_marks() -> None:
    print("[2] FingerprintStore flush 写盘异常后标记不丢")
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "fingerprints.json"
        fp = FingerprintStore(p)
        fp.add_key("k1")
        fp.flush()
        with mock.patch.object(os, "replace", side_effect=OSError("disk full")):
            try:
                fp.add_key("k2")
                fp.flush()
            except OSError:
                pass
        check("flush 异常后内存集合仍含新指纹", fp.seen_url_key("k2"))
        fp.flush()
        check("恢复后重试 flush 能补齐指纹", _load(p) == {"k1", "k2"}, _load(p))


def test_separate_instances_do_not_overwrite_each_other() -> None:
    print("[3] 独立实例共享状态文件不互相覆盖")
    for label, cls, mark, query, values in [
        ("Checkpoint", Checkpoint, lambda o, k: o.mark(k), lambda o, k: o.is_done(k), ("a", "b")),
        ("FingerprintStore", FingerprintStore, lambda o, k: o.add_key(k), lambda o, k: o.seen_url_key(k), ("x", "y")),
    ]:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "state.json"
            first = cls(p)
            mark(first, values[0])
            first.flush()
            second = cls(p)
            check(label + " 新实例读到旧实例状态", query(second, values[0]))
            mark(second, values[1])
            second.flush()
            third = cls(p)
            check(label + " 两实例标记均落盘", _load(p) == set(values), _load(p))
            mark(first, "later")
            first.flush()
            check(label + " 旧实例后续 flush 不覆盖新标记", values[1] in _load(p), _load(p))
            check(label + " 旧实例后续 flush 保留自身标记", "later" in _load(p), _load(p))
            reloaded = cls(p)
            check(label + " 重载读到旧实例后续标记", query(reloaded, "later"))


def test_concurrent_instances_no_lost_marks() -> None:
    print("[4] 多实例并发写盘不丢标记")
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "checkpoint.json"
        barrier = threading.Barrier(4)
        errors: list[BaseException] = []

        def worker(n: int) -> None:
            try:
                cp = Checkpoint(p)
                barrier.wait(timeout=10)
                for i in range(25):
                    cp.mark(f"w{n}-{i}")
                cp.flush()
            except BaseException as exc:  # pragma: no cover
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(n,)) for n in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=20)
        expected = {f"w{n}-{i}" for n in range(4) for i in range(25)}
        check("并发线程无异常", not errors, errors)
        check("并发写入 100 条标记全部落盘", _load(p) == expected,
              f"missing={len(expected - _load(p))} extra={len(_load(p) - expected)}")


def main() -> int:
    t0 = time.perf_counter()
    test_checkpoint_flush_error_keeps_marks()
    test_fingerprint_flush_error_keeps_marks()
    test_separate_instances_do_not_overwrite_each_other()
    test_concurrent_instances_no_lost_marks()
    print()
    if FAILS:
        print("失败 %d 项：" % len(FAILS))
        for f in FAILS:
            print("  -", f)
        return 1
    print("结果：全部通过（%.2fs）" % (time.perf_counter() - t0))
    return 0


if __name__ == "__main__":
    sys.exit(main())
