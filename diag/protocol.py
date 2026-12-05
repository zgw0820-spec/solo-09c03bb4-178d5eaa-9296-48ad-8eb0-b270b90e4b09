"""RTP / RTCP 解析与 NTP、RTP 时间轴换算。

所有换算都使用整数 / Fraction，避免浮点丢精度；32 位 RTP 回绕一律用
(dst - src) & 0xFFFFFFFF 的模差，跨回绕照样成立。
"""

from __future__ import annotations

import struct
from dataclasses import dataclass
from fractions import Fraction

MASK32 = 0xFFFFFFFF
HALF32 = 0x80000000
TICKS_PER_SEC = 1 << 32
# NTP 纪元(1900-01-01) 到 Unix 纪元(1970-01-01) 的秒数
NTP_UNIX_OFFSET_SEC = 2208988800
NTP_UNIX_OFFSET_TICKS = NTP_UNIX_OFFSET_SEC << 32

RTP_CLOCK = {"audio": 48000, "video": 90000}
TRACKS = ("audio", "video")


@dataclass(frozen=True)
class RtpPacket:
    version: int
    marker: bool
    payload_type: int
    seq: int
    timestamp: int
    ssrc: int
    payload: bytes


@dataclass(frozen=True)
class SenderReport:
    ssrc: int
    ntp_ticks: int
    rtp_ts: int
    packet_count: int
    octet_count: int


def rtp_delta(newer: int, older: int) -> int:
    """返回 newer 相对 older 在 32 位 RTP 时间轴上的无符号模差。"""
    return (newer - older) & MASK32


def signed32(value: int) -> int:
    """把 32 位无符号差解释为有符号差（超过半圈视为反向）。"""
    value &= MASK32
    return value - 0x100000000 if value >= HALF32 else value


def ntp_ticks_to_unix_ns(ntp_ticks: int) -> int:
    """NTP 64 位定点 -> Unix 纳秒（整数截断）。"""
    scaled = (ntp_ticks - NTP_UNIX_OFFSET_TICKS) * 1_000_000_000
    return scaled // TICKS_PER_SEC


def unix_ns_to_ntp_ticks(unix_ns: int) -> int:
    return (unix_ns * TICKS_PER_SEC) // 1_000_000_000 + NTP_UNIX_OFFSET_TICKS


def ntp_ticks_to_ms(ntp_ticks: int) -> float:
    return ntp_ticks_to_unix_ns(ntp_ticks) / 1_000_000.0


def unix_ms_to_ntp_ticks(unix_ms: float) -> int:
    return unix_ns_to_ntp_ticks(int(unix_ms * 1_000_000))


def rtp_ticks_for_elapsed(clock_rate: int, elapsed_ns: int) -> int:
    """标称时钟下经过 elapsed_ns 对应的 RTP 刻度（未取模）。"""
    return clock_rate * elapsed_ns // 1_000_000_000


def looks_like_rtcp(data: bytes) -> bool:
    """RFC 5761 的同口复用判别：整报满足 RTCP 复合包结构。"""
    if len(data) < 4 or len(data) % 4 != 0:
        return False
    version = data[0] >> 6
    packet_type = data[1]  # RTCP PT 200..207；注意 RTP 的 M 位会混入同一字节
    if version != 2 or packet_type < 200 or packet_type > 207:
        return False
    offset = 0
    while offset + 4 <= len(data):
        length_words = int.from_bytes(data[offset + 2 : offset + 4], "big")
        packet_len = (length_words + 1) * 4
        if offset + packet_len > len(data):
            return False
        offset += packet_len
    return offset == len(data)


def parse_rtp(data: bytes) -> RtpPacket | None:
    if len(data) < 12:
        return None
    if looks_like_rtcp(data):
        return None
    b0, b1 = data[0], data[1]
    version = b0 >> 6
    if version != 2:
        return None
    payload_type = b1 & 0x7F
    # RTCP 的 PT 为 200..204，落到 >=200 区间的数据报不当成 RTP。
    if payload_type >= 200:
        return None
    padding = (b0 >> 5) & 1
    extension = (b0 >> 4) & 1
    csrc_count = b0 & 0x0F
    header_len = 12 + 4 * csrc_count
    if extension:
        if len(data) < header_len + 4:
            return None
        ext_words = int.from_bytes(data[header_len + 2 : header_len + 4], "big")
        header_len += 4 + 4 * ext_words
    if len(data) < header_len:
        return None
    payload = data[header_len:]
    if padding and payload:
        pad_len = payload[-1]
        if pad_len == 0 or pad_len > len(payload):
            return None
        payload = payload[:-pad_len]
    seq = int.from_bytes(data[2:4], "big")
    timestamp = int.from_bytes(data[4:8], "big")
    ssrc = int.from_bytes(data[8:12], "big")
    return RtpPacket(version, bool(b1 & 0x80), payload_type, seq, timestamp, ssrc, payload)


def parse_rtcp_sender_reports(data: bytes) -> list[SenderReport]:
    """解析一个（可能的复合）RTCP 数据报，返回其中的所有 SR。"""
    reports: list[SenderReport] = []
    offset = 0
    total = len(data)
    while offset + 4 <= total:
        b0 = data[offset]
        version = b0 >> 6
        pt = data[offset + 1]
        length_words = int.from_bytes(data[offset + 2 : offset + 4], "big")
        packet_len = (length_words + 1) * 4
        if version != 2 or packet_len < 4 or offset + packet_len > total:
            break
        if pt == 200:  # SR
            if packet_len < 28:
                break
            (ssrc, ntp_msw, ntp_lsw, rtp_ts, packet_count, octet_count) = struct.unpack(
                "!IIIIII", data[offset + 4 : offset + 28]
            )
            reports.append(
                SenderReport(
                    ssrc=ssrc,
                    ntp_ticks=(ntp_msw << 32) | ntp_lsw,
                    rtp_ts=rtp_ts,
                    packet_count=packet_count,
                    octet_count=octet_count,
                )
            )
        offset += packet_len
    return reports


def make_rtcp_sr(
    ssrc: int,
    ntp_ticks: int,
    rtp_ts: int,
    packet_count: int = 0,
    octet_count: int = 0,
) -> bytes:
    """生成单个 SR，测试和样例端共用。"""
    # 头部 4 字节 + 6 个 32 位字段 = 28 字节，length 字段为 6
    return struct.pack(
        "!BBHIIIIII",
        0x80,
        200,
        6,
        ssrc & MASK32,
        (ntp_ticks >> 32) & MASK32,
        ntp_ticks & MASK32,
        rtp_ts & MASK32,
        packet_count & MASK32,
        octet_count & MASK32,
    )


def make_rtp(
    marker: bool,
    payload_type: int,
    seq: int,
    timestamp: int,
    ssrc: int,
    payload: bytes = b"",
) -> bytes:
    b1 = (payload_type & 0x7F) | (0x80 if marker else 0)
    return struct.pack("!BBHII", 0x80, b1, seq & 0xFFFF, timestamp & MASK32, ssrc & MASK32) + payload


def send_offset_ticks(signed_rtp_delta: int, clock_rate: int) -> Fraction:
    """RTP 刻度差 -> NTP ticks，按标称时钟。"""
    return Fraction(signed_rtp_delta * TICKS_PER_SEC, clock_rate)
