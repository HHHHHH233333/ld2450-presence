"""Multi-target per-slot occupancy state machine with Wi-Fi fusion."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import math
from typing import Any

from .protocol import RadarTarget


@dataclass(slots=True)
class ZoneRect:
    """Axis-aligned 2D detection rectangle in radar coordinates (mm)."""

    x_min_mm: int
    x_max_mm: int
    y_min_mm: int
    y_max_mm: int

    def normalized(self) -> ZoneRect:
        x_lo, x_hi = sorted((int(self.x_min_mm), int(self.x_max_mm)))
        y_lo, y_hi = sorted((int(self.y_min_mm), int(self.y_max_mm)))
        return ZoneRect(
            x_min_mm=max(-6000, min(6000, x_lo)),
            x_max_mm=max(-6000, min(6000, x_hi)),
            y_min_mm=max(0, min(8000, y_lo)),
            y_max_mm=max(0, min(8000, y_hi)),
        )

    def contains(self, x_mm: int, y_mm: int) -> bool:
        return (
            self.x_min_mm <= x_mm <= self.x_max_mm
            and self.y_min_mm <= y_mm <= self.y_max_mm
        )

    def to_dict(self) -> dict[str, int]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any], fallback: ZoneRect) -> ZoneRect:
        return cls(
            x_min_mm=int(data.get("x_min_mm", fallback.x_min_mm)),
            x_max_mm=int(data.get("x_max_mm", fallback.x_max_mm)),
            y_min_mm=int(data.get("y_min_mm", fallback.y_min_mm)),
            y_max_mm=int(data.get("y_max_mm", fallback.y_max_mm)),
        ).normalized()


DEFAULT_ROOM_ZONE = ZoneRect(x_min_mm=-6000, x_max_mm=6000, y_min_mm=50, y_max_mm=7500)
DEFAULT_EXIT_ZONE = ZoneRect(x_min_mm=-1500, x_max_mm=-500, y_min_mm=1500, y_max_mm=3500)


@dataclass(slots=True)
class OccupancyConfig:
    """Configuration for multi-target detection, stationary hold, and Wi-Fi fusion."""

    detect_all_targets: bool = True
    room_zone: ZoneRect = field(
        default_factory=lambda: ZoneRect(**DEFAULT_ROOM_ZONE.to_dict())
    )
    hold_seconds: float = 45.0
    enter_confirm_frames: int = 3
    merge_radius_mm: int = 600
    exit_zone_enabled: bool = False
    exit_zone: ZoneRect = field(
        default_factory=lambda: ZoneRect(**DEFAULT_EXIT_ZONE.to_dict())
    )
    exit_hold_seconds: float = 5.0
    stationary_hold_seconds: float = 180.0
    wifi_fusion_enabled: bool = True
    wifi_trigger_db: float = 1.5
    webhook_url: str = ""

    def validated(self) -> OccupancyConfig:
        return OccupancyConfig(
            detect_all_targets=bool(self.detect_all_targets),
            room_zone=self.room_zone.normalized(),
            hold_seconds=max(0.0, min(3600.0, float(self.hold_seconds))),
            enter_confirm_frames=max(1, min(50, int(self.enter_confirm_frames))),
            merge_radius_mm=max(100, min(2500, int(self.merge_radius_mm))),
            exit_zone_enabled=bool(self.exit_zone_enabled),
            exit_zone=self.exit_zone.normalized(),
            exit_hold_seconds=max(0.0, min(600.0, float(self.exit_hold_seconds))),
            stationary_hold_seconds=max(
                1.0, min(7200.0, float(self.stationary_hold_seconds))
            ),
            wifi_fusion_enabled=bool(self.wifi_fusion_enabled),
            wifi_trigger_db=max(0.5, min(10.0, float(self.wifi_trigger_db))),
            webhook_url=str(self.webhook_url or "").strip(),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "detect_all_targets": self.detect_all_targets,
            "room_zone": self.room_zone.to_dict(),
            "hold_seconds": self.hold_seconds,
            "enter_confirm_frames": self.enter_confirm_frames,
            "merge_radius_mm": self.merge_radius_mm,
            "exit_zone_enabled": self.exit_zone_enabled,
            "exit_zone": self.exit_zone.to_dict(),
            "exit_hold_seconds": self.exit_hold_seconds,
            "stationary_hold_seconds": self.stationary_hold_seconds,
            "wifi_fusion_enabled": self.wifi_fusion_enabled,
            "wifi_trigger_db": self.wifi_trigger_db,
            "webhook_url": self.webhook_url,
        }

    @classmethod
    def from_dict(
        cls, data: dict[str, Any], base: OccupancyConfig | None = None
    ) -> OccupancyConfig:
        ref = base or cls()
        room_data = data.get("room_zone")
        exit_data = data.get("exit_zone")
        return cls(
            detect_all_targets=bool(
                data.get("detect_all_targets", ref.detect_all_targets)
            ),
            room_zone=(
                ZoneRect.from_dict(room_data, ref.room_zone)
                if isinstance(room_data, dict)
                else ref.room_zone
            ),
            hold_seconds=float(data.get("hold_seconds", ref.hold_seconds)),
            enter_confirm_frames=int(
                data.get("enter_confirm_frames", ref.enter_confirm_frames)
            ),
            merge_radius_mm=int(data.get("merge_radius_mm", ref.merge_radius_mm)),
            exit_zone_enabled=bool(
                data.get("exit_zone_enabled", ref.exit_zone_enabled)
            ),
            exit_zone=(
                ZoneRect.from_dict(exit_data, ref.exit_zone)
                if isinstance(exit_data, dict)
                else ref.exit_zone
            ),
            exit_hold_seconds=float(
                data.get("exit_hold_seconds", ref.exit_hold_seconds)
            ),
            stationary_hold_seconds=float(
                data.get("stationary_hold_seconds", ref.stationary_hold_seconds)
            ),
            wifi_fusion_enabled=bool(
                data.get("wifi_fusion_enabled", ref.wifi_fusion_enabled)
            ),
            wifi_trigger_db=float(
                data.get("wifi_trigger_db", ref.wifi_trigger_db)
            ),
            webhook_url=str(data.get("webhook_url", ref.webhook_url)),
        ).validated()


@dataclass(slots=True)
class SlotTrack:
    """Per-slot tracking state for up to 3 simultaneous radar targets."""

    slot: int
    status: str = "INACTIVE"  # INACTIVE | CANDIDATE | ACTIVE | HOLD
    target: RadarTarget | None = None
    hit_frames: int = 0
    last_seen_ts: float = 0.0
    in_exit_zone: bool = False
    hold_duration: float = 0.0
    hold_remaining_seconds: float = 0.0

    def reset(self) -> None:
        self.status = "INACTIVE"
        self.target = None
        self.hit_frames = 0
        self.last_seen_ts = 0.0
        self.in_exit_zone = False
        self.hold_duration = 0.0
        self.hold_remaining_seconds = 0.0


class OccupancyEngine:
    """Dual-modality indoor presence state machine (LD2450 + Wi-Fi RSSI)."""

    def __init__(self, config: OccupancyConfig | None = None) -> None:
        self.config = (config or OccupancyConfig()).validated()
        self.slots: dict[int, SlotTrack] = {
            1: SlotTrack(1),
            2: SlotTrack(2),
            3: SlotTrack(3),
        }
        self.state: str = "VACANT"
        self.occupied_since_ts: float | None = None
        self.last_targets_in_zone: list[RadarTarget] = []
        self.last_disappear_in_exit_zone: bool = False
        self.active_hold_duration: float = self.config.hold_seconds
        self.hold_remaining_seconds: float = 0.0
        self.wifi_motion_active: bool = False
        self.wifi_blind_hold_until: float = 0.0
        self.detection_modality: str = "none"

    @property
    def occupied(self) -> bool:
        return self.state in ("OCCUPIED_ACTIVE", "OCCUPIED_HOLD")

    def update_config(self, config: OccupancyConfig) -> None:
        self.config = config.validated()

    def reset(self) -> None:
        for tr in self.slots.values():
            tr.reset()
        self.state = "VACANT"
        self.occupied_since_ts = None
        self.last_targets_in_zone = []
        self.last_disappear_in_exit_zone = False
        self.active_hold_duration = self.config.hold_seconds
        self.hold_remaining_seconds = 0.0
        self.wifi_motion_active = False
        self.wifi_blind_hold_until = 0.0
        self.detection_modality = "none"

    def _is_target_included(self, target: RadarTarget) -> bool:
        if self.config.detect_all_targets:
            return True
        return self.config.room_zone.contains(target.x_mm, target.y_mm)

    def _resolve_slot_hold_duration(self, in_exit_zone: bool) -> float:
        if self.config.exit_zone_enabled:
            return (
                self.config.exit_hold_seconds
                if in_exit_zone
                else self.config.stationary_hold_seconds
            )
        return self.config.hold_seconds

    def update(
        self,
        targets: list[RadarTarget],
        now: float,
        wifi_motion: bool = False,
    ) -> dict[str, Any] | None:
        """Advance per-slot radar tracks, Wi-Fi blind-zone state, and room occupancy."""
        included = [t for t in targets if self._is_target_included(t)]
        included_by_slot = {t.slot: t for t in included if t.slot in self.slots}

        for t in included_by_slot.values():
            for slot_id, other in self.slots.items():
                if (
                    slot_id != t.slot
                    and other.status == "HOLD"
                    and other.target is not None
                ):
                    dist = math.hypot(
                        t.x_mm - other.target.x_mm, t.y_mm - other.target.y_mm
                    )
                    if dist <= self.config.merge_radius_mm:
                        other.reset()

        for slot_id in (1, 2, 3):
            tr = self.slots[slot_id]
            if slot_id in included_by_slot:
                t = included_by_slot[slot_id]
                tr.target = t
                tr.last_seen_ts = now
                tr.hit_frames += 1
                tr.in_exit_zone = (
                    self.config.exit_zone_enabled
                    and self.config.exit_zone.contains(t.x_mm, t.y_mm)
                )
                tr.hold_remaining_seconds = 0.0
                if tr.status in ("INACTIVE", "CANDIDATE"):
                    tr.status = (
                        "ACTIVE"
                        if tr.hit_frames >= self.config.enter_confirm_frames
                        else "CANDIDATE"
                    )
                else:
                    tr.status = "ACTIVE"
            else:
                if tr.status == "CANDIDATE":
                    tr.reset()
                elif tr.status == "ACTIVE":
                    timeout = self._resolve_slot_hold_duration(tr.in_exit_zone)
                    tr.hold_duration = timeout
                    if timeout <= 0.0:
                        tr.reset()
                    else:
                        tr.status = "HOLD"
                        tr.hold_remaining_seconds = timeout
                elif tr.status == "HOLD":
                    elapsed = max(0.0, now - tr.last_seen_ts)
                    tr.hold_remaining_seconds = max(0.0, tr.hold_duration - elapsed)
                    if elapsed >= tr.hold_duration:
                        tr.reset()

        active_slots = [tr for tr in self.slots.values() if tr.status == "ACTIVE"]
        hold_slots = [tr for tr in self.slots.values() if tr.status == "HOLD"]

        wifi_effective = bool(wifi_motion and self.config.wifi_fusion_enabled)
        self.wifi_motion_active = wifi_effective
        if wifi_effective:
            self.wifi_blind_hold_until = now + self.config.hold_seconds

        wifi_holding = (
            self.config.wifi_fusion_enabled and self.wifi_blind_hold_until > now
        )
        wifi_hold_rem = (
            max(0.0, self.wifi_blind_hold_until - now) if wifi_holding else 0.0
        )

        prev_state = self.state
        if active_slots or wifi_effective:
            new_state = "OCCUPIED_ACTIVE"
            if active_slots and wifi_effective:
                self.detection_modality = "dual_fusion"
            elif active_slots:
                self.detection_modality = "mmwave"
            else:
                self.detection_modality = "wifi_blind_zone"

            self.last_targets_in_zone = [
                tr.target for tr in active_slots if tr.target is not None
            ]
            self.last_disappear_in_exit_zone = bool(active_slots) and all(
                tr.in_exit_zone for tr in active_slots
            )
            self.hold_remaining_seconds = 0.0
        elif hold_slots or wifi_holding:
            new_state = "OCCUPIED_HOLD"
            if hold_slots and wifi_holding:
                self.detection_modality = "dual_fusion"
            elif hold_slots:
                self.detection_modality = "mmwave"
            else:
                self.detection_modality = "wifi_blind_zone"

            self.last_targets_in_zone = [
                tr.target for tr in hold_slots if tr.target is not None
            ]
            self.last_disappear_in_exit_zone = bool(hold_slots) and all(
                tr.in_exit_zone for tr in hold_slots
            )
            self.hold_remaining_seconds = max(
                [*(tr.hold_remaining_seconds for tr in hold_slots), wifi_hold_rem]
            )
            self.active_hold_duration = max(
                [
                    *(tr.hold_duration for tr in hold_slots),
                    (self.config.hold_seconds if wifi_holding else 0.0),
                ]
            )
        else:
            new_state = "VACANT"
            self.detection_modality = "none"
            self.hold_remaining_seconds = 0.0

        self.state = new_state

        if prev_state == "VACANT" and new_state == "OCCUPIED_ACTIVE":
            self.occupied_since_ts = now
            detail = (
                f"检测到 {len(active_slots)} 个目标进入监控区"
                if active_slots
                else "Wi-Fi 信号波动感知到扇区外/室内人员活动"
            )
            return self._event("ENTER", now, len(active_slots), detail)

        if prev_state == "OCCUPIED_HOLD" and new_state == "OCCUPIED_ACTIVE":
            detail = (
                f"人员恢复活动（活动 {len(active_slots)} / 保持 {len(hold_slots)}）"
                if active_slots
                else "Wi-Fi 信号波动感知到扇区外/室内人员活动"
            )
            return self._event(
                "RESUME_ACTIVE",
                now,
                len(active_slots) + len(hold_slots),
                detail,
            )

        if prev_state == "OCCUPIED_ACTIVE" and new_state == "OCCUPIED_HOLD":
            reason = (
                "目标在门口区消失，启动快速离开倒计时"
                if self.config.exit_zone_enabled and self.last_disappear_in_exit_zone
                else "目标静止或暂离视野，进入驻留保持"
            )
            return self._event("HOLD_START", now, len(hold_slots), reason)

        if prev_state in ("OCCUPIED_ACTIVE", "OCCUPIED_HOLD") and new_state == "VACANT":
            duration = (
                round(now - self.occupied_since_ts, 1)
                if self.occupied_since_ts is not None
                else 0.0
            )
            self.occupied_since_ts = None
            return self._event(
                "EXIT", now, 0, f"全部目标离开或保持超时，判定室内无人（累计 {duration}s）"
            )

        return None

    def snapshot(self, now: float) -> dict[str, Any]:
        occupied_duration = (
            round(max(0.0, now - self.occupied_since_ts), 1)
            if self.occupied and self.occupied_since_ts is not None
            else 0.0
        )
        active_slots = [tr for tr in self.slots.values() if tr.status == "ACTIVE"]
        hold_slots = [tr for tr in self.slots.values() if tr.status == "HOLD"]
        confirmed_slots = active_slots + hold_slots

        tracked_targets = []
        for tr in sorted(confirmed_slots, key=lambda item: item.slot):
            if tr.target is None:
                continue
            item = tr.target.to_dict()
            item["track_status"] = tr.status
            item["hold_remaining_seconds"] = round(tr.hold_remaining_seconds, 1)
            tracked_targets.append(item)

        return {
            "state": self.state,
            "occupied": self.occupied,
            "detection_modality": self.detection_modality,
            "wifi_motion_active": self.wifi_motion_active,
            "active_target_count": len(active_slots),
            "holding_target_count": len(hold_slots),
            "target_count": len(confirmed_slots),
            "occupied_duration_seconds": occupied_duration,
            "hold_remaining_seconds": round(self.hold_remaining_seconds, 1),
            "active_hold_duration": round(self.active_hold_duration, 1),
            "last_disappear_in_exit_zone": self.last_disappear_in_exit_zone,
            "tracked_targets": tracked_targets,
            "anchor_targets": [
                tr.target.to_dict() for tr in hold_slots if tr.target is not None
            ],
        }

    def _event(
        self, kind: str, now: float, target_count: int, detail: str
    ) -> dict[str, Any]:
        return {
            "event": kind,
            "state": self.state,
            "occupied": self.occupied,
            "timestamp": now,
            "target_count": target_count,
            "detail": detail,
        }
