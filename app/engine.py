"""无线接入点雷达避让模拟引擎（纯逻辑、按逻辑秒推进）。

规则（逻辑秒 t 为离散整数时间，区间均为半开区间）：

1. 每个逻辑秒可提交该秒的雷达告警信道列表和编号帧；同秒内先处理告警，
   再处理接收机的侦听（CAC），最后决定信道/停发并交付帧结果。
2. 某信道收到雷达告警 -> 封禁 ``ban_seconds``（默认 10）秒，
   即信道在 [t, t + ban_seconds) 内不可用；同时作废该信道上正在进行
   的侦听以及已取得但尚未使用的合格资格。
3. 备用信道必须在“未封禁”状态下被接收机连续听满 ``listen_seconds``
   （默认 3）秒才算通过；任何中断（切去听别的信道、该信道被封禁、
   接收机听了已封禁信道）都会清零连续计数。
4. 侦听通过后 ``qualification_seconds``（默认 8）秒内可以切入，
   即可格资格在 [通过秒, 通过秒 + 8) 内有效；正在承载业务的信道
   不设资格过期（切走后需要重新侦听）。
5. 当前信道被封禁时，立即切换到编号最小的合格信道；没有合格信道则
   停发；停发期间一旦有信道侦听通过即恢复发送。
6. 接收机一次只能听一个信道；每一秒最多提交一个 ``listen_channel``。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

# ---- 事件类型 -----------------------------------------------------------

EVENT_RADAR_BAN = "RADAR_BAN"
EVENT_BAN_ACTIVE = "BAN_STILL_ACTIVE"
EVENT_LISTEN_ABORT_BANNED = "LISTEN_ABORT_TARGET_BANNED"
EVENT_LISTEN_PROGRESS = "LISTEN_PROGRESS"
EVENT_LISTEN_RESET = "LISTEN_RESET"
EVENT_LISTEN_QUALIFIED = "LISTEN_QUALIFIED"
EVENT_LISTEN_SKIP_QUALIFIED = "LISTEN_SKIP_ALREADY_QUALIFIED"
EVENT_LISTEN_SKIP_ACTIVE = "LISTEN_SKIP_ACTIVE_CHANNEL"
EVENT_CHANNEL_SWITCH = "CHANNEL_SWITCH"
EVENT_TX_STOPPED = "TX_STOPPED"
EVENT_TX_RESUMED = "TX_RESUMED"
EVENT_TX_IDLE = "TX_IDLE"

# ---- 停发原因 -----------------------------------------------------------

REASON_BANNED_NO_QUALIFIED = "CURRENT_BANNED_NO_QUALIFIED_CHANNEL"
REASON_STILL_NO_QUALIFIED = "STILL_NO_QUALIFIED_CHANNEL"


class EngineError(ValueError):
    """调用方输入错误（映射为 HTTP 400）。"""


@dataclass(frozen=True)
class EngineConfig:
    channels: tuple[int, ...] = (1, 2, 3)
    initial_channel: int = 1
    ban_seconds: int = 10
    listen_seconds: int = 3
    qualification_seconds: int = 8


@dataclass
class _ListenState:
    channel: int
    consecutive: int = 0


@dataclass
class _Qualification:
    channel: int
    qualified_at: int


@dataclass
class RadarAvoidanceEngine:
    """有状态的单实例模拟引擎，每次 :meth:`tick` 推进一个逻辑秒。"""

    config: EngineConfig = field(default_factory=EngineConfig)

    def __post_init__(self) -> None:
        cfg = self.config
        if not cfg.channels:
            raise EngineError("channels 不能为空")
        if len(set(cfg.channels)) != len(cfg.channels):
            raise EngineError("channels 不能重复")
        if cfg.initial_channel not in cfg.channels:
            raise EngineError("initial_channel 必须属于 channels")
        for name, value in (
            ("ban_seconds", cfg.ban_seconds),
            ("listen_seconds", cfg.listen_seconds),
            ("qualification_seconds", cfg.qualification_seconds),
        ):
            if value <= 0:
                raise EngineError(f"{name} 必须为正整数")
        self.reset()

    # ------------------------------------------------------------------
    # 状态管理
    # ------------------------------------------------------------------

    def reset(self) -> None:
        cfg = self.config
        self.next_t: int | None = None
        self.active_channel: int | None = cfg.initial_channel
        # channel -> 封禁解除的逻辑秒（区间右界，开区间）
        self.banned_until: dict[int, int] = {}
        # 正在进行的侦听（接收机一次只听一个）
        self.listen: _ListenState | None = None
        # channel -> 已通过侦听取得的资格
        self.qualifications: dict[int, _Qualification] = {}
        # 已结束的停发区间 [start, end)
        self.stop_intervals: list[dict[str, int]] = []
        # 当前尚未结束的停发区间起点（None 表示正在发包）
        self.open_stop_start: int | None = None
        # 每个信道累计侦听秒数（含未通过的尝试）
        self.listen_seconds_by_channel: dict[int, int] = {
            ch: 0 for ch in cfg.channels
        }

    # ------------------------------------------------------------------
    # 查询辅助
    # ------------------------------------------------------------------

    def _require_channel(self, channel: int, field_name: str) -> None:
        if channel not in self.config.channels:
            raise EngineError(
                f"{field_name}={channel} 非法，可选信道: {list(self.config.channels)}"
            )

    def is_banned(self, channel: int, at: int) -> bool:
        until = self.banned_until.get(channel)
        return until is not None and at < until

    def is_qualified(self, channel: int, at: int) -> bool:
        """信道在 ``at`` 秒是否可以切入（承载业务中的信道恒为可用）。"""
        if channel == self.active_channel:
            return not self.is_banned(channel, at)
        qual = self.qualifications.get(channel)
        if qual is None:
            return False
        if self.is_banned(channel, at):
            return False
        return at < qual.qualified_at + self.config.qualification_seconds

    def _qualified_candidates(self, at: int) -> list[int]:
        return [
            ch
            for ch in self.config.channels
            if ch != self.active_channel and self.is_qualified(ch, at)
        ]

    def _auto_listen_target(self, at: int) -> int | None:
        """未显式指定侦听信道时的自动选择策略。

        选择未封禁、未合格、且不是当前业务信道的备用信道中编号最小者；
        若所有备用信道都已合格/在封禁，则选一个合格信道返回，
        由侦听步骤产生 ``LISTEN_SKIP_QUALIFIED`` 事件（不重复 CAC、
        不刷新窗口，资格过期后会自动重新进入侦听）。
        停发期间（active_channel 为 None）所有未封禁信道都可作为备用。
        """
        candidates = [
            ch
            for ch in self.config.channels
            if ch != self.active_channel and not self.is_banned(ch, at)
        ]
        fresh = [ch for ch in candidates if ch not in self.qualifications]
        if fresh:
            return min(fresh)
        if candidates:
            return min(
                candidates,
                key=lambda ch: self.qualifications[ch].qualified_at,
            )
        return None

    # ------------------------------------------------------------------
    # 主流程：一个逻辑秒
    # ------------------------------------------------------------------

    def tick(
        self,
        t: int,
        radar_channels: list[int] | None = None,
        frames: list[dict[str, Any]] | None = None,
        listen_channel: int | None = None,
    ) -> dict[str, Any]:
        radar_channels = radar_channels or []
        frames = frames or []
        for ch in radar_channels:
            self._require_channel(ch, "radar_channels")
        if listen_channel is not None:
            self._require_channel(listen_channel, "listen_channel")

        if self.next_t is None:
            self.next_t = t
        if t != self.next_t:
            raise EngineError(
                f"逻辑秒必须连续递增提交：期望 t={self.next_t}，收到 t={t}"
            )
        self.next_t = t + 1

        events: list[dict[str, Any]] = []

        # 1) 同秒先处理雷达告警：封禁 + 作废相关侦听/资格
        for ch in radar_channels:
            self._apply_radar(ch, t, events)

        # 2) 清理已过期的未用资格（承载业务中的信道不过期）
        self._expire_qualifications(t, events)

        # 3) 接收机侦听（一秒最多一个信道）
        target = listen_channel
        if target is None:
            target = self._auto_listen_target(t)
        if target is not None:
            self._process_listen(target, t, events, explicit=listen_channel is not None)

        # 4) 决定业务信道 / 停发（含停发区间记账），并交付帧结果
        self._update_active_channel(t, events)
        frame_results = [
            self._deliver_frame(frame, t) for frame in frames
        ]

        return {
            "t": t,
            "radar_channels": list(radar_channels),
            "listen_channel": target,
            "active_channel": self.active_channel,
            "tx_active": self.active_channel is not None,
            "frame_results": frame_results,
            "stop_reason": self._stop_reason(t),
            "events": events,
            "stop_intervals": list(self.stop_intervals),
            "open_stop_interval": (
                [self.open_stop_start, t + 1]
                if self.open_stop_start is not None
                else None
            ),
            "listen_seconds_by_channel": dict(self.listen_seconds_by_channel),
            "state": self._state_snapshot(t),
        }

    # ------------------------------------------------------------------
    # 步骤 1：雷达告警
    # ------------------------------------------------------------------

    def _apply_radar(
        self, channel: int, t: int, events: list[dict[str, Any]]
    ) -> None:
        if self.is_banned(channel, t):
            events.append(
                {
                    "type": EVENT_BAN_ACTIVE,
                    "channel": channel,
                    "at": t,
                    "banned_until": self.banned_until[channel],
                    "message": "信道仍在封禁期，封禁计时不重置",
                }
            )
            return

        banned_until = t + self.config.ban_seconds
        self.banned_until[channel] = banned_until

        events.append(
            {
                "type": EVENT_RADAR_BAN,
                "channel": channel,
                "at": t,
                "banned_until": banned_until,
                "message": (
                    f"信道 {channel} 封禁 {self.config.ban_seconds} 秒，"
                    f"可用区间从 {banned_until} 开始"
                ),
            }
        )

        # 同秒告警处理中：作废该信道正在进行的侦听
        if self.listen is not None and self.listen.channel == channel:
            events.append(
                {
                    "type": EVENT_LISTEN_RESET,
                    "channel": channel,
                    "at": t,
                    "reason": "RADAR_BAN",
                    "consequent_seconds": self.listen.consecutive,
                }
            )
            self.listen = None

        # 作废已取得但尚未使用的合格资格
        if channel in self.qualifications:
            del self.qualifications[channel]

    # ------------------------------------------------------------------
    # 步骤 2：资格过期
    # ------------------------------------------------------------------

    def _expire_qualifications(
        self, t: int, events: list[dict[str, Any]]
    ) -> None:
        expired = [
            ch
            for ch, qual in self.qualifications.items()
            if t >= qual.qualified_at + self.config.qualification_seconds
        ]
        for ch in expired:
            qual = self.qualifications.pop(ch)
            events.append(
                {
                    "type": EVENT_LISTEN_RESET,
                    "channel": ch,
                    "at": t,
                    "reason": "QUALIFICATION_EXPIRED",
                    "qualified_at": qual.qualified_at,
                }
            )

    # ------------------------------------------------------------------
    # 步骤 3：侦听
    # ------------------------------------------------------------------

    def _process_listen(
        self,
        target: int,
        t: int,
        events: list[dict[str, Any]],
        explicit: bool,
    ) -> None:
        # 听了已封禁信道：本秒不积累，并作废正在进行的侦听
        if self.is_banned(target, t):
            if self.listen is not None:
                events.append(
                    {
                        "type": EVENT_LISTEN_RESET,
                        "channel": self.listen.channel,
                        "at": t,
                        "reason": "RECEIVER_TUNED_TO_BANNED_CHANNEL",
                        "consequent_seconds": self.listen.consecutive,
                    }
                )
                self.listen = None
            events.append(
                {
                    "type": EVENT_LISTEN_ABORT_BANNED,
                    "channel": target,
                    "at": t,
                    "banned_until": self.banned_until[target],
                }
            )
            return

        # 已合格的备用信道无需重复侦听
        if target in self.qualifications:
            events.append(
                {
                    "type": EVENT_LISTEN_SKIP_QUALIFIED,
                    "channel": target,
                    "at": t,
                    "qualified_at": self.qualifications[target].qualified_at,
                }
            )
            if self.listen is not None and self.listen.channel != target:
                self.listen = None
            return

        # 当前正在承载业务的信道不需要 CAC
        if target == self.active_channel:
            events.append(
                {
                    "type": EVENT_LISTEN_SKIP_ACTIVE,
                    "channel": target,
                    "at": t,
                }
            )
            if self.listen is not None and self.listen.channel != target:
                self.listen = None
            return

        # 连续侦听：换目标即清零
        if self.listen is None or self.listen.channel != target:
            if self.listen is not None:
                events.append(
                    {
                        "type": EVENT_LISTEN_RESET,
                        "channel": self.listen.channel,
                        "at": t,
                        "reason": "RECEIVER_RETARGETED",
                        "consequent_seconds": self.listen.consecutive,
                    }
                )
            self.listen = _ListenState(channel=target)

        self.listen.consecutive += 1
        self.listen_seconds_by_channel[target] += 1

        if self.listen.consecutive >= self.config.listen_seconds:
            self.qualifications[target] = _Qualification(
                channel=target, qualified_at=t
            )
            events.append(
                {
                    "type": EVENT_LISTEN_QUALIFIED,
                    "channel": target,
                    "at": t,
                    "qualified_until": t + self.config.qualification_seconds,
                    "consecutive_seconds": self.listen.consecutive,
                    "message": (
                        f"信道 {target} 连续侦听 {self.listen.consecutive} 秒通过，"
                        f"{self.config.qualification_seconds} 秒内可切入"
                    ),
                }
            )
            self.listen = None
        else:
            events.append(
                {
                    "type": EVENT_LISTEN_PROGRESS,
                    "channel": target,
                    "at": t,
                    "consecutive_seconds": self.listen.consecutive,
                    "needed_seconds": self.config.listen_seconds,
                }
            )

    # ------------------------------------------------------------------
    # 步骤 4：信道决策与帧交付
    # ------------------------------------------------------------------

    def _update_active_channel(
        self, t: int, events: list[dict[str, Any]]
    ) -> None:
        if self.active_channel is not None:
            if not self.is_banned(self.active_channel, t):
                return  # 当前信道正常，继续发送
            # 当前信道被封禁：找合格信道切换，否则停发
            candidates = self._qualified_candidates(t)
            if candidates:
                new_channel = min(candidates)
                old_channel = self.active_channel
                self.active_channel = new_channel
                # 切走后旧信道即便曾通过 CAC，也需重新侦听
                self.qualifications.pop(old_channel, None)
                events.append(
                    {
                        "type": EVENT_CHANNEL_SWITCH,
                        "from_channel": old_channel,
                        "to_channel": new_channel,
                        "at": t,
                        "reason": "CURRENT_CHANNEL_BANNED",
                    }
                )
            else:
                events.append(
                    {
                        "type": EVENT_TX_STOPPED,
                        "channel": self.active_channel,
                        "at": t,
                        "reason": REASON_BANNED_NO_QUALIFIED,
                    }
                )
                self.active_channel = None
                self.open_stop_start = t
        else:
            # 停发中：出现合格信道即恢复
            candidates = self._qualified_candidates(t)
            if candidates:
                new_channel = min(candidates)
                self.active_channel = new_channel
                self.stop_intervals.append(
                    {"start": self.open_stop_start, "end": t + 1}
                )
                self.open_stop_start = None
                events.append(
                    {
                        "type": EVENT_TX_RESUMED,
                        "channel": new_channel,
                        "at": t,
                        "reason": "CHANNEL_QUALIFIED_WHILE_STOPPED",
                    }
                )
            else:
                events.append(
                    {
                        "type": EVENT_TX_IDLE,
                        "at": t,
                        "reason": REASON_STILL_NO_QUALIFIED,
                    }
                )

    def _deliver_frame(
        self, frame: dict[str, Any], t: int
    ) -> dict[str, Any]:
        frame_id = frame.get("frame_id")
        if frame_id is None:
            raise EngineError("frames 中每个帧必须包含 frame_id")
        result: dict[str, Any] = {
            "frame_id": frame_id,
            "t": t,
            "channel": self.active_channel,
            "transmitted": self.active_channel is not None,
        }
        if self.active_channel is None:
            result["stop_reason"] = self._stop_reason(t)
        return result

    def _stop_reason(self, t: int) -> str | None:
        if self.active_channel is not None:
            return None
        # 停发区间起点等于当前秒：本秒刚因当前信道封禁且无合格信道而停发
        if self.open_stop_start == t:
            return REASON_BANNED_NO_QUALIFIED
        return REASON_STILL_NO_QUALIFIED

    # ------------------------------------------------------------------
    # 对外快照
    # ------------------------------------------------------------------

    def _state_snapshot(self, at: int) -> dict[str, Any]:
        cfg = self.config
        return {
            "channels": list(cfg.channels),
            "active_channel": self.active_channel,
            "banned": {
                str(ch): {
                    "banned_until": until,
                    "remaining_seconds": max(0, until - at),
                }
                for ch, until in self.banned_until.items()
                if at < until
            },
            "qualifications": {
                str(ch): {
                    "qualified_at": qual.qualified_at,
                    "qualified_until": qual.qualified_at
                    + cfg.qualification_seconds,
                    "remaining_seconds": max(
                        0,
                        qual.qualified_at + cfg.qualification_seconds - at,
                    ),
                }
                for ch, qual in self.qualifications.items()
                if not self.is_banned(ch, at)
                and at < qual.qualified_at + cfg.qualification_seconds
            },
            "ongoing_listen": (
                {
                    "channel": self.listen.channel,
                    "consecutive_seconds": self.listen.consecutive,
                    "needed_seconds": cfg.listen_seconds,
                }
                if self.listen is not None
                else None
            ),
            "next_t": self.next_t,
        }
