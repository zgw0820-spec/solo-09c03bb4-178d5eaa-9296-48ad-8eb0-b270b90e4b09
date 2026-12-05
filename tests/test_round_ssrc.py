from diag.measurement import MarkerObs, ReportObs, new_round

SSRC_OLD = 0xA0000001
SSRC_NEW = 0xA0001AB6


def test_old_source_rejected_after_switch():
    r = new_round(1000, excluded_ssrc={"audio": [SSRC_OLD], "video": []})
    # 新源先到，锁定本轮音频 SSRC。
    assert r.add_marker("audio", MarkerObs(SSRC_NEW, 100, 1, r.started_ns + 1))
    # 旧源迟到，应被排除。
    assert not r.add_marker("audio", MarkerObs(SSRC_OLD, 90, 1, r.started_ns + 2))
    assert not r.add_report("audio", ReportObs(SSRC_OLD, 1, 90, r.started_ns + 3))
    snap = r.snapshot(r.started_ns + 1000)
    assert snap["accepted_ssrc"]["audio"] == "0xA0001AB6"
    assert snap["rejected_ssrc"]["audio"]["0xA0000001"] == 2
    assert snap["rejected_packets"]["audio"] == 2


def test_second_ssrc_same_round_rejected():
    r = new_round(1000)
    assert r.add_marker("video", MarkerObs(0xB1, 10, 1, r.started_ns + 1))
    assert not r.add_marker("video", MarkerObs(0xB2, 20, 2, r.started_ns + 2))
    assert r.rejected["video"] == 1
