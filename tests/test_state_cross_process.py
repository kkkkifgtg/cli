"""跨进程 Checkpoint 状态文件不互相覆盖（离线）。"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "webcore-pkg"))

from webcore.reliability import Checkpoint  # noqa: E402

CHILD = (
    "import sys; from pathlib import Path; "
    "sys.path.insert(0, sys.argv[1]); "
    "from webcore.reliability import Checkpoint; "
    "cp = Checkpoint(Path(sys.argv[2])); "
    "cp.mark(sys.argv[3]); cp.flush()"
)


def main() -> int:
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "checkpoint.json"
        cp = Checkpoint(p)
        cp.mark("parent-a")
        cp.flush()
        subprocess.run([sys.executable, "-c", CHILD, str(ROOT / "webcore-pkg"), str(p), "child-b"],
                       check=True, capture_output=True)
        cp.mark("parent-c")
        cp.flush()
        got = set(json.loads(p.read_text(encoding="utf-8")))
        ok = got == {"parent-a", "child-b", "parent-c"}
        print(("  PASS  " if ok else "  FAIL  ") + "跨进程并发写盘不丢标记", got)
        return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
