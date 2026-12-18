"""宿主机硬件探测与单实例资源预算。"""
from __future__ import annotations

import ctypes
import json
import os
import shutil
import subprocess
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

CREATE_NO_WINDOW = 0x08000000
# 默认缓存 1 小时，但批量 up / 加压测试时会传入短 TTL 或 0 禁用
CACHE_TTL_SECONDS = 3600
# AVD 克隆 / 创建过程中磁盘会先膨胀（稀疏分配→首次写入），
# budget 按 data_gb 算的是稳态值，实际启动瞬间每台要多消耗 50% 写入
DISK_WRITE_BLOAT = 0.50

# 远程桌面 / 虚拟显示器上的 GPU 不能用于模拟器硬件渲染
_VIRTUAL_GPU_HINTS = (
    "oray",
    "idd",
    "virtual",
    "remote",
    "basic display",
    "parsec",
    "sunlogin",
    "anydesk",
    "teamviewer",
    "microsoft hyper-v video",
)


def is_remote_session() -> bool:
    try:
        return bool(ctypes.windll.user32.GetSystemMetrics(0x1000))
    except (AttributeError, OSError):
        return False


def has_physical_gpu(gpus: list[str]) -> bool:
    return any(
        gpu and not any(hint in gpu.lower() for hint in _VIRTUAL_GPU_HINTS) for gpu in gpus
    )


class _MemoryStatusEx(ctypes.Structure):
    _fields_ = [
        ("dwLength", ctypes.c_ulong),
        ("dwMemoryLoad", ctypes.c_ulong),
        ("ullTotalPhys", ctypes.c_ulonglong),
        ("ullAvailPhys", ctypes.c_ulonglong),
        ("ullTotalPageFile", ctypes.c_ulonglong),
        ("ullAvailPageFile", ctypes.c_ulonglong),
        ("ullTotalVirtual", ctypes.c_ulonglong),
        ("ullAvailVirtual", ctypes.c_ulonglong),
        ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
    ]


@dataclass
class HostInfo:
    cpu_name: str = ""
    physical_cores: int = 0
    logical_cores: int = 0
    ram_total_mb: int = 0
    ram_avail_mb: int = 0
    gpus: list[str] = field(default_factory=list)
    vram_total_mb: int = 0
    vram_used_mb: int = 0
    hypervisor_present: bool = False
    accel_ok: bool = False
    accel_detail: str = ""
    disk_free_gb: float = 0.0
    probed_at: float = 0.0

    def to_dict(self) -> dict:
        return asdict(self)


def _memory_mb() -> tuple[int, int]:
    status = _MemoryStatusEx()
    status.dwLength = ctypes.sizeof(_MemoryStatusEx)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
        return 0, 0
    return int(status.ullTotalPhys // (1024 * 1024)), int(status.ullAvailPhys // (1024 * 1024))


def memory_mb() -> tuple[int, int]:
    """返回 (总内存, 可用内存) MB。"""
    return _memory_mb()


def _powershell(script: str, timeout: int = 25) -> str:
    cmd = [
        "powershell.exe",
        "-NoProfile",
        "-NonInteractive",
        "-Command",
        "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; " + script,
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            timeout=timeout,
            creationflags=CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return proc.stdout.decode("utf-8", errors="ignore")


def _query_cpu_gpu_hypervisor() -> tuple[str, int, list[str], bool]:
    script = (
        "$c = Get-CimInstance Win32_Processor; "
        "'CPU=' + ($c | Select-Object -First 1).Name.Trim(); "
        "'CORES=' + (($c | Measure-Object -Property NumberOfCores -Sum).Sum); "
        "'HV=' + (Get-CimInstance Win32_ComputerSystem).HypervisorPresent; "
        "Get-CimInstance Win32_VideoController | ForEach-Object { 'GPU=' + $_.Name }"
    )
    cpu_name, cores, gpus, hypervisor = "", 0, [], False
    for line in _powershell(script).splitlines():
        line = line.strip()
        if line.startswith("CPU="):
            cpu_name = line[4:].strip()
        elif line.startswith("CORES="):
            try:
                cores = int(line[6:])
            except ValueError:
                cores = 0
        elif line.startswith("GPU=") and line[4:].strip():
            gpus.append(line[4:].strip())
        elif line.startswith("HV="):
            hypervisor = line[3:].strip().lower() == "true"
    return cpu_name, cores, gpus, hypervisor


def _query_vram() -> tuple[int, int]:
    """用 nvidia-smi 查询显存 (总, 已用)，不可用时返回 (0, 0)。"""
    try:
        proc = subprocess.run(
            ["nvidia-smi", "--query-gpu=memory.total,memory.used",
             "--format=csv,noheader,nounits"],
            capture_output=True,
            timeout=15,
            creationflags=CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.TimeoutExpired):
        return 0, 0
    total = used = 0
    for line in proc.stdout.decode("utf-8", errors="ignore").splitlines():
        parts = [part.strip() for part in line.split(",")]
        if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
            total += int(parts[0])
            used += int(parts[1])
    return total, used


def _check_accel(emulator: Path | None) -> tuple[bool, str]:
    if not emulator or not Path(emulator).is_file():
        return False, "未找到 emulator.exe"
    try:
        proc = subprocess.run(
            [str(emulator), "-accel-check"],
            capture_output=True,
            timeout=40,
            creationflags=CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"检测失败: {exc}"
    text = (proc.stdout + proc.stderr).decode("utf-8", errors="ignore").strip()
    return proc.returncode == 0, text


def probe(
    emulator: Path | None,
    disk_path: Path | None = None,
    cache_file: Path | None = None,
    use_cache: bool = True,
    cache_ttl: int | None = None,
) -> HostInfo:
    """探测宿主机硬件信息。

    :param cache_ttl: 缓存有效期（秒）。传 0 禁用缓存（实时探测）；None 用默认 3600s。
    """
    ttl = CACHE_TTL_SECONDS if cache_ttl is None else cache_ttl
    if use_cache and ttl > 0 and cache_file and cache_file.is_file():
        try:
            cached = HostInfo(**json.loads(cache_file.read_text(encoding="utf-8")))
            if time.time() - cached.probed_at < ttl:
                return cached
        except (OSError, TypeError, ValueError):
            pass

    total_mb, avail_mb = _memory_mb()
    cpu_name, physical_cores, gpus, hypervisor = _query_cpu_gpu_hypervisor()
    accel_ok, accel_detail = _check_accel(emulator)
    vram_total, vram_used = _query_vram()
    disk_target = disk_path or Path(os.environ.get("SystemDrive", "C:\\") + "\\")
    try:
        disk_free_gb = round(shutil.disk_usage(str(disk_target)).free / (1024**3), 1)
    except OSError:
        disk_free_gb = 0.0

    host = HostInfo(
        cpu_name=cpu_name,
        physical_cores=physical_cores,
        logical_cores=os.cpu_count() or 0,
        ram_total_mb=total_mb,
        ram_avail_mb=avail_mb,
        gpus=gpus,
        vram_total_mb=vram_total,
        vram_used_mb=vram_used,
        hypervisor_present=hypervisor,
        accel_ok=accel_ok,
        accel_detail=accel_detail,
        disk_free_gb=disk_free_gb,
        probed_at=time.time(),
    )

    if cache_file:
        try:
            cache_file.write_text(json.dumps(host.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError:
            pass
    return host


def disk_guard(path: Path, min_free_gb: float = 20.0, min_ratio: float = 0.15) -> tuple[bool, str]:
    """创建实例前的磁盘水位检查。"""
    try:
        usage = shutil.disk_usage(str(path))
    except OSError as exc:
        return False, f"磁盘检测失败: {exc}"
    free_gb = usage.free / (1024**3)
    ratio = usage.free / usage.total if usage.total else 0.0
    if free_gb < min_free_gb or ratio < min_ratio:
        return False, f"磁盘空间不足：剩余 {free_gb:.0f} GB（{ratio:.0%}），低于安全线"
    return True, ""


def disk_guard_batch(
    path: Path,
    count: int,
    data_gb: int,
    min_free_gb: float = 20.0,
    min_ratio: float = 0.15,
) -> tuple[bool, str]:
    """批量创建/启动前的磁盘水位检查：预留安全线 + 所有实例 data 分区 + 写入膨胀。

    比 disk_guard 多做两件事：
      1. 检查 free - count * data_gb * (1 + bloat) > min_free_gb，防止批量写入瞬间跌穿
      2. bloat 取 DISK_WRITE_BLOAT（默认 50%），覆盖稀疏→膨胀的实际写入量
    """
    ok, detail = disk_guard(path, min_free_gb, min_ratio)
    if not ok:
        return False, detail
    try:
        usage = shutil.disk_usage(str(path))
    except OSError as exc:
        return False, f"磁盘检测失败: {exc}"
    free_gb = usage.free / (1024**3)
    needed_gb = count * data_gb * (1 + DISK_WRITE_BLOAT)
    if free_gb - needed_gb < min_free_gb:
        return False, (
            f"磁盘批量预检查失败：当前 {free_gb:.1f} GB，"
            f"启动 {count} 台需预留 {needed_gb:.1f} GB（{data_gb}GB×{count} + 50% 写入膨胀），"
            f"剩 {free_gb - needed_gb:.1f} GB 低于安全线 {min_free_gb} GB"
        )
    return True, ""


def budget(host: HostInfo, limits: dict, ram_mb: int, cores: int, data_gb: int,
           vram_mb: int = 0, include_current: int = 0) -> dict:
    """按单实例规格推算本机可并行运行的实例数（含显存预算）。

    :param include_current: 当前已运行的实例数，会从磁盘预算里扣除其 data_gb，
                            避免批量 up 时忽略了「已在占用的磁盘」。
    """
    avail_ram = max(0, host.ram_total_mb - int(limits.get("reserve_ram_mb", 8192)))
    avail_cores = max(1, host.logical_cores - int(limits.get("reserve_cores", 2)))
    reserve_disk_gb = float(limits.get("reserve_disk_gb", 20.0))
    by_ram = avail_ram // max(1, ram_mb)
    by_cpu = avail_cores // max(1, cores)
    # 磁盘预算要预留安全线 + 已运行实例 + 写入膨胀，防止批量 up 瞬间跌穿
    bloat_factor = 1 + DISK_WRITE_BLOAT
    net_disk_gb = max(0.0, host.disk_free_gb - reserve_disk_gb - include_current * data_gb)
    by_disk = int(net_disk_gb // max(1, data_gb * bloat_factor))
    candidates = [by_ram, by_cpu, by_disk]
    avail_vram = max(0, host.vram_total_mb - int(limits.get("reserve_vram_mb", 1024)))
    by_vram = None
    if vram_mb > 0 and host.vram_total_mb > 0:
        by_vram = avail_vram // max(1, vram_mb)
        candidates.append(by_vram)
    max_instances = min(candidates)
    hard_cap = int(limits.get("max_instances", 0))
    if hard_cap > 0:
        max_instances = min(max_instances, hard_cap)
    return {
        "ram_budget_mb": avail_ram,
        "cores_budget": avail_cores,
        "vram_budget_mb": avail_vram,
        "vram_per_instance_mb": vram_mb,
        "by_ram": by_ram,
        "by_cpu": by_cpu,
        "by_disk": by_disk,
        "by_vram": by_vram,
        "max_instances": max(0, max_instances),
        "_net_disk_gb": round(net_disk_gb, 1),
        "_bloat_factor": bloat_factor,
    }