"""冒烟测试：只覆盖不依赖模拟器与 adb 的核心逻辑。

运行：python -m unittest discover -s tests
"""
from __future__ import annotations

import tempfile
import threading
import time
import unittest
from pathlib import Path

from avm import avd, instance, profiles, store, web
from avm.config import Config
from avm.daemon import PRIORITY_HIGH, PRIORITY_LOW, PRIORITY_NORMAL, WriteLane
from avm.hostinfo import HostInfo, budget


def _cfg(root: str) -> Config:
    return Config({}, Path(root))


class WriteLaneTest(unittest.TestCase):
    def test_priority_order(self):
        lane = WriteLane()
        order: list[str] = []
        lane.acquire(PRIORITY_NORMAL, 5, "holder")
        workers = []
        for label, priority in (("low", PRIORITY_LOW), ("high", PRIORITY_HIGH), ("normal", PRIORITY_NORMAL)):
            def worker(label=label, priority=priority) -> None:
                lane.acquire(priority, 5, label)
                order.append(label)
                lane.release()

            thread = threading.Thread(target=worker)
            thread.start()
            workers.append(thread)
            time.sleep(0.05)  # 入队顺序与优先级故意不一致
        lane.release()
        for thread in workers:
            thread.join(5)
        self.assertEqual(order, ["high", "normal", "low"])

    def test_wait_timeout(self):
        lane = WriteLane()
        lane.acquire(PRIORITY_NORMAL, 5, "holder")
        errors: list[BaseException] = []

        def waiter() -> None:
            try:
                lane.acquire(PRIORITY_LOW, 0.2, "waiter")
                lane.release()
            except BaseException as exc:  # 记录超时后由主线程断言
                errors.append(exc)

        thread = threading.Thread(target=waiter)
        thread.start()
        thread.join(5)
        lane.release()
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], TimeoutError)
        self.assertFalse(lane.snapshot()["busy"])

    def test_reentrant(self):
        lane = WriteLane()
        with lane.hold(PRIORITY_NORMAL, 5, "outer"):
            with lane.hold(PRIORITY_LOW, 5, "inner"):
                self.assertTrue(lane.snapshot()["busy"])
        self.assertFalse(lane.snapshot()["busy"])


class BudgetTest(unittest.TestCase):
    def test_four_dims(self):
        host = HostInfo(logical_cores=16, ram_total_mb=65536, disk_free_gb=200, vram_total_mb=8192)
        plan = budget(host, {"reserve_ram_mb": 8192, "reserve_cores": 2}, 3072, 2, 6, vram_mb=64)
        self.assertEqual(plan["ram_budget_mb"], 57344)
        self.assertEqual(plan["by_ram"], 57344 // 3072)
        self.assertEqual(plan["by_cpu"], 14 // 2)
        # 磁盘预算扣除 20GB 安全线 + 50% 写入膨胀: (200-20) // (6*1.5) = 180 // 9 = 20
        self.assertEqual(plan["by_disk"], 20)
        self.assertEqual(plan["by_vram"], (8192 - 1024) // 64)
        self.assertEqual(
            plan["max_instances"],
            min(plan["by_ram"], plan["by_cpu"], plan["by_disk"], plan["by_vram"]),
        )
        # include_current 参数：已运行实例的 data_gb 要从磁盘预算里扣
        plan2 = budget(host, {}, 3072, 2, 6, include_current=3)
        # net = 200 - 20 - 3*6 = 162, by_disk = 162 // 9 = 18
        self.assertEqual(plan2["by_disk"], 18)

    def test_hard_cap_and_no_gpu(self):
        host = HostInfo(logical_cores=32, ram_total_mb=131072, disk_free_gb=500)
        plan = budget(host, {"reserve_ram_mb": 0, "reserve_cores": 0, "max_instances": 3},
                      2048, 2, 4)
        self.assertEqual(plan["max_instances"], 3)
        self.assertIsNone(plan["by_vram"])


class ProfilesTest(unittest.TestCase):
    def test_estimate_vram(self):
        self.assertEqual(
            profiles.estimate_vram_mb({"gpu_mode": "swiftshader_indirect", "width": 720, "height": 1600}), 0
        )
        pixels = 1080 * 2340
        self.assertEqual(
            profiles.estimate_vram_mb({"gpu_mode": "host", "width": 1080, "height": 2340}),
            max(48, round(pixels / 1_000_000 * 64)),
        )

    def test_resolve_overrides_win(self):
        host = HostInfo(logical_cores=16, ram_total_mb=32768, disk_free_gb=100)
        spec = profiles.resolve("compact", host, {"ram_mb": 2048, "cores": 2})
        self.assertEqual(spec["ram_mb"], 2048)
        self.assertEqual(spec["cores"], 2)
        self.assertEqual(spec["width"], profiles.PROFILES["compact"]["width"])
        for key in ("ram_mb", "cores", "width", "height", "density", "heap_mb", "data_gb"):
            self.assertIsInstance(spec[key], int)

    def test_resolve_for_count(self):
        host = HostInfo(logical_cores=16, ram_total_mb=65536, disk_free_gb=200)
        spec = profiles.resolve_for_count(
            "compact", host, {"reserve_ram_mb": 8192, "reserve_cores": 2}, 8
        )
        self.assertEqual(spec["ram_mb"], 7168)  # (65536-8192)/8 按 512 对齐
        self.assertEqual(spec["cores"], 1)      # (16-2)//8 至少 1 核
        with self.assertRaises(ValueError):
            profiles.resolve_for_count("compact", host, {}, 0)

    def test_unknown_profile(self):
        with self.assertRaises(ValueError):
            profiles.resolve("no-such-profile", HostInfo())


class SlimTest(unittest.TestCase):
    def _make_avd(self, cfg: Config, name: str) -> Path:
        root = cfg.avd_home / f"{name}.avd"
        (root / "snapshots" / "default_boot").mkdir(parents=True)
        (root / "snapshots" / "default_boot" / "ram.img").write_bytes(b"r" * (2 * 1024 * 1024))
        (root / "cache.img").write_bytes(b"c" * (512 * 1024))
        (root / "userdata-qemu.img").write_bytes(b"u" * 1024)
        return root

    def test_slim_removes_snapshots_and_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _cfg(tmp)
            root = self._make_avd(cfg, "t01")
            result = avd.slim(cfg, "t01")
            self.assertFalse((root / "cache.img").exists())
            # 用户数据必须保留，否则实例等于被重置
            self.assertTrue((root / "userdata-qemu.img").exists())
            self.assertIn("cache.img", result["removed"])
            self.assertGreater(result["freed_mb"], 0)

    def test_purge_deletes_snapshot_tree(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _cfg(tmp)
            root = self._make_avd(cfg, "t03")
            result = avd.slim(cfg, "t03", purge=True)
            self.assertFalse((root / "snapshots").exists())
            self.assertGreater(result["freed_mb"], 0)

    def test_keep_snapshot_does_not_touch_cache(self):
        # 快照引用 cache 分区，删掉会导致快照加载失败，因此保留快照时不应清理
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _cfg(tmp)
            root = self._make_avd(cfg, "t02")
            result = avd.slim(cfg, "t02", keep_snapshot=True)
            self.assertTrue((root / "snapshots" / "default_boot" / "ram.img").exists())
            self.assertTrue((root / "cache.img").exists())
            self.assertEqual(result["removed"], [])
            self.assertEqual(result["sparsified"], [])

    def test_slim_missing_avd_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _cfg(tmp)
            with self.assertRaises(FileNotFoundError):
                avd.slim(cfg, "no-such-avd")


class WebCommandTest(unittest.TestCase):
    """自然语言指令解析：只验证拆解结果，不启动服务器、不碰 adb。"""

    def setUp(self):
        self.devices = [
            {
                "index": index,
                "name": f"avm{index:02d}",
                "status": "running" if index <= 5 else "stopped",
            }
            for index in range(1, 11)
        ]

    def test_range_open_url(self):
        plan = web.parse_command("1-10号设备打开 https://example.com", self.devices)
        self.assertEqual(plan["action"], "open")
        self.assertEqual(plan["params"]["url"], "https://example.com")
        self.assertEqual(len(plan["targets"]), 10)

    def test_install_absolute_path(self):
        plan = web.parse_command(r"给1-3号安装 D:\app\test.apk", self.devices)
        self.assertEqual(plan["action"], "install")
        self.assertEqual(plan["params"]["apk"], r"D:\app\test.apk")
        self.assertEqual(plan["targets"], ["avm01", "avm02", "avm03"])

    def test_all_stop(self):
        plan = web.parse_command("全部停止", self.devices)
        self.assertEqual(plan["action"], "stop")
        self.assertEqual(len(plan["targets"]), 10)

    def test_number_list(self):
        plan = web.parse_command("1,3,5号截图", self.devices)
        self.assertEqual(plan["action"], "screenshot")
        self.assertEqual(plan["targets"], ["avm01", "avm03", "avm05"])

    def test_tap_coordinates(self):
        plan = web.parse_command("1号点击 540 1200", self.devices)
        self.assertEqual(plan["action"], "tap")
        self.assertEqual(plan["params"], {"x": 540, "y": 1200})

    def test_start_defaults_to_stopped_devices(self):
        plan = web.parse_command("启动", self.devices)
        self.assertEqual(plan["action"], "start")
        self.assertEqual(plan["targets"], [f"avm{index:02d}" for index in range(6, 11)])

    def test_unknown_command_returns_error(self):
        plan = web.parse_command("帮我把天气查一下", self.devices)
        self.assertIn("error", plan)


class HealthTest(unittest.TestCase):
    def test_apply_health_batch_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _cfg(tmp)
            store.put(cfg, "a", {"status": "running", "health_fail": 0})
            store.put(cfg, "b", {"status": "running", "health_fail": 2})
            changed = instance.apply_health(cfg, [
                {"name": "a", "state": "unreachable", "detail": "adb 超时"},
                {"name": "b", "state": "unreachable", "detail": "adb 超时"},
            ], threshold=3)
            records = store.load(cfg)["instances"]
            self.assertEqual(records["a"]["health_fail"], 1)
            self.assertEqual(records["b"]["health_fail"], 3)
            self.assertEqual(records["b"]["status"], "unhealthy")
            self.assertEqual(changed, ["b"])

            # 引导中不计故障
            instance.apply_health(cfg, [{"name": "a", "state": "booting", "detail": ""}])
            self.assertEqual(store.load(cfg)["instances"]["a"]["health_fail"], 0)

            # 恢复后回到 running
            changed = instance.apply_health(cfg, [{"name": "b", "state": "ok", "detail": ""}])
            record = store.load(cfg)["instances"]["b"]
            self.assertEqual((record["status"], record["health_fail"]), ("running", 0))
            self.assertEqual(changed, ["b"])

    def test_probe_reuses_given_record(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _cfg(tmp)
            # state.json 里没有这条记录：若实现回落到 store.get 会得到 missing
            result = instance.probe(cfg, "ghost", None, {"console_port": 5599, "pid": None})
            self.assertEqual(result["state"], "dead")


class SnapshotFailureTest(unittest.TestCase):
    def test_snapshot_failure(self):
        self.assertTrue(instance._snapshot_failure(
            "Failed to load snapshot 'default_boot': snapshot is not compatible"))
        self.assertFalse(instance._snapshot_failure("boot completed, no snapshot issue"))
        self.assertFalse(instance._snapshot_failure("incompatible skin"))


if __name__ == "__main__":
    unittest.main()