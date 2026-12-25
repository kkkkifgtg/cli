"""兼容层：旧路径 `cncrawler.reliability` 转发到 `webcore.reliability`。

同 browser：抽包后旧路径未留转发，外部脚本会 ModuleNotFoundError。
新代码请直接 `from webcore.reliability import ...`。
"""
from __future__ import annotations

import sys

from ._kernel import ensure_kernel as _ensure_kernel

_ensure_kernel()

import webcore.reliability as _target  # noqa: E402

sys.modules[__name__] = _target
