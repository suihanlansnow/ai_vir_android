"""跨进程文件锁：Windows 字节区间锁，阻塞式重试。

同一进程内由 store 的 RLock 保护，跨进程由本锁串行化，
避免两个终端同时启停实例时读改写互相覆盖。
"""
from __future__ import annotations

import msvcrt
import time
from pathlib import Path


class FileLock:
    def __init__(self, path: Path, timeout: float = 30.0):
        self.path = Path(path)
        self.timeout = timeout
        self._handle = None

    def __enter__(self) -> "FileLock":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._handle = open(self.path, "a+b")
        deadline = time.time() + self.timeout
        while True:
            try:
                self._handle.seek(0)
                msvcrt.locking(self._handle.fileno(), msvcrt.LK_NBLCK, 1)
                return self
            except OSError:
                if time.time() > deadline:
                    self._handle.close()
                    self._handle = None
                    raise TimeoutError(f"获取文件锁超时: {self.path}") from None
                time.sleep(0.02)

    def __exit__(self, *exc) -> None:
        if self._handle is None:
            return
        try:
            self._handle.seek(0)
            msvcrt.locking(self._handle.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
        finally:
            self._handle.close()
            self._handle = None