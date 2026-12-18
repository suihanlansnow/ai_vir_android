"""结构化事件日志：记录启停、崩溃、强杀等生命周期事件。"""
from __future__ import annotations

import json
import threading
from datetime import datetime

from .config import Config

_LOCK = threading.Lock()
MAX_BYTES = 5 * 1024 * 1024


def path(cfg: Config):
    return cfg.log_dir / "events.jsonl"


def log(cfg: Config, name: str, event: str, **fields) -> None:
    line = json.dumps(
        {"ts": datetime.now().isoformat(timespec="seconds"), "name": name, "event": event, **fields},
        ensure_ascii=False,
    )
    target = path(cfg)
    with _LOCK:
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.is_file() and target.stat().st_size > MAX_BYTES:
                target.replace(target.with_suffix(".jsonl.1"))
            with target.open("a", encoding="utf-8") as handle:
                handle.write(line + "\n")
        except OSError:
            pass


def tail(cfg: Config, count: int = 20) -> list[dict]:
    target = path(cfg)
    if not target.is_file():
        return []
    lines = target.read_text(encoding="utf-8", errors="ignore").splitlines()[-count:]
    result = []
    for line in lines:
        try:
            result.append(json.loads(line))
        except ValueError:
            continue
    return result