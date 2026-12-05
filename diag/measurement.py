"""单轮打板测量：收集标记包与 Sender Report，换算发送/到达时差。

时间换算约定
------------
* 发送时刻来自各轨道自己的 RTP 时间轴：用夹住打板标记 RTP 时间戳的两份
  SR 做线性插值（RTP->NTP），因此两路比较的是发送端同一 NTP 时基上的
  真实发送时刻。
* 到达时刻用本机 monotonic 时钟，只取两路之差，不跨机器比较绝对值。
* 只有一份报告（或报告都在同一侧）时，按标称时钟率外推，标为暂估。
* 报告一份都没有时，该轨道标缺，整轮保持未定。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from fractions import Fraction
import time
import uuid

from .protocol import (
    MASK32,
    RTP_CLOCK,
    TICKS_PER_SEC,
    TRACKS,
    signed32,
    ntp_ticks_to_unix_ns,
)

# RTP 时间轴上夹逼时，允许的最大半圈跨度（约 12h@48k / 6.6h@90k）。
# 实际一轮只有数秒，这里只作防御，超过则视为不在同一时间轴。
MAX_BRACKET_SPAN = 1 << 31


@dataclass
class MarkerObs:
    ssrc: int
    rtp_ts: int
    seq: int
    arrival_ns: int  # monotonic


@dataclass
class ReportObs:
    ssrc: int
    ntp_ticks: int
    rtp_ts: int
    arrival_ns: int  # monotonic


@dataclass
class TrackResult:
    track: str
    clock_rate: int
    ssrc: int | None = None
    marker_rtp: int | None = None
    marker_arrival_ms: float | None = None
    reports_collected: int = 0
    bracketing_reports: int = 0
    quality: str = "missing_report"  # measured | estimated | missing_report | missing_marker
    method: str | None = None
    send_time_ms: float | None = None
    send_ntp: Fraction | None = None
    issues: list[str] = field(default_factory=list)
    detail: str = ""

    def as_dict(self) -> dict:
        out = {
            "track": self.track,
            "clock_rate": self.clock_rate,
            "ssrc": self.ssrc,
            "ssrc_hex": f"0x{self.ssrc:08X}" if self.ssrc is not None else None,
            "marker_rtp": self.marker_rtp,
            "marker_arrival_ms": None
            if self.marker_arrival_ms is None
            else round(self.marker_arrival_ms, 3),
            "reports_collected": self.reports_collected,
            "bracketing_reports": self.bracketing_reports,
            "quality": self.quality,
            "method": self.method,
            "send_time_ms": None if self.send_time_ms is None else round(self.send_time_ms, 3),
            "issues": list(self.issues),
            "detail": self.detail,
        }
        return out


def _ntp_to_unix_ms(ntp: Fraction | int) -> float:
    """NTP ticks -> Unix 毫秒，用整数除法保持微秒级精度。"""
    exact: Fraction = Fraction(ntp)
    unix_ns = (exact - Fraction(2208988800) * TICKS_PER_SEC) * 1_000_000_000 / TICKS_PER_SEC
    return float(unix_ns / 1_000_000)


def _reconstruct(
    marker_rtp: int, reports: list[ReportObs], clock_rate: int
) -> tuple[Fraction | None, str, str, int]:
    """用报告换算打板标记的发送 NTP 时刻。

    返回 (发送NTP ticks, method, quality, 夹住它的报告数)。
    """
    if not reports:
        return None, None, "missing_report", 0

    # 相对标记的 RTP 位置：负数表示报告在标记之前。
    positioned = [(signed32(r.rtp_ts - marker_rtp), r) for r in reports]

    exact = [r for d, r in positioned if d == 0]
    if exact:
        # 报告时间戳正好等于打板标记：直接取该报告 NTP。
        return Fraction(exact[0].ntp_ticks), "exact", "measured", 1

    before = [(d, r) for d, r in positioned if d < 0]
    after = [(d, r) for d, r in positioned if d > 0]

    if before and after:
        d_before, r_before = max(before, key=lambda item: item[0])
        d_after, r_after = min(after, key=lambda item: item[0])
        span = d_after - d_before
        if 0 < span < MAX_BRACKET_SPAN and r_after.ntp_ticks != r_before.ntp_ticks:
            # 夹逼插值：RTP 时间轴上的偏移按两份报告的 NTP 跨度线性换算。
            frac = Fraction(-d_before, span)
            ntp = Fraction(r_before.ntp_ticks) + frac * (
                r_after.ntp_ticks - r_before.ntp_ticks
            )
            return ntp, "interpolated", "measured", 2

    # 只有一侧报告（或跨度异常）：按标称时钟率用最近的一份外推，属暂估。
    # nearest_d 是报告 RTP 相对标记的偏移：标记 = 报告 NTP - 偏移/时钟率。
    nearest_d, nearest = min(positioned, key=lambda item: abs(item[0]))
    ntp = Fraction(nearest.ntp_ticks) - Fraction(nearest_d * TICKS_PER_SEC, clock_rate)
    return ntp, "nominal", "estimated", 0


def compute_track(
    track: str,
    markers: list[MarkerObs],
    reports: list[ReportObs],
    round_start_ns: int,
) -> TrackResult:
    clock_rate = RTP_CLOCK[track]
    result = TrackResult(track=track, clock_rate=clock_rate)

    # 取本轮最早到达的标记包；同一轮重复打板只认第一次。
    marker = min(markers, key=lambda m: m.arrival_ns) if markers else None
    if marker is None:
        result.issues.append("no_marker")
        result.quality = "missing_marker"
        result.detail = "本轮未收到该路打板标记包"
        result.reports_collected = len(reports)
        return result

    result.ssrc = marker.ssrc
    result.marker_rtp = marker.rtp_ts
    result.marker_arrival_ms = (marker.arrival_ns - round_start_ns) / 1_000_000.0

    # 只认同一个 SSRC 的报告；按 (ssrc, ntp, rtp) 去重，防重复收包。
    seen = set()
    matched: list[ReportObs] = []
    for rep in reports:
        if rep.ssrc != marker.ssrc:
            continue
        key = (rep.ssrc, rep.ntp_ticks, rep.rtp_ts)
        if key in seen:
            continue
        seen.add(key)
        matched.append(rep)
    result.reports_collected = len(matched)

    if not matched:
        result.issues.append("no_report")
        result.quality = "missing_report"
        result.detail = "等待时限内未收到该路 RTCP Sender Report"
        return result

    ntp, method, quality, bracketing = _reconstruct(marker.rtp_ts, matched, clock_rate)
    result.send_ntp = ntp
    result.send_time_ms = _ntp_to_unix_ms(ntp)
    result.method = method
    result.quality = quality
    result.bracketing_reports = bracketing
    if method == "interpolated":
        result.detail = "两份 SR 夹住打板，按 RTP 时间轴插值"
    elif method == "exact":
        result.detail = "SR 时间戳与打板标记重合"
    else:
        result.detail = "仅一份报告（或报告同侧），按标称时钟暂估"
    return result


@dataclass
class Round:
    round_id: str
    wait_timeout_ms: int
    started_ns: int
    deadline_ns: int
    accepted_ssrc: dict[str, int | None]
    excluded_ssrc: dict[str, list[int]]
    markers: dict[str, list[MarkerObs]] = field(
        default_factory=lambda: {t: [] for t in TRACKS}
    )
    reports: dict[str, list[ReportObs]] = field(
        default_factory=lambda: {t: [] for t in TRACKS}
    )
    trigger: dict = field(default_factory=dict)
    trigger_error: str | None = None
    finalized: bool = False
    final_status: str | None = None
    voided: bool = False
    # 被 SSRC 规则拒绝的包/报告数（旧源迟到、同轮第二个源等）。
    rejected: dict[str, int] = field(default_factory=lambda: {t: 0 for t in TRACKS})
    rejected_ssrc: dict[str, dict[int, int]] = field(
        default_factory=lambda: {t: {} for t in TRACKS}
    )

    def _gate(self, track: str, ssrc: int, arrival_ns: int) -> bool:
        """过滤：轮次状态、时间窗、排除 SSRC、同轮唯一 SSRC。"""
        if self.finalized or self.voided:
            return False
        if arrival_ns < self.started_ns or arrival_ns > self.deadline_ns:
            return False
        if ssrc in self.excluded_ssrc.get(track, ()):
            self._reject(track, ssrc)
            return False
        expected = self.accepted_ssrc.get(track)
        if expected is None:
            # 第一个未被排除的源锁定为本轮该轨道唯一 SSRC。
            self.accepted_ssrc[track] = ssrc
        elif ssrc != expected:
            self._reject(track, ssrc)
            return False
        return True

    def _reject(self, track: str, ssrc: int) -> None:
        self.rejected[track] += 1
        self.rejected_ssrc[track][ssrc] = self.rejected_ssrc[track].get(ssrc, 0) + 1

    def add_marker(self, track: str, m: MarkerObs) -> bool:
        if not self._gate(track, m.ssrc, m.arrival_ns):
            return False
        self.markers[track].append(m)
        return True

    def add_report(self, track: str, r: ReportObs) -> bool:
        if not self._gate(track, r.ssrc, r.arrival_ns):
            return False
        self.reports[track].append(r)
        return True

    def snapshot(self, now_ns: int | None = None) -> dict:
        now_ns = now_ns if now_ns is not None else time.monotonic_ns()
        tracks = {
            t: compute_track(t, self.markers[t], self.reports[t], self.started_ns)
            for t in TRACKS
        }

        def pair_metric(attr: str) -> float | None:
            a, v = tracks["audio"], tracks["video"]
            if getattr(a, attr) is None or getattr(v, attr) is None:
                return None
            return getattr(a, attr) - getattr(v, attr)

        # 发送时差用 NTP ticks 精确相减，避免 epoch 浮点误差。
        send_diff_ms = None
        if tracks["audio"].send_ntp is not None and tracks["video"].send_ntp is not None:
            send_diff_ms = float(
                (tracks["audio"].send_ntp - tracks["video"].send_ntp) * 1000 / TICKS_PER_SEC
            )
        arrival_diff_ms = pair_metric("marker_arrival_ms")
        offset_ms = (
            arrival_diff_ms - send_diff_ms
            if arrival_diff_ms is not None and send_diff_ms is not None
            else None
        )

        missing_tracks = [t for t in TRACKS if tracks[t].issues]
        if self.finalized:
            status = self.final_status
        elif self.voided:
            status = "voided"
        else:
            status = "collecting"

        elapsed = (now_ns - self.started_ns) / 1_000_000.0
        return {
            "round_id": self.round_id,
            "status": status,
            "finalized": self.finalized,
            "wait_timeout_ms": self.wait_timeout_ms,
            "elapsed_ms": round(elapsed, 1),
            "deadline_monotonic_ns": self.deadline_ns,
            "trigger": self.trigger,
            "trigger_error": self.trigger_error,
            "accepted_ssrc": {
                t: (None if s is None else f"0x{s:08X}")
                for t, s in self.accepted_ssrc.items()
            },
            "excluded_ssrc": {
                t: [f"0x{s:08X}" for s in vals] for t, vals in self.excluded_ssrc.items()
            },
            "rejected_packets": dict(self.rejected),
            "rejected_ssrc": {
                t: {f"0x{s:08X}": n for s, n in vals.items()}
                for t, vals in self.rejected_ssrc.items()
            },
            "tracks": {t: tracks[t].as_dict() for t in TRACKS},
            "missing_tracks": missing_tracks,
            "send_diff_ms": None if send_diff_ms is None else round(send_diff_ms, 3),
            "arrival_diff_ms": None if arrival_diff_ms is None else round(arrival_diff_ms, 3),
            "offset_ms": None if offset_ms is None else round(offset_ms, 3),
            "result_note": _result_note(status, tracks, missing_tracks),
        }

    def finalize(self) -> dict:
        if self.finalized:
            return self.snapshot()
        snap = self.snapshot()
        track_issues = [t for t in TRACKS if snap["tracks"][t]["issues"]]
        if track_issues:
            self.final_status = "undetermined"
        elif any(snap["tracks"][t]["quality"] == "estimated" for t in TRACKS):
            self.final_status = "provisional"
        else:
            self.final_status = "measured"
        self.finalized = True
        return self.snapshot()


def _result_note(status: str, tracks: dict[str, TrackResult], missing: list[str]) -> str:
    if status == "voided":
        return "切源后本轮作废，请重新测量"
    if status == "collecting":
        if missing:
            return "收集中：仍有轨道缺标记或报告，收到后会补算"
        if any(tracks[t].quality == "estimated" for t in TRACKS):
            return "收集中：当前为暂估，等待夹逼报告补算"
        return "收集中：两路均已夹逼，等待时限到点定稿"
    if status == "undetermined":
        names = "、".join("音频" if t == "audio" else "视频" for t in missing)
        return f"超时仍缺数据，测量未定；缺项轨道：{names}"
    if status == "provisional":
        return "测量暂估：至少一路只有单份报告，按标称时钟外推"
    return "测量完成：两路均由夹逼报告换算发送时刻"


def new_round(
    wait_timeout_ms: int,
    accepted_ssrc: dict[str, int | None] | None = None,
    excluded_ssrc: dict[str, list[int]] | None = None,
) -> Round:
    now = time.monotonic_ns()
    return Round(
        round_id=uuid.uuid4().hex[:12],
        wait_timeout_ms=wait_timeout_ms,
        started_ns=now,
        deadline_ns=now + wait_timeout_ms * 1_000_000,
        accepted_ssrc={t: (accepted_ssrc or {}).get(t) for t in TRACKS},
        excluded_ssrc={t: list((excluded_ssrc or {}).get(t, [])) for t in TRACKS},
    )


__all__ = [
    "MarkerObs",
    "ReportObs",
    "Round",
    "TrackResult",
    "compute_track",
    "new_round",
    "MASK32",
    "ntp_ticks_to_unix_ns",
]
