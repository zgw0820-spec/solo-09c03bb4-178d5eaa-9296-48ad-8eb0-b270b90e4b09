from diag.measurement import MarkerObs, ReportObs, compute_track
from diag.protocol import unix_ns_to_ntp_ticks

MASK32 = 0xFFFFFFFF


def ntp_from_unix_ms(ms):
    return unix_ns_to_ntp_ticks(int(ms * 1_000_000))


def obs(ssrc, rtp_ts):
    return ReportObs(ssrc=ssrc, ntp_ticks=ntp_from_unix_ms(1_700_000_000_000), rtp_ts=rtp_ts, arrival_ns=0)


def hw(markers, reports, track="video", start_ns=0):
    return compute_track(track, markers, reports, start_ns)


def test_interpolated_across_32bit_wrap():
    # RTP 时间戳紧邻回绕：之前 0xFFFF0000，之后 0x00010000，跨度 0x20000。
    ssrc = 7
    before = ReportObs(ssrc, ntp_from_unix_ms(1_700_000_000_000), 0xFFFF0000, 0)
    after = ReportObs(ssrc, ntp_from_unix_ms(1_700_000_001_000), 0x00010000, 0)
    marker = MarkerObs(ssrc, 0xFFFF8000, 1, 10)
    r = hw([marker], [before, after])
    assert r.quality == "measured"
    assert r.bracketing_reports == 2
    # 标记在 RTP 跨度 1/4 处 -> NTP 应落在 250ms 处。
    send_ms = r.send_time_ms
    expected_ms = 1_700_000_000_250
    assert abs(send_ms - expected_ms) <= 1.0


def test_single_report_estimate():
    ssrc = 7
    marker = MarkerObs(ssrc, 0x00010000, 1, 10)
    # 报告晚于标记 9000 刻度（90kHz -> 100ms）。
    rep = ReportObs(ssrc, ntp_from_unix_ms(1_700_000_000_000), 0x00010000 + 9000, 0)
    r = hw([marker], [rep])
    assert r.quality == "estimated"
    assert r.method == "nominal"
    assert abs(r.send_time_ms - 1_699_999_999_900) <= 1.0


def test_missing_report_track_and_ssrc_filter():
    old = 0xA0
    new = 0xA1
    m = MarkerObs(new, 500, 1, 10)
    reps = [
        ReportObs(old, ntp_from_unix_ms(1_700_000_000_000), 400, 0),  # 旧源，应被忽略
        ReportObs(new, ntp_from_unix_ms(1_700_000_000_000), 500, 0),
    ]
    r = hw([m], reps)
    assert r.ssrc == new
    assert r.reports_collected == 1
    assert r.quality == "measured"


def test_no_marker():
    r = hw([], [obs(1, 1)], track="audio")
    assert r.issues and r.quality == "missing_marker"


def test_round_metrics_send_arrival_offset():
    from diag.measurement import new_round
    r = new_round(1000)
    # 视频标记与报告都晚 60ms 发送；视频链路再晚 40ms 到达。
    base_ntp = 1_700_000_000_000
    # 标记在 RTP 轴上位于两份报告起点后 25ms（跨度 100ms）。
    t0 = r.started_ns
    a_m = MarkerObs(1, 4800, 0, t0 + 10_000_000)
    a_r1 = ReportObs(1, ntp_from_unix_ms(base_ntp), 0, 0)
    a_r2 = ReportObs(1, ntp_from_unix_ms(base_ntp + 1000), 48000, 0)
    v_m = MarkerObs(2, 9000, 0, t0 + 50_000_000)  # 视频标记比音频晚 40ms 到达
    v_r1 = ReportObs(2, ntp_from_unix_ms(base_ntp + 60), 0, 0)
    v_r2 = ReportObs(2, ntp_from_unix_ms(base_ntp + 60 + 1000), 90000, 0)
    for x in (a_m, v_m):
        r.markers["audio" if x is a_m else "video"].append(x)
    r.reports["audio"] += [a_r1, a_r2]
    r.reports["video"] += [v_r1, v_r2]
    snap = r.snapshot()
    assert abs(snap["send_diff_ms"] - (-60)) < 1.0
    assert abs(snap["arrival_diff_ms"] - (-40)) < 1.0
    assert abs(snap["offset_ms"] - 20) < 1.0
