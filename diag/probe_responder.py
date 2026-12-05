"""诊断端探针应答器：在原视频 RTCP 口上接收探针 SR 并逐个回 RR。

路由方式
--------
探针使用样例端/诊断端约定的**独立 SSRC**，与打板视频轨道 SSRC 不同。
HTTP 发起试测时诊断端先生成 SSRC 并注册会话，再让样例端用该 SSRC 发
SR；UDP 接收器在进入打板轮次之前先问本应答器：SR 的 SSRC 是否属于
某个探针会话，是则由本模块回 RR 并消费该数据报，否则照旧走打板流程
（因此打板测量与探针试测可同时进行、互不干扰）。

RR 计时
-------
* ``LSR``  = SR 的 64 位 NTP 时间戳中间 32 位（:func:`lsr_from_ntp`），
  原样引用，样例端据此 + 报告块源 SSRC 找回探针。
* ``DLSR`` = 本端 monotonic 钟从**收到 SR 数据报**到**发出 RR** 的实际
  等待（含“首个探针额外回报延迟”），按 1/65536 秒编码。
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field

from diag.protocol import (
    MASK32,
    dlr_from_elapsed_ns,
    lsr_from_ntp,
    make_rtcp_rr,
    parse_rtcp_sender_reports,
)

log = logging.getLogger("diag.probe_responder")

# 诊断端 RR 头部的报告者 SSRC：ASCII "DIAG"，与任何媒体/探针 SSRC 不同。
DIAG_REPORTER_SSRC = 0x44494147
MAX_SESSIONS = 16
MAX_REPLIES_PER_SESSION = 30


@dataclass
class ResponderSession:
    run_id: str
    ssrc: int
    first_delay_ms: float
    started_ns: int
    first_received: bool = False
    received: int = 0
    replied: int = 0
    delayed: int = 0
    replies: list[dict] = field(default_factory=list)

    def snapshot(self) -> dict:
        return {
            "run_id": self.run_id,
            "ssrc": self.ssrc,
            "ssrc_hex": f"0x{self.ssrc:08X}",
            "first_delay_ms": self.first_delay_ms,
            "first_received": self.first_received,
            "received": self.received,
            "replied": self.replied,
            "delayed": self.delayed,
            "replies": list(self.replies),
        }


class ProbeResponder:
    """按探针 SSRC 维护应答会话；所有方法都在事件循环线程内调用。"""

    def __init__(self, reporter_ssrc: int = DIAG_REPORTER_SSRC) -> None:
        self.reporter_ssrc = reporter_ssrc & MASK32
        self.sessions: dict[int, ResponderSession] = {}
        self._order: list[int] = []
        self.total_rr_sent = 0

    def register(self, run_id: str, ssrc: int, first_delay_ms: float) -> ResponderSession:
        ssrc = ssrc & MASK32
        session = ResponderSession(
            run_id=run_id,
            ssrc=ssrc,
            first_delay_ms=max(0.0, float(first_delay_ms)),
            started_ns=time.monotonic_ns(),
        )
        self.sessions[ssrc] = session
        if ssrc not in self._order:
            self._order.append(ssrc)
        while len(self._order) > MAX_SESSIONS:
            old_ssrc = self._order.pop(0)
            self.sessions.pop(old_ssrc, None)
        log.info("probe responder registered run=%s ssrc=0x%08X first_delay=%.1fms",
                 run_id, ssrc, session.first_delay_ms)
        return session

    def handle_datagram(self, data: bytes, addr, recv_ns: int, protocol) -> bool:
        """处理一个到达视频 RTCP 口的数据报。

        返回 True 表示其中至少有一个 SR 属于已注册探针会话（数据报已被
        探针路径消费）；返回 False 表示与探针无关，调用方应走原打板流程。
        """
        try:
            reports = parse_rtcp_sender_reports(data)
        except Exception:
            log.exception("probe responder SR 解析失败")
            return False
        handled = False
        for rep in reports:
            session = self.sessions.get(rep.ssrc)
            if session is None:
                continue
            handled = True
            self._answer(session, rep, addr, recv_ns, protocol)
        return handled

    def _answer(self, session: ResponderSession, rep, addr, recv_ns: int, protocol) -> None:
        is_first = not session.first_received
        if is_first:
            # “诊断端收到的第一个探针”加回报延迟；标记在同步回调里完成，
            # 即使多个数据报在同一轮事件循环里排队也只作用于第一个。
            session.first_received = True
        extra_ms = session.first_delay_ms if is_first else 0.0
        session.received += 1
        if extra_ms > 0:
            session.delayed += 1
            asyncio.create_task(
                self._delayed_send(session, rep, addr, recv_ns, extra_ms / 1000.0, protocol)
            )
        else:
            self._send_rr(session, rep, addr, recv_ns, 0.0, protocol)

    async def _delayed_send(
        self, session: ResponderSession, rep, addr, recv_ns: int, delay_s: float, protocol
    ) -> None:
        try:
            await asyncio.sleep(delay_s)
        except asyncio.CancelledError:
            raise
        self._send_rr(session, rep, addr, recv_ns, delay_s * 1000.0, protocol)

    def _send_rr(self, session: ResponderSession, rep, addr, recv_ns: int,
                 applied_delay_ms: float, protocol) -> None:
        # DLSR 在真正发出前一刻测量，保证包含回调调度与（可选的）额外等待。
        send_ns = time.monotonic_ns()
        wait_ns = max(0, send_ns - recv_ns)
        lsr = lsr_from_ntp(rep.ntp_ticks)
        dlr = dlr_from_elapsed_ns(wait_ns)
        rr = make_rtcp_rr(self.reporter_ssrc, rep.ssrc, lsr, dlr)

        transport = getattr(protocol, "transport", None)
        if transport is None:
            log.warning("探针 RR 无可用 UDP transport，丢弃")
            return
        try:
            transport.sendto(rr, addr)
        except Exception:
            log.exception("探针 RR 发送失败 ssrc=0x%08X", rep.ssrc)
            return

        self.total_rr_sent += 1
        session.replied += 1
        session.replies.append(
            {
                "lsr": lsr,
                "lsr_hex": f"0x{lsr:08X}",
                "recv_offset_ms": round((recv_ns - session.started_ns) / 1_000_000.0, 3),
                "dlsr_ms": round(wait_ns / 1_000_000.0, 3),
                "dlr_encoded": dlr,
                "applied_delay_ms": round(applied_delay_ms, 3),
                "peer": None if addr is None else f"{addr[0]}:{addr[1]}",
            }
        )
        if len(session.replies) > MAX_REPLIES_PER_SESSION:
            session.replies = session.replies[-MAX_REPLIES_PER_SESSION:]
        log.debug("probe RR -> %s ssrc=0x%08X lsr=0x%08X dlsr=%.3fms",
                  addr, rep.ssrc, lsr, wait_ns / 1e6)

    def snapshot(self) -> dict:
        current_ssrc = self._order[-1] if self._order else None
        current = self.sessions.get(current_ssrc) if current_ssrc is not None else None
        recent = [self.sessions[ssrc].snapshot() for ssrc in self._order[-5:]]
        return {
            "reporter_ssrc_hex": f"0x{self.reporter_ssrc:08X}",
            "total_rr_sent": self.total_rr_sent,
            "current": current.snapshot() if current is not None else None,
            "sessions": recent,
        }


__all__ = ["ProbeResponder", "ResponderSession", "DIAG_REPORTER_SSRC"]
