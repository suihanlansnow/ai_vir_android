"""Android SDK 工具链定位：sdkmanager / java / 系统镜像安装。"""
from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

CREATE_NO_WINDOW = 0x08000000


def _java_major(java: Path) -> int | None:
    try:
        proc = subprocess.run(
            [str(java), "-version"],
            capture_output=True,
            timeout=20,
            creationflags=CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    text = (proc.stderr or b"").decode("utf-8", errors="ignore") + (proc.stdout or b"").decode(
        "utf-8", errors="ignore"
    )
    match = re.search(r'version "(\d+)(?:\.(\d+))?', text)
    if not match:
        return None
    major = int(match.group(1))
    if major == 1 and match.group(2):
        return int(match.group(2))
    return major


def find_java(preferred: str | None = None) -> Path | None:
    candidates: list[Path] = []
    if preferred and preferred != "auto":
        candidates.append(Path(preferred) / "bin" / "java.exe")
    java_home = os.environ.get("JAVA_HOME")
    if java_home:
        candidates.append(Path(java_home) / "bin" / "java.exe")
    fixed = [
        Path(r"C:\Program Files\Android\Android Studio\jbr\bin\java.exe"),
        Path(r"C:\Program Files\Eclipse Adoptium"),
        Path(r"C:\Program Files\Java"),
        Path(r"C:\Program Files\Microsoft"),
        Path(r"D:\software\java"),
    ]
    for base in fixed:
        if base.is_file():
            candidates.append(base)
        elif base.is_dir():
            candidates.extend(sorted(base.glob("*/bin/java.exe")))
    seen: set[Path] = set()
    for candidate in candidates:
        if candidate in seen or not candidate.is_file():
            continue
        seen.add(candidate)
        version = _java_major(candidate)
        if version is not None and version >= 11:
            return candidate
    return None


def find_sdkmanager(sdk_root: Path | None) -> Path | None:
    if not sdk_root:
        return None
    latest = sdk_root / "cmdline-tools" / "latest" / "bin" / "sdkmanager.bat"
    if latest.is_file():
        return latest
    for candidate in sdk_root.glob("cmdline-tools/*/bin/sdkmanager.bat"):
        return candidate
    return None


def install_image(cfg, api: int, tag: str, abi: str) -> int:
    sdk_root = cfg.sdk_root
    if not sdk_root:
        raise SystemExit("未找到 Android SDK")
    sdkmanager = find_sdkmanager(sdk_root)
    if not sdkmanager:
        raise SystemExit("未找到 sdkmanager，请先安装 Android cmdline-tools")
    java = find_java(cfg.data.get("java_home"))
    if not java:
        raise SystemExit("未找到 JDK 11+（sdkmanager 运行所需），请配置 java_home")

    env = os.environ.copy()
    env["JAVA_HOME"] = str(java.parent.parent)
    env["ANDROID_SDK_ROOT"] = str(sdk_root)
    env["ANDROID_HOME"] = str(sdk_root)

    license_dir = sdk_root / "licenses"
    if not (license_dir / "android-sdk-license").is_file():
        subprocess.run(
            [str(sdkmanager), f"--sdk_root={sdk_root}", "--licenses"],
            input=("y\n" * 80).encode(),
            env=env,
            timeout=300,
        )

    package = f"system-images;android-{api};{tag};{abi}"
    proc = subprocess.run(
        [str(sdkmanager), f"--sdk_root={sdk_root}", package, "platform-tools"],
        env=env,
        timeout=7200,
    )
    return proc.returncode