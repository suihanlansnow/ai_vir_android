"""ADB 封装：面向 AI 自动化与测试的常用操作。"""
from __future__ import annotations

import subprocess
import threading
import time
import uuid
from pathlib import Path

from .config import Config

CREATE_NO_WINDOW = 0x08000000


def serial(record: dict) -> str:
    return f"emulator-{record['console_port']}"


def run(
    cfg: Config,
    args: list[str],
    serial_id: str | None = None,
    timeout: int = 60,
    text: bool = True,
) -> subprocess.CompletedProcess:
    cmd = [str(cfg.adb)]
    if serial_id:
        cmd += ["-s", serial_id]
    cmd += args
    return subprocess.run(
        cmd,
        capture_output=True,
        text=text,
        timeout=timeout,
        creationflags=CREATE_NO_WINDOW,
    )


def shell(cfg: Config, record: dict, command: list[str], timeout: int = 60) -> subprocess.CompletedProcess:
    return run(cfg, ["shell", *command], serial(record), timeout=timeout)


def shell_batch(cfg: Config, record: dict, commands: list[str], timeout: int = 120) -> subprocess.CompletedProcess:
    """把多条命令合成一次 adb 调用，省掉每条命令约 60-90ms 的进程开销。"""
    script = "; ".join(cmd.strip() for cmd in commands if cmd.strip())
    return run(cfg, ["shell", script], serial(record), timeout=timeout)


def wait_boot(cfg: Config, record: dict, timeout: int = 600, interval: float = 3.0) -> bool:
    serial_id = serial(record)
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            proc = run(cfg, ["shell", "getprop", "sys.boot_completed"], serial_id, timeout=15)
            if proc.returncode == 0 and "1" in proc.stdout:
                try:
                    run(cfg, ["shell", "input", "keyevent", "82"], serial_id, timeout=10)
                except (OSError, subprocess.TimeoutExpired):
                    pass
                return True
        except (OSError, subprocess.TimeoutExpired):
            pass
        time.sleep(interval)
    return False


def screenshot(cfg: Config, record: dict, output: Path) -> Path:
    """设备侧 PNG 编码：实测比 raw 传输 + 本地编码更快（adb 带宽是瓶颈）。"""
    output.parent.mkdir(parents=True, exist_ok=True)
    proc = run(cfg, ["exec-out", "screencap", "-p"], serial(record), timeout=60, text=False)
    if proc.returncode != 0 or not proc.stdout:
        detail = (proc.stderr or b"").decode("utf-8", errors="ignore").strip()
        raise RuntimeError(f"截图失败: {detail or '无输出'}")
    output.write_bytes(proc.stdout)
    return output


class ShellSession:
    """常驻 adb shell 会话：单条命令约 5-15ms，免去每次 spawn adb 的固定开销。"""

    def __init__(self, cfg: Config, serial_id: str):
        self._proc = subprocess.Popen(
            [str(cfg.adb), "-s", serial_id, "shell"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="ignore",
            creationflags=0x08000000,
        )
        self._closed = False

    def run(self, command: str, timeout: float = 10.0) -> str:
        if self._closed:
            raise RuntimeError("adb 会话已关闭")
        marker = f"__AVM_{uuid.uuid4().hex[:8]}__"
        timer = threading.Timer(timeout, self._kill)
        timer.start()
        try:
            self._proc.stdin.write(f"{command}; echo {marker}\n")
            self._proc.stdin.flush()
            lines: list[str] = []
            while True:
                line = self._proc.stdout.readline()
                if line == "":
                    raise RuntimeError("adb 会话已断开")
                if marker in line:
                    return "".join(lines)
                lines.append(line)
        finally:
            timer.cancel()

    def _kill(self) -> None:
        self._closed = True
        try:
            self._proc.kill()
        except OSError:
            pass

    def close(self) -> None:
        self._closed = True
        try:
            if self._proc.stdin:
                self._proc.stdin.close()
        except (OSError, ValueError):
            pass
        try:
            self._proc.terminate()
        except OSError:
            pass

    def __enter__(self) -> "ShellSession":
        return self

    def __exit__(self, *exc) -> None:
        self.close()


def tap(cfg: Config, record: dict, x: int, y: int) -> None:
    shell(cfg, record, ["input", "tap", str(x), str(y)])


def swipe(cfg: Config, record: dict, x1: int, y1: int, x2: int, y2: int, duration_ms: int = 300) -> None:
    shell(cfg, record, ["input", "swipe", str(x1), str(y1), str(x2), str(y2), str(duration_ms)])


def input_text(cfg: Config, record: dict, text: str) -> None:
    escaped = text.replace(" ", "%s").replace("'", "\\'")
    shell(cfg, record, ["input", "text", escaped])


def keyevent(cfg: Config, record: dict, key: str) -> None:
    shell(cfg, record, ["input", "keyevent", str(key)])


def install(cfg: Config, record: dict, apk: Path, replace: bool = True) -> str:
    args = ["install"]
    if replace:
        args.append("-r")
    args.append(str(apk))
    proc = run(cfg, args, serial(record), timeout=600)
    return (proc.stdout or "") + (proc.stderr or "")