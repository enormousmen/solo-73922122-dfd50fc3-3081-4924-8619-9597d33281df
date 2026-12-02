"""终端重连模式测试（/simulation/batch 携带 terminals）。

默认配置下引擎时序（channels=[1,2,3]，起始信道 1，侦听 3 秒）：
- t=0..1 自动侦听信道 2；t=1 雷达告警信道 1 -> 无合格信道，停发；
- t=2 信道 2 连续侦听满 3 秒通过 -> 当秒恢复发包（偶数秒，有信标）。
"""

from __future__ import annotations

import pytest

from app.main import app

from fastapi.testclient import TestClient


@pytest.fixture()
def client():
    with TestClient(app) as c:
        yield c


def post_batch(client, payload):
    resp = client.post("/simulation/batch", json=payload)
    assert resp.status_code == 200, resp.json()
    return resp.json()


def term_events(tick):
    return tick["terminal_events"]


def event_types(tick):
    return [e["type"] for e in tick["terminal_events"]]


# ----------------------------------------------------------------------
# 基础：起始关联与停发失效
# ----------------------------------------------------------------------


def test_initial_association_receives_frames(client):
    out = post_batch(
        client,
        {
            "terminals": ["T1", "T2"],
            "ticks": [
                {
                    "t": 0,
                    "frames": [
                        {"frame_id": 1, "dest": "T1"},
                        {"frame_id": 2, "dest": "T2"},
                    ],
                },
                {"t": 1, "frames": [{"frame_id": 3, "dest": "T1"}]},
            ],
        },
    )
    t0 = out["ticks"][0]
    assert t0["terminals"]["T1"]["status"] == "associated"
    assert t0["terminals"]["T1"]["channel"] == 1
    assert t0["terminals"]["T1"]["associated_at"] == 0
    assert [f["received"] for f in t0["frame_results"]] == [True, True]
    assert all(f["dest"] in ("T1", "T2") for f in t0["frame_results"])
    # 无雷达无换频：没有任何终端事件
    assert t0["terminal_events"] == []
    summary = out["summary"]["terminals"]
    assert summary["T1"]["frames_received"] == 2
    assert summary["T2"]["frames_received"] == 1
    assert summary["T1"]["associations"] == [
        {
            "associated_at": 0,
            "channel": 1,
            "initial": True,
            "lost_at": None,
            "lost_reason": None,
        }
    ]


def test_stop_invalidates_association_immediately(client):
    out = post_batch(
        client,
        {
            "terminals": ["T1"],
            "ticks": [
                {"t": 0, "frames": [{"frame_id": 1, "dest": "T1"}]},
                {
                    "t": 1,
                    "radar_channels": [1],
                    "frames": [{"frame_id": 2, "dest": "T1"}],
                },
            ],
        },
    )
    t1 = out["ticks"][1]
    assert t1["active_channel"] is None  # 停发
    lost = [e for e in term_events(t1) if e["type"] == "TERMINAL_ASSOC_LOST"]
    assert lost and lost[0]["reason"] == "AP_TX_STOPPED"
    assert lost[0]["channel"] == 1
    assert t1["terminals"]["T1"]["status"] == "unassociated"
    frame = t1["frame_results"][0]
    assert frame["transmitted"] is False
    assert frame["received"] is False
    assert frame["not_received_reason"] == "CURRENT_BANNED_NO_QUALIFIED_CHANNEL"
    assoc = out["summary"]["terminals"]["T1"]["associations"][0]
    assert assoc["lost_at"] == 1
    assert assoc["lost_reason"] == "AP_TX_STOPPED"


# ----------------------------------------------------------------------
# 两台终端争用关联机会
# ----------------------------------------------------------------------


def contention_payload(t3_scans, t4_scans=None):
    t4 = {
        "t": 4,
        "frames": [{"frame_id": 7, "dest": "T1"}, {"frame_id": 8, "dest": "T2"}],
    }
    if t4_scans is not None:
        t4["scans"] = t4_scans
    return {
        "terminals": ["T1", "T2"],
        "ticks": [
            {
                "t": 0,
                "frames": [{"frame_id": 1, "dest": "T1"}, {"frame_id": 2, "dest": "T2"}],
            },
            {
                "t": 1,
                "radar_channels": [1],
                "frames": [{"frame_id": 3, "dest": "T1"}],
            },
            {
                "t": 2,
                "scans": {"T1": 2, "T2": 2},
                "frames": [{"frame_id": 4, "dest": "T1"}, {"frame_id": 5, "dest": "T2"}],
            },
            {
                "t": 3,
                "scans": t3_scans,
                "frames": [{"frame_id": 6, "dest": "T2"}],
            },
            t4,
        ],
    }


def test_two_terminals_contend_for_association(client):
    out = post_batch(client, contention_payload(t3_scans={"T2": 2}))
    ticks = out["ticks"]

    # t=2：恢复发包（偶数秒有信标），两台同时扫到信道 2 并发现，
    # 每秒只关联一台 -> 编号字典序最小的 T1 当秒关联
    t2 = ticks[2]
    assert t2["active_channel"] == 2
    discovered = [e for e in term_events(t2) if e["type"] == "TERMINAL_DISCOVERED"]
    assert {e["terminal"] for e in discovered} == {"T1", "T2"}
    associated = [e for e in term_events(t2) if e["type"] == "TERMINAL_ASSOCIATED"]
    assert [e["terminal"] for e in associated] == ["T1"]
    assert t2["terminals"]["T1"]["status"] == "associated"
    assert t2["terminals"]["T2"]["status"] == "candidate"
    # 当秒关联成功即可收帧；候选中的 T2 收不到
    f4, f5 = t2["frame_results"]
    assert (f4["dest"], f4["received"]) == ("T1", True)
    assert (f5["dest"], f5["received"]) == ("T2", False)
    assert f5["not_received_reason"] == "DEST_NOT_ASSOCIATED"
    assert f5["dest_status"] == "candidate"

    # t=3：T2 继续被安排扫描信道 2，保持候选并在本秒关联（奇数秒无信标也可关联）
    t3 = ticks[3]
    assert "TERMINAL_ASSOCIATED" in event_types(t3)
    assert t3["terminals"]["T2"]["associated_at"] == 3
    assert t3["frame_results"][0]["received"] is True

    # t=4：两台都已关联，各自收帧
    assert [f["received"] for f in ticks[4]["frame_results"]] == [True, True]

    summary = out["summary"]["terminals"]
    assert [a["associated_at"] for a in summary["T1"]["associations"]] == [0, 2]
    assert [a["associated_at"] for a in summary["T2"]["associations"]] == [0, 3]
    assert summary["T1"]["associations"][0]["lost_reason"] == "AP_TX_STOPPED"
    assert summary["T2"]["associations"][1]["channel"] == 2
    assert out["summary"]["frames_received"] == 6


def test_contention_allocation_is_reproducible(client):
    first = post_batch(client, contention_payload(t3_scans={"T2": 2}))
    second = post_batch(client, contention_payload(t3_scans={"T2": 2}))
    assert first == second


# ----------------------------------------------------------------------
# 发现记录在等待中失效（没安排扫描视为离开）
# ----------------------------------------------------------------------


def test_discovery_record_expires_while_waiting(client):
    # t=3 不安排 T2（视为离开）；t=4 重新安排扫描以便重新发现
    out = post_batch(client, contention_payload(t3_scans={}, t4_scans={"T2": 2}))
    ticks = out["ticks"]

    # t=2：T1/T2 同时发现，T1 关联，T2 候选驻留
    assert ticks[2]["terminals"]["T2"]["status"] == "candidate"

    # t=3：T2 没安排扫描 -> 视为离开，发现记录立即失效
    t3 = ticks[3]
    lost = [e for e in term_events(t3) if e["type"] == "TERMINAL_DISCOVERY_LOST"]
    assert len(lost) == 1
    assert lost[0]["terminal"] == "T2"
    assert lost[0]["reason"] == "NO_SCAN_SCHEDULED"
    assert lost[0]["discovered_at"] == 2
    assert t3["terminals"]["T2"]["status"] == "unassociated"
    assert "TERMINAL_ASSOCIATED" not in event_types(t3)
    # 离开的终端收不到帧
    assert t3["frame_results"][0]["received"] is False
    assert t3["frame_results"][0]["dest_status"] == "unassociated"

    # t=4：重新安排扫描，偶数秒听见信标 -> 重新发现，且当秒作为唯一候选关联
    t4 = ticks[4]
    assert "TERMINAL_DISCOVERED" in event_types(t4)
    assert "TERMINAL_ASSOCIATED" in event_types(t4)
    assert t4["terminals"]["T2"]["associated_at"] == 4
    f8 = [f for f in t4["frame_results"] if f["dest"] == "T2"][0]
    assert f8["received"] is True

    # T2 的关联历史：起始关联(失效于 t=1) + t=4 重新关联
    assocs = out["summary"]["terminals"]["T2"]["associations"]
    assert [(a["associated_at"], a["channel"]) for a in assocs] == [(0, 1), (4, 2)]


def test_candidate_scanning_other_channel_also_leaves(client):
    out = post_batch(client, contention_payload(t3_scans={"T2": 3}))
    t3 = out["ticks"][3]
    lost = [e for e in term_events(t3) if e["type"] == "TERMINAL_DISCOVERY_LOST"]
    assert len(lost) == 1
    assert lost[0]["reason"] == "SCANNED_OTHER_CHANNEL"
    assert t3["terminals"]["T2"]["status"] == "unassociated"


# ----------------------------------------------------------------------
# 换频失效 + 奇数秒无信标
# ----------------------------------------------------------------------


def test_channel_switch_invalidates_and_odd_second_has_no_beacon(client):
    out = post_batch(
        client,
        {
            "terminals": ["T1"],
            "ticks": [
                {"t": 0, "frames": [{"frame_id": 1, "dest": "T1"}]},
                {"t": 1, "frames": [{"frame_id": 2, "dest": "T1"}]},
                {"t": 2, "frames": [{"frame_id": 3, "dest": "T1"}]},
                {
                    "t": 3,
                    "radar_channels": [1],
                    "scans": {"T1": 2},
                    "frames": [{"frame_id": 4, "dest": "T1"}],
                },
                {
                    "t": 4,
                    "scans": {"T1": 2},
                    "frames": [{"frame_id": 5, "dest": "T1"}],
                },
            ],
        },
    )
    ticks = out["ticks"]
    # t=3：信道 2 已合格，换频切入 -> 旧关联立即失效
    t3 = ticks[3]
    assert t3["active_channel"] == 2
    lost = [e for e in term_events(t3) if e["type"] == "TERMINAL_ASSOC_LOST"]
    assert lost and lost[0]["reason"] == "AP_CHANNEL_CHANGED"
    # t=3 是奇数秒：无信标，扫到信道 2 也不能发现
    assert "TERMINAL_DISCOVERED" not in event_types(t3)
    assert t3["terminals"]["T1"]["status"] == "unassociated"
    f4 = t3["frame_results"][0]
    assert f4["transmitted"] is True and f4["received"] is False
    assert f4["not_received_reason"] == "DEST_NOT_ASSOCIATED"
    # t=4 偶数秒有信标：发现 + 当秒关联 + 当秒收帧
    t4 = ticks[4]
    assert "TERMINAL_DISCOVERED" in event_types(t4)
    assert "TERMINAL_ASSOCIATED" in event_types(t4)
    assert t4["frame_results"][0]["received"] is True


# ----------------------------------------------------------------------
# 旧批量请求照常运行
# ----------------------------------------------------------------------


def test_batch_without_terminals_unchanged(client):
    payload = {
        "ticks": [
            {"t": 0, "frames": [{"frame_id": 1}]},
            {"t": 1, "radar_channels": [1], "frames": [{"frame_id": 2}]},
            {"t": 2, "frames": [{"frame_id": 3}]},
        ]
    }
    out = post_batch(client, payload)
    for tick in out["ticks"]:
        assert "terminals" not in tick
        assert "terminal_events" not in tick
        for frame in tick["frame_results"]:
            assert "received" not in frame
            assert "dest" not in frame
    assert "terminals" not in out["summary"]
    assert "frames_received" not in out["summary"]
    # 原有汇总字段保持
    assert out["summary"]["frames_total"] == 3
    assert out["summary"]["stop_intervals"] == [{"start": 1, "end": 3}]


def test_scans_and_dest_ignored_without_terminal_mode(client):
    out = post_batch(
        client,
        {
            "ticks": [
                {
                    "t": 0,
                    "scans": {"T1": 2},
                    "frames": [{"frame_id": 1, "dest": "T1"}],
                }
            ]
        },
    )
    assert "terminals" not in out["ticks"][0]
    assert "received" not in out["ticks"][0]["frame_results"][0]


# ----------------------------------------------------------------------
# 输入校验
# ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "payload, snippet",
    [
        (  # 终端编号重复
            {"terminals": ["T1", "T1"], "ticks": [{"t": 0}]},
            "不能重复",
        ),
        (  # 扫描安排引用未知终端
            {"terminals": ["T1"], "ticks": [{"t": 0, "scans": {"T9": 2}}]},
            "未知终端",
        ),
        (  # 扫描信道非法
            {"terminals": ["T1"], "ticks": [{"t": 0, "scans": {"T1": 9}}]},
            "非法",
        ),
        (  # 终端模式下帧缺少目的终端
            {"terminals": ["T1"], "ticks": [{"t": 0, "frames": [{"frame_id": 1}]}]},
            "dest",
        ),
        (  # 目的终端未知
            {
                "terminals": ["T1"],
                "ticks": [{"t": 0, "frames": [{"frame_id": 1, "dest": "T9"}]}],
            },
            "目的终端未知",
        ),
    ],
)
def test_terminal_mode_validation_errors(client, payload, snippet):
    resp = client.post("/simulation/batch", json=payload)
    assert resp.status_code == 400
    assert snippet in resp.json()["error"]


def test_terminal_ids_normalized_and_allocation_deterministic(client):
    """整型编号归一化为字符串；同输入必得同结果（分配可复现）。"""
    payload = {
        "terminals": [2, 10],
        "ticks": [
            {"t": 0, "radar_channels": [1]},
            {"t": 1},
            {"t": 2, "scans": {"2": 2, "10": 2}},
        ],
    }
    out1 = post_batch(client, payload)
    out2 = post_batch(client, payload)
    assert out1 == out2
    t2 = out1["ticks"][2]
    assert set(t2["terminals"]) == {"2", "10"}
    # 字典序 "10" < "2"：每秒一台，"10" 先关联
    associated = [e for e in term_events(t2) if e["type"] == "TERMINAL_ASSOCIATED"]
    assert [e["terminal"] for e in associated] == ["10"]
