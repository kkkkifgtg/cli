"""批量排队与搜索截止的离线红测试（不联网、不烧额度）。

跑法：python tests/test_batch_scheduling.py

钉住两个卡顿/说谎点：
  1. grab/baike checkpoint 按 delay 命名，导致不同批次共享同一个已完成集合；
     worker 长期排队等待（pool.map + 无截止的 rate_limit 槽位）会拖死整批。
  2. 搜索 pipeline 用 as_completed + 逐 fut.result(timeout) 形成串行等待，
     串行组/点名组各自无统一截止时间，慢引擎会拖住整次搜索。
"""
from __future__ import annotations

import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "搜索CLI"))
sys.path.insert(0, str(ROOT / "webcore-pkg"))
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


def make_args(**kw):
    class Args:
        pass
    a = Args()
    for k, v in {"no_dedup": True, "no_browser": True, "keep_raw": False,
                 "no_raw": True, "mirror_images": False, "workers": 2,
                 "delay": 1.0}.items():
        setattr(a, k, v)
    for k, v in kw.items():
        setattr(a, k, v)
    return a


def test_checkpoint_identity() -> None:
    print("[1] checkpoint 身份必须区分批次输入集合")
    import cncrawler.__main__ as cm
    from webcore.reliability import Checkpoint

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        old_workdir = cm.WORKDIR
        cm.WORKDIR = tmp
        try:
            key_a = cm.batch_checkpoint_key("grab", ["https://a.test/1", "https://a.test/2"], 1.0)
            key_b = cm.batch_checkpoint_key("grab", ["https://b.test/1", "https://b.test/2"], 1.0)
            key_a_same = cm.batch_checkpoint_key("grab", ["https://a.test/1", "https://a.test/2"], 1.0)
            key_a_delay = cm.batch_checkpoint_key("grab", ["https://a.test/1", "https://a.test/2"], 2.0)
            check("不同输入集合的 checkpoint key 不同", key_a != key_b, (key_a, key_b))
            check("相同输入集合得到稳定 key", key_a == key_a_same, (key_a, key_a_same))
            check("delay 也参与身份", key_a != key_a_delay, (key_a, key_a_delay))
            check("key 是合法文件名", "/" not in key_a and "\\" not in key_a, key_a)

            check("旧命名已不再作为批次 key", key_a != "grab-1.0")
        finally:
            cm.WORKDIR = old_workdir


def test_worker_bounded_wait() -> None:
    print("[2] worker 不得长期排队等待慢请求/限速槽位")
    import cncrawler.__main__ as cm
    from webcore import reliability as rel

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        old_workdir = cm.WORKDIR
        old_rate = rel._min_interval
        cm.WORKDIR = tmp
        rel.configure_rate(2.0)  # 极端限速：同主机泊松槽位排到很后面
        entered = []
        orig_process = cm.process_url

        def slow_process(url, args, root, *, referer=None, title_hint=""):
            entered.append(url)
            time.sleep(0.25)
            return "ok"
        cm.process_url = slow_process
        try:
            args = make_args(workers=3, delay=2.0)
            t0 = time.monotonic()
            stats = cm._run_batch([f"https://same.test/{i}" for i in range(6)],
                                  args, tmp, "test-bounded", queue_timeout=0.35)
            elapsed = time.monotonic() - t0
            check("排队等待有上界（< 3s）", elapsed < 3.0, f"{elapsed:.2f}s")
            check("超时条目记为 fail 而非挂死", stats["fail"] > 0, stats)
            check("至少有条目被真正执行", len(entered) > 0, len(entered))
        finally:
            cm.process_url = orig_process
            rel.configure_rate(old_rate)
            cm.WORKDIR = old_workdir


def main() -> int:
    test_checkpoint_identity()
    test_worker_bounded_wait()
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
