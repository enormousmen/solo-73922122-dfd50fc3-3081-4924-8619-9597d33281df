"""FastAPI 接口测试。"""

from __future__ import annotations

import pytest

from app.main import app

from fastapi.testclient import TestClient


@pytest.fixture()
def client():
    with TestClient(app) as c:
        c.post("/simulation/reset")
        yield c


def test_health(client):
    assert client.get("/health").json() == {"status": "ok"}


def test_full_scenario_via_api(client):
    # t=0..2：自动侦听信道 2，t=2 通过
    for t in range(3):
        r = client.post(
            "/simulation/ticks",
            json={"t": t, "frames": [{"frame_id": t + 100}]},
        ).json()
    assert r["active_channel"] == 1
    assert "2" in r["state"]["qualifications"]

    # t=2 同秒告警 + 检查通过（显式再听信道 2 的同秒场景由引擎测试覆盖，
    # 这里验证当前信道被封时立即切换合格信道）
    r = client.post(
        "/simulation/ticks",
        json={
            "t": 3,
            "radar_channels": [1],
            "frames": [{"frame_id": 103}],
        },
    ).json()
    assert r["active_channel"] == 2
    assert r["frame_results"][0]["channel"] == 2


def test_same_second_alert_and_cac_pass_via_api(client):
    client.post("/simulation/ticks", json={"t": 0, "listen_channel": 2})
    client.post("/simulation/ticks", json={"t": 1, "listen_channel": 2})
    r = client.post(
        "/simulation/ticks",
        json={"t": 2, "radar_channels": [2], "listen_channel": 2},
    ).json()
    types = [e["type"] for e in r["events"]]
    assert "RADAR_BAN" in types and "LISTEN_QUALIFIED" not in types
    assert r["state"]["ongoing_listen"] is None


def test_tick_validation_error(client):
    resp = client.post(
        "/simulation/ticks", json={"t": 0, "radar_channels": [99]}
    )
    assert resp.status_code == 400
    assert "error" in resp.json()


def test_batch_endpoint_and_summary():
    payload = {
        "config": {"channels": [1, 2, 3], "initial_channel": 1},
        "ticks": [
            {"t": 0, "frames": [{"frame_id": 1}]},
            {"t": 1, "frames": [{"frame_id": 2}]},
            {"t": 2, "frames": [{"frame_id": 3}]},
            {
                "t": 3,
                "radar_channels": [1],
                "frames": [{"frame_id": 4}],
            },
            {
                "t": 4,
                "radar_channels": [2],
                "frames": [{"frame_id": 5}],
            },
            {"t": 5, "frames": [{"frame_id": 6}]},
            {"t": 6, "frames": [{"frame_id": 7}]},
        ],
    }
    with TestClient(app) as c:
        out = c.post("/simulation/batch", json=payload).json()
    summary = out["summary"]
    assert summary["frames_total"] == 7
    assert summary["frames_transmitted"] == 6
    assert summary["frames_held"] == 1
    # t=3 已开始听信道 3，t=4 停发后连续侦听不中断，t=5 通过并恢复
    assert summary["stop_intervals"] == [{"start": 4, "end": 6}]
    assert summary["listen_seconds_by_channel"]["3"] == 3
    assert summary["final_state"]["active_channel"] == 3


def test_state_endpoint_tracks_listen_time(client):
    client.post("/simulation/ticks", json={"t": 0, "listen_channel": 2})
    state = client.get("/simulation/state").json()
    assert state["listen_seconds_by_channel"]["2"] == 1
    assert state["stop_intervals"] == []
