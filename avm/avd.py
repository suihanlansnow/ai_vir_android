"""AVD（Android 虚拟设备）文件生成与镜像探测。"""
from __future__ import annotations

import ctypes
import os
import shutil
import stat
import subprocess
import time
from pathlib import Path

from .config import Config

CREATE_NO_WINDOW = 0x08000000


def avd_dir(cfg: Config, name: str) -> Path:
    return cfg.avd_home / f"{name}.avd"


def ini_file(cfg: Config, name: str) -> Path:
    return cfg.avd_home / f"{name}.ini"


def exists(cfg: Config, name: str) -> bool:
    return ini_file(cfg, name).is_file() and avd_dir(cfg, name).is_dir()


def sysdir_for(cfg: Config, api: int, tag: str, abi: str) -> str:
    return f"system-images/android-{api}/{tag}/{abi}/"


def image_installed(cfg: Config, api: int, tag: str, abi: str) -> bool:
    if not cfg.sdk_root:
        return False
    root = cfg.sdk_root / "system-images" / f"android-{api}" / tag / abi
    return root.is_dir() and any(root.glob("*.img"))


def _dir_bytes(path: Path) -> int:
    total = 0
    for item in path.rglob("*"):
        if item.is_file():
            try:
                total += item.stat().st_size
            except OSError:
                continue
    return total


def list_images(cfg: Config) -> list[dict]:
    images: list[dict] = []
    if not cfg.sdk_root:
        return images
    base = cfg.sdk_root / "system-images"
    if not base.is_dir():
        return images
    for api_dir in sorted(base.iterdir()):
        if not api_dir.is_dir():
            continue
        for tag_dir in sorted(api_dir.iterdir()):
            if not tag_dir.is_dir():
                continue
            for abi_dir in sorted(tag_dir.iterdir()):
                if not abi_dir.is_dir():
                    continue
                images.append(
                    {
                        "api": api_dir.name,
                        "tag": tag_dir.name,
                        "abi": abi_dir.name,
                        "path": str(abi_dir),
                        "usable": abi_dir.is_dir() and any(abi_dir.glob("*.img")),
                        # 系统镜像全实例共享一份，大小决定删哪个 tag 最划算
                        "size_gb": round(_dir_bytes(abi_dir) / (1024**3), 2),
                    }
                )
    return images


def _config_ini(name: str, hardware: dict, sysdir: str, tag: str, abi: str, snapshot: bool) -> str:
    tag_display = {
        "google_apis": "Google APIs",
        "google_apis_playstore": "Google Play",
        "default": "Default Android System Image",
        "aosp_atd": "AOSP ATD",
        "google_atd": "Google ATD",
    }.get(tag, tag)
    lines = [
        "avd.ini.encoding=UTF-8",
        f"AvdId={name}",
        f"avd.ini.displayname={name}",
        f"abi.type={abi}",
        f"hw.cpu.arch={abi}",
        f"hw.cpu.ncore={hardware['cores']}",
        f"hw.ramSize={hardware['ram_mb']}",
        f"vm.heapSize={hardware['heap_mb']}",
        f"image.sysdir.1={sysdir}",
        f"tag.id={tag}",
        f"tag.display={tag_display}",
        "PlayStore.enabled=false",
        f"hw.lcd.width={hardware['width']}",
        f"hw.lcd.height={hardware['height']}",
        f"hw.lcd.density={hardware['density']}",
        "hw.initialOrientation=Portrait",
        "hw.gpu.enabled=yes",
        f"hw.gpu.mode={hardware.get('gpu_mode', 'auto')}",
        "hw.keyboard=yes",
        "hw.mainKeys=yes",
        "hw.audioInput=no",
        "hw.audioOutput=no",
        "hw.camera.back=none",
        "hw.camera.front=none",
        "hw.sdCard=no",
        "hw.battery=yes",
        "hw.gps=yes",
        "hw.accelerometer=yes",
        "hw.sensors.proximity=yes",
        f"disk.dataPartition.size={hardware['data_gb']}G",
        "showDeviceFrame=no",
        "skin.dynamic=yes",
        f"fastboot.forceColdBoot={'no' if snapshot else 'yes'}",
        "fastboot.forceFastBoot=yes" if snapshot else "fastboot.forceFastBoot=no",
        "disk.verifyConfig=no",
    ]
    return "\n".join(lines) + "\n"


def create(
    cfg: Config,
    name: str,
    hardware: dict,
    api: int,
    tag: str,
    abi: str,
    snapshot: bool = True,
) -> Path:
    if exists(cfg, name):
        raise FileExistsError(f"AVD {name} 已存在")
    target = avd_dir(cfg, name)
    if target.exists():
        # 上次删除残留的半成品目录，直接重建
        shutil.rmtree(target, ignore_errors=True)
    target.mkdir(parents=True)
    (target / "config.ini").write_text(
        _config_ini(name, hardware, sysdir_for(cfg, api, tag, abi), tag, abi, snapshot),
        encoding="utf-8",
    )
    ini = ini_file(cfg, name)
    ini.write_text(
        "\n".join(
            [
                "avd.ini.encoding=UTF-8",
                f"path={target}",
                f"path.rel=avd/{name}.avd",
                f"target=android-{api}",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    return target


def update_config_key(cfg: Config, name: str, updates: dict[str, str]) -> None:
    config_file = avd_dir(cfg, name) / "config.ini"
    current = config_file.read_text(encoding="utf-8").splitlines()
    applied = set()
    result = []
    for line in current:
        key = line.split("=", 1)[0]
        if key in updates:
            result.append(f"{key}={updates[key]}")
            applied.add(key)
        else:
            result.append(line)
    for key, value in updates.items():
        if key not in applied:
            result.append(f"{key}={value}")
    config_file.write_text("\n".join(result) + "\n", encoding="utf-8")


def clone(cfg: Config, source: str, target: str, fresh: bool = True) -> Path:
    """从已有 AVD 克隆出一台新实例。

    :param fresh: True 跳过 userdata-qemu.img 的复制，首启由 emulator 按
                  disk.dataPartition.size 自动重建（推荐，避免数 GB 磁盘写入风暴）。
                  False 完整复制数据分区，新实例启动后直接进入源实例状态。
    """
    if not exists(cfg, source):
        raise FileNotFoundError(f"源 AVD {source} 不存在")
    if exists(cfg, target):
        raise FileExistsError(f"目标 AVD {target} 已存在")
    src_dir = avd_dir(cfg, source)
    dst_dir = avd_dir(cfg, target)
    # 快照与 AVD 身份绑定，复制后引擎会判定不兼容，故始终排除
    patterns = ["*.lock", "*.lock.*", "snapshots", "cache.img", "*.pid"]
    if fresh:
        # 不复制数据分区：首启由引擎按系统镜像重建，省掉数 GB 顺序写
        patterns.append("userdata-qemu.img*")
    shutil.copytree(src_dir, dst_dir, ignore=shutil.ignore_patterns(*patterns))
    ini = ini_file(cfg, target)
    ini.write_text(
        "\n".join(
            [
                "avd.ini.encoding=UTF-8",
                f"path={dst_dir}",
                f"path.rel=avd/{target}.avd",
                "target=android-" + _target_api(cfg, target),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    update_config_key(cfg, target, {"AvdId": target, "avd.ini.displayname": target})
    return dst_dir


def _target_api(cfg: Config, name: str) -> str:
    config_file = avd_dir(cfg, name) / "config.ini"
    for line in config_file.read_text(encoding="utf-8").splitlines():
        if line.startswith("image.sysdir.1="):
            parts = line.split("=", 1)[1].split("/")
            if len(parts) > 1 and parts[0].startswith("system-images"):
                return parts[1].replace("android-", "")
    return str(cfg.data["api_level"])


def _rmtree_force(path: Path) -> None:
    """删除目录树，遇到只读属性先解除再重试，避免静默留下残留文件。"""

    def _onerror(func, target, _exc_info):
        try:
            os.chmod(target, stat.S_IWRITE)
            func(target)
        except OSError:
            pass

    shutil.rmtree(path, onerror=_onerror)


def delete(cfg: Config, name: str) -> None:
    for path in (avd_dir(cfg, name), ini_file(cfg, name)):
        if path.is_dir():
            for attempt in range(3):
                _rmtree_force(path)
                if not path.exists():
                    break
                time.sleep(1)
        elif path.is_file():
            path.unlink(missing_ok=True)


def disk_usage_gb(cfg: Config, name: str) -> float:
    total = 0
    for item in avd_dir(cfg, name).rglob("*"):
        if item.is_file():
            total += item.stat().st_size
    return round(total / (1024**3), 2)


def allocated_bytes(path: Path) -> int:
    """返回文件在磁盘上的实际占用（NTFS 稀疏/压缩后小于逻辑大小）。"""
    logical = path.stat().st_size
    if os.name != "nt":
        return logical
    try:
        kernel32 = ctypes.windll.kernel32
        kernel32.GetCompressedFileSizeW.restype = ctypes.c_ulong
        kernel32.GetCompressedFileSizeW.argtypes = [ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_ulong)]
        high = ctypes.c_ulong(0)
        low = kernel32.GetCompressedFileSizeW(str(path), ctypes.byref(high))
        value = (high.value << 32) | (low & 0xFFFFFFFF)
        return logical if value >= 0xFFFFFFFE else value
    except (AttributeError, OSError):
        return logical


def sparsify(path: Path) -> bool:
    """把预分配但内容为空的文件转成 NTFS 稀疏文件，回收物理空间。

    实测 emulator 在启动 3 秒内就会按 ``hw.ramSize`` 预分配
    ``snapshots/<name>/ram.img``，与是否保存快照无关；``-no-snapshot``
    场景下该文件内容全零，属纯占位浪费。置零后逻辑大小不变，emulator
    下次启动会复用同一文件而不再重新分配（实测 on_disk 保持 0MB）。
    """
    if os.name != "nt":
        return False
    size = path.stat().st_size
    if size <= 0:
        return True
    commands = (
        ["fsutil", "sparse", "setflag", str(path)],
        ["fsutil", "file", "setzerodata", "offset=0", f"length={size}", str(path)],
    )
    try:
        for cmd in commands:
            proc = subprocess.run(cmd, capture_output=True, creationflags=CREATE_NO_WINDOW)
            if proc.returncode != 0:
                return False
    except OSError:
        return False
    return True


# 快照里只有这两个文件按内存大小预分配，其余是可直接删除的辅助产物
_SNAPSHOT_RAM_FILES = ("ram.img", "ram.bin")


def slim(cfg: Config, name: str, keep_snapshot: bool = False, purge: bool = False) -> dict:
    """回收 AVD 目录中可重建的占用，返回回收明细。

    :param keep_snapshot: 为 True 时只清理 cache，完全不动快照（快速启动仍可用）。
    :param purge: 为 True 时直接删除快照目录，而不是原地稀疏化。
    """
    root = avd_dir(cfg, name)
    if not root.is_dir():
        raise FileNotFoundError(f"AVD {name} 不存在")

    freed = 0
    removed: list[str] = []
    skipped: list[str] = []
    sparsified: list[str] = []

    def _drop(path: Path, label: str) -> None:
        nonlocal freed
        size = allocated_bytes(path)
        try:
            path.unlink()
        except OSError:
            skipped.append(label)
            return
        freed += size
        removed.append(label)

    # 冷启动缓存：默认模式下可删，首启会重建。
    # 保留快照时不能删——快照引用了 cache 分区，删掉会让快照加载失败退回冷启动。
    if not keep_snapshot:
        for filename in ("cache.img", "cache.img.qcow2"):
            candidate = root / filename
            if candidate.is_file():
                _drop(candidate, filename)

    if keep_snapshot:
        return {"name": name, "freed_mb": round(freed / (1024**2), 1),
                "removed": removed, "sparsified": sparsified, "skipped": skipped}

    snapshots = root / "snapshots"
    if snapshots.is_dir():
        if purge:
            for path in sorted(snapshots.rglob("*")):
                if path.is_file():
                    _drop(path, f"snapshots/{path.relative_to(snapshots)}")
            shutil.rmtree(snapshots, ignore_errors=True)
        else:
            for path in sorted(snapshots.rglob("*")):
                if not path.is_file():
                    continue
                label = f"{path.parent.name}/{path.name}"
                if path.name in _SNAPSHOT_RAM_FILES:
                    size = allocated_bytes(path)
                    if size == 0:
                        continue
                    if sparsify(path):
                        freed += size
                        sparsified.append(label)
                    else:
                        # 稀疏化不可用（非 NTFS / fsutil 失败）时退化为删除
                        _drop(path, label)
                else:
                    _drop(path, label)
    return {
        "name": name,
        "freed_mb": round(freed / (1024**2), 1),
        "removed": removed,
        "sparsified": sparsified,
        "skipped": skipped,
    }


def memory_of(cfg: Config, name: str) -> dict:
    info = {"ram_mb": 0, "cores": 0, "resolution": "", "density": 0, "api": ""}
    config_file = avd_dir(cfg, name) / "config.ini"
    if not config_file.is_file():
        return info
    for line in config_file.read_text(encoding="utf-8").splitlines():
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        if key == "hw.ramSize":
            info["ram_mb"] = int(value)
        elif key == "hw.cpu.ncore":
            info["cores"] = int(value)
        elif key == "hw.lcd.width":
            info["width"] = int(value)
        elif key == "hw.lcd.height":
            info["height"] = int(value)
        elif key == "hw.lcd.density":
            info["density"] = int(value)
        elif key == "image.sysdir.1":
            parts = value.split("/")
            if len(parts) > 1:
                info["api"] = parts[1].replace("android-", "")
    if "width" in info and "height" in info:
        info["resolution"] = f"{info['width']}x{info['height']}"
    return info