"""常驻守护进程：串行化状态变更命令，并提供周期健康巡检。

协议：127.0.0.1 上的单行 JSON。
  {"op": "ping"} / {"op": "shutdown"} / {"op": "call", "argv": [...]}
启动时生成随机 token 写入 daemon.json，客户端每次请求都要带上，防止本机其他进程误操作。
守护进程内部执行 CLI 时置 INTERNAL=True，避免命令再次路由回自身。
"""
from __future__ import annotations

import argparse
import contextlib
import hmac
import io
import json
import os
import secrets
import socket
import subprocess
import sys
import threading
import time
from bisect import insort
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

from . import adb, events, instance, runtime, store
from .config import PROJECT_ROOT, Config, load_config
from .locks import FileLock
from .runtime import READ_OPS, ROUTES

_SERVER = {"heartbeat": 0, "auto_heal": False, "calls": 0, "started_at": "", "token": ""}

CREATE_NO_WINDOW = 0x08000000
CREATE_BREAKAWAY_FROM_JOB = 0x01000000

# 写通道优先级：数值越小越先执行；只影响排队顺序，不抢占已开始执行的任务
PRIORITY_HIGH = 0
PRIORITY_NORMAL = 10
PRIORITY_LOW = 20
WRITE_PRIORITY = {
    "stop": PRIORITY_HIGH,
    "delete": PRIORITY_HIGH,
    "restart": PRIORITY_HIGH,
    "snapshot": PRIORITY_HIGH,
    "clone": PRIORITY_HIGH,
}
DEFAULT_WRITE_TIMEOUT = 600.0


class WriteLane:
    """按优先级排序的写通道，避免批量/后台长任务堵住单实例即时操作。"""

    def __init__(self) -> None:
        self._cv = threading.Condition()
        self._queue: list[tuple[int, int]] = []
        self._seq = 0
        self._busy = False
        self._owner: int | None = None
        self._depth = 0
        self._current = ""

    def acquire(self, priority: int = PRIORITY_NORMAL, timeout: float | None = None,
                label: str = "") -> None:
        me = threading.get_ident()
        with self._cv:
            if self._owner == me:  # 同线程重入
                self._depth += 1
                return
            self._seq += 1
            entry = (priority, self._seq)
            insort(self._queue, entry)
            deadline = None if timeout is None else time.monotonic() + timeout
            try:
                while self._busy or self._queue[0] != entry:
                    remaining = None if deadline is None else deadline - time.monotonic()
                    if remaining is not None and remaining <= 0:
                        raise TimeoutError(
                            f"等待超过 {timeout:g}s，队列中仍有 {len(self._queue)} 个请求"
                        )
                    self._cv.wait(remaining)
                self._busy = True
                self._owner = me
                self._depth = 1
                self._current = label
            finally:
                if entry in self._queue:
                    self._queue.remove(entry)
                self._cv.notify_all()

    def release(self) -> None:
        me = threading.get_ident()
        with self._cv:
            if self._owner != me:
                return
            self._depth -= 1
            if self._depth > 0:
                return
            self._owner = None
            self._busy = False
            self._current = ""
            self._cv.notify_all()

    @contextlib.contextmanager
    def hold(self, priority: int = PRIORITY_NORMAL, timeout: float | None = None,
             label: str = ""):
        self.acquire(priority, timeout, label)
        try:
            yield
        finally:
            self.release()

    def snapshot(self) -> dict:
        with self._cv:
            return {"busy": self._busy, "current": self._current, "queue": len(self._queue)}


_LANE = WriteLane()


def info_path(cfg: Config) -> Path:
    return cfg.avd_home / "daemon.json"


def _read_info(cfg: Config) -> dict | None:
    path = info_path(cfg)
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def is_running(cfg: Config) -> dict | None:
    info = _read_info(cfg)
    if not info:
        return None
    reply = request(cfg, {"op": "ping"}, timeout=1.5, info=info)
    if reply and reply.get("ok"):
        merged = dict(info)
        for key in ("heartbeat", "auto_heal", "calls", "started_at", "write"):
            if reply.get(key) is not None:
                merged[key] = reply[key]
        return merged
    # 进程已退出但记录残留：清理，避免后续命令误判
    try:
        info_path(cfg).unlink(missing_ok=True)
    except OSError:
        pass
    return None


def request(cfg: Config, payload: dict, timeout: float = 30.0, info: dict | None = None) -> dict | None:
    info = info or _read_info(cfg)
    if not info:
        return None
    body = dict(payload)
    if info.get("token"):
        body["token"] = info["token"]
    try:
        with socket.create_connection(("127.0.0.1", int(info["port"])), timeout=timeout) as sock:
            sock.sendall((json.dumps(body, ensure_ascii=False) + "\n").encode("utf-8"))
            reader = sock.makefile("r", encoding="utf-8", newline="\n")
            line = reader.readline()
    except OSError:
        return None
    if not line.strip():
        return None
    try:
        return json.loads(line)
    except ValueError:
        return None


def _run_cli(argv: list[str]) -> tuple[int, str]:
    from . import cli

    buffer = io.StringIO()
    previous = runtime.INTERNAL
    runtime.INTERNAL = True
    try:
        with contextlib.redirect_stdout(buffer), contextlib.redirect_stderr(buffer):
            code = cli.main(argv)
        return int(code or 0), buffer.getvalue()
    finally:
        runtime.INTERNAL = previous


def _run_write(cfg: Config, argv: list[str], timeout: float | None = None) -> tuple[int, str]:
    """写通道执行：按命令优先级排队，排队超时返回明确错误而不是无限等待。"""
    priority = WRITE_PRIORITY.get(argv[0] if argv else "", PRIORITY_NORMAL)
    limit = DEFAULT_WRITE_TIMEOUT if timeout is None else float(timeout)
    queued_at = time.time()
    try:
        with _LANE.hold(priority, limit, " ".join(argv[:2])):
            waited = time.time() - queued_at
            if waited >= 1.0:
                events.log(cfg, "daemon", "queue_wait", argv=argv, s=round(waited, 1))
            return _run_cli(argv)
    except TimeoutError as exc:
        events.log(cfg, "daemon", "queue_timeout", argv=argv)
        return 4, f"错误: 写通道排队超时，{exc}\n"


def _authorized(payload: dict) -> bool:
    """校验请求携带的 token，缺失或错误一律拒绝。"""
    expected = _SERVER.get("token") or ""
    if not expected:
        return True
    return hmac.compare_digest(str(payload.get("token") or ""), expected)


def _handle(cfg: Config, conn: socket.socket) -> None:
    with conn:
        try:
            reader = conn.makefile("r", encoding="utf-8", newline="\n")
            payload = json.loads(reader.readline() or "{}")
        except (OSError, ValueError):
            return
        if not _authorized(payload):
            events.log(cfg, "daemon", "auth_reject", op=payload.get("op"))
            try:
                conn.sendall((json.dumps(
                    {"ok": False, "code": 403, "error": "认证失败：缺少或错误的守护进程 token"},
                    ensure_ascii=False) + "\n").encode("utf-8"))
            except OSError:
                pass
            return
        op = payload.get("op")
        try:
            if op == "ping":
                result = {"ok": True, "pid": os.getpid(), **_SERVER, "write": _LANE.snapshot()}
            elif op == "shutdown":
                conn.sendall((json.dumps({"ok": True}) + "\n").encode("utf-8"))
                os._exit(0)
            elif op == "call":
                argv = [str(arg) for arg in payload.get("argv") or []]
                started = time.time()
                if argv and argv[0] in READ_OPS:
                    # 读通道：状态写入本身有跨进程文件锁，无需与写通道互斥
                    code, out = _run_cli(argv)
                else:
                    code, out = _run_write(cfg, argv, payload.get("timeout"))
                _SERVER["calls"] += 1
                events.log(cfg, "daemon", "call", argv=argv,
                           ms=round((time.time() - started) * 1000), code=code)
                result = {"ok": code == 0, "code": code, "out": out}
            else:
                result = {"ok": False, "code": 2, "error": f"未知操作: {op}"}
        except Exception as exc:  # 守护进程不因单次命令失败退出
            result = {"ok": False, "code": 1, "error": str(exc)}
        try:
            conn.sendall((json.dumps(result, ensure_ascii=False) + "\n").encode("utf-8"))
        except OSError:
            pass


# 巡检复用常驻 adb shell 会话：每实例每轮不再 spawn 一次 adb（13 开约省 0.9s/轮）
_SESSIONS: dict[str, adb.ShellSession] = {}
_SESSION_LOCK = threading.Lock()


def _session_for(cfg: Config, name: str, record: dict) -> adb.ShellSession | None:
    with _SESSION_LOCK:
        session = _SESSIONS.get(name)
        if session is not None:
            return session
        try:
            session = adb.ShellSession(cfg, adb.serial(record))
        except OSError:
            return None
        _SESSIONS[name] = session
        return session


def _drop_session(name: str) -> None:
    with _SESSION_LOCK:
        session = _SESSIONS.pop(name, None)
    if session is not None:
        session.close()


def _heartbeat_loop(cfg: Config, interval: int, auto_heal: bool = False) -> None:
    healing: set[str] = set()
    next_due: dict[str, float] = {}
    slow_interval = max(interval, 30)
    # 细粒度调度：已就绪实例退避到 slow_interval，未就绪的仍按 interval 巡检
    tick = max(1.0, min(interval / 2 if interval else 1.0, 5.0))
    while True:
        time.sleep(tick)
        try:
            state = instance.reconcile(cfg)
            records = state["instances"]
            names = [name for name, record in records.items()
                     if record.get("status") in ("running", "unhealthy")]
            for name in list(_SESSIONS):
                if name not in names:
                    _drop_session(name)
            for name in list(next_due):
                if name not in names:
                    next_due.pop(name, None)
            now = time.monotonic()
            due = [name for name in names if next_due.get(name, 0.0) <= now]
            if not due:
                continue

            def probe_one(name: str) -> dict:
                record = records[name]
                session = _session_for(cfg, name, record)
                result = instance.probe(cfg, name, session, record)
                if session is not None and result["state"] == "unreachable":
                    # 会话可能已断开：关掉并让下一轮重建
                    _drop_session(name)
                return result

            with ThreadPoolExecutor(max_workers=min(8, len(due))) as pool:
                results = list(pool.map(probe_one, due))
            changed = instance.apply_health(cfg, results)
            for item in results:
                record = records.get(item["name"]) or {}
                ready = item["state"] == "ok" and record.get("booted_at")
                next_due[item["name"]] = time.monotonic() + (slow_interval if ready else interval)
            if not auto_heal:
                continue
            for name in changed:
                record = store.get(cfg, name)
                if not record or record.get("status") != "unhealthy" or name in healing:
                    continue
                healing.add(name)
                _drop_session(name)
                threading.Thread(target=_heal, args=(cfg, name, record.get("pid"), healing),
                                 daemon=True).start()
        except Exception:
            continue


def _heal(cfg: Config, name: str, pid, healing: set[str]) -> None:
    """巡检发现不可恢复的实例时重启：先强杀再重新拉起。"""
    try:
        # 期间可能已被人工重启，pid 变了就放弃这次自愈
        current = store.get(cfg, name)
        if not current or current.get("status") != "unhealthy" or current.get("pid") != pid:
            return
        events.log(cfg, "daemon", "heal", instance=name)
        # 自愈属于后台任务，排到最低优先级，让单实例即时操作先通过
        with _LANE.hold(PRIORITY_LOW, DEFAULT_WRITE_TIMEOUT, f"heal {name}"):
            _run_cli(["stop", name, "--force"])
            code, _ = _run_cli(["start", name])
        events.log(cfg, "daemon", "heal_done", instance=name, code=code)
    except TimeoutError:
        events.log(cfg, "daemon", "heal_timeout", instance=name)
    finally:
        healing.discard(name)


def _adopt(cfg: Config) -> list[str]:
    """接管启动前已在运行的实例：只做对账与登记，不重启进程。"""
    try:
        state = instance.reconcile(cfg)
    except Exception:
        return []
    names = [name for name, record in state["instances"].items()
             if record.get("status") == "running"]
    if names:
        events.log(cfg, "daemon", "adopt", instances=names)
    return names


def serve(cfg: Config, heartbeat: int = 0, auto_heal: bool = False) -> int:
    try:
        singleton = FileLock(cfg.avd_home / "daemon.lock", timeout=1.0)
        singleton.__enter__()
    except TimeoutError:
        print("已有守护进程在运行，拒绝重复启动")
        return 3

    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("127.0.0.1", 0))
    server.listen(16)
    port = server.getsockname()[1]
    _SERVER.update({
        "heartbeat": heartbeat,
        "auto_heal": auto_heal,
        "calls": 0,
        "started_at": datetime.now().isoformat(timespec="seconds"),
        # 本地认证：随机 token 只写入 daemon.json，客户端请求必须携带
        "token": secrets.token_hex(16),
    })
    info_path(cfg).write_text(json.dumps({
        "pid": os.getpid(),
        "port": port,
        **_SERVER,
    }, ensure_ascii=False), encoding="utf-8")

    _adopt(cfg)

    if heartbeat > 0:
        threading.Thread(target=_heartbeat_loop, args=(cfg, heartbeat, auto_heal),
                         daemon=True).start()

    try:
        while True:
            conn, _ = server.accept()
            threading.Thread(target=_handle, args=(cfg, conn), daemon=True).start()
    finally:
        server.close()
        for name in list(_SESSIONS):
            _drop_session(name)
        try:
            info_path(cfg).unlink(missing_ok=True)
        except OSError:
            pass
        singleton.__exit__(None, None, None)
    return 0


def spawn(cfg: Config, heartbeat: int = 10, auto_heal: bool = False) -> None:
    command = [sys.executable, "-m", "avm.daemon", "--heartbeat", str(heartbeat)]
    if auto_heal:
        command.append("--auto-heal")
    flags = CREATE_NO_WINDOW | CREATE_BREAKAWAY_FROM_JOB
    try:
        subprocess.Popen(command, cwd=str(PROJECT_ROOT), creationflags=flags,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL)
    except OSError:
        subprocess.Popen(command, cwd=str(PROJECT_ROOT), creationflags=CREATE_NO_WINDOW,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="AVM 常驻守护进程")
    parser.add_argument("--heartbeat", type=int, default=10, help="巡检间隔秒数，0 关闭")
    parser.add_argument("--auto-heal", action="store_true", help="巡检发现故障自动重启")
    args = parser.parse_args(argv)
    cfg = load_config()
    return serve(cfg, args.heartbeat, args.auto_heal)


if __name__ == "__main__":
    raise SystemExit(main())