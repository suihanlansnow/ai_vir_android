"""宿主与实例性能指标采样（Windows 原生 API，无子进程开销）。"""
from __future__ import annotations

import ctypes
import shutil
import subprocess
import time
from collections import deque
from ctypes import wintypes
from pathlib import Path

CREATE_NO_WINDOW = 0x08000000

_k32 = ctypes.WinDLL("kernel32", use_last_error=True)
_psapi = ctypes.WinDLL("psapi", use_last_error=True)

TH32CS_SNAPPROCESS = 0x00000002
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
PROCESS_VM_READ = 0x0010
MAX_PATH = 260


class _FileTime(ctypes.Structure):
    _fields_ = [("dwLowDateTime", wintypes.DWORD), ("dwHighDateTime", wintypes.DWORD)]


class _ProcessEntry32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", ctypes.c_long),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", ctypes.c_wchar * MAX_PATH),
    ]


class _ProcessMemoryCounters(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("PageFaultCount", wintypes.DWORD),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
    ]


_k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
_k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
_k32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_ProcessEntry32W)]
_k32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_ProcessEntry32W)]
_k32.OpenProcess.restype = wintypes.HANDLE
_k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
_k32.CloseHandle.argtypes = [wintypes.HANDLE]
_k32.GetProcessTimes.argtypes = [wintypes.HANDLE, ctypes.POINTER(_FileTime),
                                 ctypes.POINTER(_FileTime), ctypes.POINTER(_FileTime),
                                 ctypes.POINTER(_FileTime)]
_psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE,
                                        ctypes.POINTER(_ProcessMemoryCounters),
                                        wintypes.DWORD]
_psapi.GetProcessMemoryInfo.restype = wintypes.BOOL

INVALID_HANDLE = ctypes.c_void_p(-1).value


def _ft_to_int(value: _FileTime) -> int:
    return (int(value.dwHighDateTime) << 32) | int(value.dwLowDateTime)


def host_cpu_times() -> tuple[int, int, int, float]:
    """返回 (idle, kernel, user, timestamp)，单位 100ns，kernel 含 idle。"""
    idle, kernel, user = _FileTime(), _FileTime(), _FileTime()
    ok = _k32.GetSystemTimes(
        ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)
    )
    if not ok:
        return 0, 0, 0, time.time()
    return _ft_to_int(idle), _ft_to_int(kernel), _ft_to_int(user), time.time()


def _memory_mb() -> tuple[int, int]:
    class _MemoryStatusEx(ctypes.Structure):
        _fields_ = [
            ("dwLength", wintypes.DWORD),
            ("dwMemoryLoad", wintypes.DWORD),
            ("ullTotalPhys", ctypes.c_ulonglong),
            ("ullAvailPhys", ctypes.c_ulonglong),
            ("ullTotalPageFile", ctypes.c_ulonglong),
            ("ullAvailPageFile", ctypes.c_ulonglong),
            ("ullTotalVirtual", ctypes.c_ulonglong),
            ("ullAvailVirtual", ctypes.c_ulonglong),
            ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
        ]

    status = _MemoryStatusEx()
    status.dwLength = ctypes.sizeof(_MemoryStatusEx)
    if not _k32.GlobalMemoryStatusEx(ctypes.byref(status)):
        return 0, 0
    return int(status.ullTotalPhys // (1024 * 1024)), int(status.ullAvailPhys // (1024 * 1024))


def process_table() -> dict[int, dict]:
    """原生遍历进程：父进程、工作集与累计 CPU 时间。"""
    entries = snapshot_entries()
    usage = process_usage(set(entries))
    for pid, info in entries.items():
        info.update(usage.get(pid, {"rss_kb": 0, "cpu_100ns": 0}))
    return entries


def snapshot_entries() -> dict[int, dict]:
    """只读进程快照的 pid/父进程/名称，不打开句柄（约 1-2ms）。"""
    entries: dict[int, dict] = {}
    snapshot = _k32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if not snapshot or snapshot == INVALID_HANDLE:
        return entries
    try:
        entry = _ProcessEntry32W()
        entry.dwSize = ctypes.sizeof(_ProcessEntry32W)
        ok = _k32.Process32FirstW(snapshot, ctypes.byref(entry))
        while ok:
            entries[int(entry.th32ProcessID)] = {
                "ppid": int(entry.th32ParentProcessID),
                "name": entry.szExeFile,
            }
            ok = _k32.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        _k32.CloseHandle(snapshot)
    return entries


def process_usage(pids: set[int]) -> dict[int, dict]:
    """只对指定 pid 打开句柄读取工作集与累计 CPU 时间。"""
    usage: dict[int, dict] = {}
    for pid in pids:
        handle = _k32.OpenProcess(
            PROCESS_QUERY_LIMITED_INFORMATION | PROCESS_VM_READ, False, pid
        )
        if not handle:
            continue
        try:
            creation, exited = _FileTime(), _FileTime()
            kernel, user = _FileTime(), _FileTime()
            item = {"rss_kb": 0, "cpu_100ns": 0}
            if _k32.GetProcessTimes(
                handle, ctypes.byref(creation), ctypes.byref(exited),
                ctypes.byref(kernel), ctypes.byref(user),
            ):
                item["cpu_100ns"] = _ft_to_int(kernel) + _ft_to_int(user)
            counters = _ProcessMemoryCounters()
            counters.cb = ctypes.sizeof(_ProcessMemoryCounters)
            if _psapi.GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb):
                item["rss_kb"] = int(counters.WorkingSetSize) // 1024
            usage[pid] = item
        finally:
            _k32.CloseHandle(handle)
    return usage


def _children_map(table: dict[int, dict]) -> dict[int, list[int]]:
    children: dict[int, list[int]] = {}
    for pid, info in table.items():
        children.setdefault(info["ppid"], []).append(pid)
    return children


def _tree_pids(children: dict[int, list[int]], root: int) -> set[int]:
    """返回 root 及其所有子孙 pid。"""
    found: set[int] = set()
    stack = [root]
    while stack:
        pid = stack.pop()
        if pid in found:
            continue
        found.add(pid)
        stack.extend(children.get(pid, []))
    return found


def gpu_usage(timeout: float = 4.0) -> dict | None:
    """用 nvidia-smi 读取 GPU 利用率与显存；不可用时返回 None（带超时，不拖慢采样）。"""
    try:
        proc = subprocess.run(
            ["nvidia-smi", "--query-gpu=utilization.gpu,memory.total,memory.used",
             "--format=csv,noheader,nounits"],
            capture_output=True,
            timeout=timeout,
            creationflags=CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    util = used = total = 0
    cards = 0
    for line in proc.stdout.decode("utf-8", errors="ignore").splitlines():
        parts = [part.strip() for part in line.split(",")]
        if len(parts) < 3 or not all(part.isdigit() for part in parts[:3]):
            continue
        util += int(parts[0])
        total += int(parts[1])
        used += int(parts[2])
        cards += 1
    if not cards:
        return None
    return {"util_percent": round(util / cards, 1), "mem_used_mb": used, "mem_total_mb": total}


class Sampler:
    """按间隔采样宿主机与指定实例进程树的指标。"""

    def __init__(self, roots: dict[str, int], disk_path: Path, gpu: bool = True):
        self.roots = {k: v for k, v in roots.items() if v}
        self.disk_path = Path(disk_path)
        self._prev: dict | None = None
        self._cpu_hist: deque[float] = deque(maxlen=5)
        self._gpu_enabled = gpu

    def sample(self) -> dict:
        entries = snapshot_entries()
        children = _children_map(entries)
        trees = {name: _tree_pids(children, pid) for name, pid in self.roots.items()}
        needed = set().union(*trees.values()) if trees else set()
        usage = process_usage(needed)
        idle, kernel, user, now = host_cpu_times()
        total = kernel + user
        mem_total, mem_avail = _memory_mb()
        try:
            disk_free = round(shutil.disk_usage(str(self.disk_path)).free / (1024**3), 1)
        except OSError:
            disk_free = 0.0

        current = {}
        for name, pids in trees.items():
            rss_kb = sum(usage.get(pid, {}).get("rss_kb", 0) for pid in pids)
            cpu_100ns = sum(usage.get(pid, {}).get("cpu_100ns", 0) for pid in pids)
            current[name] = {"rss_mb": rss_kb / 1024, "cpu_100ns": cpu_100ns,
                             "procs": len(pids & usage.keys())}

        host_cpu = None
        dt = None
        if self._prev:
            d_idle = idle - self._prev["idle"]
            d_total = total - self._prev["total"]
            if d_total > 0:
                host_cpu = max(0.0, 100.0 * (1.0 - d_idle / d_total))
            dt = now - self._prev["ts"]

        instances = {}
        for name, data in current.items():
            core_pct = 0.0
            prev = self._prev["instances"].get(name) if self._prev else None
            if prev and dt and dt > 0:
                core_pct = max(0.0, (data["cpu_100ns"] - prev["cpu_100ns"]) / (dt * 1e7) * 100.0)
            instances[name] = {
                "rss_mb": round(data["rss_mb"], 1),
                "core_percent": round(core_pct, 1),
                "procs": data["procs"],
            }

        if host_cpu is not None:
            self._cpu_hist.append(host_cpu)
        smooth = round(sum(self._cpu_hist) / len(self._cpu_hist), 1) if self._cpu_hist else None
        gpu = None
        if self._gpu_enabled:
            gpu = gpu_usage()
            if gpu is None:
                # 没有 nvidia-smi / 非 N 卡：本次采样后不再尝试
                self._gpu_enabled = False
        self._prev = {"idle": idle, "total": total, "ts": now, "instances": current}
        return {
            "ts": now,
            "host_cpu_percent": None if host_cpu is None else round(host_cpu, 1),
            "host_cpu_smooth_percent": smooth,
            "mem_total_mb": mem_total,
            "mem_avail_mb": mem_avail,
            "disk_free_gb": disk_free,
            "gpu": gpu,
            "instances": instances,
        }