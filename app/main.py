"""FastAPI 接口层：按逻辑秒提交雷达告警与编号帧。"""

from __future__ import annotations

import threading
from typing import Any

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from .engine import EngineConfig, EngineError, RadarAvoidanceEngine
from .terminals import TerminalLayer

app = FastAPI(
    title="无线接入点雷达避让演练 API",
    description=(
        "三信道 DFS 雷达避让模拟：雷达告警优先处理、封禁 10 秒、"
        "备用信道连续侦听 3 秒通过、8 秒内可切入、无合格信道则停发。"
        "/simulation/batch 可选终端重连模式：跟踪终端发现/关联/收帧。"
    ),
    version="1.1.0",
)


# ----------------------------------------------------------------------
# 请求/响应模型
# ----------------------------------------------------------------------


class ConfigRequest(BaseModel):
    channels: list[int] = Field(default=[1, 2, 3], description="可用信道编号")
    initial_channel: int = Field(default=1, description="起始发包信道")
    ban_seconds: int = Field(default=10, ge=1, description="雷达告警封禁时长（秒）")
    listen_seconds: int = Field(default=3, ge=1, description="CAC 连续侦听通过时长（秒）")
    qualification_seconds: int = Field(
        default=8, ge=1, description="侦听通过后的可切入窗口（秒）"
    )


class FrameInput(BaseModel):
    frame_id: int = Field(..., description="编号帧的帧号")
    payload: str | None = Field(default=None, description="可选载荷，仅回显用")
    dest: str | int | None = Field(
        default=None,
        description="目的终端编号（仅 /simulation/batch 终端重连模式生效）",
    )


class TickRequest(BaseModel):
    t: int = Field(..., ge=0, description="逻辑秒（必须从首个值开始连续递增）")
    radar_channels: list[int] = Field(
        default_factory=list, description="本秒检测到雷达的信道（同秒最先处理）"
    )
    frames: list[FrameInput] = Field(
        default_factory=list, description="本秒要发送的编号帧"
    )
    listen_channel: int | None = Field(
        default=None, description="接收机本秒侦听的备用信道；不传则自动选择"
    )


class BatchTickRequest(TickRequest):
    scans: dict[str, int] | None = Field(
        default=None,
        description=(
            "本秒各未关联终端扫描的信道（终端编号 -> 信道，每台终端每秒最多一个）；"
            "仅终端重连模式生效，未安排的终端视为离开"
        ),
    )


class BatchRequest(BaseModel):
    config: ConfigRequest | None = Field(
        default=None, description="演练配置；不传使用默认配置"
    )
    ticks: list[BatchTickRequest] = Field(..., min_length=1, description="按逻辑秒排列的输入")
    terminals: list[str | int] | None = Field(
        default=None,
        min_length=1,
        description="终端编号列表；提供即启用终端重连模式（起初全部已关联）",
    )


# ----------------------------------------------------------------------
# 全局有状态引擎
# ----------------------------------------------------------------------

_lock = threading.Lock()
_engine = RadarAvoidanceEngine()


def _build_config(req: ConfigRequest | None) -> EngineConfig:
    if req is None:
        return EngineConfig()
    return EngineConfig(
        channels=tuple(req.channels),
        initial_channel=req.initial_channel,
        ban_seconds=req.ban_seconds,
        listen_seconds=req.listen_seconds,
        qualification_seconds=req.qualification_seconds,
    )


@app.exception_handler(EngineError)
async def engine_error_handler(_request, exc: EngineError) -> JSONResponse:
    return JSONResponse(status_code=400, content={"error": str(exc)})


@app.get("/health", tags=["运维"])
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/simulation/reset", tags=["演练"])
def reset_simulation(config: ConfigRequest | None = None) -> dict[str, Any]:
    """重置演练；可携带新配置。"""
    global _engine
    with _lock:
        _engine = RadarAvoidanceEngine(_build_config(config))
        return {
            "message": "模拟已重置",
            "config": _engine.config.__dict__ | {"channels": list(_engine.config.channels)},
            "state": _engine._state_snapshot(at=0),
        }


@app.post("/simulation/ticks", tags=["演练"])
def submit_tick(req: TickRequest) -> dict[str, Any]:
    """提交一个逻辑秒的雷达告警、编号帧和（可选的）侦听信道。"""
    with _lock:
        return _engine.tick(
            t=req.t,
            radar_channels=list(req.radar_channels),
            frames=[f.model_dump() for f in req.frames],
            listen_channel=req.listen_channel,
        )


@app.get("/simulation/state", tags=["演练"])
def get_state(at: int | None = None) -> dict[str, Any]:
    """查看当前引擎状态（停发区间、各信道侦听累计时长等）。"""
    with _lock:
        snapshot_at = at if at is not None else (
            _engine.next_t - 1 if _engine.next_t is not None else 0
        )
        return {
            "stop_intervals": list(_engine.stop_intervals),
            "open_stop_interval": (
                [_engine.open_stop_start, _engine.next_t]
                if _engine.open_stop_start is not None
                else None
            ),
            "listen_seconds_by_channel": dict(_engine.listen_seconds_by_channel),
            "state": _engine._state_snapshot(at=snapshot_at),
        }


@app.post("/simulation/batch", tags=["演练"])
def run_batch(req: BatchRequest) -> dict[str, Any]:
    """一次性跑完一串逻辑秒（使用独立引擎，不影响 /simulation/ticks 的状态）。

    携带 ``terminals`` 时启用终端重连模式：逐秒跟踪各终端的发现/关联状态，
    并在每帧结果上补充目的终端的收取情况与未收原因。
    """
    engine = RadarAvoidanceEngine(_build_config(req.config))
    term_layer: TerminalLayer | None = None
    if req.terminals is not None:
        term_layer = TerminalLayer(
            terminal_ids=req.terminals,
            initial_channel=engine.config.initial_channel,
            start_t=req.ticks[0].t,
            valid_channels=engine.config.channels,
        )
    results = []
    for tick in req.ticks:
        frames = [f.model_dump() for f in tick.frames]
        result = engine.tick(
            t=tick.t,
            radar_channels=list(tick.radar_channels),
            frames=frames,
            listen_channel=tick.listen_channel,
        )
        if term_layer is not None:
            term_out = term_layer.process_second(
                t=tick.t,
                ap_channel=result["active_channel"],
                stop_reason=result["stop_reason"],
                scans=tick.scans,
                frames=frames,
                frame_results=result["frame_results"],
            )
            result["terminal_events"] = term_out["events"]
            result["terminals"] = term_out["states"]
        results.append(result)
    last_t = req.ticks[-1].t
    summary: dict[str, Any] = {
        "frames_total": sum(len(r["frame_results"]) for r in results),
        "frames_transmitted": sum(
            1 for r in results for f in r["frame_results"] if f["transmitted"]
        ),
        "frames_held": sum(
            1 for r in results for f in r["frame_results"] if not f["transmitted"]
        ),
        "stop_intervals": list(engine.stop_intervals),
        "open_stop_interval": (
            [engine.open_stop_start, last_t + 1]
            if engine.open_stop_start is not None
            else None
        ),
        "listen_seconds_by_channel": dict(engine.listen_seconds_by_channel),
        "final_state": engine._state_snapshot(at=last_t),
    }
    if term_layer is not None:
        summary["frames_received"] = sum(
            1 for r in results for f in r["frame_results"] if f.get("received")
        )
        summary["terminals"] = term_layer.summary()
    return {"ticks": results, "summary": summary}
