"""路径解析：搜索CLI 自包含，工作区凭据在上级目录。"""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent          # ...\搜索CLI
WORKSPACE = ROOT.parent                                 # ...\爬虫CLI
ENGINES_DIR = ROOT / "config" / "engines"
VERTICAL_DIR = ROOT / "config" / "vertical"
PLATFORM_DIR = ROOT / "config" / "platform"
STATE_DIR = ROOT / ".state"
CACHE_DIR = STATE_DIR / "search-cache"
RESULTS_DIR = STATE_DIR / "search-results"
SECRETS_FILE = WORKSPACE / ".secrets" / "search-credentials.json"


def ensure_dirs() -> None:
    for d in (STATE_DIR, CACHE_DIR, RESULTS_DIR):
        d.mkdir(parents=True, exist_ok=True)
