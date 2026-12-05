"""样例媒体端 HTTP 控制面：打板触发、延迟参数、编码器切换。"""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from pydantic import BaseModel, Field

from .sample_sender import SampleService, config_from_env

STATIC = Path(__file__).parent / "static"


class DelayUpdate(BaseModel):
    send_skew_ms: float | None = Field(default=None, ge=0, le=5000)
    link_delay_ms: float | None = Field(default=None, ge=0, le=5000)
    rtcp_delay_ms: float | None = Field(default=None, ge=0, le=5000)


class CodecSwitch(BaseModel):
    codec: str
    switch_ssrc: bool = True
    ghost_triggers: int = Field(default=2, ge=0, le=10)


def build_app() -> FastAPI:
    service = SampleService(config_from_env())

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        await service.start()
        try:
            yield
        finally:
            await service.stop()

    app = FastAPI(title="样例媒体端", lifespan=lifespan)
    app.state.service = service

    @app.get("/api/state")
    async def state() -> dict:
        return service.describe()

    @app.post("/api/trigger")
    async def trigger() -> dict:
        return await service.trigger()

    @app.post("/api/tracks/{track}/delays")
    async def set_delays(track: str, body: DelayUpdate) -> dict:
        if track not in service.config:
            return {"ok": False, "reason": f"未知轨道 {track}"}
        return {"ok": True, "track": service.update(track, **body.model_dump(exclude_none=True))}

    @app.post("/api/switch-codec")
    async def switch_codec(body: CodecSwitch) -> dict:
        return await service.switch_codec(body.codec, body.switch_ssrc, body.ghost_triggers)

    @app.get("/", include_in_schema=False)
    async def index():
        from fastapi.responses import HTMLResponse

        return HTMLResponse((STATIC / "sample.html").read_text(encoding="utf-8"))

    return app
