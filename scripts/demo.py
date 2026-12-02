#!/usr/bin/env python3
"""雷达避让演练 API 演示脚本。

依次演示：
  场景 A：备用信道连续侦听 3 秒通过 -> 当前信道被封 -> 同秒切入合格信道
  场景 B：告警与检查通过同秒 -> 告警优先，正在做的检查作废，需重新听满 3 秒
  场景 C：无合格信道停发 -> 侦听通过后自动恢复，并汇总停发区间与侦听时长
  场景 D：终端重连模式 -> 停发后两台终端争用关联机会，逐台恢复收帧

用法：python scripts/demo.py [BASE_URL]
"""

from __future__ import annotations

import json
import sys

import httpx

BASE_URL = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"


def show(title: str, resp: httpx.Response) -> dict:
    print(f"\n=== {title} -> HTTP {resp.status_code} ===")
    data = resp.json()
    print(json.dumps(data, ensure_ascii=False, indent=2))
    return data


def main() -> None:
    client = httpx.Client(base_url=BASE_URL, timeout=10)

    print(">>> 健康检查")
    print(client.get("/health").json())

    # ------------------------------------------------------------------
    # 场景 A：t=0..2 自动听信道 2 并通过；t=3 信道 1 告警，同秒切到信道 2
    # ------------------------------------------------------------------
    show("重置演练", client.post("/simulation/reset"))
    for t in range(3):
        show(
            f"t={t} 发送帧 {t + 100}（接收机自动侦听）",
            client.post(
                "/simulation/ticks",
                json={"t": t, "frames": [{"frame_id": t + 100}]},
            ),
        )
    show(
        "t=3 信道 1 雷达告警（同秒切入已合格的信道 2）",
        client.post(
            "/simulation/ticks",
            json={
                "t": 3,
                "radar_channels": [1],
                "frames": [{"frame_id": 103}],
            },
        ),
    )

    # ------------------------------------------------------------------
    # 场景 B：告警与检查通过同秒，告警优先
    # ------------------------------------------------------------------
    client.post("/simulation/reset")
    client.post("/simulation/ticks", json={"t": 0, "listen_channel": 2})
    client.post("/simulation/ticks", json={"t": 1, "listen_channel": 2})
    show(
        "t=2 同秒：信道 2 雷达告警 + 本应第 3 秒侦听通过（告警优先，检查作废）",
        client.post(
            "/simulation/ticks",
            json={"t": 2, "radar_channels": [2], "listen_channel": 2},
        ),
    )

    # ------------------------------------------------------------------
    # 场景 C：batch 一次跑完停发/恢复全流程
    # ------------------------------------------------------------------
    batch = {
        "config": {
            "channels": [1, 2, 3],
            "initial_channel": 1,
            "ban_seconds": 10,
            "listen_seconds": 3,
            "qualification_seconds": 8,
        },
        "ticks": [
            {"t": 0, "radar_channels": [1], "frames": [{"frame_id": 1}]},
            {"t": 1, "frames": [{"frame_id": 2}]},
            {"t": 2, "frames": [{"frame_id": 3}]},
            {"t": 3, "frames": [{"frame_id": 4}]},
        ],
    }
    summary = show("batch：停发后听满 3 秒恢复", client.post("/simulation/batch", json=batch))
    print("\n>>> 汇总：", json.dumps(summary["summary"], ensure_ascii=False, indent=2))

    # ------------------------------------------------------------------
    # 场景 D：终端重连模式，两台终端争用关联机会
    # ------------------------------------------------------------------
    contention = {
        "terminals": ["T1", "T2"],
        "ticks": [
            {"t": 0, "frames": [{"frame_id": 1, "dest": "T1"}, {"frame_id": 2, "dest": "T2"}]},
            {"t": 1, "radar_channels": [1], "frames": [{"frame_id": 3, "dest": "T1"}]},
            {
                "t": 2,
                "scans": {"T1": 2, "T2": 2},
                "frames": [{"frame_id": 4, "dest": "T1"}, {"frame_id": 5, "dest": "T2"}],
            },
            {"t": 3, "scans": {"T2": 2}, "frames": [{"frame_id": 6, "dest": "T2"}]},
            {"t": 4, "frames": [{"frame_id": 7, "dest": "T1"}, {"frame_id": 8, "dest": "T2"}]},
        ],
    }
    out = show(
        "batch：两台终端争用关联机会（t=1 停发 -> t=2 同时发现 -> 逐台关联）",
        client.post("/simulation/batch", json=contention),
    )
    print("\n>>> 终端汇总：", json.dumps(out["summary"]["terminals"], ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
