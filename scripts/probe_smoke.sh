#!/usr/bin/env bash
# 探针试测端到端自测：本机起样例端 + 诊断端（等价 docker compose 的双进程路径），
# 跑三个场景并做断言：
#   A. 6 探针全回报 + 首探针额外延迟 250ms（逆序回报、DLSR 扣除）
#   B. 时限 250ms + 首探针延迟 1200ms -> 1 超时、迟到 RR 不改写
#   C. 探针之后照常发起打板测量，视频轨道 SSRC 不被探针污染
# 可用 PYTHON=/path/python 指定解释器；PROBE_LINK_DELAY_MS 可加模拟链路延迟。
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PY="${PYTHON:-python3}"
cd "$ROOT"

SAMPLE_HTTP=8110
DIAG_HTTP=8210
A_RTP=5104; A_RTCP=5105; V_RTP=5106; V_RTCP=5107
BASE_D=http://127.0.0.1:${DIAG_HTTP}
BASE_S=http://127.0.0.1:${SAMPLE_HTTP}
WORK=/tmp/probe-smoke
mkdir -p "$WORK"

cleanup() { kill "$SAMPLE_PID" "$DIAG_PID" 2>/dev/null || true; }
trap cleanup EXIT

DIAG_HOST=127.0.0.1 \
AUDIO_RTP_PORT=$A_RTP AUDIO_RTCP_PORT=$A_RTCP \
VIDEO_RTP_PORT=$V_RTP VIDEO_RTCP_PORT=$V_RTCP \
PROBE_LINK_DELAY_MS="${PROBE_LINK_DELAY_MS:-0}" \
"$PY" -m uvicorn diag.sample_app:build_app --factory --host 127.0.0.1 --port "$SAMPLE_HTTP" \
  >"$WORK/sample.log" 2>&1 &
SAMPLE_PID=$!
sleep 1.2

DIAG_HOST=127.0.0.1 SAMPLE_URL="$BASE_S" \
DIAG_AUDIO_PORT=$A_RTP DIAG_AUDIO_RTCP_PORT=$A_RTCP \
DIAG_VIDEO_PORT=$V_RTP DIAG_VIDEO_RTCP_PORT=$V_RTCP \
"$PY" -m uvicorn diag.app:build_app --factory --host 127.0.0.1 --port "$DIAG_HTTP" \
  >"$WORK/diag.log" 2>&1 &
DIAG_PID=$!
sleep 1.8

curl -fsS "$BASE_D/api/health" >/dev/null
curl -fsS "$BASE_S/api/health" >/dev/null 2>&1 || true
curl -fsS -o /dev/null "$BASE_D/"
curl -fsS -o /dev/null "$BASE_S/"
echo "== 双端已启动：诊断 $BASE_D 样例 $BASE_S =="

wait_probe_settled() {
  local out="$1" deadline=$((SECONDS + 8))
  while (( SECONDS < deadline )); do
    curl -fsS "$BASE_D/api/probe/state" >"$out"
    if "$PY" - "$out" <<'PY'
import json, sys
s = json.load(open(sys.argv[1]))
sys.exit(0 if s.get("status") == "finished" else 1)
PY
    then return 0; fi
    sleep 0.15
  done
  return 1
}

# ---- 场景 A：全回报 + 首探针延迟 -----------------------------------------
echo "== 场景 A：timeout=1500ms first_delay=250ms =="
curl -fsS -X POST "$BASE_D/api/probe/start" -H 'content-type: application/json' \
  -d '{"timeout_ms":1500,"first_delay_ms":250}' >"$WORK/startA.json"
wait_probe_settled "$WORK/stateA.json"
# 再等一下让诊断端延迟 RR 的 DLSR 落账（250ms 内已在时限内匹配，无需等）。
sleep 0.4
curl -fsS "$BASE_D/api/probe/state" >"$WORK/stateA.json"
"$PY" - "$WORK/stateA.json" <<'PY'
import json, sys
s = json.load(open(sys.argv[1]))
c = s["counts"]
print("A status:", s["status"], "counts:", c)
for r in s["records"]:
    print("  #%d %s send+%.1fms status=%-7s rtt=%s dlsr=%s net=%s" % (
        r["index"], r["ssrc_hex"], r["send_offset_ms"], r["status"],
        r["rtt_total_ms"], r["dlsr_ms"], r["net_rtt_ms"]))
assert c["replied"] == 6, c
assert c["timeout"] == 0, c
delayed = [r for r in s["records"] if r["dlsr_ms"] is not None and r["dlsr_ms"] >= 200]
assert len(delayed) == 1, [r["dlsr_ms"] for r in s["records"]]
assert delayed[0]["net_rtt_ms"] < 120, delayed[0]
for r in s["records"]:
    assert r["net_rtt_ms"] is not None and r["net_rtt_ms"] >= -5, r
resp = s["responder"]["current"]
assert resp["replied"] == 6 and resp["delayed"] == 1, resp
print("A PASS：6/6 回报，首探针 DLSR≈250ms 已扣除，净 RTT≈链路")
PY

# ---- 场景 B：短时限 + 大首延迟 -> 超时 + 迟到不改写 ------------------------
echo "== 场景 B：timeout=250ms first_delay=1200ms =="
curl -fsS -X POST "$BASE_D/api/probe/start" -H 'content-type: application/json' \
  -d '{"timeout_ms":250,"first_delay_ms":1200}' >"$WORK/startB.json"
wait_probe_settled "$WORK/stateB.json"
# 等到迟到 RR 被计数（诊断端 1200ms 后才发首探针 RR）。
deadline=$((SECONDS + 5))
while (( SECONDS < deadline )); do
  curl -fsS "$BASE_D/api/probe/state" >"$WORK/stateB.json"
  if "$PY" - "$WORK/stateB.json" <<'PY'
import json, sys
s = json.load(open(sys.argv[1]))
sys.exit(0 if s["counts"]["late"] >= 1 else 1)
PY
  then break; fi
  sleep 0.2
done
"$PY" - "$WORK/stateB.json" <<'PY'
import json, sys
s = json.load(open(sys.argv[1]))
c = s["counts"]
print("B status:", s["status"], "counts:", c)
for r in s["records"]:
    print("  #%d %s status=%-7s rtt=%s dlsr=%s net=%s late=%d dup=%d" % (
        r["index"], r["ssrc_hex"], r["status"], r["rtt_total_ms"],
        r["dlsr_ms"], r["net_rtt_ms"], r["late_replies"], r["duplicate_replies"]))
assert c["replied"] == 5, c
assert c["timeout"] == 1, c
assert c["late"] >= 1, c
victim = [r for r in s["records"] if r["status"] == "timeout"][0]
assert victim["rtt_total_ms"] is None and victim["net_rtt_ms"] is None
assert victim["late_replies"] >= 1
# 迟到后再次轮询结果必须保持不变（已结算不可改写）。
print("B PASS：1 超时定稿，迟到 RR 只计数不改写")
PY
cp "$WORK/stateB.json" "$WORK/stateB.frozen.json"
sleep 1.4
curl -fsS "$BASE_D/api/probe/state" >"$WORK/stateB2.json"
"$PY" - "$WORK/stateB.frozen.json" "$WORK/stateB2.json" <<'PY'
import json, sys
a = json.load(open(sys.argv[1])); b = json.load(open(sys.argv[2]))
ra = {r["index"]: r for r in a["records"]}
rb = {r["index"]: r for r in b["records"]}
for i, r in ra.items():
    assert rb[i]["status"] == r["status"]
    assert rb[i]["rtt_total_ms"] == r["rtt_total_ms"]
    assert rb[i]["net_rtt_ms"] == r["net_rtt_ms"]
assert b["counts"]["timeout"] == a["counts"]["timeout"] == 1
print("B 复核 PASS：迟到/重复后已结算结果未变（late=%d）" % b["counts"]["late"])
PY

# ---- 场景 C：探针与打板并行，打板照常且 SSRC 不被污染 --------------------
echo "== 场景 C：探针后发起打板测量 =="
curl -fsS -X POST "$BASE_D/api/rounds" -H 'content-type: application/json' \
  -d '{"wait_timeout_ms":1500,"trigger_sample":true}' >"$WORK/roundC.json"
sleep 1.9
curl -fsS "$BASE_D/api/state" >"$WORK/stateC.json"
"$PY" - "$WORK/stateC.json" <<'PY'
import json, sys
s = json.load(open(sys.argv[1]))
print("C clapper status:", s["status"], "-", s.get("result_note"))
print("  send_diff=%s arrival_diff=%s offset=%s" % (
    s.get("send_diff_ms"), s.get("arrival_diff_ms"), s.get("offset_ms")))
v = s["tracks"]["video"]; a = s["tracks"]["audio"]
print("  audio", a["ssrc_hex"], a["quality"], a["reports_collected"])
print("  video", v["ssrc_hex"], v["quality"], v["reports_collected"])
assert s["status"] in ("measured", "provisional"), s["status"]
assert v["ssrc_hex"] == "0xB0000001", v["ssrc_hex"]
assert a["ssrc_hex"] == "0xA0000001", a["ssrc_hex"]
assert v["reports_collected"] >= 2 and a["reports_collected"] >= 2
assert s["rejected_packets"] == {"audio": 0, "video": 0}, s["rejected_packets"]
print("C PASS：打板照常完成，视频/音频 SSRC 未被探针占用，无 SSRC 误拒")
PY

echo
echo "================ probe_smoke 全部场景通过 ================"
