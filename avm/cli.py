"""avm 命令行入口实现。

模块按命令懒导入：`tap` / `swipe` / `shell` / `adb` / `batch` / `logs` 这类高频短命令
不再连带加载 metrics（ctypes 原生采样）与 hostinfo（硬件探测）等重模块。
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

from .config import Config, load_config
from .errors import AvmError, EnvError, RuntimeFailure

NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,39}$")


def _setup_stdout() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass


def _require_name(name: str) -> str:
    if not NAME_RE.match(name):
        raise SystemExit("实例名只能包含字母、数字、点、下划线和短横线，且以字母或数字开头（最长 40）")
    return name


def _host(cfg: Config, refresh: bool = False):
    from . import hostinfo

    return hostinfo.probe(
        cfg.emulator, cfg.avd_home, cfg.avd_home / "host.json", use_cache=not refresh
    )


def _print_table(headers: list[str], rows: list[list[str]]) -> None:
    widths = [len(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(str(cell)))
    print("  ".join(h.ljust(widths[i]) for i, h in enumerate(headers)))
    print("  ".join("-" * widths[i] for i in range(len(headers))))
    for row in rows:
        print("  ".join(str(cell).ljust(widths[i]) for i, cell in enumerate(row)))


def cmd_init(args: argparse.Namespace) -> int:
    cfg = load_config()
    path = cfg.save_default_file()
    print(f"配置文件: {path}")
    if cfg.sdk_root:
        print(f"检测到 SDK: {cfg.sdk_root}")
    else:
        print("未检测到 Android SDK，请安装后重试或在 avm.json 填写 sdk_root")
    print(f"AVD 目录: {cfg.avd_home}")
    return 0


def cmd_host(args: argparse.Namespace) -> int:
    from . import hostinfo, profiles

    cfg = load_config()
    host = _host(cfg, refresh=getattr(args, "refresh", False))
    spec = profiles.resolve(cfg.defaults["profile"], host)
    plan = hostinfo.budget(
        host, cfg.limits, spec["ram_mb"], spec["cores"], spec["data_gb"],
        vram_mb=profiles.estimate_vram_mb(spec),
    )
    if args.json:
        print(json.dumps({"host": host.to_dict(), "suggested": spec, "budget": plan},
                         ensure_ascii=False, indent=2))
        return 0

    print(f"CPU: {host.cpu_name}")
    print(f"核心: {host.physical_cores} 物理 / {host.logical_cores} 逻辑")
    print(f"内存: {host.ram_total_mb} MB 总量 / {host.ram_avail_mb} MB 可用")
    print(f"GPU: {', '.join(host.gpus) if host.gpus else '未检测到'}"
          f"（物理 GPU: {'有' if hostinfo.has_physical_gpu(host.gpus) else '无'}）")
    print(f"会话: {'远程' if hostinfo.is_remote_session() else '本地'}"
          f"  虚拟化: Hyper-V={'是' if host.hypervisor_present else '否'} "
          f"加速={'可用' if host.accel_ok else '不可用'}")
    print(f"磁盘可用: {host.disk_free_gb} GB（{cfg.avd_home}）")
    print()
    print(f"默认画像 {cfg.defaults['profile']} 自动推算: "
          f"{spec['width']}x{spec['height']}@{spec['density']}dpi, "
          f"{spec['ram_mb']}MB 内存, {spec['cores']} 核, {spec['data_gb']}GB 数据分区")
    print(f"按此规格最多可并行: {plan['max_instances']} 个实例 "
          f"(内存上限 {plan['by_ram']}, CPU 上限 {plan['by_cpu']}, 磁盘上限 {plan['by_disk']})")
    if not host.accel_ok:
        print("警告: 硬件加速不可用，实例将极慢；请检查 WHPX/Hyper-V 与 BIOS 虚拟化")
    return 0


def cmd_plan(args: argparse.Namespace) -> int:
    from . import hostinfo, profiles

    cfg = load_config()
    host = _host(cfg)
    overrides = {
        "ram_mb": args.ram,
        "cores": args.cores,
        "width": args.width,
        "height": args.height,
        "density": args.density,
        "data_gb": args.disk,
        "gpu_mode": args.gpu,
    }
    profile = args.profile or cfg.defaults["profile"]
    try:
        if args.count:
            # 按目标开数均分资源，比「宿主总量 6%」的启发式更贴近实际多开场景
            spec = profiles.resolve_for_count(profile, host, cfg.limits, args.count, overrides)
        else:
            spec = profiles.resolve(profile, host, overrides)
    except ValueError as exc:
        raise SystemExit(str(exc))
    vram_mb = profiles.estimate_vram_mb(spec)
    plan = hostinfo.budget(host, cfg.limits, spec["ram_mb"], spec["cores"], spec["data_gb"],
                           vram_mb=vram_mb)
    print(json.dumps({"hardware": spec, "vram_mb": vram_mb, "target_count": args.count,
                      "budget": plan}, ensure_ascii=False, indent=2))
    return 0


def cmd_create(args: argparse.Namespace) -> int:
    from . import avd, events, hostinfo, instance, profiles, store

    cfg = load_config()
    name = _require_name(args.name)
    if avd.exists(cfg, name):
        raise SystemExit(f"AVD {name} 已存在")

    try:
        spec = profiles.preset(args.preset) if args.preset else {}
    except ValueError as exc:
        raise SystemExit(str(exc))

    api = args.api or spec.get("api") or int(cfg.data["api_level"])
    tag = args.tag or spec.get("tag") or str(cfg.data["image_tag"])
    abi = args.abi or str(cfg.data["abi"])
    if not avd.image_installed(cfg, api, tag, abi):
        raise SystemExit(
            f"系统镜像未安装: android-{api};{tag};{abi}\n"
            f"请执行: python avm.py image-install --api {api} --tag {tag} --abi {abi}"
        )

    host = _host(cfg)
    overrides = {
        "ram_mb": args.ram,
        "cores": args.cores,
        "width": args.width,
        "height": args.height,
        "density": args.density,
        "data_gb": args.disk,
        "gpu_mode": args.gpu,
    }
    for key in overrides:
        if overrides[key] is None and key in spec:
            overrides[key] = spec[key]
    try:
        hardware = profiles.resolve(args.profile or spec.get("profile") or cfg.defaults["profile"], host, overrides)
    except ValueError as exc:
        raise SystemExit(str(exc))

    ok, detail = hostinfo.disk_guard(cfg.avd_home)
    if not ok:
        raise EnvError(detail)

    avd.create(cfg, name, hardware, api, tag, abi, snapshot=cfg.defaults["snapshot"])
    record = {
        "name": name,
        "avd_name": name,
        "hardware": hardware,
        "api": api,
        "tag": tag,
        "abi": abi,
        "has_gpu": hostinfo.has_physical_gpu(host.gpus),
        "console_port": None,
        "adb_serial": None,
        "pid": None,
        "status": "created",
        "headless": args.headless if args.headless is not None else spec.get("headless", cfg.defaults["headless"]),
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "log": str(instance.log_path(cfg, name)),
    }
    store.put(cfg, name, record)
    events.log(cfg, name, "create", tag=tag, ram=hardware["ram_mb"], cores=hardware["cores"])

    plan = hostinfo.budget(host, cfg.limits, hardware["ram_mb"], hardware["cores"],
                           hardware["data_gb"], vram_mb=profiles.estimate_vram_mb(hardware))
    print(f"已创建 AVD: {avd.avd_dir(cfg, name)}")
    print(f"硬件: {hardware['width']}x{hardware['height']}@{hardware['density']}dpi, "
          f"{hardware['ram_mb']}MB, {hardware['cores']}核, 数据分区 {hardware['data_gb']}GB, "
          f"gpu={hardware['gpu_mode']}")
    print(f"镜像: android-{api};{tag};{abi}")
    print(f"本机按该规格最多可并行 {plan['max_instances']} 个实例")
    print(f"下一步: python avm.py start {name}")
    return 0


def cmd_start(args: argparse.Namespace) -> int:
    from . import instance

    cfg = load_config()
    instance.start(
        cfg,
        _require_name(args.name),
        headless=args.headless,
        writable_system=args.writable_system,
        snapshot=not args.no_snapshot,
        wait=not args.no_wait,
        timeout=args.timeout,
        extra_args=args.extra_arg or None,
        gpu=args.gpu,
        pin=args.pin,
    )
    return 0


def cmd_stop(args: argparse.Namespace) -> int:
    from . import avd, instance

    cfg = load_config()
    name = _require_name(args.name)
    instance.stop(cfg, name, force=args.force)
    if getattr(args, "slim", False):
        result = avd.slim(cfg, name, keep_snapshot=False)
        print(_slim_line(result))
    return 0


def _slim_line(result: dict) -> str:
    parts = []
    if result["sparsified"]:
        parts.append(f"稀疏化 {', '.join(result['sparsified'])}")
    if result["removed"]:
        parts.append(f"删除 {', '.join(result['removed'])}")
    detail = "；".join(parts) or "无可清理项"
    return f"{result['name']}: 回收 {result['freed_mb']:.1f} MB（{detail}）"


def cmd_slim(args: argparse.Namespace) -> int:
    from . import avd, instance

    cfg = load_config()
    if args.all:
        names = sorted(p.name[: -len(".avd")] for p in cfg.avd_home.glob("*.avd") if p.is_dir())
    else:
        if not args.names:
            raise SystemExit("用法: python avm.py slim <实例名...> | --all [--keep-snapshot|--purge]")
        names = [_require_name(name) for name in args.names]
    if not names:
        print("没有可清理的实例")
        return 0

    total = 0.0
    blocked: list[str] = []
    for name in names:
        if args.skip_running and instance.is_running(cfg, name):
            blocked.append(name)
            continue
        try:
            result = avd.slim(cfg, name, keep_snapshot=args.keep_snapshot, purge=args.purge)
        except FileNotFoundError as exc:
            print(f"  {name}: {exc}")
            continue
        total += result["freed_mb"]
        print(f"  {_slim_line(result)}")
        if result["skipped"]:
            blocked.append(name)
            print(f"    跳过（占用中）: {', '.join(result['skipped'])}")

    print(f"\n合计回收 {total / 1024:.2f} GB / {total:.0f} MB")
    if blocked:
        print(f"以下实例仍在运行或文件被占用，未完全清理: {', '.join(blocked)}")
    if args.keep_snapshot:
        print("提示: 保留快照模式不清理缓存（快照引用 cache 分区，删掉会导致快照不可用）"
              "；如需回收空间请去掉 --keep-snapshot")
    elif not args.purge:
        print("提示: 已删除快速启动快照，下次启动为冷启动（实测约 62s）；要保留快速启动请加 --keep-snapshot")
    elif args.purge:
        print("提示: 已删除快照目录，下次启动为冷启动（实测 atd-2g 约 65s）")
    return 0


def cmd_restart(args: argparse.Namespace) -> int:
    from . import instance

    cfg = load_config()
    name = _require_name(args.name)
    if instance.is_running(cfg, name):
        instance.stop(cfg, name, force=args.force)
    instance.start(cfg, name, headless=args.headless, wait=not args.no_wait,
                   timeout=args.timeout, extra_args=args.extra_arg or None, gpu=args.gpu, pin=args.pin)
    return 0


def cmd_delete(args: argparse.Namespace) -> int:
    from . import avd, instance, store

    cfg = load_config()
    targets: list[str] = []
    for name in [_require_name(item) for item in args.names]:
        record = store.get(cfg, name)
        if record is None and not avd.exists(cfg, name):
            print(f"实例 {name} 不存在，跳过")
            continue
        targets.append(name)
    if not targets:
        raise SystemExit("没有可删除的实例")

    running = [name for name in targets if instance.is_running(cfg, name)]
    if not args.yes:
        scope = f"{len(targets)} 个实例（{', '.join(targets)}）"
        if running:
            scope += f"，其中运行中的 {', '.join(running)} 会先被强制停止"
        try:
            answer = input(f"确认删除 {scope} 及其全部数据? [y/N] ").strip().lower()
        except EOFError:
            answer = ""
        if answer not in ("y", "yes"):
            print("已取消")
            return 1

    for name in running:
        instance.stop(cfg, name, force=True)
    for name in targets:
        avd.delete(cfg, name)
        store.remove(cfg, name)
        print(f"已删除 {name}")
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    from . import instance

    cfg = load_config()
    state = instance.reconcile(cfg)
    rows = []
    for name, record in sorted(state["instances"].items()):
        hardware = record.get("hardware", {})
        status = record.get("status", "unknown")
        rows.append(
            [
                name,
                status,
                record.get("adb_serial") or "-",
                str(hardware.get("ram_mb", "-")),
                str(hardware.get("cores", "-")),
                f"{hardware.get('width', '?')}x{hardware.get('height', '?')}",
                str(record.get("api", "-")),
                "yes" if record.get("headless") else "no",
            ]
        )
    if args.json:
        print(json.dumps(state["instances"], ensure_ascii=False, indent=2))
        return 0
    if not rows:
        print("暂无实例，执行: python avm.py create <名字>")
        return 0
    _print_table(["NAME", "STATUS", "SERIAL", "RAM", "CORES", "RES", "API", "HEADLESS"], rows)
    print(f"\n共 {len(rows)} 个，AVD 目录: {cfg.avd_home}")
    return 0


def cmd_info(args: argparse.Namespace) -> int:
    from . import avd, instance

    cfg = load_config()
    name = _require_name(args.name)
    record = instance.record_for(cfg, name)
    info = avd.memory_of(cfg, name)
    record = dict(record)
    record["avd_dir"] = str(avd.avd_dir(cfg, name))
    record["disk_gb"] = avd.disk_usage_gb(cfg, name)
    record["config"] = info
    if args.json:
        print(json.dumps(record, ensure_ascii=False, indent=2))
        return 0
    print(f"实例: {name}")
    print(f"状态: {record.get('status')}  serial={record.get('adb_serial') or '-'}  "
          f"pid={record.get('pid') or '-'}")
    print(f"硬件: {info.get('resolution') or '-'} @{info.get('density')}dpi, "
          f"{info.get('ram_mb')}MB, {info.get('cores')}核, 数据分区 {record['hardware'].get('data_gb')}GB")
    print(f"镜像: android-{record.get('api')};{record.get('tag')};{record.get('abi')}")
    print(f"AVD: {record['avd_dir']}  占用 {record['disk_gb']} GB")
    print(f"日志: {record.get('log')}")
    return 0


def cmd_clone(args: argparse.Namespace) -> int:
    from . import avd, events, instance, store

    cfg = load_config()
    source = _require_name(args.source)
    target = _require_name(args.target)
    if instance.is_running(cfg, source):
        raise SystemExit(f"请先停止 {source} 再克隆")
    avd.clone(cfg, source, target, fresh=not args.copy_data)
    record = store.get(cfg, source) or {"hardware": {}, "api": cfg.data["api_level"]}
    clone_record = dict(record)
    clone_record.update(
        {
            "name": target,
            "avd_name": target,
            "console_port": None,
            "adb_serial": None,
            "pid": None,
            "status": "created",
            "created_at": datetime.now().isoformat(timespec="seconds"),
            "log": str(instance.log_path(cfg, target)),
        }
    )
    clone_record.pop("booted_at", None)
    store.put(cfg, target, clone_record)
    events.log(cfg, target, "clone", source=source, fresh=not args.copy_data)
    suffix = "" if args.copy_data else "（不复制数据分区，首启重建）"
    print(f"已克隆 {source} -> {target}{suffix}")
    return 0


def cmd_up(args: argparse.Namespace) -> int:
    from . import avd, hostinfo, instance, profiles

    cfg = load_config()
    try:
        spec = profiles.preset(args.preset) if args.preset else None
    except ValueError as exc:
        raise SystemExit(str(exc))
    prefix = args.prefix or "avm"
    names = [f"{prefix}{i:02d}" for i in range(1, args.count + 1)]

    failures: dict[str, str] = {}
    if spec:
        # 批量 up 前禁用缓存、实时探测资源，phase1 的 probe 结果可能已经过时
        host = _host(cfg, refresh=True)
        overrides = {k: spec[k] for k in
                     ("ram_mb", "cores", "width", "height", "density", "heap_mb", "data_gb", "gpu_mode")
                     if k in spec}
        hardware = profiles.resolve(spec["profile"], host, overrides)
        # 当前已有多少实例在占用磁盘，要从预算里扣掉
        reconcile = instance.reconcile(cfg)
        running_count = sum(1 for _, state in reconcile["instances"].items()
                            if state.get("status") == "running")
        plan = hostinfo.budget(
            host, cfg.limits,
            hardware["ram_mb"], hardware["cores"], hardware["data_gb"],
            vram_mb=profiles.estimate_vram_mb(hardware),
            include_current=running_count,
        )
        # 硬拒绝：磁盘批量预检查不通过直接返回 1，防止系统卡死
        # （内存/CPU 超预算只警告，因为 OS 会 OOM kill 进程而不是整机卡死）
        ok, detail = hostinfo.disk_guard_batch(
            cfg.avd_home, args.count, hardware["data_gb"],
            min_free_gb=float(cfg.limits.get("reserve_disk_gb", 20.0)),
        )
        if not ok:
            print(f"错误: {detail}")
            print(f"  当前磁盘 {host.disk_free_gb:.1f} GB，启动 {args.count} 台需要额外预留 "
                  f"{args.count * hardware['data_gb'] * (1 + hostinfo.DISK_WRITE_BLOAT):.1f} GB 写入膨胀")
            print(f"  预算: RAM {plan['by_ram']} 台 / CPU {plan['by_cpu']} 台 / 磁盘 {plan['by_disk']} 台")
            return 1
        if args.count > plan["max_instances"]:
            print(f"警告: {args.count} 开超过本机预算 {plan['max_instances']} 开，可能出现内存或显存不足")
        missing = [name for name in names if not avd.exists(cfg, name)]
        if missing:
            def _create(name: str) -> None:
                try:
                    cmd_create(argparse.Namespace(
                        name=name, preset=args.preset, profile=None, ram=None, cores=None,
                        width=None, height=None, density=None, disk=None, gpu=None,
                        api=None, tag=None, abi=None, headless=None,
                    ))
                except BaseException as exc:  # SystemExit 也要收敛成单实例失败
                    failures[name] = str(exc).splitlines()[0] if str(exc) else "创建失败"

            # 创建阶段并行：每台只写自己的 AVD 目录，state 写入本身有文件锁
            with ThreadPoolExecutor(max_workers=min(len(missing), args.workers)) as pool:
                list(pool.map(_create, missing))

    creatable = [name for name in names if name not in failures]
    started_at = time.time()

    def _start(name: str) -> None:
        try:
            instance.start(cfg, name, wait=True, timeout=args.timeout, pin=args.pin)
        except BaseException as exc:
            failures[name] = str(exc).splitlines()[0] if str(exc) else "启动失败"

    # start 阶段并行度安全收紧：
    #   emulator 启动期间每台要吃 cores 核 + 磁盘写入 data_gb 分区，
    #   设 workers = min(用户指定, 总核数 / max(2, 单台核数), 8)
    #   8 是磁盘 IO 安全上限——再多 qemu 同时膨胀 userdata 会把 IO queue 打爆
    hw_cores = (hardware or {}).get("cores", 2) if spec else 2
    safe_workers = min(args.workers, max(1, host.logical_cores // max(2, hw_cores)), 8)
    print(f"启动并行度: {safe_workers}（用户 {args.workers}，CPU {host.logical_cores} 核 / 单台 {hw_cores} 核）")
    with ThreadPoolExecutor(max_workers=min(len(creatable), safe_workers)) as pool:
        list(pool.map(_start, creatable))

    print(f"\n并行启动完成: 成功 {len(names) - len(failures)}/{len(names)}，"
          f"耗时 {time.time() - started_at:.1f}s", flush=True)
    for name, reason in failures.items():
        print(f"  {name}: {reason}")
    return 0 if not failures else 1


def cmd_down(args: argparse.Namespace) -> int:
    from . import instance

    cfg = load_config()
    if args.names:
        names = [_require_name(name) for name in args.names]
    else:
        state = instance.reconcile(cfg)
        names = [name for name, _ in sorted(state["instances"].items())
                 if instance.is_running(cfg, name)]
    if not names:
        print("没有运行中的实例")
        return 0

    failures: dict[str, str] = {}
    started_at = time.time()

    def _stop(name: str) -> None:
        try:
            instance.stop(cfg, name, force=args.force)
        except BaseException as exc:
            failures[name] = str(exc).splitlines()[0] if str(exc) else "停止失败"

    with ThreadPoolExecutor(max_workers=min(len(names), args.workers)) as pool:
        list(pool.map(_stop, names))

    print(f"\n并行停止完成: {len(names) - len(failures)}/{len(names)}，"
          f"耗时 {time.time() - started_at:.1f}s")
    for name, reason in failures.items():
        print(f"  {name}: {reason}")
    return 0 if not failures else 1


def cmd_batch(args: argparse.Namespace) -> int:
    from . import adb

    cfg = load_config()
    record = _device(cfg, _require_name(args.name))
    if not args.cmd:
        raise SystemExit('用法: python avm.py batch <实例名> --cmd "input tap 10 20" --cmd "..."')
    proc = adb.shell_batch(cfg, record, args.cmd, timeout=args.timeout)
    sys.stdout.write(proc.stdout or "")
    sys.stderr.write(proc.stderr or "")
    return proc.returncode


def cmd_snapshot(args: argparse.Namespace) -> int:
    from . import adb, instance

    cfg = load_config()
    name = _require_name(args.name)
    record = instance.record_for(cfg, name)
    if not instance.is_running(cfg, name):
        raise SystemExit(f"实例 {name} 未运行，快照需要模拟器在线")
    serial_id = adb.serial(record)
    if args.action == "list":
        proc = adb.run(cfg, ["emu", "avd", "snapshot", "list"], serial_id, timeout=30)
        print((proc.stdout or proc.stderr).strip())
        return 0
    if not args.snapshot:
        raise SystemExit("save/load/delete 需要快照名")
    proc = adb.run(cfg, ["emu", "avd", "snapshot", args.action, args.snapshot], serial_id, timeout=120)
    output = (proc.stdout or "") + (proc.stderr or "")
    print(output.strip() or f"{args.action} {args.snapshot} 完成")
    return 0 if proc.returncode == 0 else 1


def _follow_log(path: Path, lines: int) -> int:
    """轮询日志增长输出增量；文件被清空/轮转重建时自动重新跟进。"""
    handle = None
    while handle is None:
        try:
            handle = path.open("r", encoding="utf-8", errors="replace")
        except OSError:
            time.sleep(0.3)
    try:
        if lines > 0:
            for line in handle.read().splitlines()[-lines:]:
                print(line)
        else:
            handle.seek(0, 2)
        print(f"--- 跟踪 {path}（Ctrl+C 退出）---", flush=True)
        position = handle.tell()
        idle = 0
        while True:
            try:
                size = path.stat().st_size
            except OSError:
                size = 0
            if size < position:
                # 日志轮转或截断：旧句柄已失效，重新打开并从头部读
                handle.close()
                handle = path.open("r", encoding="utf-8", errors="replace")
                position = 0
            chunk = handle.read()
            if chunk:
                sys.stdout.write(chunk)
                sys.stdout.flush()
                idle = 0
            else:
                idle += 1
            position = handle.tell()
            time.sleep(0.2 if chunk and idle < 5 else 0.5)
    except KeyboardInterrupt:
        print()
        return 0
    finally:
        handle.close()


def cmd_logs(args: argparse.Namespace) -> int:
    from . import instance

    cfg = load_config()
    name = _require_name(args.name)
    instance.record_for(cfg, name)
    if not getattr(args, "follow", False):
        print(instance.tail_log(cfg, name, args.lines))
        return 0
    return _follow_log(instance.log_path(cfg, name), args.lines)


def _device(cfg: Config, name: str) -> dict:
    from . import instance

    record = instance.record_for(cfg, name)
    if not instance.is_running(cfg, name):
        raise SystemExit(f"实例 {name} 未运行")
    return record


def cmd_adb(args: argparse.Namespace) -> int:
    from . import adb

    cfg = load_config()
    name = _require_name(args.name)
    record = _device(cfg, name)
    command = args.args
    if not command:
        raise SystemExit("用法: python avm.py adb <实例名> <adb 参数...>")
    proc = adb.run(cfg, command, adb.serial(record), timeout=600)
    sys.stdout.write(proc.stdout or "")
    sys.stderr.write(proc.stderr or "")
    return proc.returncode


def cmd_shell(args: argparse.Namespace) -> int:
    from . import adb

    cfg = load_config()
    name = _require_name(args.name)
    record = _device(cfg, name)
    if not args.command:
        raise SystemExit("用法: python avm.py shell <实例名> <命令...>")
    proc = adb.shell(cfg, record, args.command, timeout=600)
    sys.stdout.write(proc.stdout or "")
    sys.stderr.write(proc.stderr or "")
    return proc.returncode


def cmd_daemon(args: argparse.Namespace) -> int:
    from . import daemon

    cfg = load_config()
    running = daemon.is_running(cfg)
    if args.action == "status":
        if not running:
            print("守护进程未运行")
            return 0
        uptime = "-"
        try:
            started = datetime.fromisoformat(running["started_at"])
            uptime = f"{(datetime.now() - started).total_seconds() / 60:.0f} 分钟"
        except (KeyError, ValueError):
            pass
        heal = "开" if running.get("auto_heal") else "关"
        print(f"守护进程运行中 pid={running['pid']} port={running['port']} "
              f"已运行 {uptime} 处理命令 {running.get('calls', 0)} 次 "
              f"巡检 {running.get('heartbeat')}s 自愈 {heal}")
        lane = running.get("write") or {}
        busy = f"执行 {lane['current']}" if lane.get("busy") else "空闲"
        print(f"写通道: {busy}，排队 {lane.get('queue', 0)} 个请求")
        return 0
    if args.action == "stop":
        if not running:
            print("守护进程未运行")
            return 0
        daemon.request(cfg, {"op": "shutdown"}, timeout=5)
        print("已停止守护进程")
        return 0

    if running:
        print(f"守护进程已在运行 pid={running['pid']} port={running['port']}")
        return 0
    daemon.spawn(cfg, args.heartbeat, args.auto_heal)
    for _ in range(60):
        info = daemon.is_running(cfg)
        if info:
            print(f"守护进程已启动 pid={info['pid']} port={info['port']} "
                  f"heartbeat={args.heartbeat}s 自愈 {'开' if args.auto_heal else '关'}")
            return 0
        time.sleep(0.2)
    raise RuntimeFailure("守护进程启动超时")


def cmd_web(args: argparse.Namespace) -> int:
    from . import web

    return web.serve(load_config(), args.host, args.port)


def cmd_health(args: argparse.Namespace) -> int:
    from . import adb, events, instance, store

    cfg = load_config()
    state = instance.reconcile(cfg)
    records = state["instances"]
    names = args.names or [name for name, record in sorted(records.items())
                           if record.get("status") in ("running", "unhealthy")]
    if not names:
        print("没有运行中的实例")
        return 0

    sessions: dict[str, adb.ShellSession] = {}
    if args.sessions:
        for name in names:
            record = records.get(name)
            if record and instance.is_running(cfg, name):
                try:
                    sessions[name] = adb.ShellSession(cfg, adb.serial(record))
                except OSError:
                    pass

    try:
        while True:
            def probe_one(name: str) -> dict:
                session = sessions.get(name)
                # 复用对账得到的记录，避免每个实例再读一次 state.json
                result = instance.probe(cfg, name, session, records.get(name))
                if session is not None and result["state"] == "unreachable":
                    session.close()
                    sessions.pop(name, None)
                return result

            with ThreadPoolExecutor(max_workers=min(len(names), args.workers)) as pool:
                results = list(pool.map(probe_one, names))
            missing = [name for name in names if name not in sessions] if args.sessions else []
            for name in missing:
                record = store.get(cfg, name)
                if record and instance.is_running(cfg, name):
                    try:
                        sessions[name] = adb.ShellSession(cfg, adb.serial(record))
                    except OSError:
                        pass
            changed = instance.apply_health(cfg, results)
            stamp = datetime.now().strftime("%H:%M:%S")
            for item in results:
                print(f"[{stamp}] {item['name']:<10} {item['state']:<12} {item['detail']}")

            if args.auto_heal:
                for name in changed:
                    record = store.get(cfg, name)
                    if not record or record.get("status") != "unhealthy":
                        continue
                    print(f"自愈: 重启 {name}")
                    events.log(cfg, name, "heal", action="restart")
                    instance.stop(cfg, name, force=True)
                    try:
                        instance.start(cfg, name, wait=True, timeout=args.timeout)
                    except AvmError as exc:
                        print(f"  {name} 重启失败: {exc}")

            if not args.watch:
                break
            time.sleep(args.watch)
    finally:
        for session in sessions.values():
            session.close()
    return 0


def cmd_events(args: argparse.Namespace) -> int:
    from . import events

    cfg = load_config()
    rows = events.tail(cfg, args.tail)
    if not rows:
        print("暂无事件")
        return 0
    for row in rows:
        print(json.dumps(row, ensure_ascii=False))
    return 0


def cmd_screenshot(args: argparse.Namespace) -> int:
    from . import adb

    cfg = load_config()
    name = _require_name(args.name)
    record = _device(cfg, name)
    output = Path(args.output) if args.output else (
        cfg.root / "shots" / f"{name}-{datetime.now():%Y%m%d-%H%M%S}.png"
    )
    path = adb.screenshot(cfg, record, output)
    print(f"截图: {path} ({path.stat().st_size} bytes)")
    return 0


def cmd_tap(args: argparse.Namespace) -> int:
    from . import adb

    cfg = load_config()
    record = _device(cfg, _require_name(args.name))
    adb.tap(cfg, record, args.x, args.y)
    print(f"tap {args.x},{args.y}")
    return 0


def cmd_swipe(args: argparse.Namespace) -> int:
    from . import adb

    cfg = load_config()
    record = _device(cfg, _require_name(args.name))
    adb.swipe(cfg, record, args.x1, args.y1, args.x2, args.y2, args.duration)
    print(f"swipe {args.x1},{args.y1} -> {args.x2},{args.y2}")
    return 0


def cmd_text(args: argparse.Namespace) -> int:
    from . import adb

    cfg = load_config()
    record = _device(cfg, _require_name(args.name))
    adb.input_text(cfg, record, args.content)
    print("已输入文本")
    return 0


def cmd_key(args: argparse.Namespace) -> int:
    from . import adb

    cfg = load_config()
    record = _device(cfg, _require_name(args.name))
    adb.keyevent(cfg, record, args.key)
    print(f"keyevent {args.key}")
    return 0


def cmd_install(args: argparse.Namespace) -> int:
    from . import adb

    cfg = load_config()
    record = _device(cfg, _require_name(args.name))
    apk = Path(args.apk)
    if not apk.is_file():
        raise SystemExit(f"APK 不存在: {apk}")
    print(adb.install(cfg, record, apk).strip())
    return 0


def cmd_images(args: argparse.Namespace) -> int:
    from . import avd

    cfg = load_config()
    images = avd.list_images(cfg)
    if args.json:
        print(json.dumps(images, ensure_ascii=False, indent=2))
        return 0
    if not images:
        print("未安装任何系统镜像，执行: python avm.py image-install --api 33")
        return 0
    _print_table(
        ["API", "TAG", "ABI", "大小", "可用"],
        [[img["api"], img["tag"], img["abi"], f"{img.get('size_gb', 0):.2f} GB",
          "yes" if img["usable"] else "no"] for img in images],
    )
    print("\n系统镜像由所有实例共享一份；只在用某一档时，删除其余 tag 可回收对应空间")
    return 0


def cmd_image_install(args: argparse.Namespace) -> int:
    from . import sdk

    cfg = load_config()
    api = args.api or int(cfg.data["api_level"])
    tag = args.tag or str(cfg.data["image_tag"])
    abi = args.abi or str(cfg.data["abi"])
    print(f"安装系统镜像 android-{api};{tag};{abi}（首次下载约 1-2 GB）...")
    code = sdk.install_image(cfg, api, tag, abi)
    if code != 0:
        raise SystemExit(f"sdkmanager 退出码 {code}")
    print("镜像安装完成")
    return 0


def cmd_stats(args: argparse.Namespace) -> int:
    from . import instance, metrics

    cfg = load_config()
    state = instance.reconcile(cfg)
    names = args.names or [
        name
        for name, record in sorted(state["instances"].items())
        if record.get("status") == "running" and instance.is_running(cfg, name)
    ]
    roots: dict[str, int] = {}
    for name in names:
        record = instance.record_for(cfg, name)
        if not instance.is_running(cfg, name):
            print(f"跳过未运行实例 {name}")
            continue
        roots[name] = int(record.get("pid") or 0)
    if not roots:
        raise SystemExit("没有运行中的实例，先执行: python avm.py start <名字>")

    sampler = metrics.Sampler(roots, cfg.avd_home)
    sampler.sample()  # 建立基线，第一次没有 CPU 差值
    samples: list[dict] = []
    deadline = time.time() + args.duration
    while True:
        remaining = deadline - time.time()
        if remaining <= 0:
            break
        time.sleep(min(args.interval, remaining))
        snapshot = sampler.sample()
        samples.append(snapshot)
        if not args.json:
            mem_used_gb = (snapshot["mem_total_mb"] - snapshot["mem_avail_mb"]) / 1024
            parts = [
                f"{datetime.fromtimestamp(snapshot['ts']):%H:%M:%S}",
                f"CPU {snapshot['host_cpu_percent']:5.1f}%",
                f"MEM {mem_used_gb:5.1f}/{(snapshot['mem_total_mb'] / 1024):.1f}GB",
            ]
            gpu = snapshot.get("gpu")
            if gpu and gpu.get("util_percent") is not None:
                parts.append(f"GPU {gpu['util_percent']:5.1f}% "
                             f"{gpu.get('mem_used_mb', 0)}/{gpu.get('mem_total_mb', 0)}MB")
            for name, item in snapshot["instances"].items():
                parts.append(
                    f"{name}: {item['core_percent']:5.1f}%核 {item['rss_mb'] / 1024:.2f}GB"
                )
            print("  ".join(parts))

    if not samples:
        raise SystemExit("采样区间太短")

    def _avg(key: str, source: list[dict]) -> float:
        values = [s[key] for s in source if s[key] is not None]
        return round(sum(values) / len(values), 1) if values else 0.0

    summary = {
        "instances": len(roots),
        "samples": len(samples),
        "duration_s": round(samples[-1]["ts"] - samples[0]["ts"], 1),
        "host_cpu_avg_percent": _avg("host_cpu_percent", samples),
        "host_cpu_peak_percent": max(
            (s["host_cpu_percent"] for s in samples if s["host_cpu_percent"] is not None),
            default=0.0,
        ),
        "mem_used_gb": round(
            (samples[-1]["mem_total_mb"] - samples[-1]["mem_avail_mb"]) / 1024, 1
        ),
        "mem_avail_gb": round(samples[-1]["mem_avail_mb"] / 1024, 1),
        "per_instance": {},
    }
    gpu_utils = [s["gpu"]["util_percent"] for s in samples
                 if s.get("gpu") and s["gpu"].get("util_percent") is not None]
    if gpu_utils:
        last_gpu = samples[-1]["gpu"]
        summary["gpu_util_avg_percent"] = round(sum(gpu_utils) / len(gpu_utils), 1)
        summary["gpu_util_peak_percent"] = max(gpu_utils)
        summary["gpu_mem_used_mb"] = last_gpu.get("mem_used_mb")
        summary["gpu_mem_total_mb"] = last_gpu.get("mem_total_mb")
    for name in roots:
        core_values = [s["instances"][name]["core_percent"] for s in samples]
        rss_values = [s["instances"][name]["rss_mb"] for s in samples]
        summary["per_instance"][name] = {
            "core_percent_avg": round(sum(core_values) / len(core_values), 1),
            "rss_mb_avg": round(sum(rss_values) / len(rss_values), 0),
        }

    if args.json:
        print(json.dumps({"summary": summary, "samples": samples}, ensure_ascii=False, indent=2))
        return 0

    print()
    print(f"采样 {summary['samples']} 次 / {summary['duration_s']}s，实例 {summary['instances']} 台")
    print(f"宿主 CPU: 均值 {summary['host_cpu_avg_percent']}% 峰值 {summary['host_cpu_peak_percent']}%")
    print(f"内存: 已用 {summary['mem_used_gb']} GB，剩余 {summary['mem_avail_gb']} GB")
    if summary.get("gpu_util_avg_percent") is not None:
        print(f"GPU: 利用率均值 {summary['gpu_util_avg_percent']}% "
              f"峰值 {summary['gpu_util_peak_percent']}%，显存 {summary['gpu_mem_used_mb']} MB "
              f"/ {summary['gpu_mem_total_mb']} MB")
    else:
        print("GPU: 未检测到 nvidia-smi，跳过 GPU 采样")
    for name, item in summary["per_instance"].items():
        print(f"  {name}: 平均 {item['core_percent_avg']}% 单核 / 常驻 {item['rss_mb_avg']:.0f} MB")
    return 0


def cmd_wait(args: argparse.Namespace) -> int:
    from . import adb, instance

    cfg = load_config()
    name = _require_name(args.name)
    record = instance.record_for(cfg, name)
    if not instance.is_running(cfg, name):
        raise SystemExit(f"实例 {name} 未运行")
    timeout = args.timeout or int(cfg.defaults["boot_timeout"])
    if adb.wait_boot(cfg, record, timeout=timeout):
        print(f"{name} 已就绪")
        return 0
    raise SystemExit(f"{name} 等待超时")


def build_parser() -> argparse.ArgumentParser:
    from .profiles import PRESETS, PROFILES

    parser = argparse.ArgumentParser(
        prog="avm",
        description="Android 虚拟机管理器：硬件自配置 + 多开编排",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("init", help="生成默认 avm.json 并检查环境")
    p.set_defaults(func=cmd_init)

    p = sub.add_parser("host", help="探测宿主机硬件与可开实例数")
    p.add_argument("--json", action="store_true")
    p.add_argument("--refresh", action="store_true", help="跳过缓存重新探测")
    p.set_defaults(func=cmd_host)

    p = sub.add_parser("plan", help="预览实例硬件参数（不创建）")
    p.add_argument("--profile", help="设备画像: " + ", ".join(PROFILES))
    p.add_argument("--count", type=int, help="按目标开数反推单实例 RAM/核数")
    p.add_argument("--ram", type=int, help="内存 MB")
    p.add_argument("--cores", type=int, help="CPU 核心数")
    p.add_argument("--width", type=int)
    p.add_argument("--height", type=int)
    p.add_argument("--density", type=int, help="屏幕密度 dpi")
    p.add_argument("--disk", type=int, help="数据分区 GB")
    p.add_argument("--gpu", help="host / swiftshader_indirect / guest / auto")
    p.set_defaults(func=cmd_plan)

    p = sub.add_parser("create", help="创建实例（硬件自动配置）")
    p.add_argument("name")
    p.add_argument("--preset", help="预设组合: " + ", ".join(PRESETS))
    p.add_argument("--profile", help="设备画像: " + ", ".join(PROFILES))
    p.add_argument("--ram", type=int, help="内存 MB")
    p.add_argument("--cores", type=int, help="CPU 核心数")
    p.add_argument("--width", type=int)
    p.add_argument("--height", type=int)
    p.add_argument("--density", type=int)
    p.add_argument("--disk", type=int, help="数据分区 GB")
    p.add_argument("--gpu")
    p.add_argument("--api", type=int, help="Android API 级别，默认取配置")
    p.add_argument("--tag", help="镜像标签，默认 google_apis")
    p.add_argument("--abi", help="默认 x86_64")
    p.add_argument("--headless", action="store_true", default=None, help="创建后默认以无窗口启动")
    p.set_defaults(func=cmd_create)

    p = sub.add_parser("start", help="启动实例")
    p.add_argument("name")
    p.add_argument("--headless", action="store_true", help="无窗口（适合批量多开）")
    p.add_argument("--writable-system", action="store_true", help="允许 adb remount 写入系统")
    p.add_argument("--no-snapshot", action="store_true", help="冷启动，忽略快照")
    p.add_argument("--no-wait", action="store_true", help="不等待系统启动完成")
    p.add_argument("--timeout", type=int, help="启动等待秒数")
    p.add_argument("--extra-arg", action="append", help="追加给 emulator 的参数，可重复")
    p.add_argument("--gpu", help="覆盖本次启动的 GPU 模式: host / swiftshader_indirect / angle_indirect")
    p.add_argument("--pin", action="store_true", help="把该实例绑定到独占的 CPU 逻辑核")
    p.set_defaults(func=cmd_start)

    p = sub.add_parser("up", help="按数量并行启动（可自动创建 preset 实例）")
    p.add_argument("count", type=int)
    p.add_argument("--preset", help="预设组合: " + ", ".join(PRESETS))
    p.add_argument("--prefix", default="avm", help="实例名前缀，默认 avm")
    p.add_argument("--timeout", type=int, default=900, help="单台启动等待秒数")
    p.add_argument("--workers", type=int, default=16, help="并行度")
    p.add_argument("--pin", action="store_true", help="每个实例绑定独占 CPU 核")
    p.set_defaults(func=cmd_up)

    p = sub.add_parser("down", help="并行停止实例")
    p.add_argument("names", nargs="*", help="实例名，缺省为全部运行中实例")
    p.add_argument("--all", action="store_true", help="停止全部运行中实例（默认行为，显式写更清晰）")
    p.add_argument("--force", action="store_true")
    p.add_argument("--workers", type=int, default=16)
    p.set_defaults(func=cmd_down)

    p = sub.add_parser("stop", help="停止实例")
    p.add_argument("name")
    p.add_argument("--force", action="store_true")
    p.add_argument("--slim", action="store_true", help="停止后回收快照与缓存占用（每台约 2GB）")
    p.set_defaults(func=cmd_stop)

    p = sub.add_parser("slim", help="回收 AVD 中可重建的占用（快照占位 + 缓存）")
    p.add_argument("names", nargs="*")
    p.add_argument("--all", action="store_true", help="处理全部 AVD")
    p.add_argument("--keep-snapshot", action="store_true", help="保留快速启动快照，只清缓存")
    p.add_argument("--purge", action="store_true", help="删除整个快照目录（默认改为原地稀疏化）")
    p.add_argument("--skip-running", action="store_true", help="跳过正在运行的实例")
    p.set_defaults(func=cmd_slim)

    p = sub.add_parser("restart", help="重启实例")
    p.add_argument("name")
    p.add_argument("--headless", action="store_true")
    p.add_argument("--force", action="store_true")
    p.add_argument("--no-wait", action="store_true")
    p.add_argument("--timeout", type=int)
    p.add_argument("--extra-arg", action="append")
    p.add_argument("--gpu")
    p.add_argument("--pin", action="store_true")
    p.set_defaults(func=cmd_restart)

    p = sub.add_parser("delete", help="删除实例及数据（支持多个）")
    p.add_argument("names", nargs="+")
    p.add_argument("-y", "--yes", action="store_true")
    p.set_defaults(func=cmd_delete)

    p = sub.add_parser("list", help="列出实例及状态")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_list)

    p = sub.add_parser("info", help="查看实例详情")
    p.add_argument("name")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_info)

    p = sub.add_parser("clone", help="从已有实例克隆一台新机（默认跳过数据分区，首启重建）")
    p.add_argument("source")
    p.add_argument("target")
    p.add_argument("--copy-data", action="store_true",
                   help="完整复制源实例的数据分区，新实例启动后直接进入源实例状态（可能有数 GB 磁盘写入）")
    p.set_defaults(func=cmd_clone)

    p = sub.add_parser("snapshot", help="实例快照管理（需运行中）")
    p.add_argument("name")
    p.add_argument("action", choices=["save", "load", "list", "delete"])
    p.add_argument("snapshot", nargs="?")
    p.set_defaults(func=cmd_snapshot)

    p = sub.add_parser("logs", help="查看实例模拟器日志")
    p.add_argument("name")
    p.add_argument("-n", "--lines", type=int, default=40)
    p.add_argument("-f", "--follow", action="store_true", help="持续输出新增内容（Ctrl+C 退出）")
    p.set_defaults(func=cmd_logs)

    p = sub.add_parser("stats", help="采样宿主与实例性能指标")
    p.add_argument("names", nargs="*", help="实例名，缺省为全部运行中实例")
    p.add_argument("--interval", type=float, default=3.0, help="采样间隔秒")
    p.add_argument("--duration", type=int, default=30, help="采样总时长秒")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_stats)

    p = sub.add_parser("wait", help="等待实例启动完成")
    p.add_argument("name")
    p.add_argument("--timeout", type=int)
    p.set_defaults(func=cmd_wait)

    p = sub.add_parser("adb", help="透传 adb 命令")
    p.add_argument("name")
    p.add_argument("args", nargs=argparse.REMAINDER)
    p.set_defaults(func=cmd_adb)

    p = sub.add_parser("shell", help="在实例内执行 shell 命令")
    p.add_argument("name")
    p.add_argument("command", nargs=argparse.REMAINDER)
    p.set_defaults(func=cmd_shell)

    p = sub.add_parser("daemon", help="常驻守护进程（串行化命令 + 周期巡检）")
    p.add_argument("action", choices=["start", "stop", "status"])
    p.add_argument("--heartbeat", type=int, default=10, help="巡检间隔秒数，0 关闭")
    p.add_argument("--auto-heal", action="store_true", help="巡检发现故障自动重启")
    p.set_defaults(func=cmd_daemon)

    p = sub.add_parser("web", help="启动 Web 控制台（浏览器管理多开设备并批量下发指令）")
    p.add_argument("--host", default="127.0.0.1", help="监听地址，默认仅本机")
    p.add_argument("--port", type=int, default=8080, help="监听端口")
    p.set_defaults(func=cmd_web)

    p = sub.add_parser("health", help="实例健康检查（可循环与自愈）")
    p.add_argument("names", nargs="*")
    p.add_argument("--watch", type=int, default=0, help="循环间隔秒数，0 表示只查一次")
    p.add_argument("--workers", type=int, default=8)
    p.add_argument("--sessions", action="store_true", help="复用常驻 adb 会话")
    p.add_argument("--auto-heal", action="store_true", help="unhealthy 时自动重启")
    p.add_argument("--timeout", type=int, default=180, help="自愈重启等待秒数")
    p.set_defaults(func=cmd_health)

    p = sub.add_parser("events", help="查看生命周期事件")
    p.add_argument("--tail", type=int, default=20)
    p.set_defaults(func=cmd_events)

    p = sub.add_parser("batch", help="一次 adb 调用执行多条命令")
    p.add_argument("name")
    p.add_argument("--cmd", action="append", required=True, help="要执行的命令，可重复")
    p.add_argument("--timeout", type=int, default=120)
    p.set_defaults(func=cmd_batch)

    p = sub.add_parser("screenshot", help="截屏到 png")
    p.add_argument("name")
    p.add_argument("-o", "--output")
    p.set_defaults(func=cmd_screenshot)

    p = sub.add_parser("tap", help="点击坐标")
    p.add_argument("name")
    p.add_argument("x", type=int)
    p.add_argument("y", type=int)
    p.set_defaults(func=cmd_tap)

    p = sub.add_parser("swipe", help="滑动")
    p.add_argument("name")
    p.add_argument("x1", type=int)
    p.add_argument("y1", type=int)
    p.add_argument("x2", type=int)
    p.add_argument("y2", type=int)
    p.add_argument("--duration", type=int, default=300)
    p.set_defaults(func=cmd_swipe)

    p = sub.add_parser("text", help="输入文本")
    p.add_argument("name")
    p.add_argument("content")
    p.set_defaults(func=cmd_text)

    p = sub.add_parser("key", help="发送按键（如 HOME / BACK / 3）")
    p.add_argument("name")
    p.add_argument("key")
    p.set_defaults(func=cmd_key)

    p = sub.add_parser("install", help="安装 APK")
    p.add_argument("name")
    p.add_argument("apk")
    p.set_defaults(func=cmd_install)

    p = sub.add_parser("images", help="列出已安装系统镜像")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_images)

    p = sub.add_parser("image-install", help="下载并安装系统镜像")
    p.add_argument("--api", type=int)
    p.add_argument("--tag")
    p.add_argument("--abi")
    p.set_defaults(func=cmd_image_install)
    return parser


def _route_to_daemon(argv: list[str]) -> int | None:
    """守护进程在跑时把状态变更命令交给它串行执行。"""
    from . import runtime

    # 先用轻量的 runtime 判断是否需要路由：非路由命令（tap/shell 等）不导入 daemon
    if runtime.INTERNAL or not argv or argv[0] not in runtime.ROUTES:
        return None
    from . import daemon

    cfg = load_config()
    if not daemon.is_running(cfg):
        return None
    reply = daemon.request(cfg, {"op": "call", "argv": argv}, timeout=1800)
    if reply is None:
        return None
    out = reply.get("out") or ""
    if out:
        print(out, end="")
    if reply.get("error"):
        print(f"错误: {reply['error']}", file=sys.stderr)
    code = reply.get("code")
    return int(code) if code is not None else 0


def main(argv: list[str] | None = None) -> int:
    _setup_stdout()
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--local" in argv:
        argv = [arg for arg in argv if arg != "--local"]
        routed = None
    else:
        routed = _route_to_daemon(argv)
    if routed is not None:
        return routed
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except KeyboardInterrupt:
        print("\n已中断")
        return 130
    except AvmError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return exc.exit_code