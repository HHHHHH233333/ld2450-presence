"""Serial worker, hardware multi-target init, simulator, and SSE pub/sub."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
import json
import math
from pathlib import Path
import queue
import threading
import time
from typing import Any
from urllib.request import Request, urlopen

import serial
import serial.tools.list_ports

from .occupancy import OccupancyConfig, OccupancyEngine
from .precision import DoorwayAutoLearner, PrecisionConfig, RadarPrecisionPipeline
from .protocol import (
    FrameStreamParser,
    RadarTarget,
    build_clear_zone_filter_cmd,
    build_enable_config_cmd,
    build_end_config_cmd,
    build_factory_reset_cmd,
    build_query_tracking_mode_cmd,
    build_query_zone_filter_cmd,
    build_read_firmware_cmd,
    build_restart_module_cmd,
    build_set_baudrate_cmd,
    build_tracking_mode_cmd,
    extract_command_ack,
    parse_firmware_version,
)
from .wifi_sensing import RuViewWifiAnalyzer, WindowsWlanCollector


def list_available_ports() -> list[dict[str, Any]]:
    """Enumerate Windows/OS serial ports and flag CH340 adapters."""
    ports: list[dict[str, Any]] = []
    for p in serial.tools.list_ports.comports():
        desc = p.description or ""
        hwid = p.hwid or ""
        is_ch340 = (
            (p.vid == 0x1A86 and p.pid == 0x7523)
            or ("CH340" in desc.upper())
            or ("VID_1A86&PID_7523" in hwid.upper())
        )
        ports.append(
            {
                "device": p.device,
                "description": desc,
                "hwid": hwid,
                "vid": p.vid,
                "pid": p.pid,
                "is_ch340": is_ch340,
            }
        )
    ports.sort(
        key=lambda item: (not item["is_ch340"], item["device"] == "COM1", item["device"])
    )
    return ports


def auto_select_port(ports: list[dict[str, Any]] | None = None) -> str | None:
    """Pick the first CH340 USB-serial port, or fallback non-COM1 port."""
    candidates = ports if ports is not None else list_available_ports()
    for p in candidates:
        if p["is_ch340"]:
            return p["device"]
    for p in candidates:
        if p["device"].upper() != "COM1":
            return p["device"]
    return None


def detect_working_baudrate(ser: serial.Serial, preferred_baud: int) -> int:
    """Probe preferred_baud first, then fallback LD2450 baudrates for valid frames."""
    candidates = [preferred_baud] + [
        b for b in (256000, 9600, 115200, 230400, 460800) if b != preferred_baud
    ]
    for baud in candidates:
        try:
            ser.baudrate = baud
            ser.reset_input_buffer()
            probe = FrameStreamParser()
            deadline = time.monotonic() + 0.35
            while time.monotonic() < deadline:
                waiting = ser.in_waiting
                chunk = ser.read(waiting if waiting > 0 else 32)
                if chunk and probe.feed(chunk):
                    return baud
        except Exception:
            continue
    try:
        ser.baudrate = preferred_baud
    except Exception:
        pass
    return preferred_baud


def configure_radar_hardware(
    ser: serial.Serial, factory_reset: bool = False
) -> dict[str, Any]:
    """Configure LD2450 into multi-target (up to 3) full-area unfiltered mode."""

    def send_cmd(
        cmd_bytes: bytes, expected_cmd: int, timeout: float = 0.3
    ) -> tuple[bool, bytes] | None:
        ser.reset_input_buffer()
        ser.write(cmd_bytes)
        ser.flush()
        buf = bytearray()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            waiting = ser.in_waiting
            chunk = ser.read(waiting if waiting > 0 else 32)
            if chunk:
                buf.extend(chunk)
                ack = extract_command_ack(buf, expected_cmd)
                if ack is not None:
                    return ack
        return None

    enabled = False
    for _ in range(2):
        ack = send_cmd(build_enable_config_cmd(), 0x00FF, timeout=0.35)
        if ack is not None and ack[0]:
            enabled = True
            break
        time.sleep(0.05)

    if not enabled:
        return {
            "configured": False,
            "tracking_mode": "unknown",
            "firmware": "",
            "zone_filter_disabled": False,
            "note": "未收到指令应答（若需下发配置请检查 LD2450 RX ↔ CH340E TXD）",
        }

    if factory_reset:
        send_cmd(build_factory_reset_cmd(), 0x00A2, timeout=0.35)
        send_cmd(build_restart_module_cmd(), 0x00A3, timeout=0.35)
        time.sleep(1.0)
        ser.reset_input_buffer()
        enabled_after = False
        for _ in range(3):
            ack = send_cmd(build_enable_config_cmd(), 0x00FF, timeout=0.35)
            if ack is not None and ack[0]:
                enabled_after = True
                break
            time.sleep(0.1)
        if not enabled_after:
            return {
                "configured": False,
                "tracking_mode": "unknown",
                "firmware": "",
                "zone_filter_disabled": False,
                "note": "恢复出厂重启后未收到使能应答",
            }

    firmware = ""
    tracking_mode = "unknown"
    zone_disabled = False
    try:
        fw_ack = send_cmd(build_read_firmware_cmd(), 0x00A0, timeout=0.3)
        if fw_ack is not None and fw_ack[0]:
            firmware = parse_firmware_version(fw_ack[1])

        send_cmd(build_tracking_mode_cmd(multi=True), 0x0090, timeout=0.3)
        send_cmd(build_clear_zone_filter_cmd(), 0x00C2, timeout=0.3)

        q_mode = send_cmd(build_query_tracking_mode_cmd(), 0x0091, timeout=0.3)
        if q_mode is not None and q_mode[0] and len(q_mode[1]) >= 2:
            mode_val = int.from_bytes(q_mode[1][:2], "little")
            tracking_mode = "multi" if mode_val == 2 else "single"

        q_zone = send_cmd(build_query_zone_filter_cmd(), 0x00C1, timeout=0.3)
        if q_zone is not None and q_zone[0] and len(q_zone[1]) >= 2:
            filter_type = int.from_bytes(q_zone[1][:2], "little")
            zone_disabled = filter_type == 0

        if ser.baudrate != 256000:
            baud_ack = send_cmd(build_set_baudrate_cmd(7), 0x00A1, timeout=0.35)
            if baud_ack is not None and baud_ack[0]:
                send_cmd(build_restart_module_cmd(), 0x00A3, timeout=0.35)
                time.sleep(1.0)
                ser.baudrate = 256000
                ser.reset_input_buffer()
                return {
                    "configured": True,
                    "tracking_mode": tracking_mode,
                    "firmware": firmware,
                    "zone_filter_disabled": zone_disabled,
                    "note": f"多目标(最多3人) · 全区域无屏蔽 · 256000bps · {firmware}",
                }
    finally:
        if ser.baudrate == 256000:
            send_cmd(build_end_config_cmd(), 0x00FE, timeout=0.3)
        ser.reset_input_buffer()

    mode_label = "多目标(最多3人)" if tracking_mode == "multi" else tracking_mode
    zone_label = "全区域无屏蔽" if zone_disabled else "区域规则待确认"
    fw_suffix = f" · {firmware}" if firmware else ""
    return {
        "configured": True,
        "tracking_mode": tracking_mode,
        "firmware": firmware,
        "zone_filter_disabled": zone_disabled,
        "note": f"{mode_label} · {zone_label}{fw_suffix}",
    }


def _default_hardware_info() -> dict[str, Any]:
    return {
        "configured": False,
        "tracking_mode": "unknown",
        "firmware": "",
        "zone_filter_disabled": False,
        "note": "待初始化",
    }


@dataclass(slots=True)
class SerialStatus:
    mode: str = "hardware"
    preferred_port: str = "AUTO"
    port: str = ""
    baudrate: int = 256000
    connected: bool = False
    connected_at: float | None = None
    bytes_received: int = 0
    valid_frames: int = 0
    dropped_bytes: int = 0
    fps: float = 0.0
    last_frame_ts: float | None = None
    last_error: str = ""
    diagnostic: str = "正在初始化串口连接..."
    hardware_info: dict[str, Any] = field(default_factory=_default_hardware_info)

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "preferred_port": self.preferred_port,
            "port": self.port,
            "baudrate": self.baudrate,
            "connected": self.connected,
            "bytes_received": self.bytes_received,
            "valid_frames": self.valid_frames,
            "dropped_bytes": self.dropped_bytes,
            "fps": round(self.fps, 1),
            "last_frame_ts": self.last_frame_ts,
            "last_error": self.last_error,
            "diagnostic": self.diagnostic,
            "hardware_info": dict(self.hardware_info),
        }


class PresenceMonitorService:
    """Coordinates radar reading, occupancy inference, event logging, and SSE."""

    def __init__(
        self,
        data_dir: Path,
        mode: str = "hardware",
        preferred_port: str = "AUTO",
        baudrate: int = 256000,
    ) -> None:
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.config_path = self.data_dir / "config.json"
        self.events_path = self.data_dir / "presence_events.jsonl"

        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

        self.mode = mode if mode in ("hardware", "simulator") else "hardware"
        self.preferred_port = preferred_port or "AUTO"
        self.baudrate = int(baudrate)
        self.config = OccupancyConfig()
        self.precision_config = PrecisionConfig()
        self._load_persisted_config(
            override_mode=(mode if mode != "hardware" else None),
            override_port=(preferred_port if preferred_port != "AUTO" else None),
            override_baud=(baudrate if baudrate != 256000 else None),
        )

        self.engine = OccupancyEngine(self.config)
        self.precision = RadarPrecisionPipeline(self.precision_config)
        self.doorway_learner = DoorwayAutoLearner()
        self.parser = FrameStreamParser()
        self.serial_status = SerialStatus(
            mode=self.mode,
            preferred_port=self.preferred_port,
            baudrate=self.baudrate,
        )

        self.latest_targets: list[RadarTarget] = []
        self._trails: dict[int, deque[list[int]]] = {
            1: deque(maxlen=45),
            2: deque(maxlen=45),
            3: deque(maxlen=45),
        }
        self._trail_last_seen: dict[int, float] = {1: 0.0, 2: 0.0, 3: 0.0}
        self._smooth_state: dict[int, tuple[float, float, float]] = {}
        self._frame_times: deque[float] = deque(maxlen=100)
        self._events: deque[dict[str, Any]] = deque(maxlen=200)
        self._load_recent_events()

        self._subscribers: set[queue.Queue[str]] = set()
        self._ser: serial.Serial | None = None
        self._reconnect_requested = threading.Event()
        self._reinit_hardware_requested = threading.Event()
        self._sim_start = time.monotonic()
        self._last_webhook_ts: float = 0.0

        self.wifi_collector = WindowsWlanCollector()
        self.wifi_analyzer = RuViewWifiAnalyzer()
        self.latest_wifi: dict[str, Any] = {
            "connected": False,
            "motion_active": False,
            "history": [],
        }

    def _load_persisted_config(
        self,
        override_mode: str | None = None,
        override_port: str | None = None,
        override_baud: int | None = None,
    ) -> None:
        if self.config_path.exists():
            try:
                raw = json.loads(self.config_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    if "detect_all_targets" not in raw:
                        raw["detect_all_targets"] = True
                    if "wifi_fusion_enabled" not in raw:
                        raw["wifi_fusion_enabled"] = True
                    if "wifi_trigger_db" not in raw:
                        raw["wifi_trigger_db"] = 1.5
                    self.config = OccupancyConfig.from_dict(raw, self.config)
                    self.precision_config = PrecisionConfig.from_dict(
                        raw, self.precision_config
                    )
                    if raw.get("mode") in ("hardware", "simulator"):
                        self.mode = raw["mode"]
                    if isinstance(raw.get("preferred_port"), str) and raw["preferred_port"]:
                        self.preferred_port = raw["preferred_port"]
                    if isinstance(raw.get("baudrate"), int) and raw["baudrate"] > 0:
                        self.baudrate = raw["baudrate"]
            except Exception:
                pass

        if override_mode is not None:
            self.mode = override_mode
        if override_port is not None:
            self.preferred_port = override_port
        if override_baud is not None:
            self.baudrate = override_baud

    def _save_config(self) -> None:
        payload = self.config.to_dict()
        payload.update(self.precision_config.to_dict())
        payload["mode"] = self.mode
        payload["preferred_port"] = self.preferred_port
        payload["baudrate"] = self.baudrate
        self.config_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    def _load_recent_events(self) -> None:
        if not self.events_path.exists():
            return
        try:
            lines = self.events_path.read_text(encoding="utf-8").splitlines()
            for line in lines[-200:]:
                if line.strip():
                    self._events.append(json.loads(line))
        except Exception:
            pass

    def _append_event(self, evt: dict[str, Any]) -> None:
        self._events.appendleft(evt)
        try:
            with self.events_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(evt, ensure_ascii=False) + "\n")
        except Exception:
            pass

        webhook = self.config.webhook_url
        if webhook and evt.get("event") in ("ENTER", "EXIT"):
            now_mono = time.monotonic()
            if now_mono - self._last_webhook_ts >= 30.0:
                self._last_webhook_ts = now_mono
                threading.Thread(
                    target=self._send_webhook, args=(webhook, evt), daemon=True
                ).start()

    @staticmethod
    def _send_webhook(url: str, evt: dict[str, Any]) -> None:
        try:
            if "qyapi.weixin.qq.com" in url:
                ts_str = time.strftime(
                    "%H:%M:%S", time.localtime(evt.get("timestamp", time.time()))
                )
                is_enter = evt.get("event") == "ENTER"
                title = "### 🟢 室内有人进入" if is_enter else "### ⚪ 室内已无人"
                content = (
                    f"{title}\n"
                    f"- **时间**：`{ts_str}`\n"
                    f"- **详情**：{evt.get('detail', '')}"
                )
                body: dict[str, Any] = {
                    "msgtype": "markdown",
                    "markdown": {"content": content},
                }
            else:
                body = evt
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            req = Request(
                url,
                data=data,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urlopen(req, timeout=4.0):
                pass
        except Exception:
            pass

    @property
    def is_stopping(self) -> bool:
        return self._stop_event.is_set()

    def notify_shutdown(self) -> None:
        self._stop_event.set()
        with self._lock:
            subs = list(self._subscribers)
        for q in subs:
            try:
                if q.full():
                    q.get_nowait()
                q.put_nowait("")
            except Exception:
                pass

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run_loop, name="ld2450-monitor", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self.notify_shutdown()
        if self._thread is not None:
            self._thread.join(timeout=2.5)
        self._close_serial()
        self.wifi_collector.close()

    def request_radar_reinit(self) -> None:
        self._reinit_hardware_requested.set()

    def start_clutter_calibration(self, duration_sec: float = 6.0) -> dict[str, Any]:
        with self._lock:
            now_mono = time.monotonic()
            self.precision.start_clutter_calibration(now_mono, duration_sec=duration_sec)
            return self.precision.calibration_status(now_mono)

    def clear_clutter_points(self) -> dict[str, Any]:
        with self._lock:
            self.precision.clear_clutter_points()
            self.precision_config = self.precision.config
            self._save_config()
            return self.precision.calibration_status(time.monotonic())

    def apply_learned_doorway(self) -> dict[str, Any]:
        with self._lock:
            rec = self.doorway_learner.get_recommendation()
            zone = rec.get("suggested_zone")
            if not rec.get("ready") or not isinstance(zone, dict):
                return {"ok": False, "message": "进出样本不足（需至少 3 次进出），请正常走动后再试", "doorway_learner": rec}
            new_cfg = OccupancyConfig.from_dict(
                {"exit_zone_enabled": True, "exit_zone": zone}, self.config
            )
            self.config = new_cfg
            self.engine.update_config(new_cfg)
            self._save_config()
            return {
                "ok": True,
                "message": f"已应用自动学习的门口区（置信度 {rec['confidence']}%）",
                "config": self.get_state_snapshot()["config"],
                "doorway_learner": rec,
            }

    def reset_learned_doorway(self) -> dict[str, Any]:
        with self._lock:
            self.doorway_learner.reset()
            return {"ok": True, "message": "已重置门口学习样本", "doorway_learner": self.doorway_learner.get_recommendation()}

    def reset_hold_anchors(self) -> dict[str, Any]:
        with self._lock:
            self.engine.hold_anchors.clear()
            return {"ok": True, "message": "已清空静止驻留锚点，重新统计人数"}

    def remove_hold_anchor(self, anchor_id: int) -> dict[str, Any]:
        with self._lock:
            before = len(self.engine.hold_anchors)
            self.engine.hold_anchors = [
                a for a in self.engine.hold_anchors if a.anchor_id != anchor_id
            ]
            removed = len(self.engine.hold_anchors) < before
            return {
                "ok": removed,
                "message": "已移除该静止锚点" if removed else "未找到对应锚点",
            }

    def _close_serial(self) -> None:
        if self._ser is not None:
            try:
                if self._ser.is_open:
                    self._ser.close()
            except Exception:
                pass
            self._ser = None

    def subscribe(self) -> queue.Queue[str]:
        q: queue.Queue[str] = queue.Queue(maxsize=4)
        with self._lock:
            self._subscribers.add(q)
        return q

    def unsubscribe(self, q: queue.Queue[str]) -> None:
        with self._lock:
            self._subscribers.discard(q)

    def _publish_snapshot(self, payload_json: str) -> None:
        with self._lock:
            subs = list(self._subscribers)
        for q in subs:
            try:
                if q.full():
                    q.get_nowait()
                q.put_nowait(payload_json)
            except Exception:
                pass

    def get_state_snapshot(self) -> dict[str, Any]:
        now = time.time()
        with self._lock:
            trails = {
                str(slot): list(pts) for slot, pts in self._trails.items() if pts
            }
            return {
                "timestamp": now,
                "occupancy": self.engine.snapshot(now),
                "targets": [t.to_dict() for t in self.latest_targets],
                "trails": trails,
                "serial": self.serial_status.to_dict(),
                "wifi": dict(self.latest_wifi),
                "precision": self.precision.calibration_status(time.monotonic()),
                "doorway_learner": self.doorway_learner.get_recommendation(),
                "config": {
                    **self.config.to_dict(),
                    **self.precision_config.to_dict(),
                    "mode": self.mode,
                    "preferred_port": self.preferred_port,
                    "baudrate": self.baudrate,
                },
            }

    def get_events(self, limit: int = 80) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._events)[:limit]

    def apply_config(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            new_cfg = OccupancyConfig.from_dict(payload, self.config)
            self.config = new_cfg
            self.engine.update_config(new_cfg)

            new_prec = PrecisionConfig.from_dict(payload, self.precision_config)
            self.precision_config = new_prec
            self.precision.update_config(new_prec)

            mode_changed = False
            port_changed = False

            new_mode = payload.get("mode")
            if new_mode in ("hardware", "simulator") and new_mode != self.mode:
                self.mode = new_mode
                mode_changed = True

            new_port = payload.get("preferred_port")
            if isinstance(new_port, str) and new_port and new_port != self.preferred_port:
                self.preferred_port = new_port
                port_changed = True

            new_baud = payload.get("baudrate")
            if isinstance(new_baud, int) and new_baud > 0 and new_baud != self.baudrate:
                self.baudrate = new_baud
                port_changed = True

            self._save_config()

            if mode_changed or port_changed:
                self.serial_status.mode = self.mode
                self.serial_status.preferred_port = self.preferred_port
                self.serial_status.baudrate = self.baudrate
                self.serial_status.hardware_info = _default_hardware_info()
                self.latest_targets = []
                for dq in self._trails.values():
                    dq.clear()
                self._frame_times.clear()
                self.engine.reset()
                self.precision.reset()
                self.wifi_analyzer.reset()
                self._sim_start = time.monotonic()
                self._reconnect_requested.set()

            return self.get_state_snapshot()

    def _resolve_target_port(self) -> str | None:
        ports = list_available_ports()
        if self.preferred_port and self.preferred_port.upper() != "AUTO":
            for p in ports:
                if p["device"].upper() == self.preferred_port.upper():
                    return p["device"]
            return None
        return auto_select_port(ports)

    def _update_fps(self, now_mono: float) -> None:
        cutoff = now_mono - 2.0
        while self._frame_times and self._frame_times[0] < cutoff:
            self._frame_times.popleft()
        self.serial_status.fps = len(self._frame_times) / 2.0

    def _smooth_targets(
        self, targets: list[RadarTarget], now_mono: float
    ) -> list[RadarTarget]:
        """Adaptive EMA smoothing: strong jitter suppression when still, fast follow when moving."""
        smoothed: list[RadarTarget] = []
        active_slots = {t.slot for t in targets}
        for slot in (1, 2, 3):
            if slot not in active_slots and slot in self._smooth_state:
                if now_mono - self._smooth_state[slot][2] > 1.5:
                    del self._smooth_state[slot]

        for t in targets:
            prev = self._smooth_state.get(t.slot)
            if prev is None or (now_mono - prev[2] > 1.5):
                sx, sy = float(t.x_mm), float(t.y_mm)
            else:
                alpha = 0.72 if abs(t.speed_cms) >= 20 else 0.28
                sx = alpha * t.x_mm + (1.0 - alpha) * prev[0]
                sy = alpha * t.y_mm + (1.0 - alpha) * prev[1]
            self._smooth_state[t.slot] = (sx, sy, now_mono)
            rx, ry = int(round(sx)), int(round(sy))
            smoothed.append(
                RadarTarget(
                    slot=t.slot,
                    x_mm=rx,
                    y_mm=ry,
                    speed_cms=t.speed_cms,
                    resolution_mm=t.resolution_mm,
                    distance_mm=int(round(math.hypot(rx, ry))),
                    angle_deg=round(math.degrees(math.atan2(rx, ry)), 1),
                )
            )
        return smoothed

    def _record_targets(
        self, targets: list[RadarTarget], now_wall: float, now_mono: float
    ) -> None:
        was_calibrating = self.precision._calibrating_until > 0.0
        targets = self.precision.process(targets, now_mono)
        self.doorway_learner.update(targets, now_mono)
        if was_calibrating and self.precision._calibrating_until == 0.0:
            self.precision_config = self.precision.config
            self._save_config()
        self.latest_targets = targets
        active_slots = {t.slot for t in targets}
        for t in targets:
            if t.slot in self._trails:
                self._trails[t.slot].append([t.x_mm, t.y_mm])
                self._trail_last_seen[t.slot] = now_mono
        for slot in (1, 2, 3):
            if (
                slot not in active_slots
                and len(self._trails[slot]) > 0
                and now_mono - self._trail_last_seen[slot] > 3.0
            ):
                self._trails[slot].clear()

        self._frame_times.append(now_mono)
        self._update_fps(now_mono)
        self.serial_status.last_frame_ts = now_wall

        wifi_motion = bool(self.latest_wifi.get("motion_active", False))
        evt = self.engine.update(
            targets,
            now_wall,
            wifi_motion=wifi_motion,
            track_velocities=self.precision.get_track_velocities(),
        )
        if evt is not None:
            self._append_event(evt)

    def _step_simulator(self, now_wall: float, now_mono: float) -> None:
        t = (now_mono - self._sim_start) % 34.0
        targets: list[RadarTarget] = []

        # Person 1 sits near desk (moves slightly then stays still)
        if 0.5 <= t < 18.0:
            x1 = int(300 + 80 * math.sin(t * 2.0))
            y1 = 1500
            if t < 6.0 or t >= 15.0:
                targets.append(
                    RadarTarget(
                        slot=1,
                        x_mm=x1,
                        y_mm=y1,
                        speed_cms=15,
                        resolution_mm=360,
                        distance_mm=int(math.hypot(x1, y1)),
                        angle_deg=round(math.degrees(math.atan2(x1, y1)), 1),
                    )
                )

        # Person 2 walks across the room concurrently
        if 3.0 <= t < 24.0:
            prog = (t - 3.0) / 21.0
            x2 = int(-1800 + prog * 3400)
            y2 = int(2600 + 400 * math.cos(t * 1.5))
            targets.append(
                RadarTarget(
                    slot=2,
                    x_mm=x2,
                    y_mm=y2,
                    speed_cms=55,
                    resolution_mm=360,
                    distance_mm=int(math.hypot(x2, y2)),
                    angle_deg=round(math.degrees(math.atan2(x2, y2)), 1),
                )
            )

        with self._lock:
            self.serial_status.mode = "simulator"
            self.serial_status.port = "SIMULATOR"
            self.serial_status.connected = True
            self.serial_status.valid_frames += 1
            self.serial_status.bytes_received += 30
            self.serial_status.last_error = ""
            self.serial_status.hardware_info = {
                "configured": True,
                "tracking_mode": "multi",
                "firmware": "SIM-MULTI",
                "zone_filter_disabled": True,
                "note": "模拟双人多目标场景",
            }
            self.serial_status.diagnostic = "模拟演示模式运行中（双人多目标 + 静止保持演示）"
            self._record_targets(targets, now_wall, now_mono)

    def _run_loop(self) -> None:
        last_publish_mono = 0.0
        last_tick_mono = 0.0
        last_wifi_mono = 0.0
        last_connect_attempt = 0.0

        while not self._stop_event.is_set():
            now_mono = time.monotonic()
            now_wall = time.time()

            if now_mono - last_wifi_mono >= 0.2:
                last_wifi_mono = now_mono
                if self.mode == "simulator":
                    wifi_snap = self.wifi_analyzer.step_simulator(
                        now_wall, self.config.wifi_trigger_db
                    )
                else:
                    sample = self.wifi_collector.collect_once(now_wall)
                    wifi_snap = self.wifi_analyzer.process_sample(
                        sample, self.config.wifi_trigger_db
                    )
                with self._lock:
                    self.latest_wifi = wifi_snap

            if self._reconnect_requested.is_set():
                self._reconnect_requested.clear()
                self._close_serial()
                with self._lock:
                    self.parser.reset()
                    self.serial_status.connected = False
                    self.serial_status.connected_at = None
                    self.serial_status.bytes_received = 0
                    self.serial_status.valid_frames = 0
                    self.serial_status.dropped_bytes = 0
                    self.serial_status.fps = 0.0
                    self.serial_status.last_error = ""

            if self.mode == "simulator":
                if now_mono - last_tick_mono >= 0.1:
                    last_tick_mono = now_mono
                    self._step_simulator(now_wall, now_mono)
                if now_mono - last_publish_mono >= 0.1:
                    last_publish_mono = now_mono
                    self._publish_snapshot(
                        json.dumps(self.get_state_snapshot(), ensure_ascii=False)
                    )
                time.sleep(0.02)
                continue

            # Hardware mode
            if self._ser is None or not self._ser.is_open:
                if now_mono - last_connect_attempt >= 1.5:
                    last_connect_attempt = now_mono
                    port_name = self._resolve_target_port()
                    if not port_name:
                        with self._lock:
                            self.serial_status.connected = False
                            self.serial_status.port = ""
                            self.serial_status.diagnostic = (
                                "未检测到 CH340 串口设备，请检查 USB 连接或切换模拟模式"
                            )
                    else:
                        try:
                            ser = serial.Serial(
                                port=port_name,
                                baudrate=self.baudrate,
                                bytesize=serial.EIGHTBITS,
                                parity=serial.PARITY_NONE,
                                stopbits=serial.STOPBITS_ONE,
                                timeout=0.05,
                            )
                            active_baud = detect_working_baudrate(ser, self.baudrate)
                            hw_info = configure_radar_hardware(ser)
                            active_baud = ser.baudrate
                            self._ser = ser
                            with self._lock:
                                self.parser.reset()
                                self.baudrate = active_baud
                                self.serial_status.mode = "hardware"
                                self.serial_status.port = port_name
                                self.serial_status.baudrate = active_baud
                                self.serial_status.connected = True
                                self.serial_status.connected_at = time.monotonic()
                                self.serial_status.bytes_received = 0
                                self.serial_status.valid_frames = 0
                                self.serial_status.dropped_bytes = 0
                                self.serial_status.last_error = ""
                                self.serial_status.hardware_info = hw_info
                                self.serial_status.diagnostic = (
                                    f"已连接 {port_name}@{active_baud} ({hw_info.get('note', '')})，等待数据帧..."
                                )
                        except Exception as exc:
                            self._close_serial()
                            with self._lock:
                                self.serial_status.connected = False
                                self.serial_status.port = port_name
                                self.serial_status.last_error = str(exc)
                                self.serial_status.diagnostic = (
                                    f"打开串口 {port_name} 失败: {exc}"
                                )
            else:
                if self._reinit_hardware_requested.is_set():
                    self._reinit_hardware_requested.clear()
                    try:
                        hw_info = configure_radar_hardware(self._ser, factory_reset=True)
                        with self._lock:
                            self.parser.reset()
                            self.serial_status.hardware_info = hw_info
                            self.serial_status.diagnostic = (
                                f"已完成雷达出厂重置与多目标重设：{hw_info.get('note', '')}"
                            )
                    except Exception as exc:
                        with self._lock:
                            self.serial_status.last_error = str(exc)

                try:
                    waiting = self._ser.in_waiting
                    chunk = self._ser.read(waiting if waiting > 0 else 64)
                    if chunk:
                        frames = self.parser.feed(chunk, timestamp=now_wall)
                        with self._lock:
                            self.serial_status.bytes_received += len(chunk)
                            self.serial_status.valid_frames = self.parser.valid_frames
                            self.serial_status.dropped_bytes = self.parser.dropped_bytes
                            for frame in frames:
                                self._record_targets(frame.targets, frame.timestamp, now_mono)
                            if self.parser.valid_frames > 0:
                                self.serial_status.diagnostic = "雷达数据流正常"
                            elif (
                                self.serial_status.connected_at is not None
                                and now_mono - self.serial_status.connected_at > 2.0
                                and self.serial_status.bytes_received > 120
                            ):
                                self.serial_status.diagnostic = (
                                    "波特率不匹配，正在自动重新探测串口速率..."
                                )
                                self._reconnect_requested.set()
                            elif (
                                self.serial_status.connected_at is not None
                                and now_mono - self.serial_status.connected_at > 3.0
                            ):
                                self.serial_status.diagnostic = (
                                    "收到串口字节但未匹配到 LD2450 帧头 (AA FF 03 00)：请确认波特率及 GND 共地"
                                )
                    else:
                        with self._lock:
                            self._update_fps(now_mono)
                            if (
                                self.serial_status.valid_frames > 0
                                and self.serial_status.last_frame_ts is not None
                                and now_wall - self.serial_status.last_frame_ts > 8.0
                            ):
                                self.serial_status.diagnostic = (
                                    "雷达数据流中断超过 8 秒（看门狗触发），正在自动重连串口..."
                                )
                                self._reconnect_requested.set()
                            elif (
                                self.serial_status.connected_at is not None
                                and now_mono - self.serial_status.connected_at > 3.0
                                and self.serial_status.bytes_received == 0
                            ):
                                self.serial_status.diagnostic = (
                                    "串口已连接但无数据输入 (0 B)：请检查 LD2450 与 CH340E 的 TX/RX 是否交叉连接 (TX→RXD, RX→TXD)，以及供电是否为 5V"
                                )
                except Exception as exc:
                    self._close_serial()
                    with self._lock:
                        self.serial_status.connected = False
                        self.serial_status.fps = 0.0
                        self.serial_status.last_error = str(exc)
                        self.serial_status.diagnostic = f"串口读取异常，准备重连: {exc}"

            if now_mono - last_tick_mono >= 0.1:
                last_tick_mono = now_mono
                with self._lock:
                    if (
                        self.serial_status.last_frame_ts is None
                        or now_wall - self.serial_status.last_frame_ts >= 0.25
                    ):
                        wifi_motion = bool(self.latest_wifi.get("motion_active", False))
                        evt = self.engine.update([], now_wall, wifi_motion=wifi_motion)
                        if evt is not None:
                            self._append_event(evt)

            if now_mono - last_publish_mono >= 0.1:
                last_publish_mono = now_mono
                self._publish_snapshot(
                    json.dumps(self.get_state_snapshot(), ensure_ascii=False)
                )

            if self._ser is None or not self._ser.is_open:
                time.sleep(0.05)

        self._close_serial()
