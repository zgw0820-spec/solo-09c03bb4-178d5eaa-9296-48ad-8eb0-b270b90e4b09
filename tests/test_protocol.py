from diag.protocol import (
    MASK32, make_rtcp_sr, make_rtp, ntp_ticks_to_unix_ns, parse_rtcp_sender_reports,
    parse_rtp, rtp_delta, signed32, unix_ns_to_ntp_ticks, rtp_ticks_for_elapsed,
)


def test_rtp_delta_wraps():
    assert rtp_delta(10, MASK32 - 5) == 16
    assert rtp_delta(MASK32 - 4, 3) == MASK32 - 7
    assert signed32(10) == 10
    assert signed32(MASK32) == -1
    assert signed32(0x80000000) == -0x80000000


def test_ntp_roundtrip():
    ns = 1_700_000_000_123_456_789
    ticks = unix_ns_to_ntp_ticks(ns)
    back = ntp_ticks_to_unix_ns(ticks)
    assert abs(back - ns) <= 1_000_000_000 // (1 << 32) + 1


def test_parse_rtp_marker():
    pkt = make_rtp(True, 96, 7, 0xFFFFFF00, 0xA0000001, b"x")
    p = parse_rtp(pkt)
    assert p.marker and p.payload_type == 96 and p.seq == 7
    assert p.ssrc == 0xA0000001 and p.payload == b"x"


def test_rtcp_not_misread_as_rtp():
    sr = make_rtcp_sr(1, 2, 3)
    assert parse_rtp(sr) is None


def test_parse_sr_and_compound():
    sr1 = make_rtcp_sr(0xA0000001, 0x123456789ABCDEF0, 12345)
    sr2 = make_rtcp_sr(0xB0000001, 0x00000000FFFFFFFF, 90000)
    compound = sr1 + sr2
    got = parse_rtcp_sender_reports(compound)
    assert len(got) == 2
    assert got[0].ssrc == 0xA0000001
    assert got[0].ntp_ticks == 0x123456789ABCDEF0
    assert got[1].rtp_ts == 90000


def test_rtp_ticks_nominal():
    assert rtp_ticks_for_elapsed(48000, 1_000_000_000) == 48000
    assert rtp_ticks_for_elapsed(90000, 500_000_000) == 45000
