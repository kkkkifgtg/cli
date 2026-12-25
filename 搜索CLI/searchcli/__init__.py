"""searchcli：通用搜索引擎 CLI（纯搜索，不抓正文）。

- 传统并行组（bing/搜狗/360/searxng）同时发，结果合并去重；
- AI 串行组（anysearch→exa→tavily→keenable→firecrawl→parallel）一次只发一个请求；
- 引擎知识全部在 config/engines/*.yaml，本包核心代码零站点字面量；
- 共用内核在 webcore（HTTP/浏览器/限速），本包不接 cncrawler 的任何钩子。
"""
from ._kernel import ensure_kernel as _ensure_kernel

_ensure_kernel()   # 未 pip install webcore 时回退到仓库自带的 webcore-pkg/

__version__ = "0.1.0"