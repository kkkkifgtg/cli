"""兼容层：旧路径 `cncrawler.browser` 转发到 `webcore.browser`。

2026-10-30 抽包时 http/browser/reliability 迁入 webcore-pkg，cncrawler 全量改了
import，但旧路径没有留转发模块——早期用过 `from cncrawler.browser import ...`
的外部脚本会直接 ModuleNotFoundError。这里补上真正可用的兼容转发。

新代码请直接 `from webcore.browser import ...`；本模块只为不破坏旧脚本。
"""
from __future__ import annotations

import sys

from ._kernel import ensure_kernel as _ensure_kernel

_ensure_kernel()

import webcore.browser as _target  # noqa: E402

# 整体转发：让 cncrawler.browser.X / cncrawler.browser._start_pw 等全部可用，
# 且保持与原模块是同一份对象（状态不分裂）。
sys.modules[__name__] = _target
