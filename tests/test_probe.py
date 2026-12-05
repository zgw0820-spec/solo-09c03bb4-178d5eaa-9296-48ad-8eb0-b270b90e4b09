"""视频 RTCP SR->RR 探针：协议编解码、匹配结算、窗口、超时/迟到/重复。"""

from __future__ import annotations

import asyncio
import time

import pytest

from diag.probe import ProbeRun, ProbeService
from diag.probe_responder import ProbeResponder
from diag.protocol import (
    dlr_from_elapsed_ns,
    dlr_to_ms,
    lsr_from_ntp,
    make_rtcp_rr,
    make_rtcp_sr,
    parse_rtcp_receiver_reports,
)
from diag.receiver import ReceiverHub

REPORTER = 0x44494147
PROBE_SSRC = 0xC0FFEE01


# ---------------------------------------------------------------------------
# 协议层
# ---------------------------------------------------------------------------

def test_rr_wire_format_and_parse():
    ntp = 0x00000001_00000000
    lsr = lsr_from_ntp(ntp)
    assert lsr == 0x00010000  # (ntp >> 16) & 0xffffffff
    dlr = dlr_from_elapsed_ns(1_000_000)  # 1 ms
    assert dlr == 66  # round(1e6ns * 65536 / 1e9) = 65.536 -> 66
    assert abs(dlr_to_ms(dlr) - 1.007) < 0.01

    rr = make_rtcp_rr(REPORTER, PROBE_SSRC, lsr, dlr)
    assert len(rr) == 32
    assert rr[0] == 0x81  # V=2, RC=1
    assert rr[1] == 201  # RR
    assert int.from_bytes(rr[2:4], "big") == 7  # length = 7 words

    blocks = parse_rtcp_receiver_reports(rr)
    assert len(blocks) == 1
    b = blocks[0]
    assert b.reporter_ssrc == REPORTER
    assert b.source_ssrc == PROBE_SSRC
    assert b.lsr == lsr
    assert b.dlr == dlr


def test_rr_compound_after_sr_parses_both_walks():
    sr = make_rtcp_sr(PROBE_SSRC, 0x123456789ABCDEF0, 90000)
    rr = make_rtcp_rr(REPORTER, PROBE_SSRC, 0x56789ABC, 100)
    blocks = parse_rtcp_receiver_reports(sr + rr)
    assert len(blocks) == 1
    assert blocks[0].lsr == 0x56789ABC


# ---------------------------------------------------------------------------
# 结算逻辑（假时钟 + 假 transport，确定性算术）
# ---------------------------------------------------------------------------

class FakeClock:
    def __init__(self, ns: int = 1_700_000_000_000_000_000) -> None:
        self.ns = ns

    def now(self) -> int:
        return self.ns

    def advance_ms(self, ms: float) -> None:
        self.ns += int(ms * 1_000_000)


class FakeTransport:
    def __init__(self) -> None:
        self.sent: list[tuple[bytes, object]] = []
        self.closed = False

    def sendto(self, data: bytes, addr=None) -> None:
        self.sent.append((data, addr))

    def is_closing(self) -> bool:
        return self.closed


def _run_async(coro):
    return asyncio.run(coro)


def test_out_of_order_replies_settle_with_net_rtt_minus_dlsr():
    clock = FakeClock()

    async def scenario():
        run = ProbeRun(
            run_id="t1", ssrc=PROBE_SSRC, count=3, max_inflight=3,
            timeout_ms=5000, clock=clock.now,
        )
        transport = FakeTransport()
        run.start(transport)
        await asyncio.sleep(0.05)
        assert len(transport.sent) == 3
        assert all(len(pkt) == 28 and pkt[1] == 200 for pkt, _ in transport.sent)

        # 链路往返 50ms；诊断端 DLSR 20ms -> 净 RTT 30ms。故意逆序回 RR。
        clock.advance_ms(50)
        for rec in reversed(run.records):
            rr = make_rtcp_rr(REPORTER, run.ssrc, rec.lsr, dlr_from_elapsed_ns(20_000_000))
            run.on_datagram(rr, ("127.0.0.1", 1234))
        await asyncio.sleep(0.05)

        snap = run.snapshot()
        assert snap["status"] == "finished"
        assert snap["counts"]["replied"] == 3
        for rec in run.records:
            assert rec.status == "replied"
            assert rec.rtt_total_ms == pytest.approx(50.0, abs=0.01)
            assert rec.dlsr_ms == pytest.approx(20.0, abs=0.05)
            assert rec.net_rtt_ms == pytest.approx(30.0, abs=0.06)
        # 逆序到达也全部立即结算，记录仍按发送序号排列。
        assert [r.index for r in run.records] == [1, 2, 3]

    _run_async(scenario())


def test_timeout_settles_and_late_rr_cannot_rewrite():
    async def scenario():
        run = ProbeRun(run_id="t2", ssrc=PROBE_SSRC, count=2, max_inflight=2,
                       timeout_ms=120)
        transport = FakeTransport()
        run.start(transport)
        await asyncio.sleep(0.35)  # 超过各自时限
        assert all(r.status == "timeout" for r in run.records)
        timed_out = run.records[0]
        assert timed_out.rtt_total_ms is None and timed_out.net_rtt_ms is None
        frozen = timed_out.settled_offset_ms

        # 迟到 RR（两次）：只计 late，不改写任何字段。
        for _ in range(2):
            rr = make_rtcp_rr(REPORTER, run.ssrc, timed_out.lsr, dlr_from_elapsed_ns(5_000_000))
            run.on_datagram(rr, ("127.0.0.1", 1))
        assert run.late_count == 2
        assert timed_out.late_replies == 2
        assert timed_out.status == "timeout"
        assert timed_out.settled_offset_ms == frozen
        assert timed_out.rtt_total_ms is None

    _run_async(scenario())


def test_duplicate_rr_does_not_overwrite_first_result():
    async def scenario():
        run = ProbeRun(run_id="t3", ssrc=PROBE_SSRC, count=1, max_inflight=1,
                       timeout_ms=5000)
        transport = FakeTransport()
        run.start(transport)
        await asyncio.sleep(0.05)
        rec = run.records[0]

        rr1 = make_rtcp_rr(REPORTER, run.ssrc, rec.lsr, dlr_from_elapsed_ns(10_000_000))
        run.on_datagram(rr1, ("127.0.0.1", 1))
        assert rec.status == "replied"
        first_dlsr = rec.dlsr_ms
        first_net = rec.net_rtt_ms

        # 重复回报携带夸张 DLSR，不得覆盖。
        rr2 = make_rtcp_rr(REPORTER, run.ssrc, rec.lsr, dlr_from_elapsed_ns(999_000_000))
        run.on_datagram(rr2, ("127.0.0.1", 1))
        assert run.duplicate_count == 1
        assert rec.duplicate_replies == 1
        assert rec.dlsr_ms == first_dlsr
        assert rec.net_rtt_ms == first_net

    _run_async(scenario())


def test_wrong_ssrc_and_lsr_count_unmatched():
    async def scenario():
        run = ProbeRun(run_id="t4", ssrc=PROBE_SSRC, count=1, max_inflight=1,
                       timeout_ms=5000)
        run.start(FakeTransport())
        await asyncio.sleep(0.05)
        rec = run.records[0]

        wrong_ssrc = make_rtcp_rr(REPORTER, 0xDEADBEEF, rec.lsr, 10)
        run.on_datagram(wrong_ssrc)
        wrong_lsr = make_rtcp_rr(REPORTER, run.ssrc, (rec.lsr ^ 0xFFFFFFFF) & 0xFFFFFFFF, 10)
        run.on_datagram(wrong_lsr)
        assert run.unmatched_count == 2
        assert rec.status == "pending"

    _run_async(scenario())


def test_concurrency_window_capped_at_three_then_refills():
    async def scenario():
        run = ProbeRun(run_id="t5", ssrc=PROBE_SSRC, count=6, max_inflight=3,
                       timeout_ms=5000)
        transport = FakeTransport()
        run.start(transport)
        await asyncio.sleep(0.1)
        # 初始最多 3 个在途：只发出前 3 个。
        assert len(transport.sent) == 3

        async def reply_pending():
            pending = [r for r in run.records
                       if r.status == "pending" and r.send_ns is not None]
            for rec in pending:
                rr = make_rtcp_rr(REPORTER, run.ssrc, rec.lsr, 0)
                run.on_datagram(rr)

        await reply_pending()
        await asyncio.sleep(0.1)
        # 槽位释放后补发第 4..6 个。
        assert len(transport.sent) == 6
        await reply_pending()
        await asyncio.sleep(0.1)
        assert run.counts()["replied"] == 6
        assert run.status == "finished"

    _run_async(scenario())


def test_lsr_uniqueness_for_burst_sends():
    # 即使时钟刻度相同，构造器也保证一轮内 LSR 不撞车。
    clock = FakeClock()

    async def scenario():
        run = ProbeRun(run_id="t6", ssrc=PROBE_SSRC, count=6, max_inflight=6,
                       timeout_ms=5000, clock=clock.now)
        run.start(FakeTransport())
        await asyncio.sleep(0.05)
        lsrs = [r.lsr for r in run.records]
        assert len(set(lsrs)) == 6

    _run_async(scenario())


# ---------------------------------------------------------------------------
# 诊断端应答器（假 protocol/transport）
# ---------------------------------------------------------------------------

class FakeProtocol:
    def __init__(self) -> None:
        self.transport = FakeTransport()


def test_responder_echoes_lsr_and_measures_dlsr():
    async def scenario():
        resp = ProbeResponder()
        session = resp.register("r1", PROBE_SSRC, first_delay_ms=0)
        proto = FakeProtocol()
        ntp = 0x00000002_00000000
        sr = make_rtcp_sr(PROBE_SSRC, ntp, 0)
        recv_ns = time.monotonic_ns() - 5_000_000  # 模拟 5ms 前收到
        handled = resp.handle_datagram(sr, ("10.0.0.1", 40000), recv_ns, proto)
        assert handled is True
        assert len(proto.transport.sent) == 1
        rr_bytes, addr = proto.transport.sent[0]
        assert addr == ("10.0.0.1", 40000)
        blocks = parse_rtcp_receiver_reports(rr_bytes)
        assert len(blocks) == 1
        b = blocks[0]
        assert b.source_ssrc == PROBE_SSRC
        assert b.lsr == lsr_from_ntp(ntp)
        assert b.dlr > 0  # 回调到发送有真实等待
        assert session.replied == 1 and resp.total_rr_sent == 1

        # 非探针 SSRC 的 SR 不被消费。
        other = make_rtcp_sr(0xB0000001, ntp, 0)
        assert resp.handle_datagram(other, ("10.0.0.2", 1), time.monotonic_ns(), proto) is False
        assert len(proto.transport.sent) == 1

    _run_async(scenario())


def test_responder_first_probe_delay_included_in_dlsr():
    async def scenario():
        resp = ProbeResponder()
        session = resp.register("r2", PROBE_SSRC, first_delay_ms=60)
        proto = FakeProtocol()
        sr = make_rtcp_sr(PROBE_SSRC, 0x00000003_00000000, 0)
        resp.handle_datagram(sr, ("127.0.0.1", 1), time.monotonic_ns(), proto)
        # 延迟任务尚未发出 RR。
        assert len(proto.transport.sent) == 0
        await asyncio.sleep(0.2)
        assert len(proto.transport.sent) == 1
        blocks = parse_rtcp_receiver_reports(proto.transport.sent[0][0])
        assert dlr_to_ms(blocks[0].dlr) >= 50.0
        assert session.delayed == 1 and session.replied == 1
        assert session.replies[0]["applied_delay_ms"] == 60.0
        assert session.replies[0]["dlsr_ms"] >= 55.0

    _run_async(scenario())


# ---------------------------------------------------------------------------
# 真实 UDP 回环集成：ReceiverHub(视频 RTCP 口) <-> ProbeService
# ---------------------------------------------------------------------------

def test_udp_loopback_six_probes_all_settle():
    async def scenario():
        hub = ReceiverHub({("video", "rtcp"): 0})
        responder = ProbeResponder()
        hub.probe = responder
        await hub.start()
        port = hub.bound_ports[("video", "rtcp")]
        svc = ProbeService("127.0.0.1", port, link_delay_ms=0.0)
        await svc.start()
        try:
            ssrc = 0x1234ABCD
            responder.register("it-happy", ssrc, first_delay_ms=0)
            await svc.run_probe(run_id="it-happy", ssrc=ssrc, count=6,
                                max_inflight=3, timeout_ms=2000)
            run = svc.runs["it-happy"]
            for _ in range(100):
                if run.status == "finished":
                    break
                await asyncio.sleep(0.05)
            snap = run.snapshot()
            assert snap["counts"]["replied"] == 6, snap
            assert snap["counts"]["timeout"] == 0
            for rec in run.records:
                assert rec.net_rtt_ms is not None and rec.net_rtt_ms >= -1.0
                assert rec.dlsr_ms is not None and rec.dlsr_ms >= 0.0
            assert responder.snapshot()["total_rr_sent"] == 6
        finally:
            await svc.stop()
            await hub.stop()

    _run_async(scenario())


def test_udp_loopback_first_delay_creates_late_timeout():
    async def scenario():
        hub = ReceiverHub({("video", "rtcp"): 0})
        responder = ProbeResponder()
        hub.probe = responder
        await hub.start()
        port = hub.bound_ports[("video", "rtcp")]
        svc = ProbeService("127.0.0.1", port, link_delay_ms=0.0)
        await svc.start()
        try:
            ssrc = 0x5678CDEF
            # 第一个探针延迟 700ms；探针时限仅 150ms -> 首探针超时，RR 迟到。
            responder.register("it-timeout", ssrc, first_delay_ms=700)
            await svc.run_probe(run_id="it-timeout", ssrc=ssrc, count=4,
                                max_inflight=3, timeout_ms=150)
            run = svc.runs["it-timeout"]
            for _ in range(60):  # 最多 3s 等 run 定稿
                if run.status == "finished":
                    break
                await asyncio.sleep(0.05)
            assert run.status == "finished"
            snap = run.snapshot()
            # 除第一个（被加延迟）外，其余 3 个立即得到 RR。
            assert snap["counts"]["replied"] == 3, snap
            assert snap["counts"]["timeout"] == 1, snap
            victim = next(r for r in run.records if r.status == "timeout")
            assert victim.rtt_total_ms is None
            # 等诊断端延迟 RR（约 700ms）发出并路由为迟到回报。
            for _ in range(60):
                if run.late_count >= 1:
                    break
                await asyncio.sleep(0.05)
            assert run.late_count >= 1
            assert victim.status == "timeout"  # 迟到回报不改写
            # 被加延迟的是“诊断端收到的第一个探针”：其 DLSR 实测值记录在
            # 诊断端应答器快照里（>= 配置的 700ms），且只此一条。
            resp_snap = responder.snapshot()["current"]
            assert resp_snap["delayed"] == 1
            slow_replies = [r for r in resp_snap["replies"] if r["dlsr_ms"] >= 600]
            assert len(slow_replies) == 1
            assert slow_replies[0]["applied_delay_ms"] == 700
        finally:
            await svc.stop()
            await hub.stop()

    _run_async(scenario())
