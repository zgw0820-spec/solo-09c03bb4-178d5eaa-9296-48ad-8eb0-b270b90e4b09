"""视频 RTCP SR 探针（样例端）：发探针、收 RR、匹配并结算。

一轮试测固定发 ``count=6`` 个 SR 探针，使用**独立 SSRC**（与打板音视频
轨道的 SSRC 不同），全部发往诊断端**原视频 RTCP 口**。发送窗口
``max_inflight=3``：每个探针占一个信号量槽位，直到它被匹配 RR 结算或
自身超时定稿后才释放，因此任意时刻在途（未定稿）探针不超过 3 个。

时间与结算约定
--------------
* 发出/往返都用本端 ``time.monotonic_ns``；``send_ns`` 取在报文离场前
  （若配置了模拟链路延迟，该延迟计入往返，与既有样例时间模型一致）。
* 每个 SR 的 NTP 时间戳经 :func:`lsr_from_ntp` 得到期望 LSR；若一批
  时间戳的 LSR 撞车（同一 1/65536 秒刻度内连发），把 NTP 加一个 LSR
  单位直到唯一，保证 ``(SSRC, LSR)`` 在一轮内可唯一定位探针。
* 诊断端 RR 报告块的 LSR 原样引用 SR；DLSR 是诊断端"收 SR→发 RR"的
  monotonic 等待（单位 1/65536 s）。净 RTT = 本端测得总往返 − DLSR，
  即剔除诊断端应答等待后的链路往返耗时。
* 时限从每个探针**各自发出时刻**起算（``wait_for`` 紧跟发送）。到点未
  匹配 → ``timeout`` 定稿；此后到达的 RR 只记迟到/重复计数，绝不改写
  已结算记录。后发先回时各探针独立结算，快照里立即出数。
"""

from __future__ import annotations

import asyncio
import logging
import os
import socket
import time
from dataclasses import dataclass, field
from typing import Callable

from diag.protocol import (
    MASK32,
    dlr_to_ms,
    lsr_from_ntp,
    make_rtcp_sr,
    parse_rtcp_receiver_reports,
    unix_ns_to_ntp_ticks,
)

log = logging.getLogger("diag.probe")

PROBE_COUNT = 6
PROBE_MAX_INFLIGHT = 3
# 一轮最多保留的历史 run 数（用于让旧 run 的迟到 RR 仍能路由结算）。
MAX_RETAINED_RUNS = 10
MAX_EVENTS = 40


@dataclass
class ProbeRecord:
    index: int  # 1..count，按发送调度顺序
    ssrc: int
    lsr: int = 0
    send_ns: int | None = None  # 本端 monotonic，发出起点
    send_wall_ms: float | None = None  # 本端墙上钟（展示绝对发出时刻）
    status: str = "pending"  # pending | replied | timeout | error
    rtt_total_ms: float | None = None  # 本端 monotonic 总往返
    dlsr_ms: float | None = None  # RR 中 DLSR 解码出的诊断端等待
    net_rtt_ms: float | None = None  # rtt_total - dlsr
    settled_offset_ms: float | None = None  # 相对本轮起点的定稿时刻
    late_replies: int = 0
    duplicate_replies: int = 0
    error: str | None = None
    event: asyncio.Event | None = field(default=None, repr=False, compare=False)

    def as_dict(self) -> dict:
        return {
            "index": self.index,
            "ssrc": self.ssrc,
            "ssrc_hex": f"0x{self.ssrc:08X}",
            "lsr": self.lsr,
            "lsr_hex": f"0x{self.lsr:08X}",
            "send_wall_ms": None if self.send_wall_ms is None else round(self.send_wall_ms, 3),
            "send_offset_ms": None
            if self.send_ns is None
            else round((self.send_ns - self._run_started_ns()) / 1_000_000.0, 3),
            "status": self.status,
            "rtt_total_ms": None if self.rtt_total_ms is None else round(self.rtt_total_ms, 3),
            "dlsr_ms": None if self.dlsr_ms is None else round(self.dlsr_ms, 3),
            "net_rtt_ms": None if self.net_rtt_ms is None else round(self.net_rtt_ms, 3),
            "settled_offset_ms": None
            if self.settled_offset_ms is None
            else round(self.settled_offset_ms, 3),
            "late_replies": self.late_replies,
            "duplicate_replies": self.duplicate_replies,
            "error": self.error,
        }

    # as_dict 需要本轮起点；由 ProbeRun 在序列化时注入，避免记录反向持有 run。
    _run_started_ns: Callable[[], int] = field(default=lambda: 0, repr=False, compare=False)


class ProbeRun:
    """一轮 6 探针的发送、匹配与不可变结算。所有方法均在事件循环线程调用。"""

    def __init__(
        self,
        *,
        run_id: str,
        ssrc: int,
        count: int = PROBE_COUNT,
        max_inflight: int = PROBE_MAX_INFLIGHT,
        timeout_ms: int = 1000,
        link_delay_ms: float = 0.0,
        clock: Callable[[], int] = time.monotonic_ns,
    ) -> None:
        self.run_id = run_id
        self.ssrc = ssrc & MASK32
        self.count = count
        self.max_inflight = max_inflight
        self.timeout_ms = timeout_ms
        self.link_delay_ms = max(0.0, float(link_delay_ms))
        self._clock = clock
        self.started_ns = clock()
        self.finished_ns: int | None = None
        self.status = "running"  # running | finished
        self.records: list[ProbeRecord] = [
            ProbeRecord(index=i + 1, ssrc=self.ssrc, _run_started_ns=self._started_ns)
            for i in range(count)
        ]
        self._used_lsr: set[int] = set()
        self.late_count = 0
        self.duplicate_count = 0
        self.unmatched_count = 0
        self.matched_count = 0
        self.events: list[dict] = []
        self._sem: asyncio.Semaphore | None = None
        self._transport: asyncio.BaseTransport | None = None
        self._tasks: list[asyncio.Task] = []
        self._watch_task: asyncio.Task | None = None

    def _started_ns(self) -> int:
        return self.started_ns

    # ---- 生命周期 -------------------------------------------------------
    def start(self, transport: asyncio.BaseTransport) -> None:
        self._transport = transport
        self._sem = asyncio.Semaphore(self.max_inflight)
        for rec in self.records:
            rec.event = asyncio.Event()
        self._tasks = [asyncio.create_task(self._probe_one(rec)) for rec in self.records]
        self._watch_task = asyncio.create_task(self._watch())
        self._log("run_start", f"探针轮次 {self.run_id} 开始：{self.count} 个 SR，"
                               f"窗口 {self.max_inflight}，时限 {self.timeout_ms} ms")

    def cancel(self) -> None:
        for task in self._tasks:
            task.cancel()
        if self._watch_task is not None:
            self._watch_task.cancel()

    async def _watch(self) -> None:
        results = await asyncio.gather(*self._tasks, return_exceptions=True)
        for res in results:
            if isinstance(res, Exception) and not isinstance(res, asyncio.CancelledError):
                log.exception("probe task failed: %s", res)
        self.status = "finished"
        self.finished_ns = self._clock()
        self._log("run_finish", "全部探针已定稿")

    def _log(self, kind: str, message: str, **extra) -> None:
        entry = {
            "t_offset_ms": round((self._clock() - self.started_ns) / 1_000_000.0, 2),
            "kind": kind,
            "message": message,
        }
        entry.update(extra)
        self.events.append(entry)
        if len(self.events) > MAX_EVENTS:
            self.events = self.events[-MAX_EVENTS:]

    # ---- 发送窗口 ------------------------------------------------------
    async def _probe_one(self, rec: ProbeRecord) -> None:
        assert self._sem is not None
        async with self._sem:
            try:
                await self._send_probe(rec)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # 发送失败也要定稿，避免槽位/UI 悬空
                rec.status = "error"
                rec.error = f"发送失败: {exc}"
                rec.settled_offset_ms = (self._clock() - self.started_ns) / 1_000_000.0
                self._log("send_error", f"#{rec.index} {rec.error}")
                return
            if rec.status != "pending" or rec.event is None:
                return
            # 时限从本探针发出起算。
            try:
                await asyncio.wait_for(rec.event.wait(), timeout=self.timeout_ms / 1000.0)
            except asyncio.TimeoutError:
                self._settle_timeout(rec)

    async def _send_probe(self, rec: ProbeRecord) -> None:
        rec.send_ns = self._clock()
        rec.send_wall_ms = time.time() * 1000.0
        ntp_ticks = unix_ns_to_ntp_ticks(time.time_ns())
        lsr = lsr_from_ntp(ntp_ticks)
        # 保证一轮内 (SSRC, LSR) 唯一：撞刻度时把 NTP 顺移一个 LSR 单位。
        while lsr in self._used_lsr:
            ntp_ticks = (ntp_ticks + (1 << 16)) & ((1 << 64) - 1)
            lsr = lsr_from_ntp(ntp_ticks)
        self._used_lsr.add(lsr)
        rec.lsr = lsr

        if self.link_delay_ms > 0:
            # 模拟单向链路传播：计时起点已在上方记录，延迟计入往返。
            await asyncio.sleep(self.link_delay_ms / 1000.0)

        packet = make_rtcp_sr(self.ssrc, ntp_ticks, rtp_ts=0)
        if self._transport is None or getattr(self._transport, "is_closing", lambda: False)():
            raise RuntimeError("probe UDP transport 不可用")
        self._transport.sendto(packet)  # type: ignore[attr-defined]
        self._log(
            "sent",
            f"#{rec.index} SR 已发 lsr={lsr:08X}",
            index=rec.index,
            lsr=lsr,
            lsr_hex=f"0x{lsr:08X}",
        )

    # ---- RR 接收与匹配 -------------------------------------------------
    def on_datagram(self, data: bytes, addr=None, recv_ns: int | None = None) -> None:
        now = self._clock() if recv_ns is None else recv_ns
        try:
            blocks = parse_rtcp_receiver_reports(data)
        except Exception:
            log.exception("probe RR 解析失败")
            return
        for block in blocks:
            self._handle_block(block, now, addr)

    def _handle_block(self, block, now_ns: int, addr=None) -> None:
        # 报告块的源 SSRC 必须是本轮探针的独立 SSRC。
        if block.source_ssrc != self.ssrc:
            self.unmatched_count += 1
            self._log("unmatched_ssrc",
                      f"RR 源 SSRC 0x{block.source_ssrc:08X} 不属于本轮 0x{self.ssrc:08X}")
            return

        pending = next(
            (
                r
                for r in self.records
                if r.status == "pending" and r.send_ns is not None and r.lsr == block.lsr
            ),
            None,
        )
        if pending is not None:
            self._settle_reply(pending, block, now_ns)
            return

        settled = next((r for r in self.records if r.lsr == block.lsr and r.status != "pending"), None)
        if settled is not None:
            # 已结算：迟到（超时后到达）或重复（已回复后再次到达），只计数不改写。
            if settled.status == "timeout":
                self.late_count += 1
                settled.late_replies += 1
                self._log(
                    "late_rr",
                    f"#{settled.index} 超时后收到迟到 RR（第 {settled.late_replies} 次），结果不改写",
                    index=settled.index,
                    lsr=block.lsr,
                )
            elif settled.status == "replied":
                self.duplicate_count += 1
                settled.duplicate_replies += 1
                self._log(
                    "duplicate_rr",
                    f"#{settled.index} 收到重复 RR（第 {settled.duplicate_replies} 次），结果不改写",
                    index=settled.index,
                    lsr=block.lsr,
                )
            else:
                self.unmatched_count += 1
        else:
            self.unmatched_count += 1
            self._log("unmatched_lsr", f"RR LSR 0x{block.lsr:08X} 找不到本轮探针")

    def _settle_reply(self, rec: ProbeRecord, block, now_ns: int) -> None:
        assert rec.send_ns is not None
        rtt_ns = max(0, now_ns - rec.send_ns)
        rec.status = "replied"
        rec.rtt_total_ms = rtt_ns / 1_000_000.0
        rec.dlsr_ms = dlr_to_ms(block.dlr)
        # 扣掉诊断端等待：净 RTT 近似链路往返（含两端少量处理/量化残差）。
        rec.net_rtt_ms = rec.rtt_total_ms - rec.dlsr_ms
        rec.settled_offset_ms = (now_ns - self.started_ns) / 1_000_000.0
        self.matched_count += 1
        self._log(
            "replied",
            f"#{rec.index} 匹配成功：总往返 {rec.rtt_total_ms:.2f} ms，"
            f"DLSR {rec.dlsr_ms:.2f} ms，净 RTT {rec.net_rtt_ms:.2f} ms",
            index=rec.index,
            rtt_total_ms=round(rec.rtt_total_ms, 3),
            dlsr_ms=round(rec.dlsr_ms, 3),
            net_rtt_ms=round(rec.net_rtt_ms, 3),
        )
        if rec.event is not None:
            rec.event.set()

    def _settle_timeout(self, rec: ProbeRecord) -> None:
        if rec.status != "pending":
            return
        rec.status = "timeout"
        rec.settled_offset_ms = (self._clock() - self.started_ns) / 1_000_000.0
        self._log(
            "timeout",
            f"#{rec.index} 发出后 {self.timeout_ms} ms 无匹配 RR，记超时定稿",
            index=rec.index,
            timeout_ms=self.timeout_ms,
        )

    # ---- 快照 ----------------------------------------------------------
    def counts(self) -> dict:
        return {
            "total": self.count,
            "pending": sum(1 for r in self.records if r.status == "pending"),
            "replied": sum(1 for r in self.records if r.status == "replied"),
            "timeout": sum(1 for r in self.records if r.status == "timeout"),
            "error": sum(1 for r in self.records if r.status == "error"),
            "matched": self.matched_count,
            "late": self.late_count,
            "duplicate": self.duplicate_count,
            "unmatched": self.unmatched_count,
        }

    def snapshot(self) -> dict:
        end_ns = self.finished_ns if self.finished_ns is not None else self._clock()
        return {
            "run_id": self.run_id,
            "status": self.status,
            "ssrc": self.ssrc,
            "ssrc_hex": f"0x{self.ssrc:08X}",
            "count": self.count,
            "max_inflight": self.max_inflight,
            "timeout_ms": self.timeout_ms,
            "link_delay_ms": self.link_delay_ms,
            "elapsed_ms": round((end_ns - self.started_ns) / 1_000_000.0, 1),
            "counts": self.counts(),
            "records": [r.as_dict() for r in self.records],
            "events": list(self.events[-MAX_EVENTS:]),
        }


class ProbeReplyProtocol(asyncio.DatagramProtocol):
    """探针专用 UDP 出口：从发送 SR 的同一 socket 收 RR。"""

    def __init__(self, service: "ProbeService") -> None:
        self.service = service

    def datagram_received(self, data: bytes, addr) -> None:
        self.service.on_datagram(data, addr)

    def error_received(self, exc: Exception) -> None:  # pragma: no cover - 环境相关
        log.warning("probe udp error: %s", exc)


class ProbeService:
    """样例端探针服务：持有一个 UDP socket，管理最近的探针轮次。"""

    def __init__(self, target_host: str, target_port: int, link_delay_ms: float = 0.0) -> None:
        self.target_host = target_host
        self.target_port = target_port
        self.link_delay_ms = link_delay_ms
        self.transport: asyncio.BaseTransport | None = None
        self.protocol: ProbeReplyProtocol | None = None
        self.runs: dict[str, ProbeRun] = {}
        self.current_id: str | None = None

    async def start(self) -> None:
        loop = asyncio.get_running_loop()
        self.protocol = ProbeReplyProtocol(self)
        self.transport, _ = await loop.create_datagram_endpoint(
            lambda: self.protocol,
            local_addr=("0.0.0.0", 0),
            remote_addr=(self.target_host, self.target_port),
            family=socket.AF_INET,
        )
        actual = self.transport.get_extra_info("socket").getsockname()[1]
        log.info("probe socket udp/%d -> %s:%d", actual, self.target_host, self.target_port)

    async def stop(self) -> None:
        for run in self.runs.values():
            run.cancel()
        if self.transport is not None:
            self.transport.close()
            self.transport = None

    def on_datagram(self, data: bytes, addr) -> None:
        # RR 块里带源 SSRC，按它路由到对应 run；旧 run 的迟到/重复 RR 也能结算计数。
        try:
            blocks = parse_rtcp_receiver_reports(data)
        except Exception:
            log.exception("probe service 解析 RR 失败")
            return
        touched: set[str] = set()
        for block in blocks:
            run = next((r for r in self.runs.values() if r.ssrc == block.source_ssrc), None)
            if run is not None and run.run_id not in touched:
                touched.add(run.run_id)
                run.on_datagram(data, addr)

    async def run_probe(
        self,
        *,
        run_id: str,
        ssrc: int,
        count: int = PROBE_COUNT,
        max_inflight: int = PROBE_MAX_INFLIGHT,
        timeout_ms: int = 1000,
    ) -> dict:
        run = ProbeRun(
            run_id=run_id,
            ssrc=ssrc,
            count=count,
            max_inflight=max_inflight,
            timeout_ms=timeout_ms,
            link_delay_ms=self.link_delay_ms,
        )
        self.runs[run_id] = run
        self.current_id = run_id
        run.start(self.transport)
        # 保留最近若干轮；更老的轮次取消其任务（RR 路由仍按 SSRC 匹配不到也无害）。
        if len(self.runs) > MAX_RETAINED_RUNS:
            for old_id in list(self.runs)[:-MAX_RETAINED_RUNS]:
                old = self.runs.pop(old_id)
                old.cancel()
        return run.snapshot()

    def state(self) -> dict:
        run = self.runs.get(self.current_id) if self.current_id else None
        if run is None:
            return {
                "status": "idle",
                "run_id": None,
                "count": PROBE_COUNT,
                "max_inflight": PROBE_MAX_INFLIGHT,
                "counts": {"total": PROBE_COUNT, "pending": 0, "replied": 0, "timeout": 0,
                           "error": 0, "matched": 0, "late": 0, "duplicate": 0, "unmatched": 0},
                "records": [],
                "events": [],
                "target": {"host": self.target_host, "port": self.target_port,
                           "link_delay_ms": self.link_delay_ms},
            }
        snap = run.snapshot()
        snap["target"] = {
            "host": self.target_host,
            "port": self.target_port,
            "link_delay_ms": self.link_delay_ms,
        }
        return snap


def probe_config_from_env() -> dict:
    """探针目标默认沿用视频 RTCP 口配置（DIAG_HOST / VIDEO_RTCP_PORT）。"""
    return {
        "target_host": os.environ.get(
            "PROBE_TARGET_HOST", os.environ.get("DIAG_HOST", "diag")
        ),
        "target_port": int(
            os.environ.get("PROBE_TARGET_PORT", os.environ.get("VIDEO_RTCP_PORT", "5007"))
        ),
        "link_delay_ms": float(os.environ.get("PROBE_LINK_DELAY_MS", "0")),
    }


__all__ = [
    "PROBE_COUNT",
    "PROBE_MAX_INFLIGHT",
    "ProbeRecord",
    "ProbeRun",
    "ProbeService",
    "ProbeReplyProtocol",
    "probe_config_from_env",
]
