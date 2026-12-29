"""时间同步。

秒杀拼的是毫秒，本地时钟偏差一两秒就足以出局。

这里从 NTP 服务器取权威时间算出偏移量，UDP 123 被封时自动退回 HTTP Date 头。
"""
from __future__ import annotations

import socket
import struct
import threading
import time
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone

from ..utils.logger import get_logger

logger = get_logger(__name__)

_NTP_DELTA = 2_208_988_800  # 1900-01-01 与 1970-01-01 之间的秒数

#: 超出这个范围的校时样本视为无效（本机时钟差一天以内都还能接受）
_MAX_PLAUSIBLE_OFFSET = 86_400.0
#: 往返超过 5 秒的样本没有校时价值
_MAX_PLAUSIBLE_RTT = 5.0
#: 达到此往返时延且多样本一致时可提前结束采样
_FAST_STOP_RTT = 0.05
#: 超过此往返时延（180ms）视为高延迟/易受路径不对称影响，绝不盲信
_MAX_TRUSTED_RTT = 0.18
#: 提前结束采样前要求最优两个样本偏差一致的阈值
_CONSISTENT_OFFSET_SPREAD = 0.06
#: 超过该时长（3 分钟）的旧校时在静默复校遇到低延迟样本时允许平滑刷新
_RESYNC_STALE_SECONDS = 180.0
#: 刷新过期校时时要求新样本往返不高于该上限（毫秒）
_RESYNC_FRESH_RTT_CAP_MS = 80.0

DEFAULT_NTP_SERVERS = (
    "ntp.aliyun.com",
    "ntp.tencent.com",
    "cn.pool.ntp.org",
    "time.windows.com",
    "pool.ntp.org",
)

DEFAULT_HTTP_SOURCES = (
    "https://www.baidu.com",
    "https://www.taobao.com",
    "https://www.jd.com",
    "https://www.cloudflare.com",
)


@dataclass(slots=True)
class SyncResult:
    ok: bool
    offset_ms: float = 0.0
    source: str = ""
    rtt_ms: float = 0.0
    message: str = ""
    degraded: bool = False

    def __str__(self) -> str:
        if not self.ok:
            if self.degraded:
                return f"校时保守回退：{self.message}"
            return f"校时失败：{self.message}"
        if self.degraded:
            return self.message
        return f"已与 {self.source} 校时，偏差 {self.offset_ms:+.0f} ms（往返 {self.rtt_ms:.0f} ms）"


def _query_ntp(server: str, timeout: float = 1.5) -> tuple[float, float]:
    """返回 (offset_seconds, rtt_seconds)。失败抛异常。

    先完成 DNS 解析再打 t0 时间戳，避免冷解析耗时混入去程造成虚假大偏移。
    """
    infos = socket.getaddrinfo(server, 123, socket.AF_INET, socket.SOCK_DGRAM)
    if not infos:
        raise OSError(f"无法解析 {server}")
    target_ip = infos[0][4][0]
    msg = b"\x1b" + 47 * b"\0"
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.settimeout(timeout)
        t0 = time.time()
        p0 = time.perf_counter()
        sock.sendto(msg, (target_ip, 123))
        data, _ = sock.recvfrom(1024)
        elapsed = time.perf_counter() - p0
        t3 = t0 + elapsed
    if len(data) < 48:
        raise ValueError("NTP 响应过短")
    # 48 字节报文：32-39 是 Receive Timestamp，40-47 是 Transmit Timestamp，
    # 各占 8 字节（高 4 字节整秒自 1900 起，低 4 字节为 2^-32 秒的小数部分）
    recv_int, recv_frac = struct.unpack("!II", data[32:40])
    trans_int, trans_frac = struct.unpack("!II", data[40:48])
    t1 = (recv_int - _NTP_DELTA) + recv_frac / 2**32
    t2 = (trans_int - _NTP_DELTA) + trans_frac / 2**32
    offset = ((t1 - t0) + (t2 - t3)) / 2
    rtt = (t3 - t0) - (t2 - t1)
    # 解析或网络异常时可能产出离谱样本，直接作废
    if abs(offset) > _MAX_PLAUSIBLE_OFFSET or rtt < 0 or rtt > _MAX_PLAUSIBLE_RTT:
        raise ValueError(f"NTP 样本不合理（offset={offset:.1f}s rtt={rtt:.3f}s）")
    return offset, max(rtt, 0.0)


def _query_http(url: str, timeout: float = 2.0) -> tuple[float, float]:
    """用 HTTP Date 头估算偏移。精度不及 NTP，但能穿过只放通 80/443 的网络。"""
    req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": "SecKill/2.0"})
    t0 = time.time()
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - 地址来自内置列表
        date_str = resp.headers.get("Date")
        t3 = time.time()
    if not date_str:
        raise ValueError("响应缺少 Date 头")
    server_time = datetime.strptime(date_str, "%a, %d %b %Y %H:%M:%S %Z").replace(
        tzinfo=timezone.utc
    )
    midpoint = (t0 + t3) / 2
    offset = server_time.timestamp() - midpoint
    return offset, t3 - t0


class Clock:
    """带偏移量校正的时钟。线程安全，可在任意线程调用 now()。"""

    def __init__(self) -> None:
        self._offset = 0.0
        self._lock = threading.Lock()
        self._synced_at: datetime | None = None
        self._synced_mono: float | None = None
        self._source = ""
        self._rtt_ms = 0.0
        self._trusted = False

    @property
    def synced(self) -> bool:
        with self._lock:
            return self._synced_at is not None

    @property
    def offset_ms(self) -> float:
        with self._lock:
            return self._offset * 1000

    @property
    def rtt_ms(self) -> float:
        with self._lock:
            return self._rtt_ms

    @property
    def trusted(self) -> bool:
        with self._lock:
            return self._trusted

    @property
    def source(self) -> str:
        with self._lock:
            return self._source

    @property
    def synced_at(self) -> datetime | None:
        with self._lock:
            return self._synced_at

    def probe_ntp(
        self,
        servers: tuple[str, ...] = DEFAULT_NTP_SERVERS,
        timeout: float = 1.5,
        tries: int = 2,
    ) -> SyncResult:
        """多源、多次快速采样 NTP 并按最小 RTT 择优，不直接修改当前偏移。"""
        trusted_samples: list[tuple[float, float, str]] = []
        trusted_sources: set[str] = set()
        best_trusted: tuple[float, float, str] | None = None
        best_any: tuple[float, float, str] | None = None
        last_error = ""
        attempts = max(1, tries)
        min_sources = min(2, len(servers)) if servers else 1

        for server in servers:
            for _ in range(attempts):
                try:
                    offset, rtt = _query_ntp(server, timeout)
                except Exception as exc:  # noqa: BLE001 - 单个服务器失败不影响其它
                    last_error = f"{server}: {exc}"
                    if isinstance(exc, (socket.gaierror, TimeoutError)) and len(servers) > 1:
                        break
                    continue
                sample = (offset, rtt, server)
                if best_any is None or rtt < best_any[1]:
                    best_any = sample
                if rtt <= _MAX_TRUSTED_RTT:
                    trusted_samples.append(sample)
                    trusted_sources.add(server)
                    if best_trusted is None or rtt < best_trusted[1]:
                        best_trusted = sample

            if (
                best_trusted is not None
                and best_trusted[1] < _FAST_STOP_RTT
                and len(trusted_samples) >= 2
                and len(trusted_sources) >= min_sources
            ):
                top_two = sorted(trusted_samples, key=lambda item: item[1])[:2]
                if abs(top_two[0][0] - top_two[1][0]) <= _CONSISTENT_OFFSET_SPREAD:
                    break

        if best_trusted is not None:
            offset, rtt, server = best_trusted
            return SyncResult(True, offset * 1000, server, rtt * 1000, "NTP 校时成功", degraded=False)

        if best_any is not None:
            offset, rtt, server = best_any
            # 全网高延迟时，若算出的偏移落在往返不确定度内（如 578ms 往返算出 +279ms 虚偏），
            # 拒绝盲信并保守沿用本机时钟，避免抢跑撞上未开售。
            if abs(offset) <= max(rtt, 0.5):
                return SyncResult(
                    ok=False,
                    offset_ms=0.0,
                    source=server,
                    rtt_ms=rtt * 1000,
                    message=(
                        f"网络高延迟（最低往返 {rtt * 1000:.0f} ms，疑似不对称偏差 {offset * 1000:+.0f} ms），"
                        "未采信高延迟样本，保守沿用本机时钟"
                    ),
                    degraded=True,
                )
            return SyncResult(
                ok=True,
                offset_ms=offset * 1000,
                source=server,
                rtt_ms=rtt * 1000,
                message=(
                    f"网络高延迟（{server} 往返 {rtt * 1000:.0f} ms），"
                    f"偏差较大（{offset * 1000:+.0f} ms）已保守校时"
                ),
                degraded=True,
            )

        return SyncResult(ok=False, message=last_error or "NTP 无响应")

    def apply_resync(self, result: SyncResult, prefer_better: bool = False) -> tuple[bool, float]:
        """线程安全地应用一次校时样本，返回 (是否更新, 偏移变化秒数)。"""
        if not result.ok:
            return False, 0.0
        with self._lock:
            if prefer_better:
                if result.degraded:
                    return False, 0.0
                if self._synced_at is not None and self._trusted:
                    age = (
                        time.monotonic() - self._synced_mono
                        if self._synced_mono is not None
                        else _RESYNC_STALE_SECONDS
                    )
                    better_rtt = result.rtt_ms < self._rtt_ms
                    fresh_low_rtt = (
                        age >= _RESYNC_STALE_SECONDS
                        and result.rtt_ms <= max(self._rtt_ms, _RESYNC_FRESH_RTT_CAP_MS)
                    )
                    if not (better_rtt or fresh_low_rtt):
                        return False, 0.0
            new_offset = result.offset_ms / 1000.0
            delta = new_offset - self._offset
            self._offset = new_offset
            self._synced_at = datetime.now(tz=timezone.utc)
            self._synced_mono = time.monotonic()
            self._source = result.source
            self._rtt_ms = result.rtt_ms
            self._trusted = not result.degraded and not result.source.startswith("http")
            return True, delta

    def sync(
        self,
        servers: tuple[str, ...] = DEFAULT_NTP_SERVERS,
        timeout: float = 1.5,
        tries: int = 2,
    ) -> SyncResult:
        """多源快速采样 NTP 按最小 RTT 择优；高延迟采取保守策略；全不可达时退回 HTTP。"""
        probe = self.probe_ntp(servers=servers, timeout=timeout, tries=tries)
        if probe.ok and not probe.degraded:
            self.apply_resync(probe, prefer_better=False)
            logger.info(
                "NTP 校时成功 %s 偏移 %.1f ms 往返 %.1f ms",
                probe.source, probe.offset_ms, probe.rtt_ms,
            )
            return probe

        if probe.degraded:
            with self._lock:
                has_trusted = self._synced_at is not None and self._trusted
                prev_offset_ms = self._offset * 1000
                prev_source = self._source
                prev_rtt_ms = self._rtt_ms
            if has_trusted:
                msg = (
                    f"网络高延迟（最低往返 {probe.rtt_ms:.0f} ms），"
                    f"沿用此前校时（{prev_source} 偏差 {prev_offset_ms:+.0f} ms，往返 {prev_rtt_ms:.0f} ms）"
                )
                logger.warning("NTP 校时遇高延迟，继续沿用此前低延迟校时：%s", msg)
                return SyncResult(True, prev_offset_ms, prev_source, prev_rtt_ms, msg, degraded=True)
            if probe.ok:
                self.apply_resync(probe, prefer_better=False)
                logger.warning(
                    "NTP 高延迟保守校时 %s 偏移 %.1f ms 往返 %.1f ms",
                    probe.source, probe.offset_ms, probe.rtt_ms,
                )
                return probe
            logger.warning("NTP 校时保守回退：%s", probe.message)
            return probe

        result = self._sync_http()
        if result.ok:
            return result
        return SyncResult(ok=False, message=probe.message or result.message)

    def _sync_http(self, sources: tuple[str, ...] = DEFAULT_HTTP_SOURCES) -> SyncResult:
        last_error = ""
        for url in sources:
            try:
                offset, rtt = _query_http(url)
            except Exception as exc:  # noqa: BLE001
                last_error = f"{url}: {exc}"
                continue
            with self._lock:
                self._offset = offset
                self._synced_at = datetime.now(tz=timezone.utc)
                self._synced_mono = time.monotonic()
                self._source = url
                self._rtt_ms = rtt * 1000
                self._trusted = False
            logger.info("HTTP 校时成功 %s 偏移 %.1f ms", url, offset * 1000)
            return SyncResult(True, offset * 1000, url, rtt * 1000, "HTTP 校时成功（NTP 不可用）")
        return SyncResult(ok=False, message=f"NTP 与 HTTP 均不可用（{last_error}）")

    def now(self, tz: timezone | None = None) -> datetime:
        """返回校正后的当前时间。"""
        with self._lock:
            offset = self._offset
        corrected = datetime.now(tz=timezone.utc).timestamp() + offset
        return datetime.fromtimestamp(corrected, tz=tz or timezone.utc)

    def seconds_until(self, target: datetime) -> float:
        """距离目标时刻还有多少秒，已过则为负。"""
        return (target - self.now()).total_seconds()
