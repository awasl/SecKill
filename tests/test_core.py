"""核心逻辑自测：不依赖浏览器，秒级跑完。

重点验证这些行为约束：
  * 中止信号能真正停下循环
  * 重试退避生效且次数有上限
  * 平台配置可按 YAML 加载、链接能自动识别
"""
from __future__ import annotations

import threading
import unittest.mock
import unittest
from datetime import datetime, timedelta, timezone

from seckill.adapters.base import BaseAdapter, StepInterrupted
from seckill.core.clock import Clock
from seckill.core.events import EventBus, EventKind
from seckill.core.executor import SeckillExecutor
from seckill.core.models import SeckillTask


class FakeAdapter(BaseAdapter):
    """永远失败的适配器，用来观察重试与中止行为。"""

    def __init__(self, bus: EventBus) -> None:
        super().__init__(
            {"platform": {"id": "fake", "name": "测试", "match": ["fake.com"]}}, bus
        )
        self.calls = 0

    def fire_dom(self, session, task):
        self.calls += 1
        return seckill_ok(False)


def seckill_ok(ok: bool):
    from seckill.core.models import OrderResult

    return OrderResult(ok, "dom", "模拟结果")


class ExecutorTest(unittest.TestCase):
    def setUp(self) -> None:
        self.bus = EventBus()
        self.clock = Clock()
        self.adapter = FakeAdapter(self.bus)

    def _executor(self, stop_event: threading.Event, **kw) -> SeckillExecutor:
        task = SeckillTask(platform="fake", url="https://fake.com/1", **kw)
        task.prefer_api = False
        return SeckillExecutor(self.adapter, None, task, self.bus, self.clock, stop_event)

    def test_retries_are_bounded(self) -> None:
        ex = self._executor(threading.Event(), max_attempts=5, timeout_seconds=60)
        result = ex.run()
        self.assertFalse(result.ok)
        self.assertEqual(self.adapter.calls, 5, "重试次数应当有硬上限")
        self.assertEqual(result.detail.get("reason"), "exhausted")

    def test_stop_actually_stops(self) -> None:
        """中止信号必须能停下循环。"""
        stop = threading.Event()
        stop.set()  # 一开始就要求停止
        ex = self._executor(stop, max_attempts=999, timeout_seconds=60)
        result = ex.run()
        self.assertEqual(self.adapter.calls, 0, "已请求停止就不该再发起尝试")
        self.assertEqual(result.detail.get("reason"), "user")

    def test_stop_during_backoff(self) -> None:
        stop = threading.Event()

        def arm_later() -> None:
            stop.set()

        threading.Timer(0.05, arm_later).start()
        ex = self._executor(stop, max_attempts=999, timeout_seconds=60)
        result = ex.run()
        self.assertLess(self.adapter.calls, 999, "应能在退避等待中被打断")
        self.assertEqual(result.detail.get("reason"), "user")


class AdapterTest(unittest.TestCase):
    def setUp(self) -> None:
        self.bus = EventBus()

    def test_steps_check_stop_signal(self) -> None:
        adapter = FakeAdapter(self.bus)
        adapter.bind_stop(lambda: True)
        with self.assertRaises(StepInterrupted):
            adapter.run_steps(None, [{"action": "sleep", "ms": 1}], None)

    def test_render_placeholders(self) -> None:
        adapter = FakeAdapter(self.bus)
        adapter.config["platform"]["sku_pattern"] = r"fake\.com/(\d+)"
        task = SeckillTask(platform="fake", url="https://fake.com/42", quantity=3)
        self.assertEqual(adapter.extract_sku(task.url), "42")
        self.assertEqual(adapter.render("https://x/{sku}/{quantity}", task), "https://x/42/3")


class ClockTest(unittest.TestCase):
    def test_offset_applied(self) -> None:
        clock = Clock()
        clock._offset = 5.0
        before = datetime.now(tz=timezone.utc)
        after = clock.now()
        self.assertGreaterEqual((after - before).total_seconds(), 4.5)

    def test_seconds_until(self) -> None:
        clock = Clock()
        clock._offset = 0.0
        target = clock.now() + timedelta(seconds=10)
        self.assertAlmostEqual(clock.seconds_until(target), 10, delta=0.5)

    def test_real_ntp_query_is_sane(self) -> None:
        """回归：报文解析曾把 Receive 小数部分当成 Transmit，产出负 6 年的偏差。"""
        from seckill.core.clock import _query_ntp

        try:
            offset, rtt = _query_ntp("ntp.aliyun.com", timeout=3)
        except OSError:
            self.skipTest("网络不可用")
        self.assertLess(abs(offset), 60, "与 NTP 服务器的偏差应在分钟级以内")
        self.assertLess(rtt, 2.0, "往返时延应在秒级以内")

    def test_plausible_filter_rejects_garbage(self) -> None:
        """离谱样本必须被拒收，避免污染时钟。"""
        from seckill.core.clock import _query_ntp

        with unittest.mock.patch("seckill.core.clock.struct.unpack") as bad_unpack:
            bad_unpack.return_value = (0, 4000000000)  # 模拟解析错位
            with self.assertRaises(ValueError):
                _query_ntp("ntp.aliyun.com", timeout=3)

    def test_query_ntp_resolves_dns_before_t0(self) -> None:
        """冷 DNS 解析耗时必须发生在打 t0 之前，不能混入去程造成虚假大偏移。"""
        import struct
        from seckill.core.clock import _NTP_DELTA, _query_ntp

        base_wall = 1_700_000_000.0
        wall_now = [base_wall]
        perf_now = [100.0]

        def slow_dns(*_args, **_kwargs):
            # 模拟冷 DNS 耗时 550ms
            wall_now[0] += 0.550
            perf_now[0] += 0.550
            return [(2, 2, 17, "", ("1.2.3.4", 123))]

        class FakeSocket:
            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

            def settimeout(self, _t):
                pass

            def sendto(self, _msg, addr):
                # 必须发送给已解析的 IP 而非域名
                assert addr == ("1.2.3.4", 123)
                # 模拟 14ms 去程
                wall_now[0] += 0.014
                perf_now[0] += 0.014

            def recvfrom(self, _size):
                server_ts = wall_now[0] + 0.003  # 真实偏差仅 +3ms
                sec = int(server_ts) + _NTP_DELTA
                frac = int((server_ts - int(server_ts)) * (2**32))
                # 模拟 14ms 回程
                wall_now[0] += 0.014
                perf_now[0] += 0.014
                pkt = bytearray(48)
                struct.pack_into("!II", pkt, 32, sec, frac)
                struct.pack_into("!II", pkt, 40, sec, frac)
                return bytes(pkt), ("1.2.3.4", 123)

        with unittest.mock.patch("seckill.core.clock.socket.getaddrinfo", side_effect=slow_dns), \
                unittest.mock.patch("seckill.core.clock.socket.socket", return_value=FakeSocket()), \
                unittest.mock.patch("seckill.core.clock.time.time", side_effect=lambda: wall_now[0]), \
                unittest.mock.patch("seckill.core.clock.time.perf_counter", side_effect=lambda: perf_now[0]):
            offset, rtt = _query_ntp("ntp.aliyun.com", timeout=1.5)

        self.assertAlmostEqual(offset * 1000, 3.0, delta=1.0)
        self.assertAlmostEqual(rtt * 1000, 28.0, delta=1.0)

    def test_sync_rejects_high_rtt_and_selects_min_rtt_across_sources(self) -> None:
        """首个源出现 578ms 高延迟虚偏时不能提前停止，应继续多源采样并按最小 RTT 择优。"""
        clock = Clock()
        responses = {
            "s1": [(0.279, 0.578), (0.240, 0.520)],
            "s2": [(0.004, 0.036), (0.002, 0.024)],
            "s3": [(0.003, 0.031), (0.003, 0.029)],
        }
        calls: list[str] = []

        def fake_query(server: str, timeout: float = 1.5):
            calls.append(server)
            return responses[server].pop(0)

        with unittest.mock.patch("seckill.core.clock._query_ntp", side_effect=fake_query):
            res = clock.sync(servers=("s1", "s2", "s3"), tries=2)

        self.assertTrue(res.ok)
        self.assertFalse(res.degraded)
        self.assertEqual(res.source, "s2")
        self.assertAlmostEqual(res.rtt_ms, 24.0, places=1)
        self.assertAlmostEqual(clock.offset_ms, 2.0, places=1)
        self.assertIn("s2", calls)
        self.assertIn("s3", calls)

    def test_sync_all_high_rtt_uses_conservative_local_clock_fallback(self) -> None:
        """全网高延迟且偏移落在往返不确定度内时，拒绝盲信并保守沿用本机时钟。"""
        clock = Clock()

        def fake_query(server: str, timeout: float = 1.5):
            return (0.279, 0.578) if server == "s1" else (0.310, 0.640)

        with unittest.mock.patch("seckill.core.clock._query_ntp", side_effect=fake_query), \
                unittest.mock.patch.object(clock, "_sync_http") as http_mock:
            res = clock.sync(servers=("s1", "s2"), tries=2)

        self.assertFalse(res.ok)
        self.assertTrue(res.degraded)
        self.assertEqual(clock.offset_ms, 0.0)
        self.assertFalse(clock.trusted)
        self.assertIn("高延迟", str(res))
        self.assertIn("本机时钟", str(res))
        http_mock.assert_not_called()

    def test_sync_all_high_rtt_keeps_previous_trusted_sync(self) -> None:
        """已有低延迟可信校时后，再遇全网高延迟时应保留旧偏移。"""
        clock = Clock()
        with unittest.mock.patch(
            "seckill.core.clock._query_ntp",
            side_effect=[(0.003, 0.028), (0.003, 0.026), (0.004, 0.032), (0.004, 0.030)],
        ):
            first = clock.sync(servers=("s1", "s2"), tries=2)
        self.assertTrue(first.ok)
        self.assertAlmostEqual(clock.offset_ms, 3.0, places=1)

        with unittest.mock.patch("seckill.core.clock._query_ntp", return_value=(0.279, 0.578)):
            second = clock.sync(servers=("s1", "s2"), tries=2)

        self.assertTrue(second.ok)
        self.assertTrue(second.degraded)
        self.assertEqual(second.source, "s1")
        self.assertAlmostEqual(clock.offset_ms, 3.0, places=1)

    def test_apply_resync_prefer_better_rules(self) -> None:
        """静默复校只采信更低 RTT 或过期后的低延迟可信样本，拒收高延迟或更差样本。"""
        from seckill.core.clock import SyncResult

        clock = Clock()
        # 初始未校时：接受可信低延迟样本
        ok, delta = clock.apply_resync(SyncResult(True, 5.0, "s1", 30.0, "ok"), prefer_better=True)
        self.assertTrue(ok)
        self.assertAlmostEqual(delta, 0.005, places=6)
        # 拒收降级/高延迟样本
        ok, _ = clock.apply_resync(
            SyncResult(True, 279.0, "s1", 578.0, "high", degraded=True), prefer_better=True
        )
        self.assertFalse(ok)
        # 新鲜期（<3 分钟）拒收更高 RTT 样本
        ok, _ = clock.apply_resync(SyncResult(True, 10.0, "s2", 45.0, "ok"), prefer_better=True)
        self.assertFalse(ok)
        # 接受更低 RTT 样本
        ok, delta = clock.apply_resync(SyncResult(True, 3.0, "s2", 20.0, "ok"), prefer_better=True)
        self.assertTrue(ok)
        self.assertAlmostEqual(delta, -0.002, places=6)
        # 超过 3 分钟过期后，接受新鲜低延迟样本（<=80ms），仍拒收 >80ms 样本
        clock._synced_mono -= 200.0
        ok, _ = clock.apply_resync(SyncResult(True, 12.0, "s3", 120.0, "ok"), prefer_better=True)
        self.assertFalse(ok)
        ok, delta = clock.apply_resync(SyncResult(True, 8.0, "s3", 32.0, "ok"), prefer_better=True)
        self.assertTrue(ok)
        self.assertAlmostEqual(delta, 0.005, places=6)


class EventBusTest(unittest.TestCase):
    def test_listener_exception_isolated(self) -> None:
        bus = EventBus()
        seen: list[str] = []

        def boom(_event) -> None:
            raise RuntimeError("监听器炸了")

        bus.subscribe(boom)
        bus.subscribe(lambda e: seen.append(e.message))
        bus.log("still works")
        self.assertEqual(seen, ["still works"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
