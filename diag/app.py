"""打板诊断页的 HTTP 控制面。"""

from __future__ import annotations

import asyncio
import logging
import os
import random
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from .measurement import Round, new_round
from .probe import PROBE_COUNT, PROBE_MAX_INFLIGHT
from .probe_responder import ProbeResponder
from .receiver import ReceiverHub

log = logging.getLogger("diag.app")
STATIC = Path(__file__).parent / "static"
VALID_CODECS = {"opus", "aac", "pcmu"}
MAX_TIMEOUT_MS = 10_000
MAX_PROBE_DELAY_MS = 10_000


class RoundRequest(BaseModel):
    wait_timeout_ms: int = Field(default=1100, ge=100, le=MAX_TIMEOUT_MS)
    trigger_sample: bool = True
    exclude_audio_ssrcs: list[str] = Field(default_factory=list)


class ProbeStartRequest(BaseModel):
    # 每个探针各自的回报时限，从该探针发出起算。
    timeout_ms: int = Field(default=1000, ge=100, le=MAX_TIMEOUT_MS)
    # 诊断端给“收到的第一个探针”额外增加的回报延迟（模拟诊断端处理/排队）。
    first_delay_ms: int = Field(default=0, ge=0, le=MAX_PROBE_DELAY_MS)


class CodecRequest(BaseModel):
    codec: str
    switch_ssrc: bool = True
    remeasure: bool = True
    wait_timeout_ms: int = Field(default=1100, ge=100, le=MAX_TIMEOUT_MS)


def _parse_ssrc(text: str) -> int:
    text = text.strip()
    value = int(text, 16) if text.lower().startswith("0x") else int(text, 0)
    return value & 0xFFFFFFFF


class DiagService:
    def __init__(self, hub: ReceiverHub, sample_url: str | None) -> None:
        self.hub = hub
        self.sample_url = sample_url
        self.http = httpx.AsyncClient(timeout=3.0)
        self.finalize_task: asyncio.Task | None = None
        self.last_final: dict | None = None
        self._all_audio_ssrcs: list[int] = []
        # 视频 RTCP 探针应答器：挂到 UDP hub 上，先于打板轮次分流探针 SR。
        self.responder = ProbeResponder()
        hub.probe = self.responder
        self._probe_ssrcs: set[int] = set()

    async def close(self) -> None:
        if self.finalize_task is not None:
            self.finalize_task.cancel()
        await self.http.aclose()

    def _new_probe_ssrc(self) -> int:
        """生成与媒体轨道/历史探针不冲突的独立 SSRC。"""
        used = set(self._probe_ssrcs)
        for round_ in (self.hub.current,):
            if round_ is not None:
                used.update(s for s in round_.accepted_ssrc.values() if s is not None)
        used.update([0xA0000001, 0xB0000001, self.responder.reporter_ssrc])
        for _ in range(100):
            ssrc = random.randrange(0x01000000, 0xF0000000)
            if ssrc not in used:
                self._probe_ssrcs.add(ssrc)
                return ssrc
        ssrc = random.getrandbits(32) | 0x01000000
        self._probe_ssrcs.add(ssrc)
        return ssrc

    # ---- 轮次 ---------------------------------------------------------
    def _start(self, wait_timeout_ms: int, exclude_audio: list[int] | None = None) -> Round:
        if self.finalize_task is not None:
            self.finalize_task.cancel()
        if self.hub.current is not None:
            self._remember_ssrcs(self.hub.current)
            snap = self.hub.current.snapshot()
            if snap["status"] not in ("measured", "provisional", "undetermined", "voided"):
                self.hub.current.voided = True
                self.hub.current.final_status = "voided"
        excluded = {"audio": list(exclude_audio or []), "video": []}
        round_ = new_round(wait_timeout_ms, excluded_ssrc=excluded)
        self.hub.current = round_
        self.finalize_task = asyncio.create_task(self._finalize_later(round_))
        return round_

    async def _finalize_later(self, round_: Round) -> None:
        delay = max(0.0, (round_.deadline_ns - _now_ns()) / 1e9)
        await asyncio.sleep(delay)
        if self.hub.current is round_ and not round_.finalized and not round_.voided:
            snap = round_.finalize()
            self.last_final = snap
            self._remember_ssrcs(round_)
            log.info("round %s finalized: %s", round_.round_id, snap["status"])

    def _remember_ssrcs(self, round_: Round) -> None:
        ssrc = round_.accepted_ssrc.get("audio")
        if ssrc is not None and ssrc not in self._all_audio_ssrcs:
            self._all_audio_ssrcs.append(ssrc)

    # ---- HTTP -> 样例端 ----------------------------------------------
    async def call_sample(self, method: str, path: str, json: dict | None = None) -> dict:
        if not self.sample_url:
            raise HTTPException(503, "未配置 SAMPLE_URL，无法控制样例端")
        try:
            resp = await self.http.request(method, f"{self.sample_url}{path}", json=json)
            resp.raise_for_status()
            return resp.json()
        except httpx.HTTPError as exc:
            raise HTTPException(502, f"样例端调用失败: {exc}") from exc

    async def start_round(self, req: RoundRequest) -> dict:
        exclude = [_parse_ssrc(s) for s in req.exclude_audio_ssrcs]
        round_ = self._start(req.wait_timeout_ms, exclude)
        if req.trigger_sample:
            try:
                trig = await self.call_sample("POST", "/api/trigger")
                round_.trigger = trig
            except HTTPException as exc:
                round_.trigger = {"started": False}
                round_.trigger_error = str(exc.detail)
        return round_.snapshot()

    async def switch_codec(self, req: CodecRequest) -> dict:
        if req.codec not in VALID_CODECS:
            raise HTTPException(400, f"不支持的编码器: {req.codec}")
        previous = self.hub.current
        old_audio_ssrc = (
            previous.accepted_ssrc.get("audio") if previous is not None else None
        )
        switch = await self.call_sample(
            "POST", "/api/switch-codec", {"codec": req.codec, "switch_ssrc": req.switch_ssrc}
        )
        result = {"switch": switch}
        if req.remeasure:
            candidates = list(self._all_audio_ssrcs)
            if old_audio_ssrc is not None:
                candidates.append(old_audio_ssrc)
            if switch.get("old_ssrc"):
                candidates.append(_parse_ssrc(switch["old_ssrc"]))
            exclude = list(dict.fromkeys(candidates))
            round_ = self._start(req.wait_timeout_ms, exclude)
            trig = await self.call_sample("POST", "/api/trigger")
            round_.trigger = trig
            result["round"] = round_.snapshot()
        return result

    # ---- 查询 ---------------------------------------------------------
    def state(self) -> dict:
        round_ = self.hub.current
        if round_ is None:
            return {
                "status": "idle",
                "result_note": "尚未发起测量",
                "hub_stats": self.hub.snapshot_stats(),
                "sample_url": self.sample_url,
                "last_final": self.last_final,
                "known_audio_ssrcs": [f"0x{s:08X}" for s in self._all_audio_ssrcs],
            }
        snap = round_.snapshot()
        if round_.finalized and self.last_final is None:
            self.last_final = snap
        snap["hub_stats"] = self.hub.snapshot_stats()
        snap["sample_url"] = self.sample_url
        snap["can_finalize"] = not round_.finalized and not round_.voided
        snap["known_audio_ssrcs"] = [f"0x{s:08X}" for s in self._all_audio_ssrcs]
        return snap

    # ---- 视频 RTCP 探针 ------------------------------------------------
    async def start_probe(self, req: ProbeStartRequest) -> dict:
        if not self.sample_url:
            raise HTTPException(503, "未配置 SAMPLE_URL，无法控制样例端发起探针")
        run_id = uuid.uuid4().hex[:12]
        ssrc = self._new_probe_ssrc()
        # 先注册应答会话再通知样例端：探针 SR 可能在 HTTP 响应返回前到达。
        session = self.responder.register(run_id, ssrc, req.first_delay_ms)
        ack = await self.call_sample(
            "POST",
            "/api/probe/run",
            {
                "run_id": run_id,
                "ssrc": ssrc,
                "count": PROBE_COUNT,
                "max_inflight": PROBE_MAX_INFLIGHT,
                "timeout_ms": req.timeout_ms,
            },
        )
        return {
            "ok": True,
            "run_id": run_id,
            "ssrc": ssrc,
            "ssrc_hex": f"0x{ssrc:08X}",
            "params": {
                "timeout_ms": req.timeout_ms,
                "first_delay_ms": req.first_delay_ms,
                "count": PROBE_COUNT,
                "max_inflight": PROBE_MAX_INFLIGHT,
            },
            "sample": ack,
            "responder": session.snapshot(),
        }

    async def probe_state(self) -> dict:
        """样例端结算状态 + 诊断端应答器实测，合并给网页。"""
        sample_state = await self.call_sample("GET", "/api/probe/state")
        sample_state["responder"] = self.responder.snapshot()
        return sample_state


def _now_ns() -> int:
    import time

    return time.monotonic_ns()


def build_app() -> FastAPI:
    ports = {
        ("audio", "rtp"): int(os.environ.get("DIAG_AUDIO_PORT", "5004")),
        ("audio", "rtcp"): int(os.environ.get("DIAG_AUDIO_RTCP_PORT", "5005")),
        ("video", "rtp"): int(os.environ.get("DIAG_VIDEO_PORT", "5006")),
        ("video", "rtcp"): int(os.environ.get("DIAG_VIDEO_RTCP_PORT", "5007")),
    }
    sample_url = os.environ.get("SAMPLE_URL", "").rstrip("/") or None
    hub = ReceiverHub(ports)
    service = DiagService(hub, sample_url)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        await hub.start()
        try:
            yield
        finally:
            await service.close()
            await hub.stop()

    app = FastAPI(title="演播室打板诊断", lifespan=lifespan)
    app.state.service = service

    @app.get("/", response_class=HTMLResponse)
    async def index() -> HTMLResponse:
        return HTMLResponse((STATIC / "index.html").read_text(encoding="utf-8"))

    @app.get("/api/state")
    async def state() -> dict:
        return service.state()

    @app.post("/api/rounds")
    async def create_round(req: RoundRequest) -> dict:
        return await service.start_round(req)

    @app.post("/api/rounds/current/finalize")
    async def finalize_current() -> dict:
        round_ = hub.current
        if round_ is None:
            raise HTTPException(404, "没有进行中的测量")
        if not round_.finalized and not round_.voided:
            snap = round_.finalize()
            service.last_final = snap
            service._remember_ssrcs(round_)
        return service.state()

    @app.post("/api/codec")
    async def switch_codec(req: CodecRequest) -> dict:
        return await service.switch_codec(req)

    @app.get("/api/sample")
    async def sample_state() -> dict:
        return await service.call_sample("GET", "/api/state")

    @app.post("/api/probe/start")
    async def start_probe(req: ProbeStartRequest) -> dict:
        return await service.start_probe(req)

    @app.get("/api/probe/state")
    async def probe_state() -> dict:
        return await service.probe_state()

    @app.get("/api/health")
    async def health() -> dict:
        return {"ok": True, "bound_ports": hub.bound_ports}

    return app
