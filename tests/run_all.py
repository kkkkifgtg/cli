"""标准测试总入口：一条命令跑完全部离线闸门与回归。

跑法：python tests/run_all.py          # 离线（不联网、不烧额度，约 30 秒）
      python tests/run_all.py --live   # 另加联网冒烟（约 3-5 分钟）

离线项（任何改动后都应全绿）：
  1. tests/no_site_literals.py                  仓库核心零站点字面量
  2. 搜索CLI/tests/no_site_literals.py          searchcli 零站点字面量、不依赖爬虫
  3. tests/test_perf_kernel.py                  解码/壳页/限速/状态落盘不变量
  4. tests/test_flow_pipeline.py                规则引擎端到端（本地夹具）
  4. 搜索CLI/tests/test_search_pipeline.py      搜索全链路（本地夹具）
  5. tests/test_crawler_contracts.py            爬虫输出契约与退出码
  6. 搜索CLI/tests/test_contracts.py            搜索输出契约与退出码

联网项（--live）：.state/tests/live_smoke.py，两条取材路径的最小可用性。
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

OFFLINE = [
    ("零站点字面量（爬虫 + webcore）", ["tests/no_site_literals.py"]),
    ("零站点字面量（searchcli）", ["搜索CLI/tests/no_site_literals.py"]),
    ("内核回退与旧路径兼容", ["tests/test_kernel_fallback.py"]),
    ("内核提速不变量", ["tests/test_perf_kernel.py"]),
    ("规则引擎端到端", ["tests/test_flow_pipeline.py"]),
    ("搜索全链路", ["搜索CLI/tests/test_search_pipeline.py"]),
    ("爬虫输出契约", ["tests/test_crawler_contracts.py"]),
    ("搜索输出契约", ["搜索CLI/tests/test_contracts.py"]),
]

LIVE = [("联网冒烟（真实取材）", [".state/tests/live_smoke.py"])]


def run_one(name: str, argv: list[str], *, env, timeout: int) -> bool:
    print(f"\n=== {name} ===")
    p = subprocess.run([sys.executable] + argv, cwd=str(ROOT), capture_output=True,
                       text=True, encoding="utf-8", errors="replace",
                       env=env, timeout=timeout)
    tail = (p.stdout or "").strip().splitlines()
    for line in tail[-6:]:
        print("  " + line)
    ok = p.returncode == 0
    print(("  => 通过" if ok else "  => 失败（exit %d）" % p.returncode))
    if not ok and p.stderr:
        print("  stderr: " + (p.stderr or "").strip()[-400:])
    return ok


def main() -> int:
    import os
    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}
    live = "--live" in sys.argv

    results = {}
    for name, argv in OFFLINE:
        results[name] = run_one(name, argv, env=env, timeout=300)
    if live:
        for name, argv in LIVE:
            results[name] = run_one(name, argv, env=env, timeout=900)

    print("\n" + "=" * 60)
    print("汇总")
    for name, ok in results.items():
        print(("  PASS  " if ok else "  FAIL  ") + name)
    bad = [n for n, ok in results.items() if not ok]
    if not bad:
        print(f"\n{len(results)}/{len(results)} 全部通过")
    else:
        print(f"\n失败 {len(bad)} 项：" + "、".join(bad))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
