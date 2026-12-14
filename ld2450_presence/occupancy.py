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
    exit_side: str = "zone"  # zone | left | right | far
    exit_side_threshold_mm: int = 1800
    exit_side_angle_deg: float = 45.0
    exit_zone: ZoneRect = field(
        default_factory=lambda: ZoneRect(**DEFAULT_EXIT_ZONE.to_dict())
    )
    exit_hold_seconds: float = 5.0
    stationary_hold_seconds: float = 180.0
    strict_doorway_exit: bool = True
    doorway_entry_conservation: bool = True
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
            exit_side=(
                self.exit_side
                if self.exit_side in ("zone", "left", "right", "far")
                else "zone"
            ),
            exit_side_threshold_mm=max(
                300, min(6000, int(self.exit_side_threshold_mm))
            ),
            exit_side_angle_deg=max(
                15.0, min(58.0, float(self.exit_side_angle_deg))
            ),
            exit_zone=self.exit_zone.normalized(),
            exit_hold_seconds=max(0.0, min(600.0, float(self.exit_hold_seconds))),
            stationary_hold_seconds=max(
                1.0, min(259200.0, float(self.stationary_hold_seconds))
            ),
            strict_doorway_exit=bool(self.strict_doorway_exit),
            doorway_entry_conservation=bool(self.doorway_entry_conservation),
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
            "exit_side": self.exit_side,
            "exit_side_threshold_mm": self.exit_side_threshold_mm,
            "exit_side_angle_deg": round(self.exit_side_angle_deg, 1),
            "exit_zone": self.exit_zone.to_dict(),
            "exit_hold_seconds": self.exit_hold_seconds,
            "stationary_hold_seconds": self.stationary_hold_seconds,
            "strict_doorway_exit": self.strict_doorway_exit,
            "doorway_entry_conservation": self.doorway_entry_conservation,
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
            exit_side=str(data.get("exit_side", ref.exit_side)),
            exit_side_threshold_mm=int(
                data.get("exit_side_threshold_mm", ref.exit_side_threshold_mm)
            ),
            exit_side_angle_deg=float(
                data.get("exit_side_angle_deg", ref.exit_side_angle_deg)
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
            strict_doorway_exit=bool(
                data.get("strict_doorway_exit", ref.strict_doorway_exit)
            ),
            doorway_entry_conservation=bool(
                data.get(
                    "doorway_entry_conservation", ref.doorway_entry_conservation
                )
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
    first_seen_ts: float = 0.0
    last_seen_ts: float = 0.0
    in_exit_zone: bool = False
    appeared_in_exit_zone: bool = False
    authorized_person: bool = False
    seen_outside_exit_zone: bool = False
    hold_duration: float = 0.0
    hold_remaining_seconds: float = 0.0

    def reset(self) -> None:
        self.status = "INACTIVE"
        self.target = None
        self.hit_frames = 0
        self.first_seen_ts = 0.0
        self.last_seen_ts = 0.0
        self.in_exit_zone = False
        self.appeared_in_exit_zone = False
        self.authorized_person = False
        self.seen_outside_exit_zone = False
        self.hold_duration = 0.0
        self.hold_remaining_seconds = 0.0


@dataclass(slots=True)
class HoldAnchor:
    """Independent stationary-held person anchor (not limited to 3 radar slots)."""

    anchor_id: int
    target: RadarTarget
    last_seen_ts: float
    in_exit_zone: bool
    hold_duration: float
    hold_remaining_seconds: float = 0.0
    created_ts: float = 0.0


class OccupancyEngine:
    """Dual-modality indoor presence state machine (LD2450 + Wi-Fi RSSI)."""

    MAX_HOLD_ANCHORS = 12

    def __init__(self, config: OccupancyConfig | None = None) -> None:
        self.config = (config or OccupancyConfig()).validated()
        self.slots: dict[int, SlotTrack] = {
            1: SlotTrack(1),
            2: SlotTrack(2),
            3: SlotTrack(3),
        }
        self.hold_anchors: list[HoldAnchor] = []
        self._next_anchor_id: int = 1
        self._last_doorway_entry_ts: float = -1e9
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
        self.hold_anchors.clear()
        self._next_anchor_id = 1
        self._last_doorway_entry_ts = -1e9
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
            if in_exit_zone:
                return self.config.exit_hold_seconds
            if self.config.strict_doorway_exit:
                return math.inf
            return self.config.stationary_hold_seconds
        return self.config.hold_seconds

    def _is_in_exit_boundary(self, x_mm: int, y_mm: int) -> bool:
        if not self.config.exit_zone_enabled:
            return False
        side = self.config.exit_side
        if side == "left":
            if math.hypot(x_mm, y_mm) < 850.0:
                return False
            angle = math.degrees(math.atan2(x_mm, max(1, y_mm)))
            return angle <= -self.config.exit_side_angle_deg
        if side == "right":
            if math.hypot(x_mm, y_mm) < 850.0:
                return False
            angle = math.degrees(math.atan2(x_mm, max(1, y_mm)))
            return angle >= self.config.exit_side_angle_deg
        if side == "far":
            return y_mm >= self.config.exit_side_threshold_mm
        return self.config.exit_zone.contains(x_mm, y_mm)

    def _is_near_exit_boundary(self, x_mm: int, y_mm: int) -> bool:
        """Slightly wider buffer around exit boundary to catch doorway-frame occlusions."""
        if not self.config.exit_zone_enabled:
            return False
        side = self.config.exit_side
        if side == "left":
            if math.hypot(x_mm, y_mm) < 750.0:
                return False
            angle = math.degrees(math.atan2(x_mm, max(1, y_mm)))
            return angle <= -(self.config.exit_side_angle_deg - 10.0)
        if side == "right":
            if math.hypot(x_mm, y_mm) < 750.0:
                return False
            angle = math.degrees(math.atan2(x_mm, max(1, y_mm)))
            return angle >= (self.config.exit_side_angle_deg - 10.0)
        if side == "far":
            return y_mm >= max(300, self.config.exit_side_threshold_mm - 500)
        ez = self.config.exit_zone
        pad = 500
        return (
            (ez.x_min_mm - pad) <= x_mm <= (ez.x_max_mm + pad)
            and (ez.y_min_mm - pad) <= y_mm <= (ez.y_max_mm + pad)
        )

    def _is_non_exit_doorway_motion(
        self,
        tr: SlotTrack,
        vel: tuple[float, float] | None,
    ) -> bool:
        """Return True if a target in exit boundary was walking INWARD or PASSING BY (not exiting)."""
        if not tr.in_exit_zone or vel is None or tr.target is None:
            return False
        vx, vy = vel
        speed = math.hypot(vx, vy)
        if speed < 250.0:
            return False
        side = self.config.exit_side
        if side == "left":
            # Only block exit if clearly running fast INWARD (+x toward room interior)
            return vx > 350.0
        if side == "right":
            # Only block exit if clearly running fast INWARD (-x toward room interior)
            return vx < -350.0
        if side == "far":
            return vy < -350.0
        ez = self.config.exit_zone
        rz = self.config.room_zone
        ex = 0.5 * (ez.x_min_mm + ez.x_max_mm)
        ey = 0.5 * (ez.y_min_mm + ez.y_max_mm)
        rx = 0.5 * (rz.x_min_mm + rz.x_max_mm)
        ry = 0.5 * (rz.y_min_mm + rz.y_max_mm)
        dx, dy = ex - rx, ey - ry
        norm = math.hypot(dx, dy)
        if norm < 1.0:
            return False
        outward_cos = (vx * dx + vy * dy) / (speed * norm)
        # Any clear motion that is NOT heading outward (inward or lateral pass-by)
        return outward_cos < 0.25

    def update(
        self,
        targets: list[RadarTarget],
        now: float,
        wifi_motion: bool = False,
        track_velocities: dict[int, tuple[float, float]] | None = None,
    ) -> dict[str, Any] | None:
        """Advance per-slot radar tracks, Wi-Fi blind-zone state, and room occupancy."""
        included = [t for t in targets if self._is_target_included(t)]
        included_by_slot = {t.slot: t for t in included if t.slot in self.slots}

        # Spatial de-duplication:
        # - Doorway exit-countdown anchors (in_exit_zone=True): use wide 2200mm radius so
        #   someone who steps to the door and walks back inside never splits into 2 people.
        # - Fresh anchors (< 1.5s old): brief walking dropouts -> 1200mm radius.
        # - Stable anchors (>= 1.5s old): seated people -> tight merge_radius_mm.
        slot_absorbed_anchor: dict[int, bool] = {}
        for slot_id, t in included_by_slot.items():
            if self.slots[slot_id].status in ("INACTIVE", "CANDIDATE"):
                kept_after_dedup: list[HoldAnchor] = []
                absorbed = False
                for a in self.hold_anchors:
                    age = max(0.0, now - a.created_ts)
                    near_door_recent = (
                        age < 10.0
                        and self._is_near_exit_boundary(a.target.x_mm, a.target.y_mm)
                    )
                    if a.in_exit_zone or near_door_recent:
                        radius = max(self.config.merge_radius_mm, 2200)
                    elif age < 1.5:
                        radius = max(self.config.merge_radius_mm, 1200)
                    else:
                        radius = self.config.merge_radius_mm
                    if math.hypot(t.x_mm - a.target.x_mm, t.y_mm - a.target.y_mm) > radius:
                        kept_after_dedup.append(a)
                    else:
                        absorbed = True
                self.hold_anchors = kept_after_dedup
                slot_absorbed_anchor[slot_id] = absorbed

        for slot_id in (1, 2, 3):
            tr = self.slots[slot_id]
            if slot_id in included_by_slot:
                t = included_by_slot[slot_id]
                was_inactive_or_cand = tr.status in ("INACTIVE", "CANDIDATE")
                tr.target = t
                if tr.hit_frames == 0:
                    tr.first_seen_ts = now
                tr.last_seen_ts = now
                tr.hit_frames += 1
                tr.in_exit_zone = self._is_in_exit_boundary(t.x_mm, t.y_mm)
                if tr.hit_frames == 1 and tr.in_exit_zone:
                    tr.appeared_in_exit_zone = True
                if not tr.in_exit_zone:
                    tr.seen_outside_exit_zone = True
                tr.hold_remaining_seconds = 0.0
                if was_inactive_or_cand:
                    if tr.hit_frames >= self.config.enter_confirm_frames:
                        tr.status = "ACTIVE"
                        other_active = any(
                            s.status == "ACTIVE" and s.slot != slot_id
                            for s in self.slots.values()
                        )
                        room_was_empty = (not other_active) and (not self.hold_anchors)
                        conservation_on = (
                            self.config.exit_zone_enabled
                            and self.config.doorway_entry_conservation
                        )
                        if not conservation_on:
                            tr.authorized_person = True
                        elif room_was_empty:
                            tr.authorized_person = True
                            if tr.appeared_in_exit_zone:
                                self._last_doorway_entry_ts = now
                        elif slot_absorbed_anchor.get(slot_id, False):
                            tr.authorized_person = True
                        elif tr.appeared_in_exit_zone:
                            # Doorway entry cooldown (3.0s): a single person lingering/turning
                            # or swinging the door often creates a 2nd multipath slot within 1-2s.
                            if (now - self._last_doorway_entry_ts) >= 3.0:
                                tr.authorized_person = True
                                self._last_doorway_entry_ts = now
                            else:
                                tr.authorized_person = False
                        elif self.hold_anchors:
                            # Claim nearest existing HoldAnchor so indoor blind-zone return
                            # never spawns an extra person.
                            nearest_idx = min(
                                range(len(self.hold_anchors)),
                                key=lambda i: (
                                    self.hold_anchors[i].in_exit_zone,
                                    math.hypot(
                                        t.x_mm - self.hold_anchors[i].target.x_mm,
                                        t.y_mm - self.hold_anchors[i].target.y_mm,
                                    ),
                                ),
                            )
                            self.hold_anchors.pop(nearest_idx)
                            tr.authorized_person = True
                        else:
                            # Multipath reflection / extra slot spawned mid-room while another
                            # person is already active: do NOT authorize it to spawn a new anchor.
                            tr.authorized_person = False
                    else:
                        tr.status = "CANDIDATE"
                else:
                    tr.status = "ACTIVE"
                    # Delayed authorization for a real 2nd person who walked in right behind
                    # someone else (either within 3s cooldown, or closely tailgating through the
                    # door and only separating once inside the room within 12s of door entry).
                    recent_entry = (now - self._last_doorway_entry_ts) <= 12.0
                    if (
                        not tr.authorized_person
                        and (tr.appeared_in_exit_zone or recent_entry)
                        and tr.seen_outside_exit_zone
                        and (now - tr.first_seen_ts) >= 2.0
                        and tr.hit_frames >= 10
                    ):
                        far_from_others = all(
                            s.target is None
                            or math.hypot(
                                t.x_mm - s.target.x_mm, t.y_mm - s.target.y_mm
                            )
                            >= 900.0
                            for s in self.slots.values()
                            if s.slot != slot_id and s.status == "ACTIVE"
                        )
                        if far_from_others:
                            tr.authorized_person = True
            else:
                if tr.status == "CANDIDATE":
                    tr.reset()
                elif tr.status == "ACTIVE" and tr.target is not None:
                    vel = track_velocities.get(slot_id) if track_velocities else None
                    # A target that ONLY ever appeared inside the doorway (e.g. swinging door
                    # reflection or doorway ghost) and never walked into the room interior
                    # must NEVER be promoted to a long indoor stationary hold.
                    door_only_ghost = (
                        self.config.exit_zone_enabled
                        and tr.appeared_in_exit_zone
                        and not tr.seen_outside_exit_zone
                    )
                    other_present = (
                        any(
                            s.status == "ACTIVE" and s.slot != slot_id
                            for s in self.slots.values()
                        )
                        or bool(self.hold_anchors)
                    )
                    if door_only_ghost and other_present:
                        # Door swing / secondary reflection while the real person is already tracked
                        tr.reset()
                        continue
                    effective_exit = tr.in_exit_zone and not self._is_non_exit_doorway_motion(
                        tr, vel
                    )
                    timeout = self._resolve_slot_hold_duration(effective_exit)
                    conservation_on = (
                        self.config.exit_zone_enabled
                        and self.config.doorway_entry_conservation
                    )
                    allow_anchor = tr.authorized_person or (not conservation_on)
                    if timeout > 0.0 and allow_anchor:
                        rem = -1.0 if math.isinf(timeout) else timeout
                        # Merge only if nearly overlapping (< 450mm) to avoid merging two seated people
                        anchor_merge_r = min(self.config.merge_radius_mm, 450)
                        merged_existing = False
                        for existing in self.hold_anchors:
                            if (
                                math.hypot(
                                    tr.target.x_mm - existing.target.x_mm,
                                    tr.target.y_mm - existing.target.y_mm,
                                )
                                <= anchor_merge_r
                            ):
                                existing.target = tr.target
                                existing.last_seen_ts = tr.last_seen_ts
                                existing.in_exit_zone = effective_exit
                                existing.hold_duration = timeout
                                existing.hold_remaining_seconds = rem
                                merged_existing = True
                                break
                        if not merged_existing:
                            self.hold_anchors.append(
                                HoldAnchor(
                                    anchor_id=self._next_anchor_id,
                                    target=tr.target,
                                    last_seen_ts=tr.last_seen_ts,
                                    in_exit_zone=effective_exit,
                                    hold_duration=timeout,
                                    hold_remaining_seconds=rem,
                                    created_ts=now,
                                )
                            )
                            self._next_anchor_id += 1
                            if len(self.hold_anchors) > self.MAX_HOLD_ANCHORS:
                                self.hold_anchors.pop(0)
                    tr.reset()

        # Advance hold_anchors countdowns
        kept_anchors: list[HoldAnchor] = []
        for a in self.hold_anchors:
            if math.isinf(a.hold_duration):
                a.hold_remaining_seconds = -1.0
                kept_anchors.append(a)
            else:
                elapsed = max(0.0, now - a.last_seen_ts)
                a.hold_remaining_seconds = max(0.0, a.hold_duration - elapsed)
                if elapsed < a.hold_duration:
                    kept_anchors.append(a)
        self.hold_anchors = kept_anchors

        active_slots = [tr for tr in self.slots.values() if tr.status == "ACTIVE"]
        hold_anchors = self.hold_anchors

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
        elif hold_anchors or wifi_holding:
            new_state = "OCCUPIED_HOLD"
            if hold_anchors and wifi_holding:
                self.detection_modality = "dual_fusion"
            elif hold_anchors:
                self.detection_modality = "mmwave"
            else:
                self.detection_modality = "wifi_blind_zone"

            self.last_targets_in_zone = [a.target for a in hold_anchors]
            self.last_disappear_in_exit_zone = bool(hold_anchors) and all(
                a.in_exit_zone for a in hold_anchors
            )
            finite_holds = [
                a.hold_remaining_seconds
                for a in hold_anchors
                if not math.isinf(a.hold_duration)
            ]
            has_inf = any(math.isinf(a.hold_duration) for a in hold_anchors)
            self.hold_remaining_seconds = (
                -1.0
                if has_inf
                else max([*finite_holds, wifi_hold_rem], default=0.0)
            )
            finite_durs = [
                a.hold_duration
                for a in hold_anchors
                if not math.isinf(a.hold_duration)
            ]
            self.active_hold_duration = (
                -1.0
                if has_inf
                else max(
                    [*finite_durs, (self.config.hold_seconds if wifi_holding else 0.0)],
                    default=0.0,
                )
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
                f"人员恢复活动（活动 {len(active_slots)} / 保持 {len(hold_anchors)}）"
                if active_slots
                else "Wi-Fi 信号波动感知到扇区外/室内人员活动"
            )
            return self._event(
                "RESUME_ACTIVE",
                now,
                len(active_slots) + len(hold_anchors),
                detail,
            )

        if prev_state == "OCCUPIED_ACTIVE" and new_state == "OCCUPIED_HOLD":
            reason = (
                "目标在门口区消失，启动快速离开倒计时"
                if self.config.exit_zone_enabled and self.last_disappear_in_exit_zone
                else "目标静止或暂离视野，进入驻留保持"
            )
            return self._event("HOLD_START", now, len(hold_anchors), reason)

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
        hold_anchors = self.hold_anchors

        tracked_targets = []
        for tr in sorted(active_slots, key=lambda item: item.slot):
            if tr.target is None:
                continue
            item = tr.target.to_dict()
            item["track_status"] = "ACTIVE"
            item["hold_remaining_seconds"] = 0.0
            tracked_targets.append(item)
        for a in hold_anchors:
            item = a.target.to_dict()
            item["anchor_id"] = a.anchor_id
            item["track_status"] = "HOLD"
            item["hold_remaining_seconds"] = round(a.hold_remaining_seconds, 1)
            tracked_targets.append(item)

        infinite_hold = any(math.isinf(a.hold_duration) for a in hold_anchors)
        crowd_saturated = len(active_slots) >= 3 and (
            len(hold_anchors) > 0 or self.wifi_motion_active
        )
        return {
            "state": self.state,
            "occupied": self.occupied,
            "infinite_hold": infinite_hold,
            "crowd_saturated": crowd_saturated,
            "detection_modality": self.detection_modality,
            "wifi_motion_active": self.wifi_motion_active,
            "active_target_count": len(active_slots),
            "holding_target_count": len(hold_anchors),
            "target_count": len(active_slots) + len(hold_anchors),
            "occupied_duration_seconds": occupied_duration,
            "hold_remaining_seconds": round(self.hold_remaining_seconds, 1),
            "active_hold_duration": round(self.active_hold_duration, 1),
            "last_disappear_in_exit_zone": self.last_disappear_in_exit_zone,
            "tracked_targets": tracked_targets,
            "anchor_targets": [a.target.to_dict() for a in hold_anchors],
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
