"""Radar signal precision pipeline: calibration, clutter suppression, clustering,
cross-frame GNN association, outlier gating, and 2D Kalman filtering.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import math
from typing import Any

from .protocol import RadarTarget


@dataclass(slots=True)
class ClutterPoint:
    """Learned static interference / multipath ghost mask circle."""

    x_mm: int
    y_mm: int
    radius_mm: int = 350

    def to_dict(self) -> dict[str, int]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ClutterPoint:
        return cls(
            x_mm=int(data.get("x_mm", 0)),
            y_mm=int(data.get("y_mm", 0)),
            radius_mm=max(100, min(1500, int(data.get("radius_mm", 350)))),
        )


@dataclass(slots=True)
class PrecisionConfig:
    """Configuration for radar coordinate calibration and filtering."""

    kalman_enabled: bool = True
    cluster_radius_mm: int = 420
    outlier_gate_mm: int = 900
    mount_yaw_deg: float = 0.0
    mount_offset_x_mm: int = 0
    mount_offset_y_mm: int = 0
    mirror_x: bool = True
    clutter_suppression_enabled: bool = True
    clutter_points: list[ClutterPoint] = field(default_factory=list)

    def validated(self) -> PrecisionConfig:
        pts: list[ClutterPoint] = []
        for p in self.clutter_points[:24]:
            if isinstance(p, ClutterPoint):
                pts.append(
                    ClutterPoint(
                        x_mm=max(-6000, min(6000, int(p.x_mm))),
                        y_mm=max(0, min(8000, int(p.y_mm))),
                        radius_mm=max(100, min(1500, int(p.radius_mm))),
                    )
                )
        return PrecisionConfig(
            kalman_enabled=bool(self.kalman_enabled),
            cluster_radius_mm=max(0, min(1500, int(self.cluster_radius_mm))),
            outlier_gate_mm=max(300, min(3000, int(self.outlier_gate_mm))),
            mount_yaw_deg=max(-45.0, min(45.0, float(self.mount_yaw_deg))),
            mount_offset_x_mm=max(-3000, min(3000, int(self.mount_offset_x_mm))),
            mount_offset_y_mm=max(-3000, min(3000, int(self.mount_offset_y_mm))),
            mirror_x=bool(self.mirror_x),
            clutter_suppression_enabled=bool(self.clutter_suppression_enabled),
            clutter_points=pts,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "kalman_enabled": self.kalman_enabled,
            "cluster_radius_mm": self.cluster_radius_mm,
            "outlier_gate_mm": self.outlier_gate_mm,
            "mount_yaw_deg": round(self.mount_yaw_deg, 1),
            "mount_offset_x_mm": self.mount_offset_x_mm,
            "mount_offset_y_mm": self.mount_offset_y_mm,
            "mirror_x": self.mirror_x,
            "clutter_suppression_enabled": self.clutter_suppression_enabled,
            "clutter_points": [p.to_dict() for p in self.clutter_points],
        }

    @classmethod
    def from_dict(
        cls, data: dict[str, Any], base: PrecisionConfig | None = None
    ) -> PrecisionConfig:
        ref = base or cls()
        raw_pts = data.get("clutter_points")
        if isinstance(raw_pts, list):
            pts = [
                ClutterPoint.from_dict(item)
                for item in raw_pts
                if isinstance(item, dict)
            ]
        else:
            pts = list(ref.clutter_points)
        return cls(
            kalman_enabled=bool(data.get("kalman_enabled", ref.kalman_enabled)),
            cluster_radius_mm=int(
                data.get("cluster_radius_mm", ref.cluster_radius_mm)
            ),
            outlier_gate_mm=int(data.get("outlier_gate_mm", ref.outlier_gate_mm)),
            mount_yaw_deg=float(data.get("mount_yaw_deg", ref.mount_yaw_deg)),
            mount_offset_x_mm=int(
                data.get("mount_offset_x_mm", ref.mount_offset_x_mm)
            ),
            mount_offset_y_mm=int(
                data.get("mount_offset_y_mm", ref.mount_offset_y_mm)
            ),
            mirror_x=bool(data.get("mirror_x", ref.mirror_x)),
            clutter_suppression_enabled=bool(
                data.get(
                    "clutter_suppression_enabled", ref.clutter_suppression_enabled
                )
            ),
            clutter_points=pts,
        ).validated()


class _KalmanTrack2D:
    """Lightweight 2D constant-velocity Kalman filter for a single person track."""

    __slots__ = (
        "slot",
        "x",
        "y",
        "vx",
        "vy",
        "px",
        "py",
        "pvx",
        "pvy",
        "last_ts",
        "hits",
        "misses",
    )

    def __init__(self, slot: int, x: float, y: float, ts: float) -> None:
        self.slot = slot
        self.x = x
        self.y = y
        self.vx = 0.0
        self.vy = 0.0
        self.px = 250.0 * 250.0
        self.py = 250.0 * 250.0
        self.pvx = 400.0 * 400.0
        self.pvy = 400.0 * 400.0
        self.last_ts = ts
        self.hits = 1
        self.misses = 0

    def predict(self, now: float) -> tuple[float, float]:
        dt = max(0.02, min(1.5, now - self.last_ts))
        pred_x = self.x + self.vx * dt
        pred_y = self.y + self.vy * dt
        return pred_x, pred_y

    def update(self, meas_x: float, meas_y: float, speed_cms: int, now: float) -> None:
        dt = max(0.02, min(1.5, now - self.last_ts))
        # Adaptive process noise: tight when stationary, responsive when moving
        moving = abs(speed_cms) >= 18 or math.hypot(self.vx, self.vy) >= 220.0
        q_pos = (160.0 if moving else 35.0) ** 2 * dt
        q_vel = (450.0 if moving else 110.0) ** 2 * dt
        r_meas = (120.0 if moving else 220.0) ** 2

        # Predict
        px_pred = self.x + self.vx * dt
        py_pred = self.y + self.vy * dt
        self.px += self.pvx * dt * dt + q_pos
        self.py += self.pvy * dt * dt + q_pos
        self.pvx += q_vel
        self.pvy += q_vel

        # Innovation
        ix = meas_x - px_pred
        iy = meas_y - py_pred

        # Kalman gain (decoupled X/Y for speed and numerical stability)
        kx = self.px / (self.px + r_meas)
        ky = self.py / (self.py + r_meas)

        self.x = px_pred + kx * ix
        self.y = py_pred + ky * iy
        self.px = (1.0 - kx) * self.px
        self.py = (1.0 - ky) * self.py

        # Velocity update with damping when stationary
        kvx = min(0.55, self.pvx / (self.pvx + r_meas / max(dt * dt, 0.01)))
        kvy = min(0.55, self.pvy / (self.pvy + r_meas / max(dt * dt, 0.01)))
        self.vx = self.vx + kvx * (ix / dt)
        self.vy = self.vy + kvy * (iy / dt)
        if not moving:
            self.vx *= 0.65
            self.vy *= 0.65
        self.pvx = (1.0 - kvx * 0.5) * self.pvx
        self.pvy = (1.0 - kvy * 0.5) * self.pvy

        self.last_ts = now
        self.hits += 1
        self.misses = 0


class RadarPrecisionPipeline:
    """Full radar precision pipeline producing clean, calibrated, associated targets."""

    def __init__(self, config: PrecisionConfig | None = None) -> None:
        self.config = (config or PrecisionConfig()).validated()
        self._tracks: dict[int, _KalmanTrack2D] = {}
        self._calibrating_until: float = 0.0
        self._calib_samples: list[tuple[int, int]] = []
        self.stats_filtered_clutter: int = 0
        self.stats_merged_splits: int = 0
        self.stats_rejected_outliers: int = 0

    def update_config(self, config: PrecisionConfig) -> None:
        self.config = config.validated()

    def reset(self) -> None:
        self._tracks.clear()
        self._calibrating_until = 0.0
        self._calib_samples.clear()

    def start_clutter_calibration(self, now_mono: float, duration_sec: float = 6.0) -> None:
        self._calib_samples.clear()
        self._calibrating_until = now_mono + max(2.0, min(30.0, duration_sec))

    def clear_clutter_points(self) -> None:
        self.config.clutter_points.clear()
        self._calibrating_until = 0.0
        self._calib_samples.clear()

    def calibration_status(self, now_mono: float) -> dict[str, Any]:
        active = now_mono < self._calibrating_until
        return {
            "calibrating": active,
            "remaining_seconds": round(max(0.0, self._calibrating_until - now_mono), 1)
            if active
            else 0.0,
            "clutter_point_count": len(self.config.clutter_points),
            "filtered_clutter": self.stats_filtered_clutter,
            "merged_splits": self.stats_merged_splits,
            "rejected_outliers": self.stats_rejected_outliers,
        }

    def get_track_velocities(self) -> dict[int, tuple[float, float]]:
        """Return estimated (vx_mms, vy_mms) per logical slot."""
        return {slot: (tr.vx, tr.vy) for slot, tr in self._tracks.items()}

    def _transform_coords(self, x_mm: int, y_mm: int) -> tuple[int, int]:
        if self.config.mirror_x:
            x_mm = -x_mm
        yaw = self.config.mount_yaw_deg
        ox = self.config.mount_offset_x_mm
        oy = self.config.mount_offset_y_mm
        if yaw == 0.0 and ox == 0 and oy == 0:
            return x_mm, y_mm
        rad = math.radians(yaw)
        cos_a = math.cos(rad)
        sin_a = math.sin(rad)
        nx = x_mm * cos_a - y_mm * sin_a + ox
        ny = x_mm * sin_a + y_mm * cos_a + oy
        return int(round(nx)), int(round(ny))

    def _finalize_clutter_calibration(self) -> None:
        if not self._calib_samples:
            return
        clusters: list[list[tuple[int, int]]] = []
        for sx, sy in self._calib_samples:
            placed = False
            for cl in clusters:
                cx = sum(p[0] for p in cl) / len(cl)
                cy = sum(p[1] for p in cl) / len(cl)
                if math.hypot(sx - cx, sy - cy) <= 450.0:
                    cl.append((sx, sy))
                    placed = True
                    break
            if not placed:
                clusters.append([(sx, sy)])

        new_masks: list[ClutterPoint] = []
        for cl in clusters:
            if len(cl) < 3:
                continue
            cx = int(round(sum(p[0] for p in cl) / len(cl)))
            cy = int(round(sum(p[1] for p in cl) / len(cl)))
            spread = max(math.hypot(p[0] - cx, p[1] - cy) for p in cl)
            radius = int(max(280, min(800, round(spread + 200))))
            new_masks.append(ClutterPoint(x_mm=cx, y_mm=cy, radius_mm=radius))

        if new_masks:
            self.config.clutter_points = new_masks[:24]
        self._calib_samples.clear()

    def _suppress_clutter(self, targets: list[RadarTarget]) -> list[RadarTarget]:
        if not self.config.clutter_suppression_enabled or not self.config.clutter_points:
            return targets
        kept: list[RadarTarget] = []
        for t in targets:
            is_ghost = False
            if abs(t.speed_cms) < 25:
                for cp in self.config.clutter_points:
                    if math.hypot(t.x_mm - cp.x_mm, t.y_mm - cp.y_mm) <= cp.radius_mm:
                        is_ghost = True
                        break
            if is_ghost:
                self.stats_filtered_clutter += 1
            else:
                kept.append(t)
        return kept

    def _cluster_splits(self, targets: list[RadarTarget]) -> list[RadarTarget]:
        radius = self.config.cluster_radius_mm
        if radius <= 0 or len(targets) <= 1:
            return targets
        used = [False] * len(targets)
        merged: list[RadarTarget] = []
        for i, t in enumerate(targets):
            if used[i]:
                continue
            used[i] = True
            group = [t]
            for j in range(i + 1, len(targets)):
                if used[j]:
                    continue
                if math.hypot(t.x_mm - targets[j].x_mm, t.y_mm - targets[j].y_mm) <= radius:
                    used[j] = True
                    group.append(targets[j])
            if len(group) == 1:
                merged.append(t)
            else:
                self.stats_merged_splits += len(group) - 1
                # Pick primary slot & speed from strongest/fastest target, average coords
                primary = max(group, key=lambda g: (abs(g.speed_cms), -g.resolution_mm))
                mx = int(round(sum(g.x_mm for g in group) / len(group)))
                my = int(round(sum(g.y_mm for g in group) / len(group)))
                merged.append(
                    RadarTarget(
                        slot=primary.slot,
                        x_mm=mx,
                        y_mm=my,
                        speed_cms=primary.speed_cms,
                        resolution_mm=min(g.resolution_mm for g in group),
                        distance_mm=int(round(math.hypot(mx, my))),
                        angle_deg=round(math.degrees(math.atan2(mx, my)), 1),
                    )
                )
        return merged

    def process(self, raw_targets: list[RadarTarget], now_mono: float) -> list[RadarTarget]:
        """Run calibration -> clutter suppression -> clustering -> GNN + 2D Kalman."""
        # 1. Coordinate calibration transform
        calibrated: list[RadarTarget] = []
        for t in raw_targets:
            cx, cy = self._transform_coords(t.x_mm, t.y_mm)
            calibrated.append(
                RadarTarget(
                    slot=t.slot,
                    x_mm=cx,
                    y_mm=cy,
                    speed_cms=t.speed_cms,
                    resolution_mm=t.resolution_mm,
                    distance_mm=int(round(math.hypot(cx, cy))),
                    angle_deg=round(math.degrees(math.atan2(cx, cy)), 1),
                )
            )

        # 2. Background clutter learning window (if active)
        if self._calibrating_until > 0.0:
            if now_mono < self._calibrating_until:
                for t in calibrated:
                    if abs(t.speed_cms) < 25:
                        self._calib_samples.append((t.x_mm, t.y_mm))
            else:
                self._calibrating_until = 0.0
                self._finalize_clutter_calibration()

        # 3. Static clutter suppression
        cleaned = self._suppress_clutter(calibrated)

        # 4. Intra-frame split-target clustering
        clustered = self._cluster_splits(cleaned)

        if not self.config.kalman_enabled:
            return clustered

        # 5. Expire stale Kalman tracks (> 1.8s unseen)
        for slot in list(self._tracks.keys()):
            if now_mono - self._tracks[slot].last_ts > 1.8:
                del self._tracks[slot]

        # 6. Global Nearest Neighbor (GNN) association with outlier gating
        pairs: list[tuple[float, int, int]] = []
        for slot, tr in self._tracks.items():
            px, py = tr.predict(now_mono)
            dt = max(0.05, now_mono - tr.last_ts)
            for idx, obs in enumerate(clustered):
                dist = math.hypot(obs.x_mm - px, obs.y_mm - py)
                # Dynamic gate: base gate + allowance for motion over dt
                gate = self.config.outlier_gate_mm + min(600.0, abs(obs.speed_cms) * 10.0 * dt)
                if dist <= gate:
                    pairs.append((dist, slot, idx))

        pairs.sort(key=lambda item: item[0])
        matched_slots: set[int] = set()
        matched_obs: set[int] = set()
        output: list[RadarTarget] = []

        for _, slot, idx in pairs:
            if slot in matched_slots or idx in matched_obs:
                continue
            matched_slots.add(slot)
            matched_obs.add(idx)
            obs = clustered[idx]
            tr = self._tracks[slot]
            tr.update(float(obs.x_mm), float(obs.y_mm), obs.speed_cms, now_mono)
            rx, ry = int(round(tr.x)), int(round(tr.y))
            output.append(
                RadarTarget(
                    slot=slot,
                    x_mm=rx,
                    y_mm=ry,
                    speed_cms=obs.speed_cms,
                    resolution_mm=obs.resolution_mm,
                    distance_mm=int(round(math.hypot(rx, ry))),
                    angle_deg=round(math.degrees(math.atan2(rx, ry)), 1),
                )
            )

        # Unmatched observations: assign to free logical slots (1..3)
        free_slots = [s for s in (1, 2, 3) if s not in self._tracks]
        for idx, obs in enumerate(clustered):
            if idx in matched_obs:
                continue
            if not free_slots:
                self.stats_rejected_outliers += 1
                continue
            # Prefer original slot if free, else first free slot
            slot = obs.slot if obs.slot in free_slots else free_slots[0]
            free_slots.remove(slot)
            self._tracks[slot] = _KalmanTrack2D(slot, float(obs.x_mm), float(obs.y_mm), now_mono)
            output.append(
                RadarTarget(
                    slot=slot,
                    x_mm=obs.x_mm,
                    y_mm=obs.y_mm,
                    speed_cms=obs.speed_cms,
                    resolution_mm=obs.resolution_mm,
                    distance_mm=obs.distance_mm,
                    angle_deg=obs.angle_deg,
                )
            )

        output.sort(key=lambda item: item.slot)
        return output


class DoorwayAutoLearner:
    """Continuously learns doorway location from entry/exit endpoints."""

    def __init__(self, max_samples: int = 60) -> None:
        self.max_samples = max_samples
        self._samples: list[tuple[int, int]] = []
        self._active_tracks: dict[int, tuple[int, int, float, int]] = {}
        # Pending disappearances waiting to confirm they didn't immediately reappear
        self._pending_exits: list[tuple[int, int, float]] = []

    def reset(self) -> None:
        self._samples.clear()
        self._active_tracks.clear()
        self._pending_exits.clear()

    def _add_sample(self, x_mm: int, y_mm: int) -> None:
        self._samples.append((x_mm, y_mm))
        if len(self._samples) > self.max_samples:
            self._samples.pop(0)

    def update(self, targets: list[RadarTarget], now_mono: float) -> None:
        """Observe live targets to harvest entry (first-seen) and exit (last-seen) points."""
        current_by_slot = {t.slot: t for t in targets}

        # Confirm pending exits: if a disappeared point stayed empty for >= 4.0s, it's likely a real exit
        remaining_pending: list[tuple[int, int, float]] = []
        for px, py, ts in self._pending_exits:
            # If any target reappeared near this spot, it was just a momentary dropout (not an exit)
            reappeared = any(
                math.hypot(t.x_mm - px, t.y_mm - py) <= 650.0 for t in targets
            )
            if reappeared:
                continue
            if now_mono - ts >= 4.0:
                self._add_sample(px, py)
            else:
                remaining_pending.append((px, py, ts))
        self._pending_exits = remaining_pending

        # Check disappeared tracks
        for slot in list(self._active_tracks.keys()):
            if slot not in current_by_slot:
                lx, ly, last_ts, hits = self._active_tracks[slot]
                if now_mono - last_ts >= 0.8:
                    if hits >= 5:
                        self._pending_exits.append((lx, ly, last_ts))
                    del self._active_tracks[slot]

        # Update or register active tracks
        for slot, t in current_by_slot.items():
            if slot not in self._active_tracks:
                # Newly appeared target -> record as potential entry point if far from existing tracks
                near_other = any(
                    math.hypot(t.x_mm - ox, t.y_mm - oy) <= 650.0
                    for s, (ox, oy, _, _) in self._active_tracks.items()
                    if s != slot
                )
                if not near_other:
                    self._add_sample(t.x_mm, t.y_mm)
                self._active_tracks[slot] = (t.x_mm, t.y_mm, now_mono, 1)
            else:
                _, _, _, hits = self._active_tracks[slot]
                self._active_tracks[slot] = (t.x_mm, t.y_mm, now_mono, hits + 1)

    def get_recommendation(self) -> dict[str, Any]:
        """Cluster harvested endpoints and return the highest-confidence doorway zone."""
        total = len(self._samples)
        if total < 3:
            return {
                "sample_count": total,
                "ready": False,
                "confidence": 0,
                "suggested_zone": None,
            }

        clusters: list[list[tuple[int, int]]] = []
        for sx, sy in self._samples:
            placed = False
            for cl in clusters:
                cx = sum(p[0] for p in cl) / len(cl)
                cy = sum(p[1] for p in cl) / len(cl)
                if math.hypot(sx - cx, sy - cy) <= 700.0:
                    cl.append((sx, sy))
                    placed = True
                    break
            if not placed:
                clusters.append([(sx, sy)])

        best = max(clusters, key=len)
        if len(best) < 3:
            return {
                "sample_count": total,
                "ready": False,
                "confidence": min(40, len(best) * 15),
                "suggested_zone": None,
            }

        xs = [p[0] for p in best]
        ys = [p[1] for p in best]
        pad = 350
        zone = {
            "x_min_mm": max(-6000, min(xs) - pad),
            "x_max_mm": min(6000, max(xs) + pad),
            "y_min_mm": max(0, min(ys) - pad),
            "y_max_mm": min(7500, max(ys) + pad),
        }
        confidence = min(98, int(45 + len(best) * 10))
        return {
            "sample_count": total,
            "cluster_hits": len(best),
            "ready": True,
            "confidence": confidence,
            "suggested_zone": zone,
        }

