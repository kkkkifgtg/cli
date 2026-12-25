"""webcore 自带内核加载器（全仓唯一实现）。

为什么需要它：`webcore` 正常情况下 `import webcore` 即可（已 pip install）。
但仓库自带一份 `webcore-pkg/`，为了让 clone 后不装也能跑，两个包
（`cncrawler/_kernel.py`、`搜索CLI/searchcli/_kernel.py`）在 import 失败时
按显式路径加载这份自带内核。

**实现只能有一份**：逻辑放这里，两个 `_kernel.py` 只做"按路径找到本文件并调用"。
本模块不 import webcore（那正是它要解决的问题），也不 import 任何宿主包。
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

_READY = False


def find_vendored(here: Path) -> Path | None:
    """从 `here` 向上找仓库自带的 `webcore-pkg/webcore`；找不到返回 None。"""
    for parent in here.parents:
        candidate = parent / "webcore-pkg" / "webcore"
        if candidate.is_dir():
            return candidate
    return None


def load_vendored(package_dir: Path) -> None:
    """按显式路径把自带内核注册进 sys.modules（含子模块）。

    刻意不用"把目录塞进 sys.path 再 import"：环境里可能装了同名但不同版本的
    webcore，靠 sys.path 顺序赌谁先命中并不可靠。命中哪份文件是确定的。
    """
    init = package_dir / "__init__.py"
    if not init.is_file():
        raise ImportError(f"自带内核不完整，缺少 {init}")
    spec = importlib.util.spec_from_file_location(
        "webcore", init, submodule_search_locations=[str(package_dir)]
    )
    if spec is None or spec.loader is None:
        raise ImportError(f"无法从 {init} 构造模块规格")
    module = importlib.util.module_from_spec(spec)
    sys.modules["webcore"] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop("webcore", None)   # 半成品别留在缓存里
        raise


def ensure_kernel(here: Path) -> None:
    """确保 webcore 可导入；已可用时立即返回（幂等）。

    - 已安装：正常 import，行为不变；
    - 未安装：加载仓库自带的那份；
    - 两次都失败：原样抛出，不吞错。
    """
    global _READY
    if _READY:
        return
    if "webcore" not in sys.modules:
        try:
            import webcore  # noqa: F401
        except ImportError:
            vendored = find_vendored(here)
            if vendored is None:
                raise          # 没有自带内核：原始异常原样上抛
            load_vendored(vendored)
    _READY = True
