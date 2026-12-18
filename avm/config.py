"""配置加载与路径解析。"""
from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
CONFIG_FILENAME = "avm.json"

DEFAULT_CONFIG = {
    "sdk_root": "auto",
    "java_home": "auto",
    "avd_home": ".avm/avd",
    "api_level": 33,
    "image_tag": "google_apis",
    "abi": "x86_64",
    "emulator_args": [],
    "defaults": {
        "profile": "pixel_5",
        "headless": False,
        "gpu_mode": "auto",
        "snapshot": True,
        "boot_timeout": 600,
    },
    "limits": {
        "reserve_ram_mb": 8192,
        "reserve_cores": 2,
        "max_instances": 0,
    },
}


def _deep_merge(base: dict, override: dict) -> dict:
    out = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def find_sdk_root(value: str | None) -> Path | None:
    candidates: list[Path] = []
    if value and value != "auto":
        candidates.append(Path(value))
    for env_name in ("ANDROID_SDK_ROOT", "ANDROID_HOME"):
        env_value = os.environ.get(env_name)
        if env_value:
            candidates.append(Path(env_value))
    local_appdata = os.environ.get("LOCALAPPDATA")
    if local_appdata:
        candidates.append(Path(local_appdata) / "Android" / "Sdk")
    candidates.append(Path.home() / "AppData" / "Local" / "Android" / "Sdk")
    for candidate in candidates:
        try:
            if (candidate / "emulator" / "emulator.exe").is_file():
                return candidate.resolve()
        except OSError:
            continue
    return None


class Config:
    def __init__(self, data: dict | None = None, root: Path = PROJECT_ROOT):
        self.root = root
        self.path = root / CONFIG_FILENAME
        self.data = _deep_merge(DEFAULT_CONFIG, data or {})
        self.sdk_root = find_sdk_root(self.data.get("sdk_root"))
        avd_home = Path(self.data["avd_home"])
        self.avd_home = avd_home if avd_home.is_absolute() else (root / avd_home)
        self.avd_home.mkdir(parents=True, exist_ok=True)
        self.log_dir = self.avd_home / "logs"
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.state_file = self.avd_home / "state.json"

    @property
    def defaults(self) -> dict:
        return self.data["defaults"]

    @property
    def emulator_args(self) -> list[str]:
        """追加到 emulator 命令行的参数（特性开关、加速选项等）。"""
        return [str(arg) for arg in self.data.get("emulator_args") or []]

    @property
    def limits(self) -> dict:
        return self.data["limits"]

    @property
    def emulator(self) -> Path:
        if not self.sdk_root:
            raise SystemExit("未找到 Android SDK，请在 avm.json 中配置 sdk_root")
        return self.sdk_root / "emulator" / "emulator.exe"

    @property
    def adb(self) -> Path:
        if self.sdk_root:
            sdk_adb = self.sdk_root / "platform-tools" / "adb.exe"
            if sdk_adb.is_file():
                return sdk_adb
        path_adb = shutil.which("adb")
        if path_adb:
            return Path(path_adb)
        raise SystemExit("未找到 adb.exe，请安装 Android SDK platform-tools")

    @property
    def image_sysdir(self) -> str:
        return f"system-images/android-{self.data['api_level']}/{self.data['image_tag']}/{self.data['abi']}"

    def save_default_file(self) -> Path:
        if not self.path.exists():
            self.path.write_text(
                json.dumps(DEFAULT_CONFIG, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
        return self.path


def load_config(root: Path = PROJECT_ROOT) -> Config:
    data: dict = {}
    path = root / CONFIG_FILENAME
    if path.exists():
        data = json.loads(path.read_text(encoding="utf-8"))
    return Config(data, root)