"""Web 控制台：浏览器里管理多开设备，并用一句中文指令批量操作。

指令解析走规则匹配而不是模型，好处是本地、可预测、不会把“安装”理解成“卸载”。
覆盖的高频动作：打开网址、安装 APK、启动/停止/重启、截图、点击、返回桌面。
"""
from __future__ import annotations

import json
import re
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlparse

from . import adb, instance, store
from .config import Config, load_config

MAX_WORKERS = 8
SCREEN_INTERVAL = 5
_UI_FILE = Path(__file__).parent / "webui.html"

_RANGE = re.compile(r"(\d+)\s*(?:[-~到至])\s*(\d+)")
_URL = re.compile(r"https?://[^\s，,；;]+")
_TAP = re.compile(r"(?:点击|tap)\s*(\d+)\s*[,，\s]\s*(\d+)", re.I)
_NUM_LIST = re.compile(r"((?:\d+\s*[,，、]\s*)+\d+)\s*号")


def _find_apk(raw: str) -> str | None:
    """优先认盘符开头的绝对路径，其次按空白切词找 .apk 结尾的片段。"""
    match = re.search(r"[A-Za-z]:\\[^\s，,；;]+\.apk", raw, re.I)
    if match:
        return match.group(0)
    for token in re.split(r"[\s，,；;]+", raw):
        cleaned = token.strip("“”\"'")
        if cleaned.lower().endswith(".apk"):
            return cleaned
    return None


def list_devices(cfg: Config) -> list[dict]:
    """按实例名排序后从 1 开始编号，指令里的“N 号”就是这个序号。"""
    state = instance.reconcile(cfg)
    devices: list[dict] = []
    for index, (name, record) in enumerate(sorted(state["instances"].items()), start=1):
        hardware = record.get("hardware", {})
        devices.append(
            {
                "index": index,
                "name": name,
                "status": record.get("status", "unknown"),
                "serial": record.get("adb_serial") or "",
                "ram_mb": hardware.get("ram_mb"),
                "cores": hardware.get("cores"),
                "resolution": f"{hardware.get('width', '?')}x{hardware.get('height', '?')}",
                "headless": bool(record.get("headless")),
                "booted_at": record.get("booted_at"),
            }
        )
    return devices


def _pick_targets(text: str, devices: list[dict], want_stopped: bool) -> list[dict]:
    if re.search(r"全部|所有|每台|all\b", text, re.I):
        return devices
    named = [item for item in devices if item["name"] in text]
    if named:
        return named
    match = _RANGE.search(text)
    if match:
        low, high = sorted((int(match.group(1)), int(match.group(2))))
        return [item for item in devices if low <= item["index"] <= high]
    match = _NUM_LIST.search(text)
    if match:
        wanted = {int(value) for value in re.findall(r"\d+", match.group(1))}
        return [item for item in devices if item["index"] in wanted]
    match = re.search(r"(\d+)\s*号", text)
    if match:
        number = int(match.group(1))
        return [item for item in devices if item["index"] == number]
    # 没写范围时按动作给默认值：启动类默认挑没跑的，其余挑在跑的
    if want_stopped:
        return [item for item in devices if item["status"] != "running"]
    return [item for item in devices if item["status"] == "running"]


def parse_command(text: str, devices: list[dict]) -> dict:
    """把一句中文拆成 {action, params, targets, explain}，认不出来就返回 error。"""
    raw = (text or "").strip()
    if not raw:
        return {"error": "指令为空"}

    action = ""
    params: dict = {}
    if match := _URL.search(raw):
        action = "open"
        params = {"url": match.group(0).rstrip("。，,.；;")}
    elif apk := _find_apk(raw):
        action = "install"
        params = {"apk": apk}
    elif _TAP.search(raw):
        match = _TAP.search(raw)
        action = "tap"
        params = {"x": int(match.group(1)), "y": int(match.group(2))}
    elif re.search(r"截图|截屏|screenshot", raw, re.I):
        action = "screenshot"
    elif re.search(r"重启|restart", raw, re.I):
        action = "restart"
    elif re.search(r"启动|开机|start", raw, re.I):
        action = "start"
    elif re.search(r"停止|关闭|关机|stop|shutdown", raw, re.I):
        action = "stop"
    elif re.search(r"返回|back", raw, re.I):
        action = "back"
    elif re.search(r"桌面|主页|home", raw, re.I):
        action = "home"
    else:
        return {"error": "没看懂这条指令。支持：打开网址、安装 APK、启动、停止、重启、截图、点击、返回、桌面"}

    targets = _pick_targets(raw, devices, want_stopped=action == "start")
    if not targets:
        hint = "没有未运行的设备" if action == "start" else "没有运行中的设备"
        return {"error": f"{hint}，先确认设备状态"}

    return {
        "action": action,
        "params": params,
        "targets": [item["name"] for item in targets],
        "explain": f"{action} → {len(targets)} 台（{', '.join(item['name'] for item in targets)}）",
    }


def _run_one(cfg: Config, name: str, action: str, params: dict) -> dict:
    record = store.get(cfg, name)
    if record is None:
        return {"device": name, "ok": False, "detail": "实例不存在"}

    if action == "start":
        try:
            instance.start(cfg, name)
            return {"device": name, "ok": True, "detail": "已启动"}
        except (RuntimeError, SystemExit, OSError) as exc:
            return {"device": name, "ok": False, "detail": str(exc)}
    if action == "stop":
        try:
            instance.stop(cfg, name)
            return {"device": name, "ok": True, "detail": "已停止"}
        except (RuntimeError, SystemExit, OSError) as exc:
            return {"device": name, "ok": False, "detail": str(exc)}
    if action == "restart":
        try:
            instance.stop(cfg, name)
            instance.start(cfg, name)
            return {"device": name, "ok": True, "detail": "已重启"}
        except (RuntimeError, SystemExit, OSError) as exc:
            return {"device": name, "ok": False, "detail": str(exc)}

    if record.get("status") != "running":
        return {"device": name, "ok": False, "detail": f"未运行（{record.get('status')}）"}
    serial_id = adb.serial(record)
    try:
        if action == "open":
            proc = adb.run(
                cfg,
                ["shell", "am", "start", "-a", "android.intent.action.VIEW", "-d", params["url"]],
                serial_id,
                timeout=30,
            )
            text = (proc.stdout or "") + (proc.stderr or "")
            ok = "Error" not in text and "Exception" not in text
            return {"device": name, "ok": ok, "detail": text.strip()[:300] or "已打开"}
        if action == "install":
            apk_path = Path(params["apk"])
            if not apk_path.is_file():
                return {"device": name, "ok": False, "detail": f"APK 不存在: {apk_path}"}
            output = adb.install(cfg, record, apk_path)
            ok = "Success" in output
            return {"device": name, "ok": ok, "detail": output.strip()[-300:]}
        if action == "screenshot":
            shots = cfg.root / "shots"
            target = shots / f"{name}-web-{datetime.now():%H%M%S}.png"
            adb.screenshot(cfg, record, target)
            return {"device": name, "ok": True, "detail": str(target)}
        if action == "tap":
            adb.tap(cfg, record, int(params["x"]), int(params["y"]))
            return {"device": name, "ok": True, "detail": f"点击 ({params['x']},{params['y']})"}
        if action == "back":
            adb.keyevent(cfg, record, "4")
            return {"device": name, "ok": True, "detail": "已返回"}
        if action == "home":
            adb.keyevent(cfg, record, "3")
            return {"device": name, "ok": True, "detail": "已回桌面"}
    except (OSError, RuntimeError, ValueError) as exc:
        return {"device": name, "ok": False, "detail": str(exc)}
    return {"device": name, "ok": False, "detail": f"未知动作: {action}"}


def run_batch(cfg: Config, targets: list[str], action: str, params: dict) -> list[dict]:
    workers = min(MAX_WORKERS, max(1, len(targets)))
    results: list[dict] = []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(_run_one, cfg, name, action, params) for name in targets]
        for future in as_completed(futures):
            results.append(future.result())
    return sorted(results, key=lambda item: item["device"])


def _grab(cfg: Config, record: dict) -> bytes | None:
    """直接取 PNG 字节流，不落盘。设备忙时 adb 可能超时，按无帧处理。"""
    try:
        proc = adb.run(cfg, ["exec-out", "screencap", "-p"], adb.serial(record), timeout=15, text=False)
    except (OSError, RuntimeError, subprocess.TimeoutExpired):
        return None
    if proc.returncode == 0 and proc.stdout:
        return proc.stdout
    return None


class ScreenCache:
    """后台轮询抓屏，页面只读缓存帧。

    单次截图约 2 秒，如果让前端同步拉，N 台设备会把页面拖到几分钟才刷完，
    所以抓屏放在后台线程里并发做，HTTP 接口只返回最近一帧。
    """

    def __init__(self, cfg: Config, interval: float = SCREEN_INTERVAL):
        self.cfg = cfg
        self.interval = interval
        self._frames: dict[str, tuple[float, bytes]] = {}
        self._lock = threading.Lock()
        self._stop = threading.Event()

    def start(self) -> None:
        threading.Thread(target=self._loop, name="avm-screen", daemon=True).start()

    def stop(self) -> None:
        self._stop.set()

    def frame(self, name: str) -> bytes | None:
        with self._lock:
            item = self._frames.get(name)
        return item[1] if item else None

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self._round()
            except Exception:  # 单轮出错（锁竞争、adb 超时等）不能杀死后台抓屏线程
                pass
            self._stop.wait(self.interval)

    def _round(self) -> None:
        state = instance.reconcile(self.cfg)
        running = [
            (name, record)
            for name, record in state["instances"].items()
            if record.get("status") == "running"
        ]
        with self._lock:
            alive = {name for name, _ in running}
            for name in list(self._frames):
                if name not in alive:
                    self._frames.pop(name, None)
        if not running:
            return
        workers = min(MAX_WORKERS, len(running))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {pool.submit(_grab, self.cfg, record): name for name, record in running}
            for future in as_completed(futures):
                name = futures[future]
                try:
                    data = future.result()
                except Exception:
                    data = None
                if data:
                    with self._lock:
                        self._frames[name] = (time.time(), data)
            self._stop.wait(self.interval)


class _Handler(BaseHTTPRequestHandler):
    cfg: Config = None  # type: ignore[assignment]
    screens: ScreenCache = None  # type: ignore[assignment]
    server_version = "avm-web/1.0"

    def _send(self, code: int, body: bytes | dict, content_type: str = "application/json; charset=utf-8") -> None:
        data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            if not _UI_FILE.is_file():
                self._send(500, {"error": f"缺少界面文件 {_UI_FILE}"})
                return
            self._send(200, _UI_FILE.read_bytes(), "text/html; charset=utf-8")
        elif path == "/api/devices":
            self._send(200, {"devices": list_devices(self.cfg)})
        elif path.startswith("/api/screen/"):
            name = unquote(path[len("/api/screen/"):])
            data = self.screens.frame(name) if self.screens else None
            if data:
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(data)
            else:
                # 还没抓到帧（启动中或刚停止），前端据此显示占位文字
                self._send(503, {"error": "画面尚未就绪"})
        else:
            self._send(404, {"error": "not found"})

    def do_POST(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        length = int(self.headers.get("Content-Length") or 0)
        try:
            payload = json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            self._send(400, {"error": "请求体不是合法 JSON"})
            return
        if path == "/api/command":
            devices = list_devices(self.cfg)
            plan = parse_command(str(payload.get("text") or ""), devices)
            if "error" in plan:
                self._send(400, plan)
                return
            plan["results"] = run_batch(self.cfg, plan["targets"], plan["action"], plan["params"])
            self._send(200, plan)
        elif path == "/api/action":
            targets = [str(name) for name in payload.get("devices") or []]
            action = str(payload.get("action") or "")
            if not targets or not action:
                self._send(400, {"error": "需要 devices 和 action"})
                return
            self._send(200, {"results": run_batch(self.cfg, targets, action, payload.get("params") or {})})
        else:
            self._send(404, {"error": "not found"})

    def log_message(self, fmt: str, *args) -> None:
        # 只记录出错的请求，正常轮询每秒一次太吵
        if args and str(args[1]) >= "400":
            super().log_message(fmt, *args)


def serve(cfg: Config, host: str = "127.0.0.1", port: int = 8080) -> int:
    _Handler.cfg = cfg
    screens = ScreenCache(cfg)
    screens.start()
    _Handler.screens = screens
    httpd = ThreadingHTTPServer((host, port), _Handler)
    print(f"Web 控制台已启动: http://{host}:{port}")
    print(f"后台抓屏: 每 {SCREEN_INTERVAL}s 一轮，只抓运行中的实例")
    print("提示: 模拟器由本进程托管，关闭控制台（Ctrl+C）会连带停止它们")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n正在关闭 Web 控制台")
    finally:
        screens.stop()
        httpd.server_close()
    return 0


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="AVM Web 控制台")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    args = parser.parse_args(argv)
    return serve(load_config(), args.host, args.port)


if __name__ == "__main__":
    raise SystemExit(main())