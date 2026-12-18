"""实例状态持久化（JSON，原子写入 + 跨进程锁）。"""
from __future__ import annotations

import json
import os
import tempfile
import threading
import time
from pathlib import Path

from .config import Config
from .errors import RuntimeFailure
from .locks import FileLock

_LOCK = threading.RLock()


def _lock_path(cfg: Config) -> Path:
    return cfg.avd_home / "state.lock"


def _read(cfg: Config) -> dict:
    if cfg.state_file.is_file():
        try:
            return json.loads(cfg.state_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
    return {"instances": {}}


def _write(cfg: Config, state: dict) -> None:
    fd, tmp_path = tempfile.mkstemp(dir=str(cfg.avd_home), suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(state, handle, ensure_ascii=False, indent=2)
        # 其他进程正在读 state.json 时 Windows 会拒绝替换，短暂重试
        last_error: OSError | None = None
        for attempt in range(8):
            try:
                os.replace(tmp_path, cfg.state_file)
                return
            except PermissionError as exc:
                last_error = exc
                time.sleep(0.05 * (attempt + 1))
        raise last_error  # type: ignore[misc]
    finally:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)


def load(cfg: Config) -> dict:
    with _LOCK:
        return _read(cfg)


def save(cfg: Config, state: dict) -> None:
    with _LOCK:
        try:
            with FileLock(_lock_path(cfg)):
                _write(cfg, state)
        except TimeoutError as exc:
            raise RuntimeFailure(f"状态文件被占用: {exc}") from exc


def get(cfg: Config, name: str) -> dict | None:
    return load(cfg)["instances"].get(name)


def put(cfg: Config, name: str, record: dict) -> dict:
    with _LOCK:
        try:
            with FileLock(_lock_path(cfg)):
                state = _read(cfg)
                state["instances"][name] = record
                _write(cfg, state)
        except TimeoutError as exc:
            raise RuntimeFailure(f"状态文件被占用: {exc}") from exc
    return record


def remove(cfg: Config, name: str) -> None:
    with _LOCK:
        try:
            with FileLock(_lock_path(cfg)):
                state = _read(cfg)
                state["instances"].pop(name, None)
                _write(cfg, state)
        except TimeoutError as exc:
            raise RuntimeFailure(f"状态文件被占用: {exc}") from exc