"""设备画像，以及基于宿主机资源的硬件参数推算。"""
from __future__ import annotations

from .hostinfo import HostInfo

PROFILES = {
    "pixel_5": {"width": 1080, "height": 2340, "density": 440, "data_gb": 8, "heap_mb": 384},
    "pixel_7": {"width": 1080, "height": 2400, "density": 420, "data_gb": 10, "heap_mb": 512},
    "tablet": {"width": 1600, "height": 2560, "density": 320, "data_gb": 12, "heap_mb": 512},
    "compact": {"width": 720, "height": 1280, "density": 320, "data_gb": 6, "heap_mb": 256},
}


PRESETS = {
    # 资源最小自动化档：ATD 镜像 + host GPU + headless + 低分辨率
    "atd-min": {
        "profile": "compact",
        "tag": "aosp_atd",
        "api": 33,
        "width": 720,
        "height": 1600,
        "density": 320,
        "ram_mb": 3072,
        "cores": 2,
        "heap_mb": 256,
        "data_gb": 6,
        "gpu_mode": "host",
        "headless": True,
    },
    # 2GB 档：进一步压低单台内存占用，用更小的数据分区换开数
    "atd-2g": {
        "profile": "compact",
        "tag": "aosp_atd",
        "api": 33,
        "width": 720,
        "height": 1600,
        "density": 320,
        "ram_mb": 2048,
        "cores": 2,
        "heap_mb": 256,
        "data_gb": 3,
        "gpu_mode": "host",
        "headless": True,
    },
}


def estimate_vram_mb(hardware: dict) -> int:
    """按渲染后端与分辨率估算单实例显存占用（软件渲染不计显存）。"""
    if hardware.get("gpu_mode") in ("swiftshader_indirect", "guest"):
        return 0
    pixels = int(hardware.get("width", 0)) * int(hardware.get("height", 0))
    if pixels <= 0:
        return 0
    return max(48, round(pixels / 1_000_000 * 64))


def preset(name: str) -> dict:
    spec = PRESETS.get(name)
    if spec is None:
        raise ValueError(f"未知 preset {name}，可选: {', '.join(PRESETS)}")
    return dict(spec)


def _round_to(value: float, step: int) -> int:
    return max(step, int(round(value / step)) * step)


def _assemble(profile: str, base: dict, overrides: dict, ram_mb: int, cores: int,
              data_gb: int) -> dict:
    hardware = {
        "profile": profile,
        "width": overrides.get("width", base["width"]),
        "height": overrides.get("height", base["height"]),
        "density": overrides.get("density", base["density"]),
        "ram_mb": overrides.get("ram_mb", ram_mb),
        "cores": overrides.get("cores", cores),
        "heap_mb": overrides.get("heap_mb", base["heap_mb"]),
        "data_gb": overrides.get("data_gb", data_gb),
        "gpu_mode": overrides.get("gpu_mode", "auto"),
    }
    for key in ("ram_mb", "cores", "width", "height", "density", "heap_mb", "data_gb"):
        hardware[key] = int(hardware[key])
    return hardware


def _base_profile(profile: str) -> dict:
    base = PROFILES.get(profile)
    if base is None:
        raise ValueError(f"未知设备画像 {profile}，可选: {', '.join(PROFILES)}")
    return base


def _data_gb_for(base: dict, host: HostInfo) -> int:
    data_gb = base["data_gb"]
    if 0 < host.disk_free_gb < 40:
        data_gb = min(data_gb, 4)
    return data_gb


def resolve(profile: str, host: HostInfo, overrides: dict | None = None) -> dict:
    """未显式指定的硬件参数按宿主资源自动推算。"""
    overrides = {k: v for k, v in (overrides or {}).items() if v}
    base = _base_profile(profile)

    # 内存约为宿主总量的 6%，限制在 2-6 GB，按 512 MB 对齐
    auto_ram = min(max(_round_to(host.ram_total_mb * 0.06, 512), 2048), 6144)
    # CPU 核心数取逻辑核心的 1/12（多开更均衡），限制在 2-6
    auto_cores = min(max(host.logical_cores // 12, 2), 6)
    return _assemble(profile, base, overrides, auto_ram, auto_cores,
                     _data_gb_for(base, host))


def resolve_for_count(profile: str, host: HostInfo, limits: dict, count: int,
                      overrides: dict | None = None) -> dict:
    """按目标开数反推单实例规格：把可用预算均分，而不是套用固定百分比。"""
    if count < 1:
        raise ValueError("--count 必须 ≥ 1")
    overrides = {k: v for k, v in (overrides or {}).items() if v}
    base = _base_profile(profile)
    avail_ram = max(0, host.ram_total_mb - int(limits.get("reserve_ram_mb", 8192)))
    avail_cores = max(1, host.logical_cores - int(limits.get("reserve_cores", 2)))
    # 均分后按 512 MB 对齐，并收敛到 1.5-8 GB；核数至少 1，最多 8
    ram_mb = min(max(_round_to(avail_ram / count, 512), 1536), 8192)
    cores = min(max(avail_cores // count, 1), 8)
    return _assemble(profile, base, overrides, ram_mb, cores, _data_gb_for(base, host))


def pick_gpu_mode(hardware: dict, has_gpu: bool, remote: bool = False) -> str:
    """auto 模式下：有物理 GPU 且非远程会话时走 host 渲染，headless 同样适用。"""
    mode = hardware.get("gpu_mode") or "auto"
    if mode != "auto":
        return mode
    if remote or not has_gpu:
        return "swiftshader_indirect"
    return "host"