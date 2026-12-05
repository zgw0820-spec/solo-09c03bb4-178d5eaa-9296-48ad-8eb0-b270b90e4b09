"""样例媒体端：向诊断页发 RTP 打板标记包与 RTCP SR，延迟可独立设置。

时间模型（关键）
----------------
发送端为每路维护一条名义 RTP 时间轴：
    rtp = epoch + clock_rate * (名义墙钟 - epoch_wall)
本路真实发送时刻 = 名义墙钟 + send_skew（发出时差）。
SR 的 NTP 字段写真实发送时刻，RTP 时间戳与该时刻对应；因此接收端用
两份 SR 夹逼即可还原标记包的发送时刻，链路延迟与 RTCP 延迟只推迟
到达、不污染 NTP 值。调用方据此区分：
    send_diff  = 发出时差（源自发送端）
    offset     = 到达时差 - 发送时差（源自传输途中）
"""

from __future__ import annotations

import asyncio
import os
import random
import time
from dataclasses import dataclass

from diag.protocol import (
    RTP_CLOCK,
    TRACKS,
    make_rtcp_sr,
    make_rtp,
    unix_ms_to_ntp_ticks,
)

CODEC_PAYLOAD_TYPE = {"opus": 96, "aac": 97, "pcmu": 98}


def wall_ms() -> float:
    return time.time_ns() / 1_000_000.0


@dataclass
class TrackConfig:
    track: str
    host: str
    rtp_port: int
    rtcp_port: int
    ssrc: int
    send_skew_ms: float
    link_delay_ms: float
    rtcp_delay_ms: float
    sr_period_ms: int = 500


class TrackSender:
    """一路轨道的名义时间轴与报文构造器。

    报文在 **离场时刻** 构造：RTP 时间戳 = nominal_rtp(离场墙钟)，
    SR 的 NTP = 离场墙钟。因此链路上的延迟只改变到达时刻，不改变
    SR 里记录的发送时刻；而 send_skew 真正推迟离场，会体现在发送时差。
    """

    def __init__(self, cfg: TrackConfig) -> None:
        self.cfg = cfg
        self.clock = RTP_CLOCK[cfg.track]
        self.epoch_wall_ms = wall_ms()
        self.epoch_rtp = random.getrandbits(32)
        self.seq = random.getrandbits(16)
        self.codec = "opus" if cfg.track == "audio" else "h264"
        self.payload_type = CODEC_PAYLOAD_TYPE.get(self.codec, 96)
        self.ssrc = cfg.ssrc

    def nominal_rtp(self, at_wall_ms: float) -> int:
        elapsed = at_wall_ms - self.epoch_wall_ms
        return (self.epoch_rtp + int(round(self.clock * elapsed / 1000.0))) & 0xFFFFFFFF

    def build_marker(self) -> bytes:
        now = wall_ms()
        pkt = make_rtp(
            True, self.payload_type, self.seq, self.nominal_rtp(now), self.ssrc,
            f"{self.cfg.track}:{self.codec}:beat".encode(),
        )
        self.seq = (self.seq + 1) & 0xFFFF
        return pkt

    def build_sr(self) -> bytes:
        now = wall_ms()
        return make_rtcp_sr(self.ssrc, unix_ms_to_ntp_ticks(now), self.nominal_rtp(now))

    def depart_delay_s(self) -> float:
        return self.cfg.send_skew_ms / 1000.0


class UdpEmitter:
    """一路轨道的一对 UDP 出口：RTP 与 RTCP 分端口。"""

    def __init__(self, sender: TrackSender) -> None:
        self.sender = sender
        self.rtp_transport = None
        self.rtcp_transport = None

    async def start(self) -> None:
        loop = asyncio.get_running_loop()
        cfg = self.sender.cfg
        self.rtp_transport, _ = await loop.create_datagram_endpoint(
            asyncio.DatagramProtocol, remote_addr=(cfg.host, cfg.rtp_port)
        )
        self.rtcp_transport, _ = await loop.create_datagram_endpoint(
            asyncio.DatagramProtocol, remote_addr=(cfg.host, cfg.rtcp_port)
        )

    def send_marker(self, extra_delay_ms: float = 0.0) -> None:
        cfg = self.sender.cfg
        # 先睡过发出时差（+额外推迟），构造后按链路延迟发出。
        delay_before = self.sender.depart_delay_s() + extra_delay_ms / 1000.0
        link = cfg.link_delay_ms / 1000.0
        asyncio.create_task(
            self._send_after(self.rtp_transport, self.sender.build_marker, delay_before, link)
        )

    def send_sr(self, extra_delay_ms: float = 0.0) -> None:
        cfg = self.sender.cfg
        delay_before = self.sender.depart_delay_s() + extra_delay_ms / 1000.0
        link = cfg.rtcp_delay_ms / 1000.0
        asyncio.create_task(
            self._send_after(self.rtcp_transport, self.sender.build_sr, delay_before, link)
        )

    @staticmethod
    async def _send_after(transport, build, delay_before_s: float, link_s: float) -> None:
        if delay_before_s > 0:
            await asyncio.sleep(delay_before_s)
        data = build()  # 在离场时刻构造：NTP / RTP 都对应真实发送时刻
        if link_s > 0:
            await asyncio.sleep(link_s)
        if transport is not None and not transport.is_closing():
            transport.sendto(data)

    def close(self) -> None:
        for tr in (self.rtp_transport, self.rtcp_transport):
            if tr is not None:
                tr.close()


@dataclass
class GhostSource:
    """切源后仍以旧 SSRC 迟到的"幽灵"源，用于验证按 SSRC 排除。"""

    sender: TrackSender
    emitter: UdpEmitter
    remaining_triggers: int
    extra_delay_ms: float = 120.0


class SampleService:
    def __init__(self, config: dict[str, TrackConfig], sends_per_trigger: int = 3) -> None:
        self.config = config
        self.senders: dict[str, TrackSender] = {}
        self.emitters: dict[str, UdpEmitter] = {}
        self.ghosts: list[GhostSource] = []
        self.sends_per_trigger = sends_per_trigger
        self._sr_tasks: list[asyncio.Task] = []
        self._trigger_lock = asyncio.Lock()
        self.switch_log: list[dict] = []

    async def start(self) -> None:
        for track in TRACKS:
            sender = TrackSender(self.config[track])
            emitter = UdpEmitter(sender)
            await emitter.start()
            self.senders[track] = sender
            self.emitters[track] = emitter
            self._sr_tasks.append(asyncio.create_task(self._sr_loop(track)))

    async def stop(self) -> None:
        for task in self._sr_tasks:
            task.cancel()
        for ghost in self.ghosts:
            ghost.emitter.close()
        for emitter in self.emitters.values():
            emitter.close()

    async def _sr_loop(self, track: str) -> None:
        period = self.config[track].sr_period_ms / 1000.0
        while True:
            self.emitters[track].send_sr()
            for ghost in self.ghosts:
                if ghost.sender.cfg.track == track:
                    ghost.emitter.send_sr(ghost.extra_delay_ms)
            await asyncio.sleep(period)

    def describe(self) -> dict:
        return {
            "tracks": {
                t: {
                    "host": c.host,
                    "rtp_port": c.rtp_port,
                    "rtcp_port": c.rtcp_port,
                    "ssrc_hex": f"0x{self.senders[t].ssrc:08X}",
                    "codec": self.senders[t].codec,
                    "payload_type": self.senders[t].payload_type,
                    "send_skew_ms": c.send_skew_ms,
                    "link_delay_ms": c.link_delay_ms,
                    "rtcp_delay_ms": c.rtcp_delay_ms,
                    "sr_period_ms": c.sr_period_ms,
                }
                for t, c in self.config.items()
            },
            "ghost_ssrcs": {
                t: [f"0x{g.sender.ssrc:08X}" for g in self.ghosts if g.sender.cfg.track == t]
                for t in TRACKS
            },
            "sends_per_trigger": self.sends_per_trigger,
            "recent_switches": self.switch_log[-5:],
        }

    def update(self, track: str, *, send_skew_ms=None, link_delay_ms=None,
               rtcp_delay_ms=None, sr_period_ms=None) -> dict:
        cfg = self.config[track]
        if send_skew_ms is not None:
            cfg.send_skew_ms = float(send_skew_ms)
        if link_delay_ms is not None:
            cfg.link_delay_ms = float(link_delay_ms)
        if rtcp_delay_ms is not None:
            cfg.rtcp_delay_ms = float(rtcp_delay_ms)
        if sr_period_ms is not None:
            cfg.sr_period_ms = int(sr_period_ms)
        return self.describe()["tracks"][track]

    async def switch_codec(self, codec: str, switch_ssrc: bool = True, ghost_triggers: int = 2) -> dict:
        """切换音频编码器；可选同时换 SSRC，并保留旧源迟到若干次打板。"""
        if codec not in CODEC_PAYLOAD_TYPE:
            return {"ok": False, "reason": f"不支持的编码器 {codec!r}"}
        sender = self.senders["audio"]
        old_ssrc = sender.ssrc
        old_sender = TrackSender(self.config["audio"])
        # 旧源沿用同一时间轴，只是 SSRC 不同，且额外迟到。
        old_sender.epoch_wall_ms = sender.epoch_wall_ms
        old_sender.epoch_rtp = sender.epoch_rtp
        old_sender.ssrc = old_ssrc
        old_sender.codec = sender.codec
        old_sender.payload_type = sender.payload_type

        sender.codec = codec
        sender.payload_type = CODEC_PAYLOAD_TYPE[codec]
        new_ssrc = old_ssrc
        if switch_ssrc:
            new_ssrc = (old_ssrc ^ random.getrandbits(16) ^ 0x1) & 0xFFFFFFFF
            sender.ssrc = new_ssrc

        ghost = None
        if ghost_triggers > 0:
            emitter = UdpEmitter(old_sender)
            await emitter.start()
            self.ghosts.append(GhostSource(old_sender, emitter, ghost_triggers))
            ghost = f"0x{old_ssrc:08X}"

        entry = {
            "codec": codec,
            "old_ssrc": f"0x{old_ssrc:08X}",
            "new_ssrc": f"0x{new_ssrc:08X}",
            "ghost": ghost,
        }
        self.switch_log.append(entry)
        return {"ok": True, **entry}

    async def trigger(self) -> dict:
        if self._trigger_lock.locked():
            return {"started": False, "reason": "上一轮打板仍在发送"}
        asyncio.create_task(self._run_trigger())
        return {"started": True, "sends": self.sends_per_trigger}

    async def _run_trigger(self) -> None:
        async with self._trigger_lock:
            # 打板前先补一份 SR：它与标记同走"离场时差+链路"路径，
            # 保证接收端能在标记前后各拿到至少一份报告做夹逼。
            # PRE_SR=0 用于制造"只有单份报告"的暂估场景。
            if os.environ.get("TRIGGER_PRE_SR", "1") != "0":
                for track in TRACKS:
                    self.emitters[track].send_sr()
                    for ghost in self.ghosts:
                        if ghost.sender.cfg.track == track:
                            ghost.emitter.send_sr(ghost.extra_delay_ms)
                await asyncio.sleep(0.12)
            for _ in range(self.sends_per_trigger):
                for track in TRACKS:
                    self.emitters[track].send_marker()
                    for ghost in self.ghosts:
                        if ghost.sender.cfg.track == track:
                            ghost.emitter.send_marker(ghost.extra_delay_ms)
                await asyncio.sleep(0.03)
            # 本轮幽灵源计数递减，用完后关闭，避免长期污染。
            for ghost in self.ghosts:
                ghost.remaining_triggers -= 1
            survivors = [g for g in self.ghosts if g.remaining_triggers > 0]
            for g in self.ghosts:
                if g.remaining_triggers <= 0:
                    g.emitter.close()
            self.ghosts = survivors


def config_from_env() -> dict[str, TrackConfig]:
    return {
        "audio": TrackConfig(
            track="audio",
            host=os.environ.get("DIAG_HOST", "diag"),
            rtp_port=int(os.environ.get("AUDIO_RTP_PORT", "5004")),
            rtcp_port=int(os.environ.get("AUDIO_RTCP_PORT", "5005")),
            ssrc=int(os.environ.get("AUDIO_SSRC", "0xA0000001"), 0),
            send_skew_ms=float(os.environ.get("AUDIO_SEND_SKEW_MS", "0")),
            link_delay_ms=float(os.environ.get("AUDIO_LINK_DELAY_MS", "40")),
            rtcp_delay_ms=float(os.environ.get("AUDIO_RTCP_DELAY_MS", "40")),
            sr_period_ms=int(os.environ.get("AUDIO_SR_PERIOD_MS", "500")),
        ),
        "video": TrackConfig(
            track="video",
            host=os.environ.get("DIAG_HOST", "diag"),
            rtp_port=int(os.environ.get("VIDEO_RTP_PORT", "5006")),
            rtcp_port=int(os.environ.get("VIDEO_RTCP_PORT", "5007")),
            ssrc=int(os.environ.get("VIDEO_SSRC", "0xB0000001"), 0),
            send_skew_ms=float(os.environ.get("VIDEO_SEND_SKEW_MS", "60")),
            link_delay_ms=float(os.environ.get("VIDEO_LINK_DELAY_MS", "80")),
            rtcp_delay_ms=float(os.environ.get("VIDEO_RTCP_DELAY_MS", "80")),
            sr_period_ms=int(os.environ.get("VIDEO_SR_PERIOD_MS", "500")),
        ),
    }
