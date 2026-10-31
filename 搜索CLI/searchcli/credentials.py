"""凭据解析与多 key 轮换。

来源优先级：环境变量 > .secrets/search-credentials.json。
凭据永不进代码、永不进文档、永不进版本库（.gitignore 已排除 .secrets/）。
轮换语义（GLOSSARY「额度轮换」）：同引擎多把 key 先在引擎内轮换；
全部耗尽 → 换引擎（进回退链下一个），不是继续换 key。
"""
from __future__ import annotations

import json
import os
import threading
from pathlib import Path

from .paths import SECRETS_FILE

ENV_PREFIX = "SEARCHCLI_"


class KeyRing:
    """一个引擎的多把 key：round-robin 游标 + 拉黑表（进程内）。"""

    def __init__(self, engine: str, keys: list[str]):
        self.engine = engine
        self._keys = list(keys)
        self._burned: set[str] = set()
        self._cursor = 0
        self._lock = threading.Lock()

    @property
    def remaining(self) -> int:
        return len([k for k in self._keys if k not in self._burned])

    def next(self) -> str | None:
        with self._lock:
            n = len(self._keys)
            for _ in range(n):
                k = self._keys[self._cursor % n]
                self._cursor += 1
                if k not in self._burned:
                    return k
            return None

    def peek(self, index: int) -> str | None:
        """取「原始第 index 把起、向后找第一把尚未拉黑的」key（不推进游标）。

        index 随拉黑递增（0→1→2），对应「原始位置」：burn 掉第一把后
        index=1 直接取原始第 2 把。若改成「未拉黑的第 index 把」，burn 后
        序号会前移，导致又拿到已拉黑的那把——请求重复打在坏 key 上。
        全部拉黑时返回 None，调用方据此结束轮换。
        """
        n = len(self._keys)
        i = max(0, index)
        while i < n:
            k = self._keys[i]
            if k not in self._burned:
                return k
            i += 1
        return None

    def burn(self, key: str) -> None:
        with self._lock:
            self._burned.add(key)

    def used_count(self) -> int:
        return len(self._burned)


class CredentialStore:
    def __init__(self, path: Path | str | None = None):
        self.path = Path(path or SECRETS_FILE)
        self._data: dict[str, list[str]] = {}
        self._rings: dict[str, KeyRing] = {}
        self._lock = threading.Lock()
        self.reload()

    def reload(self) -> None:
        data: dict = {}
        try:
            if self.path.exists():
                data = json.loads(self.path.read_text(encoding="utf-8")) or {}
        except (OSError, ValueError):
            data = {}
        out: dict[str, list[str]] = {}
        for k, v in data.items():
            if isinstance(v, str):
                v = [v]
            out[str(k)] = [str(x).strip() for x in (v or []) if str(x).strip()]
        self._data = out
        self._rings.clear()

    def _env_keys(self, engine_id: str, key_env: list[str]) -> list[str]:
        # 显式声明的环境变量名优先，其次约定名 SEARCHCLI_<ID>_KEYS / _KEY
        names = list(key_env or [])
        up = engine_id.upper().replace("-", "_")
        names += [ENV_PREFIX + up + "_KEYS", ENV_PREFIX + up + "_KEY"]
        for name in names:
            raw = os.environ.get(name, "")
            got = [x.strip() for x in raw.replace(";", ",").replace("\n", ",").split(",")
                   if x.strip()]
            if got:
                return got
        return []

    def keys(self, engine_id: str, key_env: list[str] | None = None) -> list[str]:
        env = self._env_keys(engine_id, key_env or [])
        if env:
            return env
        return list(self._data.get(engine_id, []))

    def has(self, engine_id: str, key_env: list[str] | None = None) -> bool:
        return bool(self.keys(engine_id, key_env))

    def ring(self, engine_id: str, key_env: list[str] | None = None) -> KeyRing | None:
        with self._lock:
            r = self._rings.get(engine_id)
            if r is None:
                ks = self.keys(engine_id, key_env)
                if not ks:
                    return None
                r = KeyRing(engine_id, ks)
                self._rings[engine_id] = r
            return r

    def snapshot(self) -> dict[str, int]:
        """{引擎: 可用 key 数}——只报数量，永不报 key 内容。"""
        return {k: len(v) for k, v in self._data.items() if v}
