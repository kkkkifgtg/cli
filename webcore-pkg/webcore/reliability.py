"""可靠性层：主机级限速、断点续爬、URL 指纹去重、原始响应可重放。

限速口径（2026-12-25 提速改造）：基础间隔由 `configure_rate` 设定，
**每个主机**再乘一个自适应惩罚因子——收到 429/403/412/503 就翻倍（上限 16×），
恢复期按 60s/级逐步回落。意思是：正常站点按基础间隔跑，被限流的站自动慢下来，
不用用户手动调 `--delay` 重跑。
"""
from __future__ import annotations


import hashlib
import json
import os
import threading
import time
from pathlib import Path

from urllib.parse import urlsplit

_min_interval: float = 1.0
_last_hit: dict[str, float] = {}
_rate_lock = threading.Lock()

#: 自适应削峰：host → 惩罚级别（0=无，1..4 → 2/4/8/16 倍间隔）
_penalty: dict[str, int] = {}
_recover_at: dict[str, float] = {}
_MAX_LEVEL = 4
_RECOVER_SECONDS = 60.0
_PENALTY_STATUSES = frozenset({429, 403, 412, 503})


def configure_rate(interval: float) -> None:
    global _min_interval
    _min_interval = max(0.0, interval)
    # 重新配置即视为新一轮：清空主机惩罚与排队槽位，避免上一轮的慢速残留
    with _rate_lock:
        _penalty.clear()
        _recover_at.clear()
        _last_hit.clear()


def _decayed_level(host: str, now: float) -> int:
    """取当前惩罚级别；恢复期到一个就降一级（锁内调用）。"""
    level = _penalty.get(host, 0)
    if not level:
        return 0
    at = _recover_at.get(host, 0.0)
    if now < at:
        return level
    level = max(0, level - 1)
    if level:
        _penalty[host] = level
        _recover_at[host] = now + _RECOVER_SECONDS
    else:
        _penalty.pop(host, None)
        _recover_at.pop(host, None)
    return level


def note_response(url: str, status: int) -> None:
    """把响应码喂给限速器：被限流就加大该主机的间隔，成功不主动加速。"""
    host = urlsplit(url).netloc
    if not host:
        return
    now = time.monotonic()
    with _rate_lock:
        if status in _PENALTY_STATUSES:
            level = min(_penalty.get(host, 0) + 1, _MAX_LEVEL)
            _penalty[host] = level
            _recover_at[host] = now + _RECOVER_SECONDS * level
        else:
            _decayed_level(host, now)


def current_interval(url: str) -> float:
    """该 URL 所属主机当前的生效间隔（秒）；0 表示不限速。"""
    if _min_interval <= 0:
        return 0.0
    host = urlsplit(url).netloc
    with _rate_lock:
        level = _decayed_level(host, time.monotonic())
    return _min_interval * (2 ** level)


def rate_limit(url: str) -> None:
    """同主机请求间隔服从泊松过程（指数分布），均值=基础间隔×惩罚因子。

    固定 sleep 压得住速率、压不掉分布——等间隔本身就是机器人特征。
    线程安全：锁内只做「预约槽位」（把计划发出时刻写进 _last_hit），sleep 在锁外——
    并行组的不同主机互不等待，同主机的并发请求自动排队到各自的槽位。
    """
    import random
    host = urlsplit(url).netloc
    now = time.monotonic()
    with _rate_lock:
        interval = 0.0
        if _min_interval > 0:
            mean = _min_interval * (2 ** _decayed_level(host, now))
            interval = random.expovariate(1.0 / mean)
        slot = max(_last_hit.get(host, 0.0) + interval, now)
        _last_hit[host] = slot
    wait = slot - time.monotonic()
    if wait > 0:
        time.sleep(wait)


def backoff_sleep(attempt: int, base: float = 1.5) -> None:
    """指数退避 + 抖动。"""
    import random
    time.sleep(base ** attempt + random.random())


# ------------------------------------------------------------ 状态落盘协调 --

_STATE_LOCKS_GUARD = threading.Lock()
_STATE_LOCKS: dict[str, threading.RLock] = {}
_STATE_FDS: dict[str, object] = {}  # 进程内持有的 Windows 文件锁句柄，防同 fd 重复释放


def _state_path_key(path: Path) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


def _state_lock(path: Path) -> threading.RLock:
    key = _state_path_key(path)
    with _STATE_LOCKS_GUARD:
        lock = _STATE_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _STATE_LOCKS[key] = lock
        return lock


def _os_lock(path: Path, exclusive: bool):
    """跨进程 advisory 文件锁；返回 release 回调（无锁平台返回 no-op）。

    调用方须先持有对应 _state_lock(path)，保证同进程内同一把 OS 锁不被重复获取。
    """
    import fcntl
    fd = os.open(str(path), os.O_CREAT | os.O_RDWR, 0o666)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
    except BaseException:
        os.close(fd)
        raise

    def release():
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)
    return release


def _init_os_lock() -> None:
    global _os_lock
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        _OVERLAPPED = type(
            "_OVERLAPPED",
            (ctypes.Structure,),
            {"_fields_": [
                ("Internal", ctypes.c_size_t),
                ("InternalHigh", ctypes.c_size_t),
                ("Offset", wintypes.DWORD),
                ("OffsetHigh", wintypes.DWORD),
                ("hEvent", wintypes.HANDLE),
            ]},
        )
        _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        _k32.CreateFileW.argtypes = [
            wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
            wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
        ]
        _k32.CreateFileW.restype = ctypes.c_void_p
        _k32.LockFileEx.argtypes = [
            wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD,
            wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(_OVERLAPPED),
        ]
        _k32.LockFileEx.restype = wintypes.BOOL
        _k32.UnlockFileEx.argtypes = [
            wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD,
            wintypes.DWORD, ctypes.POINTER(_OVERLAPPED),
        ]
        _k32.UnlockFileEx.restype = wintypes.BOOL
        _k32.CloseHandle.argtypes = [wintypes.HANDLE]

        def _os_lock(path: Path, exclusive: bool):
            key = _state_path_key(path)
            handle = _k32.CreateFileW(
                str(path), 0xC0000000, 1, None, 4, 0x80, None)
            if not handle or handle == -1:
                err = ctypes.get_last_error()
                raise OSError(err, "cannot open state lock file")
            ov = _OVERLAPPED()
            # LOCKFILE_FAIL_IMMEDIATELY=1, LOCKFILE_EXCLUSIVE_LOCK=2
            flags = 3 if exclusive else 1
            if not _k32.LockFileEx(handle, flags, 0, 1, 0, ctypes.byref(ov)):
                err = ctypes.get_last_error()
                _k32.CloseHandle(handle)
                return lambda: None
            shared = _STATE_FDS.get(key)
            if shared is not None and shared[0] != handle:
                _STATE_FDS.pop(key)
                _k32.UnlockFileEx(shared[0], 0, 1, 0, ctypes.byref(shared[1]))
                _k32.CloseHandle(shared[0])
            _STATE_FDS[key] = (handle, ov)

            def release():
                cur = _STATE_FDS.get(key)
                if cur is not None and cur[0] == handle:
                    _STATE_FDS.pop(key)
                    _k32.UnlockFileEx(handle, 0, 1, 0, ctypes.byref(ov))
                    _k32.CloseHandle(handle)
            return release

    else:
        import fcntl

        def _os_lock(path: Path, exclusive: bool):
            fd = os.open(str(path), os.O_CREAT | os.O_RDWR, 0o666)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
            except BaseException:
                os.close(fd)
                raise

            def release():
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                finally:
                    os.close(fd)
            return release


_init_os_lock()


def _read_locked(path: Path) -> set[str]:
    if not path.exists():
        return set()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return set(data) if isinstance(data, list) else set()
    except (json.JSONDecodeError, OSError, ValueError):
        return set()


def _write_locked(path: Path, values: set[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(
        f"{path.name}.{os.getpid()}.{threading.get_ident()}.{time.time_ns()}.tmp")
    try:
        tmp.write_text(json.dumps(sorted(values), ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


class _SetStateStore:
    """集合型断点状态的统一事务协调点。

    进程内按文件路径共享 RLock + 权威集合；跨进程用 OS 文件锁串行化
    「读盘合并 → 原子替换」，保证：
    * flush 失败不丢待写标记（下一轮 flush 重试）；
    * 同路径的多个实例共享权威集合，不互相覆盖；
    * 多线程/多进程并发写盘不丢标记。
    """

    def __init__(self, path: Path):
        self.path = path
        self.lock = _state_lock(path)
        self.lock_path = path.with_name(path.name + ".lock")
        self.data: set[str] = set()
        self._dirty = 0
        self._loaded = False
        with self.lock:
            release = _os_lock(self.lock_path, False)
            try:
                self.data = _read_locked(path)
            finally:
                release()
        self._loaded = True

    def mark(self, key: str, flush_every: int) -> None:
        with self.lock:
            self.data.add(key)
            self._dirty += 1
            due = self._dirty >= flush_every
        if due:
            self.flush()

    def flush(self) -> None:
        with self.lock:
            if not self._dirty:
                return
            release = _os_lock(self.lock_path, True)
            try:
                latest = _read_locked(self.path)
                latest.update(self.data)
                if self._dirty or latest != self.data:
                    _write_locked(self.path, latest)
                self.data = latest
                self._dirty = 0
            finally:
                release()

    def contains(self, key: str) -> bool:
        with self.lock:
            return key in self.data


class Checkpoint:
    """批量任务的断点续爬：临时文件写入 + os.replace 原子替换，中断可恢复。

    写入策略（提速）：内存集合是权威，`mark` 只标脏；每 20 条或显式 `flush()`
    落盘一次。崩溃最多丢 20 条进度，重跑会命中落盘去重索引，不会重复入库。
    flush 失败或同路径多实例并发时由 _SetStateStore 协调，标记不会丢、不会被覆盖。
    """

    _FLUSH_EVERY = 20

    def __init__(self, path: Path):
        self._store = _SetStateStore(path)

    @property
    def path(self) -> Path:
        return self._store.path

    @property
    def done(self) -> set[str]:
        return self._store.data

    def mark(self, key: str) -> None:
        self._store.mark(key, self._FLUSH_EVERY)

    def flush(self) -> None:
        self._store.flush()

    def is_done(self, key: str) -> bool:
        return self._store.contains(key)


class FingerprintStore:
    """全局 URL 指纹去重（MD5），落盘持久；写入同样按批落盘（见 Checkpoint）。"""

    _FLUSH_EVERY = 50

    def __init__(self, path: Path):
        self._store = _SetStateStore(path)

    @property
    def path(self) -> Path:
        return self._store.path

    @property
    def seen(self) -> set[str]:
        return self._store.data

    @staticmethod
    def key(url: str) -> str:
        return hashlib.md5(urlsplit(url)._replace(fragment="").geturl().encode()).hexdigest()

    def seen_url(self, url: str) -> bool:
        return self.seen_url_key(self.key(url))

    def seen_url_key(self, key: str) -> bool:
        return self._store.contains(key)

    def add(self, url: str) -> None:
        self.add_key(self.key(url))

    def add_key(self, key: str) -> None:
        self._store.mark(key, self._FLUSH_EVERY)

    def flush(self) -> None:
        self._store.flush()


def save_raw(root: Path, url: str, html: str) -> Path:
    """原始响应先落盘（--keep-raw），解析失败可重放。"""
    day = time.strftime("%Y-%m-%d")
    d = root / "原始响应" / day
    d.mkdir(parents=True, exist_ok=True)
    name = f"{time.strftime('%H%M%S')}-{FingerprintStore.key(url)[:12]}.html"
    p = d / name
    p.write_text(html, encoding="utf-8", errors="replace")
    return p
