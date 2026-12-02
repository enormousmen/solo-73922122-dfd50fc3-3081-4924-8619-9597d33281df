"""终端重连模拟层：依附于雷达避让引擎的逐秒输出，跟踪终端的关联/发现状态。

仅在 ``/simulation/batch`` 请求携带 ``terminals`` 时启用；引擎本体不受影响。

规则（在引擎每个逻辑秒的结果之后执行，时间语义与引擎一致）：

1. 终端起初全部关联在接入点的起始信道。
2. 接入点停发或换频（业务信道相对上一秒发生变化，含变为 None）时，
   所有旧关联与发现记录**立即失效**。
3. 接入点只在可发包的**偶数秒**发送信标。
4. 未关联终端每秒最多扫一个信道（由逐秒扫描安排 ``scans`` 给出）；
   扫到接入点信道且当秒有信标 -> 发现接入点，成为关联候选（驻留等候关联）。
5. 候选终端须继续被安排扫描接入点信道才保持候选；没安排扫描、或改扫别的
   信道，均视为离开，发现记录立即失效，之后须重新发现。
6. 每秒若有候选则关联一台，按终端编号字典序选取（分配可复现）；当秒关联
   成功当秒即可收帧；关联后留在接入点信道，直到再次失联。
7. 帧按目的终端交付：帧已发出且目的终端当秒已关联 -> 收取成功；否则记录
   未收原因（停发原因或 ``DEST_NOT_ASSOCIATED``）。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .engine import EngineError

# ---- 终端状态 -------------------------------------------------------------

STATUS_ASSOCIATED = "associated"
STATUS_CANDIDATE = "candidate"
STATUS_UNASSOCIATED = "unassociated"

# ---- 事件类型 -------------------------------------------------------------

EVENT_TERMINAL_DISCOVERED = "TERMINAL_DISCOVERED"
EVENT_TERMINAL_ASSOCIATED = "TERMINAL_ASSOCIATED"
EVENT_TERMINAL_ASSOC_LOST = "TERMINAL_ASSOC_LOST"
EVENT_TERMINAL_DISCOVERY_LOST = "TERMINAL_DISCOVERY_LOST"

# ---- 关联/发现失效原因 -----------------------------------------------------

REASON_AP_TX_STOPPED = "AP_TX_STOPPED"
REASON_AP_CHANNEL_CHANGED = "AP_CHANNEL_CHANGED"
REASON_NO_SCAN_SCHEDULED = "NO_SCAN_SCHEDULED"
REASON_SCANNED_OTHER_CHANNEL = "SCANNED_OTHER_CHANNEL"

# ---- 未收帧原因 -----------------------------------------------------------

REASON_DEST_NOT_ASSOCIATED = "DEST_NOT_ASSOCIATED"


@dataclass
class _Terminal:
    tid: str
    status: str
    channel: int | None = None  # 关联/驻留的信道
    associated_at: int | None = None
    discovered_at: int | None = None


class TerminalLayer:
    """终端重连状态机，每个逻辑秒由 :meth:`process_second` 推进一次。"""

    def __init__(
        self,
        terminal_ids: list[str | int],
        initial_channel: int,
        start_t: int,
        valid_channels: tuple[int, ...] | list[int],
    ) -> None:
        ids = [str(t) for t in terminal_ids]
        if not ids:
            raise EngineError("terminals 至少需要一个终端编号")
        if len(set(ids)) != len(ids):
            raise EngineError(f"terminals 终端编号不能重复: {ids}")
        self._valid_channels = tuple(valid_channels)
        # 上一秒的业务信道，用于检测停发/换频
        self._prev_channel = initial_channel
        self._terminals: dict[str, _Terminal] = {}
        # 每台终端的关联历史（含起始关联），失效时回填 lost_at/lost_reason
        self.associations: dict[str, list[dict[str, Any]]] = {}
        self.frames_received: dict[str, int] = {}
        self.frames_missed: dict[str, int] = {}
        for tid in sorted(ids):
            self._terminals[tid] = _Terminal(
                tid=tid,
                status=STATUS_ASSOCIATED,
                channel=initial_channel,
                associated_at=start_t,
            )
            self.associations[tid] = [
                {
                    "associated_at": start_t,
                    "channel": initial_channel,
                    "initial": True,
                    "lost_at": None,
                    "lost_reason": None,
                }
            ]
            self.frames_received[tid] = 0
            self.frames_missed[tid] = 0

    # ------------------------------------------------------------------
    # 主流程：一个逻辑秒（在引擎 tick 之后执行）
    # ------------------------------------------------------------------

    def process_second(
        self,
        t: int,
        ap_channel: int | None,
        stop_reason: str | None,
        scans: dict[str, int] | None,
        frames: list[dict[str, Any]],
        frame_results: list[dict[str, Any]],
    ) -> dict[str, Any]:
        scans = {str(k): v for k, v in (scans or {}).items()}
        for tid, ch in scans.items():
            if tid not in self._terminals:
                raise EngineError(
                    f"scans 包含未知终端: {tid}，已登记终端: {sorted(self._terminals)}"
                )
            if ch not in self._valid_channels:
                raise EngineError(
                    f"scans[{tid}]={ch} 非法，可选信道: {list(self._valid_channels)}"
                )

        events: list[dict[str, Any]] = []

        # 1) 停发/换频 -> 旧关联与发现记录立即失效
        if ap_channel != self._prev_channel:
            reason = (
                REASON_AP_TX_STOPPED
                if ap_channel is None
                else REASON_AP_CHANNEL_CHANGED
            )
            self._invalidate_all(t, reason, events)
            self._prev_channel = ap_channel

        # 2) 信标：仅可发包的偶数秒
        beacon = ap_channel is not None and t % 2 == 0

        # 3) 扫描：候选离开判定 + 新发现
        for tid in sorted(self._terminals):
            term = self._terminals[tid]
            if term.status == STATUS_ASSOCIATED:
                continue  # 关联终端留在接入点信道，不扫描
            scan_ch = scans.get(tid)
            if term.status == STATUS_CANDIDATE:
                if scan_ch is None:
                    # 没安排扫描 -> 视为离开，发现记录失效
                    self._drop_discovery(term, t, REASON_NO_SCAN_SCHEDULED, events)
                elif scan_ch != ap_channel:
                    # 改扫别的信道 -> 离开接入点信道，发现记录失效
                    self._drop_discovery(term, t, REASON_SCANNED_OTHER_CHANNEL, events)
                # 扫的仍是接入点信道 -> 继续驻留等候关联
                continue
            # 未关联：扫到接入点信道且当秒有信标 -> 发现
            if scan_ch is not None and scan_ch == ap_channel and beacon:
                term.status = STATUS_CANDIDATE
                term.channel = ap_channel
                term.discovered_at = t
                events.append(
                    {
                        "type": EVENT_TERMINAL_DISCOVERED,
                        "terminal": tid,
                        "channel": ap_channel,
                        "at": t,
                        "message": (
                            f"终端 {tid} 在信道 {ap_channel} 听见信标，驻留等候关联"
                        ),
                    }
                )

        # 4) 关联：每秒最多一台，按终端编号字典序选取（分配可复现）
        if ap_channel is not None:
            candidates = [
                term
                for tid, term in sorted(self._terminals.items())
                if term.status == STATUS_CANDIDATE
            ]
            if candidates:
                chosen = candidates[0]
                chosen.status = STATUS_ASSOCIATED
                chosen.channel = ap_channel
                chosen.associated_at = t
                chosen.discovered_at = None
                self.associations[chosen.tid].append(
                    {
                        "associated_at": t,
                        "channel": ap_channel,
                        "initial": False,
                        "lost_at": None,
                        "lost_reason": None,
                    }
                )
                events.append(
                    {
                        "type": EVENT_TERMINAL_ASSOCIATED,
                        "terminal": chosen.tid,
                        "channel": ap_channel,
                        "at": t,
                        "message": f"终端 {chosen.tid} 关联成功，当秒即可收帧",
                    }
                )

        # 5) 帧交付：按目的终端判定收取
        for frame, result in zip(frames, frame_results):
            dest = frame.get("dest")
            if dest is None:
                raise EngineError("终端重连模式下每帧必须给出目的终端 dest")
            dest_tid = str(dest)
            if dest_tid not in self._terminals:
                raise EngineError(
                    f"帧 {frame.get('frame_id')} 的目的终端未知: {dest_tid}"
                )
            result["dest"] = dest_tid
            if not result["transmitted"]:
                result["received"] = False
                result["not_received_reason"] = result.get("stop_reason") or stop_reason
                self.frames_missed[dest_tid] += 1
                continue
            term = self._terminals[dest_tid]
            if term.status == STATUS_ASSOCIATED:
                result["received"] = True
                self.frames_received[dest_tid] += 1
            else:
                result["received"] = False
                result["not_received_reason"] = REASON_DEST_NOT_ASSOCIATED
                result["dest_status"] = term.status
                self.frames_missed[dest_tid] += 1

        return {"events": events, "states": self._states_snapshot(scans)}

    # ------------------------------------------------------------------
    # 失效处理
    # ------------------------------------------------------------------

    def _invalidate_all(
        self, t: int, reason: str, events: list[dict[str, Any]]
    ) -> None:
        for tid in sorted(self._terminals):
            term = self._terminals[tid]
            if term.status == STATUS_ASSOCIATED:
                self._close_association(term, t, reason)
                events.append(
                    {
                        "type": EVENT_TERMINAL_ASSOC_LOST,
                        "terminal": tid,
                        "channel": term.channel,
                        "at": t,
                        "reason": reason,
                    }
                )
                term.status = STATUS_UNASSOCIATED
                term.channel = None
                term.associated_at = None
            elif term.status == STATUS_CANDIDATE:
                self._drop_discovery(term, t, reason, events)

    def _drop_discovery(
        self, term: _Terminal, t: int, reason: str, events: list[dict[str, Any]]
    ) -> None:
        events.append(
            {
                "type": EVENT_TERMINAL_DISCOVERY_LOST,
                "terminal": term.tid,
                "channel": term.channel,
                "at": t,
                "reason": reason,
                "discovered_at": term.discovered_at,
            }
        )
        term.status = STATUS_UNASSOCIATED
        term.channel = None
        term.discovered_at = None

    def _close_association(self, term: _Terminal, t: int, reason: str) -> None:
        records = self.associations[term.tid]
        if records and records[-1]["lost_at"] is None:
            records[-1]["lost_at"] = t
            records[-1]["lost_reason"] = reason

    # ------------------------------------------------------------------
    # 快照与汇总
    # ------------------------------------------------------------------

    def _states_snapshot(self, scans: dict[str, int]) -> dict[str, Any]:
        states: dict[str, Any] = {}
        for tid in sorted(self._terminals):
            term = self._terminals[tid]
            entry: dict[str, Any] = {"status": term.status}
            if term.status == STATUS_ASSOCIATED:
                entry["channel"] = term.channel
                entry["associated_at"] = term.associated_at
                entry["scan_channel"] = None
            elif term.status == STATUS_CANDIDATE:
                entry["channel"] = term.channel
                entry["discovered_at"] = term.discovered_at
                entry["scan_channel"] = scans.get(tid)
            else:
                entry["channel"] = None
                entry["scan_channel"] = scans.get(tid)
            states[tid] = entry
        return states

    def summary(self) -> dict[str, Any]:
        """各终端的关联时刻/信道历史、当前状态与收帧统计。"""
        out: dict[str, Any] = {}
        for tid in sorted(self._terminals):
            term = self._terminals[tid]
            out[tid] = {
                "status": term.status,
                "channel": term.channel,
                "associated_at": term.associated_at,
                "associations": self.associations[tid],
                "frames_received": self.frames_received[tid],
                "frames_missed": self.frames_missed[tid],
            }
        return out
