#!/usr/bin/env bash
# 本机无容器时的等价试跑：一个样例端 + 一个诊断端，跑一轮并打印三项指标。
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PY="${PYTHON:-python3}"
cd "$ROOT"

DIAG_HOST=127.0.0.1 "$PY" -m uvicorn diag.sample_app:build_app --factory --host 127.0.0.1 --port 8100 \
  >/tmp/smoke-sample.log 2>&1 &
SAMPLE_PID=$!
sleep 1.2
DIAG_HOST=127.0.0.1 SAMPLE_URL=http://127.0.0.1:8100 \
  "$PY" -m uvicorn diag.app:build_app --factory --host 127.0.0.1 --port 8200 \
  >/tmp/smoke-diag.log 2>&1 &
DIAG_PID=$!
trap 'kill $SAMPLE_PID $DIAG_PID 2>/dev/null || true' EXIT
sleep 1.5

curl -sS -X POST http://127.0.0.1:8200/api/rounds \
  -H 'content-type: application/json' \
  -d '{"wait_timeout_ms":1000,"trigger_sample":true}' >/dev/null
sleep 1.3
curl -sS http://127.0.0.1:8200/api/state | "$PY" -c '
import json,sys
s=json.load(sys.stdin)
print("status      ", s["status"], "-", s["result_note"])
print("send diff   ", s["send_diff_ms"], "ms")
print("arrival diff", s["arrival_diff_ms"], "ms")
print("offset      ", s["offset_ms"], "ms  (arrival - send)")
for t, v in s["tracks"].items():
    print("  %-5s %s %s/%s reports=%s bracketing=%s" % (
        t, v["ssrc_hex"], v["quality"], v["method"],
        v["reports_collected"], v["bracketing_reports"]))
'
