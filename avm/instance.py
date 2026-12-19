"""实例生命周期：端口编排、启动、停止、多开。"""
from __future__ import annotations

import ctypes
import os
import shutil
import socket
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path

from . import adb, avd, events, hostinfo, store
from .config import Config
from .errors import RuntimeFailure, UserError
from .locks import FileLock
from .profiles import pick_gpu_mode

CREATE_NO_WINDOW = 0x08000000
_PORT_LOCK = threading.Lock()

PROCESS_SET_INFORMATION = 0x0200
_k32 = ctypes.WinDLL("kernel32", use_last_error=True)
_k32.OpenProcess.restype = ctypes.c_void_p
_k32.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
_k32.SetProcessAffinityMask.restype = ctypes.c_int
_k32.SetProcessAffinityMask.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
_k32.CloseHandle.argtypes = [ctypes.c_void_p]


class _FileTime(ctypes.Structure):
    _fields_ = [("dwLowDateTime", ctypes.c_uint32), ("dwHighDateTime", ctypes.c_uint32)]


_k32.GetProcessTimes.argtypes = [ctypes.c_void_p, ctypes.POINTER(_FileTime),
                                 ctypes.POINTER(_FileTime), ctypes.POINTER(_FileTime),
                                 ctypes.POINTER(_FileTime)]
_k32.GetProcessTimes.restype = ctypes.c_int


def _pid_creation(pid: int) -> int | None:
    """进程创建时间（100ns），用于规避 PID 复用导致的存活误判。"""
    handle = _k32.OpenProcess(0x1000, False, int(pid))
    if not handle:
        return None
    try:
        creation, exited = _FileTime(), _FileTime()
        kernel, user = _FileTime(), _FileTime()
        if not _k32.GetProcessTimes(handle, ctypes.byref(creation), ctypes.byref(exited),
                                    ctypes.byref(kernel), ctypes.byref(user)):
            return None
        return (int(creation.dwHighDateTime) << 32) | int(creation.dwLowDateTime)
    finally:
        _k32.CloseHandle(handle)


def set_process_affinity(pid: int, cores: list[int]) -> bool:
    """把模拟器进程（含其子进程）绑定到指定逻辑核。"""
    mask = 0
    for core in cores:
        mask |= 1 << core
    handle = _k32.OpenProcess(PROCESS_SET_INFORMATION, False, pid)
    if not handle:
        return False
    try:
        return bool(_k32.SetProcessAffinityMask(handle, ctypes.c_size_t(mask)))
    finally:
        _k32.CloseHandle(handle)


def _allocate_cores(cfg: Config, cores: int) -> list[int]:
    logical = os.cpu_count() or 4
    used: set[int] = set()
    for record in store.load(cfg).get("instances", {}).values():
        if record.get("status") in ("starting", "running"):
            used.update(record.get("pin_cores") or [])
    free = [core for core in range(logical) if core not in used]
    if len(free) < cores:
        raise SystemExit(f"CPU 绑定失败：需要 {cores} 核，仅剩 {len(free)} 核可用")
    return free[:cores]
CREATE_NEW_PROCESS_GROUP = 0x00000200
CREATE_BREAKAWAY_FROM_JOB = 0x01000000
PORT_BASE = 5554
PORT_MAX = 5680


def _pid_alive(pid: int | None, created: int | None = None) -> bool:
    if not pid:
        return False
    handle = _k32.OpenProcess(0x1000, False, int(pid))
    if not handle:
        return False
    try:
        code = ctypes.c_ulong()
        if not _k32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return False
        if code.value != 259:
            return False
        if created:
            return _pid_creation(int(pid)) == created
        return True
    finally:
        _k32.CloseHandle(handle)


def _port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


def allocate_ports(cfg: Config) -> int:
    """控制台端口从 5554 起按 2 递增，ADB 端口为控制台端口 +1。"""
    state = store.load(cfg)
    used = {rec.get("console_port") for rec in state["instances"].values()}
    for port in range(PORT_BASE, PORT_MAX, 2):
        if port in used:
            continue
        if _port_free(port) and _port_free(port + 1):
            return port
    raise RuntimeError("没有可用的模拟器端口（5554-5680 已占满）")


def reconcile(cfg: Config) -> dict:
    """四方对账：进程（含创建时间）/ AVD 目录 / 端口 / 状态字段，返回修正项。"""
    state = store.load(cfg)
    changed = False
    fixes: list[dict] = []
    for name, record in state["instances"].items():
        status = record.get("status")
        if status not in ("running", "starting", "unhealthy"):
            continue
        pid = record.get("pid")
        created = record.get("pid_create")
        alive = _pid_alive(pid, created)
        if not alive:
            was_starting = status == "starting"
            record["status"] = "crashed" if was_starting else "stopped"
            record["pid"] = None
            record["pid_create"] = None
            record["pin_cores"] = None
            record.pop("intent", None)
            changed = True
            fixes.append({"name": name, "fix": "crashed" if was_starting else "stopped",
                          "detail": "进程已退出"})
            events.log(cfg, name, "crashed" if was_starting else "stopped",
                       reason="reconcile", was=status)
            continue
        if not avd.exists(cfg, name):
            record["status"] = "orphaned"
            changed = True
            fixes.append({"name": name, "fix": "orphaned", "detail": "AVD 目录缺失"})
            events.log(cfg, name, "orphaned")
    if changed:
        store.save(cfg, state)
    state["fixes"] = fixes
    return state


def record_for(cfg: Config, name: str) -> dict:
    record = store.get(cfg, name)
    if record is None:
        raise SystemExit(f"实例 {name} 不存在，先执行: python avm.py create {name}")
    return record


def log_path(cfg: Config, name: str) -> Path:
    return cfg.log_dir / f"{name}.log"


def _rotate_log(log_file: Path, keep: int = 3, max_bytes: int = 20 * 1024 * 1024) -> None:
    """模拟器日志按 20MB 轮转，最多保留 3 份历史。"""
    try:
        if not log_file.is_file() or log_file.stat().st_size < max_bytes:
            return
        for index in range(keep - 1, 0, -1):
            src = log_file.parent / f"{log_file.stem}.log.{index}"
            if src.is_file():
                src.replace(log_file.parent / f"{log_file.stem}.log.{index + 1}")
        log_file.replace(log_file.parent / f"{log_file.stem}.log.1")
    except OSError:
        pass


def is_running(cfg: Config, name: str) -> bool:
    record = store.get(cfg, name)
    return bool(record and record.get("status") in ("running", "unhealthy")
                and _pid_alive(record.get("pid"), record.get("pid_create")))


def _adb_unready(name: str, first_boot: bool, detail: str) -> dict:
    """首次引导期间 adb 不可用属于正常阶段，不计入故障。"""
    if first_boot:
        return {"name": name, "state": "booting", "detail": "adb 未就绪（引导中）"}
    return {"name": name, "state": "unreachable", "detail": detail}


def probe(cfg: Config, name: str, session=None, record: dict | None = None) -> dict:
    """轻量探活：进程存活 + adb 可用 + 系统已引导（合并为单次 adb 调用）。

    record 可由调用方传入（如 daemon 巡检、health 命令），省掉一次 state.json 读盘。
    """
    if record is None:
        record = store.get(cfg, name)
    if not record:
        return {"name": name, "state": "missing", "detail": "记录不存在"}
    if not _pid_alive(record.get("pid"), record.get("pid_create")):
        return {"name": name, "state": "dead", "detail": "进程不在"}
    serial_id = adb.serial(record)
    first_boot = not record.get("booted_at")
    try:
        if session is not None:
            out = session.run("echo ok; getprop sys.boot_completed")
        else:
            proc = adb.run(cfg, ["shell", "echo ok; getprop sys.boot_completed"],
                           serial_id, timeout=8)
            if proc.returncode != 0:
                return _adb_unready(name, first_boot, "adb 返回非零")
            out = proc.stdout or ""
        if "ok" not in out:
            return _adb_unready(name, first_boot, "adb 无响应")
        if "1" not in out:
            return {"name": name, "state": "booting", "detail": "系统未完成引导"}
    except (OSError, subprocess.TimeoutExpired, RuntimeError, TimeoutError):
        return _adb_unready(name, first_boot, "adb 超时")
    return {"name": name, "state": "ok", "detail": ""}


def apply_health(cfg: Config, results: list[dict], threshold: int = 3) -> list[str]:
    """把探活结果写回状态，返回状态发生变化的实例名。

    一次 load、内存内改完、单次 save：多开巡检时把 N 次全量读改写 + N 次锁降到 1 次。
    """
    state = store.load(cfg)
    records = state["instances"]
    changed: list[str] = []
    dirty = False
    for item in results:
        record = records.get(item["name"])
        if not record:
            continue
        if item["state"] in ("dead", "unreachable"):
            fails = int(record.get("health_fail", 0)) + 1
            record["health_fail"] = fails
            dirty = True
            if fails >= threshold and record.get("status") in ("running", "starting"):
                record["status"] = "unhealthy"
                events.log(cfg, item["name"], "unhealthy", detail=item["detail"], fails=fails)
                changed.append(item["name"])
        elif item["state"] == "booting":
            # 引导过程属于正常阶段，不计入故障，避免刚启动就被判死
            if record.get("health_fail"):
                record["health_fail"] = 0
                dirty = True
        elif item["state"] == "ok" and (record.get("health_fail") or record.get("status") == "unhealthy"):
            record["health_fail"] = 0
            dirty = True
            if record.get("status") == "unhealthy":
                record["status"] = "running"
                events.log(cfg, item["name"], "recovered")
                changed.append(item["name"])
    if dirty:
        store.save(cfg, state)
    return changed


def start(
    cfg: Config,
    name: str,
    headless: bool | None = None,
    writable_system: bool = False,
    snapshot: bool | None = None,
    wait: bool = True,
    timeout: int | None = None,
    extra_args: list[str] | None = None,
    gpu: str | None = None,
    pin: bool = False,
    skip_load: bool = False,
) -> dict:
    record = record_for(cfg, name)
    if is_running(cfg, name):
        print(f"实例 {name} 已在运行 (emulator-{record['console_port']})")
        return record
    if not avd.exists(cfg, name):
        raise SystemExit(f"AVD 文件缺失: {avd.avd_dir(cfg, name)}")
    if not cfg.sdk_root:
        raise SystemExit("未找到 Android SDK")

    hardware = record.get("hardware", {})
    headless = record.get("headless", cfg.defaults["headless"]) if headless is None else headless
    snapshot = cfg.defaults["snapshot"] if snapshot is None else snapshot
    # 上次是强杀时 userdata 处于脏状态，恢复旧快照容易带病启动，改为只跳过快照加载
    if not snapshot:
        snapshot_mode = "off"
    elif skip_load or record.get("dirty_shutdown"):
        snapshot_mode = "cold"
    else:
        snapshot_mode = "load"
    gpu_mode = pick_gpu_mode(
        hardware,
        bool(record.get("has_gpu", True)),
        hostinfo.is_remote_session(),
    ) if not gpu else gpu

    # 端口分配与「写 starting + intent」必须原子：跨进程文件锁避免两个终端抢到同一端口
    try:
        with _PORT_LOCK, FileLock(cfg.avd_home / "ports.lock", timeout=15):
            console_port = record.get("console_port") or allocate_ports(cfg)
            if not (_port_free(console_port) and _port_free(console_port + 1)):
                console_port = allocate_ports(cfg)
            record["console_port"] = console_port
            record["adb_serial"] = f"emulator-{console_port}"
            if pin:
                record["pin_cores"] = _allocate_cores(cfg, int(hardware.get("cores", 2)))
            record["status"] = "starting"
            # 本次启动尚未完成引导：health 据此把 adb 未就绪视为“引导中”而非故障
            record.pop("booted_at", None)
            record["intent"] = {
                "at": datetime.now().isoformat(timespec="seconds"),
                "port": console_port,
                "cores": record.get("pin_cores"),
            }
            store.put(cfg, name, record)
    except TimeoutError as exc:
        raise RuntimeFailure(f"端口分配被其他进程占用: {exc}") from exc

    cmd = [
        str(cfg.emulator),
        "-avd",
        name,
        "-port",
        str(console_port),
        "-gpu",
        gpu_mode,
        "-no-boot-anim",
        "-no-audio",
        # 关闭模拟器自身的指标上报，多开时省掉一份常驻网络/统计开销
        "-no-metrics",
        "-netdelay",
        "none",
        "-netspeed",
        "full",
        "-camera-back",
        "none",
        "-camera-front",
        "none",
    ]
    if headless:
        cmd.append("-no-window")
    if writable_system:
        cmd.append("-writable-system")
    if not snapshot:
        cmd += ["-no-snapshot"]
    elif snapshot_mode == "cold":
        cmd += ["-no-snapshot-load"]
    cmd += extra_args if extra_args is not None else cfg.emulator_args

    env = os.environ.copy()
    env.update(
        {
            "ANDROID_AVD_HOME": str(cfg.avd_home),
            "ANDROID_SDK_ROOT": str(cfg.sdk_root),
            "ANDROID_HOME": str(cfg.sdk_root),
            "PATH": str(cfg.sdk_root / "emulator")
            + ";"
            + str(cfg.sdk_root / "platform-tools")
            + ";"
            + env.get("PATH", ""),
        }
    )
    log_file = log_path(cfg, name)
    log_file.parent.mkdir(parents=True, exist_ok=True)
    _rotate_log(log_file)
    _clear_stale_locks(cfg, name)

    with open(log_file, "wb") as handle:
        popen_kwargs = dict(
            cwd=str(cfg.sdk_root / "emulator"),
            env=env,
            stdout=handle,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
        )
        # 尝试脱离父进程的作业对象，避免启动器退出时连带结束模拟器
        try:
            proc = subprocess.Popen(
                cmd,
                creationflags=CREATE_NO_WINDOW
                | CREATE_NEW_PROCESS_GROUP
                | CREATE_BREAKAWAY_FROM_JOB,
                **popen_kwargs,
            )
        except OSError:
            proc = subprocess.Popen(
                cmd,
                creationflags=CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP,
                **popen_kwargs,
            )

    record.update(
        {
            "console_port": console_port,
            "adb_serial": f"emulator-{console_port}",
            "pid": proc.pid,
            "pid_create": _pid_creation(proc.pid),
            "status": "running",
            "headless": bool(headless),
            "gpu_mode": gpu_mode,
            "started_at": datetime.now().isoformat(timespec="seconds"),
            "log": str(log_file),
        }
    )
    record.pop("intent", None)
    if pin and record.get("pin_cores"):
        set_process_affinity(proc.pid, record["pin_cores"])
    store.put(cfg, name, record)
    events.log(cfg, name, "start", pid=proc.pid, port=console_port, gpu=gpu_mode,
               headless=bool(headless), pin=record.get("pin_cores"), snapshot=snapshot_mode)
    print(f"启动 {name}: pid={proc.pid} serial={record['adb_serial']} gpu={gpu_mode} "
          f"mem={hardware.get('ram_mb')}MB cores={hardware.get('cores')} headless={bool(headless)}")

    if not wait:
        return record

    boot_timeout = timeout or int(cfg.defaults["boot_timeout"])
    print(f"等待系统启动（最长 {boot_timeout}s）...")
    booted, info = _wait_boot(cfg, record, proc.pid, boot_timeout, wait_ui=not headless)
    if booted:
        record["booted_at"] = datetime.now().isoformat(timespec="seconds")
        record["boot_ready_s"] = info.get("boot_ready_s")
        record["ui_ready_s"] = info.get("ui_ready_s")
        record["home_ready_s"] = info.get("home_ready_s")
        record["dirty_shutdown"] = False
        record["health_fail"] = 0
        store.put(cfg, name, record)
        events.log(cfg, name, "ready", **info)
        # 快照可能因脏标记或与 userdata 不一致被 emulator 内部回退冷启动，
        # 标签按实际引导耗时判定，避免把 60s 的冷启动谎报成快照启动
        boot_s = info.get("boot_ready_s") or 999
        if snapshot_mode == "off":
            mode_label = "无快照"
        elif snapshot_mode == "load" and boot_s < 40:
            # 快照加载实测 9–30s（部分脏页需重放），完全冷启动 58–62s
            mode_label = "快照启动"
        elif snapshot_mode == "load":
            mode_label = "冷启动（快照不可用）"
        else:
            mode_label = "冷启动"
        extra = ""
        if info.get("boot_ready_s"):
            extra = f"（{mode_label}，引导 {info['boot_ready_s']}s"
            extra += f"，UI 就绪 {info['ui_ready_s']}s" if info.get("ui_ready_s") else ""
            extra += f"，桌面就绪 {info['home_ready_s']}s）" if info.get("home_ready_s") else "）"
        print(f"已就绪: {record['adb_serial']}{extra}")
        return record

    tail = tail_log(cfg, name, 80)
    # 快照损坏或版本不兼容是启动失败最常见的原因：清掉进程后自动冷启动重试一次
    if snapshot_mode == "load" and _snapshot_failure(tail):
        print("快照恢复失败，清理进程后改用冷启动重试")
        events.log(cfg, name, "snapshot_fallback", reason=info.get("reason"))
        _kill_tree(proc.pid, record.get("pid_create"))
        record.update({"status": "stopped", "pid": None, "pid_create": None})
        store.put(cfg, name, record)
        return start(cfg, name, headless=headless, writable_system=writable_system,
                     snapshot=True, wait=wait, timeout=boot_timeout,
                     extra_args=extra_args, gpu=gpu, pin=pin, skip_load=True)

    alive = _pid_alive(proc.pid, record.get("pid_create"))
    record["status"] = "running" if alive else "crashed"
    store.put(cfg, name, record)
    events.log(cfg, name, "start_failed", reason=info.get("reason"), alive=alive)
    state_text = "模拟器进程已退出" if info.get("reason") == "exited" else "启动超时"
    recent = "\n".join(tail.splitlines()[-25:])
    raise RuntimeFailure(f"{state_text}，日志 {log_file} 末尾:\n{recent}")


def _wait_boot(cfg: Config, record: dict, pid: int, timeout: int,
               wait_ui: bool = True) -> tuple[bool, dict]:
    """两段等待：系统引导完成 → window 服务可用，分别记录耗时。

    :param wait_ui: 为 True 时额外等待桌面接管焦点（排除 FallbackHome 占位屏）。
    """
    serial_id = adb.serial(record)
    created = record.get("pid_create")
    started = time.time()
    deadline = started + timeout

    while time.time() < deadline:
        if not _pid_alive(pid, created):
            return False, {"reason": "exited"}
        try:
            adb.run(cfg, ["wait-for-device"], serial_id, timeout=5)
            break
        except subprocess.TimeoutExpired:
            continue
        except OSError:
            time.sleep(1)

    boot_ready_s = None
    while time.time() < deadline:
        if not _pid_alive(pid, created):
            return False, {"reason": "exited"}
        remaining = max(5, int(deadline - time.time()))
        try:
            proc = adb.run(
                cfg,
                ["shell", 'while [ "$(getprop sys.boot_completed)" != "1" ]; do sleep 0.5; done'],
                serial_id,
                timeout=remaining,
            )
        except subprocess.TimeoutExpired:
            break
        except OSError:
            time.sleep(1)
            continue
        if proc.returncode == 0:
            boot_ready_s = round(time.time() - started, 1)
            break
        time.sleep(1)
    if boot_ready_s is None:
        return False, {"reason": "timeout"}

    ui_ready_s = None
    ui_deadline = time.time() + min(90, max(15, timeout - boot_ready_s))
    while time.time() < ui_deadline:
        if not _pid_alive(pid, created):
            return False, {"reason": "exited"}
        try:
            proc = adb.run(
                cfg,
                ["shell",
                 'while ! service check window 2>/dev/null | grep -q found; do sleep 0.5; done'],
                serial_id,
                timeout=max(5, int(ui_deadline - time.time())),
            )
        except subprocess.TimeoutExpired:
            break
        except OSError:
            time.sleep(1)
            continue
        if proc.returncode == 0:
            ui_ready_s = round(time.time() - started, 1)
            break
        time.sleep(1)

    # 解锁事件只是顺手点亮屏幕，设备忙时 adb input 可能超时，不能因此否掉已完成的引导
    try:
        adb.run(cfg, ["shell", "input", "keyevent", "82"], serial_id, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        pass

    # boot_completed 与 window 服务就绪时，Android 13 仍可能停在
    # com.android.settings/.FallbackHome（画面是“Pixel is starting...”的深色占位），
    # 用户会误判成黑屏。有窗口时等桌面真正接管焦点再返回；headless 无画面可看，
    # 跳过以免拖慢多开启动。
    home_ready_s = None
    if wait_ui:
        home_deadline = time.time() + min(120, max(10, timeout - (time.time() - started)))
        while time.time() < home_deadline:
            if not _pid_alive(pid, created):
                return False, {"reason": "exited"}
            try:
                proc = adb.run(
                    cfg,
                    ["shell", "dumpsys window 2>/dev/null | grep mCurrentFocus | head -n 1"],
                    serial_id,
                    timeout=10,
                )
            except (OSError, subprocess.TimeoutExpired):
                time.sleep(2)
                continue
            focus = (proc.stdout or "").strip()
            if focus and "FallbackHome" not in focus and "Starting" not in focus:
                home_ready_s = round(time.time() - started, 1)
                break
            time.sleep(2)
    return True, {"boot_ready_s": boot_ready_s, "ui_ready_s": ui_ready_s,
                  "home_ready_s": home_ready_s}


# 快照加载失败时模拟器日志里的典型片段
_SNAPSHOT_ERRORS = ("cannot be used", "incompatible", "corrupt", "failed to load",
                    "unsupported_vk_app", "snapshot is not valid")


def _snapshot_failure(text: str) -> bool:
    lowered = text.lower()
    return "snapshot" in lowered and any(key in lowered for key in _SNAPSHOT_ERRORS)


def _kill_tree(pid: int | None, created: int | None = None) -> None:
    """强杀进程树并等待退出，避免残留 qemu 子进程继续占用 userdata。"""
    if not pid:
        return
    subprocess.run(
        ["taskkill", "/F", "/T", "/PID", str(pid)],
        capture_output=True,
        creationflags=CREATE_NO_WINDOW,
    )
    deadline = time.time() + 10
    while time.time() < deadline and _pid_alive(pid, created):
        time.sleep(0.5)


def stop(cfg: Config, name: str, force: bool = False) -> dict:
    record = record_for(cfg, name)
    pid = record.get("pid")
    created = record.get("pid_create")
    if not _pid_alive(pid, created):
        record.update({"status": "stopped", "pid": None, "pid_create": None, "pin_cores": None})
        store.put(cfg, name, record)
        print(f"实例 {name} 未在运行")
        return record

    serial_id = adb.serial(record)
    forced = False
    if not force:
        # 先刷盘再优雅关机，减少强杀导致 userdata 损坏的概率
        try:
            adb.run(cfg, ["shell", "sync"], serial_id, timeout=15)
        except (OSError, subprocess.TimeoutExpired):
            pass
        try:
            adb.run(cfg, ["emu", "kill"], serial_id, timeout=15)
        except (OSError, subprocess.TimeoutExpired):
            pass
        # emulator 退出前要把整个 RAM 写进快照，4GB 实例实测超过 20s；
        # 等待不足会被强杀，快照写坏后下次只能冷启动（18s → 60s）
        snapshot_wait = 25 + int(record.get("ram_mb", 2048) or 2048) // 128
        deadline = time.time() + snapshot_wait
        while time.time() < deadline and _pid_alive(pid, created):
            time.sleep(0.5)

    if _pid_alive(pid, created):
        forced = True
        _kill_tree(pid, created)

    record.update({
        "status": "stopped",
        "pid": None,
        "pid_create": None,
        "pin_cores": None,
        "forced_stop": forced,
        "dirty_shutdown": bool(forced) or bool(record.get("dirty_shutdown")),
    })
    store.put(cfg, name, record)
    events.log(cfg, name, "stop", forced=forced)
    print(f"已停止 {name}" + ("（强制）" if forced else ""))
    return record


def _clear_stale_locks(cfg: Config, name: str) -> None:
    """清理上次异常退出的 *.lock；仍被占用的锁跳过。"""
    for lock in avd.avd_dir(cfg, name).glob("*.lock"):
        try:
            if lock.is_dir():
                shutil.rmtree(lock, ignore_errors=True)
            else:
                lock.unlink(missing_ok=True)
        except OSError:
            continue


def tail_log(cfg: Config, name: str, lines: int = 20) -> str:
    path = log_path(cfg, name)
    if not path.is_file():
        return "（无日志）"
    try:
        content = path.read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        return "（日志不可读）"
    return "\n".join(content[-lines:])