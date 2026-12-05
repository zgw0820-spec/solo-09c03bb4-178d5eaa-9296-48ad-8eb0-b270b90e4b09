"""诊断端 UDP 接收器：按监听端口区分音频/视频轨道，解析后送入当前轮次。"""

from __future__ import annotations

import asyncio
import logging
import socket
import time

from .measurement import MarkerObs, ReportObs
from .protocol import RTP_CLOCK, TRACKS, parse_rtcp_sender_reports, parse_rtp

log = logging.getLogger("diag.receiver")


class DatagramProtocol(asyncio.DatagramProtocol):
    def __init__(self, track: str, hub: "ReceiverHub") -> None:
        self.track = track
        self.hub = hub
        self.transport: asyncio.BaseTransport | None = None

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self.transport = transport

    def datagram_received(self, data: bytes, addr) -> None:
        # 在回调入口打时间戳，尽量贴近内核收包时刻，供探针 DLSR 测量。
        recv_ns = time.monotonic_ns()
        self.hub.ingest(self.track, data, addr, recv_ns=recv_ns, protocol=self)

    def error_received(self, exc: Exception) -> None:  # pragma: no cover - 环境相关
        log.warning("udp error on %s: %s", self.track, exc)


class ReceiverHub:
    """一个轮次容器 + 端口监听。所有方法都在事件循环线程内调用。"""

    def __init__(self, ports: dict[tuple[str, str], int], host: str = "0.0.0.0") -> None:
        """ports: {(track, 'rtp'|'rtcp'): port}。RTP 与 RTCP 可同口也可分口。"""
        self.ports = ports
        self.host = host
        self.bound_ports: dict[tuple[str, str], int] = {}
        self.current = None  # type: ignore[assignment]
        self.transports: list[asyncio.BaseTransport] = []
        self.lock = asyncio.Lock()
        self.last_round_id: str | None = None
        # 视频 RTCP 口上的独立 SSRC SR 探针由该应答器处理；None 时退回纯打板。
        self.probe = None  # type: ignore[assignment]
        self.stats = {
            "rtp": {t: 0 for t in TRACKS},
            "sr": {t: 0 for t in TRACKS},
            "invalid": {t: 0 for t in TRACKS},
            "off_round": {t: 0 for t in TRACKS},
            "probe_sr": 0,
        }

    async def start(self) -> None:
        loop = asyncio.get_running_loop()
        seen: dict[int, int] = {}
        for (track, channel), port in self.ports.items():
            if port in seen and port != 0:
                # RTP/RTCP 同口：复用同一监听，按 PT/版本区分。
                # port == 0 表示由内核分配临时端口，每条通道各自绑定。
                self.bound_ports[(track, channel)] = seen[port]
                continue
            transport, _ = await loop.create_datagram_endpoint(
                lambda t=track: DatagramProtocol(t, self),
                local_addr=(self.host, port),
                family=socket.AF_INET,
            )
            self.transports.append(transport)
            actual = transport.get_extra_info("socket").getsockname()[1]
            self.bound_ports[(track, channel)] = actual
            seen[port] = actual
            log.info("listening %s on udp/%s:%d", track, self.host, actual)

    async def stop(self) -> None:
        for transport in self.transports:
            transport.close()
        self.transports.clear()

    def ingest(
        self,
        track: str,
        data: bytes,
        addr,
        recv_ns: int | None = None,
        protocol=None,
    ) -> None:
        if not data:
            return
        now = recv_ns if recv_ns is not None else time.monotonic_ns()

        # 探针 SR 走原视频 RTCP 口、用独立 SSRC：优先交给探针应答器，
        # 不进入打板轮次的 SSRC 锁定/时间窗逻辑，保证两条测量互不干扰。
        if track == "video" and self.probe is not None:
            try:
                if self.probe.handle_datagram(data, addr, now, protocol):
                    self.stats["probe_sr"] += 1
                    return
            except Exception:
                log.exception("probe 应答处理异常，回退打板流程")

        round_ = self.current
        if round_ is None or round_.finalized or round_.voided:
            self.stats["off_round"][track] += 1
            return

        # 先按结构判断 RTCP，再退化为 RTP；同口/分口都能正确处理。
        reports = parse_rtcp_sender_reports(data)
        if reports:
            self.stats["sr"][track] += 1
            for rep in reports:
                round_.add_report(
                    track,
                    ReportObs(
                        ssrc=rep.ssrc,
                        ntp_ticks=rep.ntp_ticks,
                        rtp_ts=rep.rtp_ts,
                        arrival_ns=now,
                    ),
                )
            return

        rtp = parse_rtp(data)
        if rtp is not None:
            self.stats["rtp"][track] += 1
            # 只把带 marker 位的包当作打板标记；普通媒体包不进入测量。
            if rtp.marker:
                round_.add_marker(
                    track,
                    MarkerObs(
                        ssrc=rtp.ssrc,
                        rtp_ts=rtp.timestamp,
                        seq=rtp.seq,
                        arrival_ns=now,
                    ),
                )
            return

        self.stats["invalid"][track] += 1

    def snapshot_stats(self) -> dict:
        out: dict = {}
        for key, value in self.stats.items():
            out[key] = dict(value) if isinstance(value, dict) else value
        return out


__all__ = ["ReceiverHub", "RTP_CLOCK"]
