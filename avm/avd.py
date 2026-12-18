"""AVD（Android 虚拟设备）文件生成与镜像探测。"""
from __future__ import annotations

import shutil
import time
from pathlib import Path

from .config import Config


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


def delete(cfg: Config, name: str) -> None:
    for path in (avd_dir(cfg, name), ini_file(cfg, name)):
        if path.is_dir():
            for attempt in range(3):
                shutil.rmtree(path, ignore_errors=True)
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