"""雷达避让引擎单元测试。"""

from __future__ import annotations

import pytest

from app.engine import (
    EVENT_CHANNEL_SWITCH,
    EVENT_LISTEN_ABORT_BANNED,
    EVENT_LISTEN_PROGRESS,
    EVENT_LISTEN_QUALIFIED,
    EVENT_LISTEN_RESET,
    EVENT_RADAR_BAN,
    EVENT_TX_RESUMED,
    EVENT_TX_STOPPED,
    REASON_BANNED_NO_QUALIFIED,
    EngineConfig,
    EngineError,
    RadarAvoidanceEngine,
)


def run(engine, ticks, listen=None):
    """ticks: [(t, radar, frame_ids, listen_override), ...]"""
    out = []
    for item in ticks:
        t, radar, frames = item[0], item[1], item[2]
        override = item[3] if len(item) > 3 else listen
        out.append(
            engine.tick(
                t=t,
                radar_channels=radar,
                frames=[{"frame_id": f} for f in frames],
                listen_channel=override,
            )
        )
    return out


def advance(engine, start_t, end_t, **kwargs):
    """补齐 [start_t, end_t) 之间没有显式构造的逻辑秒。"""
    last = None
    for t in range(start_t, end_t):
        last = engine.tick(t, **kwargs)
    return last


def event_types(result):
    return [e["type"] for e in result["events"]]


def test_initial_channel_carries_frames():
    engine = RadarAvoidanceEngine()
    r = engine.tick(0, frames=[{"frame_id": 1}])
    assert r["active_channel"] == 1
    assert r["frame_results"] == [
        {"frame_id": 1, "t": 0, "channel": 1, "transmitted": True}
    ]


def test_ban_without_qualified_channel_stops_tx_and_records_interval():
    engine = RadarAvoidanceEngine()
    # 自动侦听会在 t=0..2 连续听信道 2
    r0 = engine.tick(0, frames=[{"frame_id": 1}])
    r1 = engine.tick(1, frames=[{"frame_id": 2}])
    r2 = engine.tick(2, frames=[{"frame_id": 3}])
    assert r2["events"][-1]["type"] == EVENT_LISTEN_QUALIFIED
    assert r2["state"]["qualifications"]["2"]["qualified_until"] == 10

    # t=3 当前信道 1 被雷达封禁 -> 切到合格信道 2
    r3 = engine.tick(3, radar_channels=[1], frames=[{"frame_id": 4}])
    assert EVENT_RADAR_BAN in event_types(r3)
    assert EVENT_CHANNEL_SWITCH in event_types(r3)
    assert r3["active_channel"] == 2
    assert r3["frame_results"][0]["channel"] == 2

    # t=4 信道 2 也被封，无合格信道 -> 停发
    r4 = engine.tick(4, radar_channels=[2], frames=[{"frame_id": 5}])
    assert r4["active_channel"] is None
    assert r4["stop_reason"] == REASON_BANNED_NO_QUALIFIED
    assert r4["frame_results"][0] == {
        "frame_id": 5,
        "t": 4,
        "channel": None,
        "transmitted": False,
        "stop_reason": REASON_BANNED_NO_QUALIFIED,
    }
    assert r4["open_stop_interval"] == [4, 5]

    # t=3 切到信道 2 后，接收机自动开始侦听信道 3（已合格的 2 不重复听）；
    # t=4 停发时信道 3 已累计 1 秒，连续侦听不中断，t=5 听满 3 秒并恢复
    r5 = engine.tick(5, frames=[{"frame_id": 6}])
    assert r5["active_channel"] == 3
    assert EVENT_TX_RESUMED in event_types(r5)
    assert r5["frame_results"][0]["channel"] == 3
    assert r5["stop_intervals"] == [{"start": 4, "end": 6}]
    assert r5["open_stop_interval"] is None
    # 信道 3 在 t=3,4,5 共侦听 3 秒
    assert r5["listen_seconds_by_channel"][3] == 3


def test_radar_alert_processed_before_same_second_cac_pass():
    """同秒告警与检查通过：先处理告警，正在做的检查作废，本秒不能通过。"""
    engine = RadarAvoidanceEngine()
    run(engine, [(0, [], [], 2), (1, [], [], 2)])
    # t=2 本应是信道 2 连续侦听的第 3 秒，但同秒信道 2 来了雷达
    r2 = engine.tick(2, radar_channels=[2], listen_channel=2)
    types = event_types(r2)
    assert types.index(EVENT_RADAR_BAN) < types.index(EVENT_LISTEN_RESET)
    assert EVENT_LISTEN_QUALIFIED not in types
    # 侦听被作废，连续计数清零
    assert r2["state"]["ongoing_listen"] is None
    assert engine.listen is None

    # 封禁期内再听信道 2：不积累，返回封禁中止事件
    r3 = engine.tick(3, listen_channel=2)
    assert EVENT_LISTEN_ABORT_BANNED in event_types(r3)
    assert engine.listen_seconds_by_channel[2] == 2  # 只有 t=0,1 两秒入账

    # 补齐 t=4..11（封禁期内自动侦听会反复尝试信道 2 并被中止）
    advance(engine, 4, 12)
    # t=12 封禁解除（[2,12) 封禁），重新连续听 3 秒才通过
    r12 = engine.tick(12, listen_channel=2)
    r13 = engine.tick(13, listen_channel=2)
    r14 = engine.tick(14, listen_channel=2)
    assert EVENT_LISTEN_PROGRESS in event_types(r12)
    assert r14["state"]["ongoing_listen"] is None
    assert EVENT_LISTEN_QUALIFIED in event_types(r14)
    assert "2" in r14["state"]["qualifications"]


def test_same_second_cac_pass_then_current_channel_banned_switches_immediately():
    """同秒：备用信道检查通过 + 当前信道告警封禁 -> 当秒即切到新合格信道。"""
    engine = RadarAvoidanceEngine()
    run(engine, [(0, [], [], 2), (1, [], [], 2)])
    r2 = engine.tick(2, radar_channels=[1], frames=[{"frame_id": 9}], listen_channel=2)
    types = event_types(r2)
    # 顺序：雷达封禁 -> 侦听通过 -> 信道切换
    assert types.index(EVENT_RADAR_BAN) < types.index(EVENT_LISTEN_QUALIFIED)
    assert types.index(EVENT_LISTEN_QUALIFIED) < types.index(EVENT_CHANNEL_SWITCH)
    assert r2["active_channel"] == 2
    assert r2["frame_results"][0] == {
        "frame_id": 9,
        "t": 2,
        "channel": 2,
        "transmitted": True,
    }
    assert r2["stop_intervals"] == []


def test_ban_invalidates_existing_unused_qualification():
    engine = RadarAvoidanceEngine()
    r2 = run(engine, [(0, [], [], 2), (1, [], [], 2), (2, [], [], 2)])[-1]
    assert "2" in r2["state"]["qualifications"]
    # 信道 2 在切入前被雷达告警 -> 资格作废
    r3 = engine.tick(3, radar_channels=[2])
    assert "2" not in r3["state"]["qualifications"]
    assert engine.qualifications == {}


def test_ban_last_ten_seconds_and_repeated_alert_keeps_window():
    engine = RadarAvoidanceEngine()
    r = engine.tick(0, radar_channels=[1])
    assert r["state"]["banned"]["1"]["banned_until"] == 10
    assert r["state"]["banned"]["1"]["remaining_seconds"] == 10
    # 补齐 t=1..4
    advance(engine, 1, 5)
    # t=5 再次告警，仍在封禁期：不重置窗口
    r5 = engine.tick(5, radar_channels=[1])
    assert r5["state"]["banned"]["1"]["banned_until"] == 10
    advance(engine, 6, 9)
    r9 = engine.tick(9)
    assert "1" in r9["state"]["banned"]
    r10 = engine.tick(10)
    assert "1" not in r10["state"]["banned"]


def test_qualification_expires_after_eight_seconds():
    engine = RadarAvoidanceEngine()
    # t=0..2 听信道 2，t=2 通过，资格窗口 [2, 10)
    run(engine, [(0, [], [], 2), (1, [], [], 2), (2, [], [], 2)])
    advance(engine, 3, 9)
    r9 = engine.tick(9)
    assert "2" in r9["state"]["qualifications"]
    r10 = engine.tick(10)
    assert "2" not in r10["state"]["qualifications"]
    assert any(
        e["type"] == EVENT_LISTEN_RESET and e["reason"] == "QUALIFICATION_EXPIRED"
        for e in r10["events"]
    )
    # 过期后自动侦听重新对信道 2 计数
    assert r10["state"]["ongoing_listen"] == {
        "channel": 2,
        "consecutive_seconds": 1,
        "needed_seconds": 3,
    }


def test_retargeting_listen_resets_consecutive_counter():
    engine = RadarAvoidanceEngine()
    r0 = engine.tick(0, listen_channel=2)
    assert r0["state"]["ongoing_listen"]["consecutive_seconds"] == 1
    r1 = engine.tick(1, listen_channel=3)
    reset = [e for e in r1["events"] if e["type"] == EVENT_LISTEN_RESET]
    assert reset and reset[0]["channel"] == 2
    assert r1["state"]["ongoing_listen"] == {
        "channel": 3,
        "consecutive_seconds": 1,
        "needed_seconds": 3,
    }
    assert engine.listen_seconds_by_channel == {1: 0, 2: 1, 3: 1}


def test_stopped_tx_resumes_after_full_three_second_cac_from_scratch():
    """停发时没有任何在途侦听：必须从停发秒起重新听满 3 秒才恢复。"""
    engine = RadarAvoidanceEngine()
    # t=0 封信道 1（无备用合格信道）-> 停发；同时开始听信道 2
    r0 = engine.tick(0, radar_channels=[1], frames=[{"frame_id": 1}])
    assert r0["active_channel"] is None
    assert EVENT_TX_STOPPED in event_types(r0)
    assert r0["open_stop_interval"] == [0, 1]
    r1 = engine.tick(1, frames=[{"frame_id": 2}])
    assert r1["active_channel"] is None
    assert r1["stop_reason"] == "STILL_NO_QUALIFIED_CHANNEL"
    r2 = engine.tick(2, frames=[{"frame_id": 3}])
    assert r2["active_channel"] == 2
    assert EVENT_TX_RESUMED in event_types(r2)
    assert r2["stop_intervals"] == [{"start": 0, "end": 3}]
    # 停发 3 秒，侦听信道 2 累计 3 秒
    assert r2["listen_seconds_by_channel"][2] == 3


def test_stopped_tx_resumes_as_soon_as_cac_passes():
    engine = RadarAvoidanceEngine()
    # t=0 封信道 1（无备用合格信道）-> 停发；同时开始听信道 2
    r0 = engine.tick(0, radar_channels=[1], frames=[{"frame_id": 1}])
    assert r0["active_channel"] is None
    assert EVENT_TX_STOPPED in event_types(r0)
    r1 = engine.tick(1, frames=[{"frame_id": 2}])
    assert r1["active_channel"] is None
    r2 = engine.tick(2, frames=[{"frame_id": 3}])
    assert r2["active_channel"] == 2
    assert EVENT_TX_RESUMED in event_types(r2)
    assert r2["stop_intervals"] == [{"start": 0, "end": 3}]
    # 停发 3 秒，侦听信道 2 累计 3 秒
    assert r2["listen_seconds_by_channel"][2] == 3


def test_non_consecutive_tick_and_bad_channel_raise():
    engine = RadarAvoidanceEngine()
    engine.tick(0)
    with pytest.raises(EngineError):
        engine.tick(2)
    with pytest.raises(EngineError):
        engine.tick(1, radar_channels=[9])
    with pytest.raises(EngineError):
        engine.tick(1, listen_channel=9)
    with pytest.raises(EngineError):
        RadarAvoidanceEngine(EngineConfig(initial_channel=9))


def test_custom_config_and_listen_seconds_aggregation():
    engine = RadarAvoidanceEngine(
        EngineConfig(channels=(1, 2, 3), initial_channel=1, listen_seconds=2)
    )
    r1 = engine.tick(0, listen_channel=2)
    assert r1["state"]["ongoing_listen"]["consecutive_seconds"] == 1
    r2 = engine.tick(1, listen_channel=2)
    assert EVENT_LISTEN_QUALIFIED in event_types(r2)
    assert r2["listen_seconds_by_channel"] == {1: 0, 2: 2, 3: 0}
