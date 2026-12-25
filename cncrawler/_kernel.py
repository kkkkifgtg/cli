"""内核定位（薄转发）：实现只有一份，位于 `webcore-pkg/_boot.py`。

本文件之所以必须存在：它要在"webcore 尚未可 import"时就生效，因此不能
自己 import webcore；只能按显式路径找到 `_boot.py` 再调用。

`搜索CLI/searchcli/_kernel.py` 与本文件必须逐字节相同（tests/test_kernel_fallback.py
有断言），避免两份引导逻辑各自漂移。
"""
from __future__ import annotations

import importlib.util
from pathlib import Path


def _load_boot():
    """向上找仓库根的 webcore-pkg/_boot.py，按路径加载（不污染 sys.path）。"""
    for parent in Path(__file__).resolve().parents:
        target = parent / "webcore-pkg" / "_boot.py"
        if target.is_file():
            spec = importlib.util.spec_from_file_location("_webcore_boot", target)
            if spec is None or spec.loader is None:
                raise ImportError(f"无法从 {target} 构造模块规格")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            return module
    raise ImportError("仓库不完整：找不到 webcore-pkg/_boot.py")


_BOOT = _load_boot()


def ensure_kernel() -> None:
    """确保 webcore 可导入（已安装优先，否则用仓库自带的那份）。"""
    _BOOT.ensure_kernel(Path(__file__).resolve())
