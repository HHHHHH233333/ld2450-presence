"""Binary UART protocol parser and command builders for Hi-Link HLK-LD2450."""

from __future__ import annotations

from dataclasses import asdict, dataclass
import math
import time

REPORT_HEADER = b"\xAA\xFF\x03\x00"
REPORT_FOOTER = b"\x55\xCC"
REPORT_FRAME_SIZE = 30
MAX_TARGETS = 3
TARGET_BLOCK_SIZE = 8

CMD_HEADER = b"\xFD\xFC\xFB\xFA"
CMD_FOOTER = b"\x04\x03\x02\x01"


def decode_signed16(lo: int, hi: int) -> int:
    """Decode LD2450 16-bit little-endian sign-magnitude integer.

    Bit 15 (0x8000) is the sign flag: 1 means positive, 0 means negative.
    The lower 15 bits (0x7FFF) carry the magnitude.
    """
    raw = (hi << 8) | lo
    magnitude = raw & 0x7FFF
    if raw & 0x8000:
        return magnitude
    return -magnitude if magnitude != 0 else 0


@dataclass(slots=True)
class RadarTarget:
    """Single tracked target reported by HLK-LD2450."""

    slot: int
    x_mm: int
    y_mm: int
    speed_cms: int
    resolution_mm: int
    distance_mm: int
    angle_deg: float

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(slots=True)
class RadarFrame:
    """Parsed 30-byte HLK-LD2450 target report frame."""

    timestamp: float
    targets: list[RadarTarget]
    raw_hex: str

    def to_dict(self) -> dict:
        return {
            "timestamp": self.timestamp,
            "targets": [t.to_dict() for t in self.targets],
            "raw_hex": self.raw_hex,
        }


def parse_report_frame(
    frame: bytes | bytearray, timestamp: float | None = None
) -> RadarFrame | None:
    """Parse one 30-byte LD2450 report frame, returning None if invalid."""
    if len(frame) != REPORT_FRAME_SIZE:
        return None
    if frame[:4] != REPORT_HEADER or frame[28:30] != REPORT_FOOTER:
        return None

    ts = time.time() if timestamp is None else timestamp
    targets: list[RadarTarget] = []

    for idx in range(MAX_TARGETS):
        offset = 4 + idx * TARGET_BLOCK_SIZE
        x_mm = decode_signed16(frame[offset], frame[offset + 1])
        y_mm = decode_signed16(frame[offset + 2], frame[offset + 3])
        speed_cms = decode_signed16(frame[offset + 4], frame[offset + 5])
        resolution_mm = frame[offset + 6] | (frame[offset + 7] << 8)

        if x_mm == 0 and y_mm == 0 and resolution_mm == 0:
            continue

        distance_mm = int(round(math.hypot(x_mm, y_mm)))
        angle_deg = round(math.degrees(math.atan2(x_mm, y_mm)), 1)
        targets.append(
            RadarTarget(
                slot=idx + 1,
                x_mm=x_mm,
                y_mm=y_mm,
                speed_cms=speed_cms,
                resolution_mm=resolution_mm,
                distance_mm=distance_mm,
                angle_deg=angle_deg,
            )
        )

    return RadarFrame(timestamp=ts, targets=targets, raw_hex=bytes(frame).hex())


class FrameStreamParser:
    """Streaming byte parser that synchronizes and extracts LD2450 frames."""

    def __init__(self) -> None:
        self._buf = bytearray()
        self.valid_frames = 0
        self.dropped_bytes = 0

    def reset(self) -> None:
        self._buf.clear()

    def feed(self, data: bytes, timestamp: float | None = None) -> list[RadarFrame]:
        """Append incoming bytes and return all complete valid frames parsed."""
        if not data:
            return []

        self._buf.extend(data)
        frames: list[RadarFrame] = []

        while True:
            idx = self._buf.find(REPORT_HEADER)
            if idx < 0:
                if len(self._buf) > 3:
                    drop = len(self._buf) - 3
                    self.dropped_bytes += drop
                    del self._buf[:drop]
                break

            if idx > 0:
                self.dropped_bytes += idx
                del self._buf[:idx]

            if len(self._buf) < REPORT_FRAME_SIZE:
                break

            if self._buf[28:30] == REPORT_FOOTER:
                parsed = parse_report_frame(
                    self._buf[:REPORT_FRAME_SIZE], timestamp=timestamp
                )
                if parsed is not None:
                    frames.append(parsed)
                    self.valid_frames += 1
                del self._buf[:REPORT_FRAME_SIZE]
            else:
                # Advance only 1 byte so an embedded true header inside noise is preserved.
                self.dropped_bytes += 1
                del self._buf[:1]

        return frames


def _build_command(cmd_word: int, payload: bytes = b"") -> bytes:
    """Build a framed LD2450 configuration command."""
    body = cmd_word.to_bytes(2, "little") + payload
    length = len(body).to_bytes(2, "little")
    return CMD_HEADER + length + body + CMD_FOOTER


def build_enable_config_cmd() -> bytes:
    """Enable LD2450 configuration mode (must precede setting commands)."""
    return _build_command(0x00FF, b"\x01\x00")


def build_end_config_cmd() -> bytes:
    """Exit LD2450 configuration mode and resume normal reporting."""
    return _build_command(0x00FE)


def build_tracking_mode_cmd(multi: bool = True) -> bytes:
    """Switch between multi-target (0x0090) and single-target (0x0080) tracking."""
    return _build_command(0x0090 if multi else 0x0080)


def build_query_tracking_mode_cmd() -> bytes:
    """Query current tracking mode (0x0091: 1=single, 2=multi)."""
    return _build_command(0x0091)


def build_read_firmware_cmd() -> bytes:
    """Read LD2450 firmware version (0x00A0)."""
    return _build_command(0x00A0)


def build_clear_zone_filter_cmd() -> bytes:
    """Disable hardware zone filtering (0x00C2, filter_type=0x0000 + 24 zero bytes)."""
    return _build_command(0x00C2, b"\x00" * 26)


def build_query_zone_filter_cmd() -> bytes:
    """Query hardware zone filtering configuration (0x00C1)."""
    return _build_command(0x00C1)


def build_factory_reset_cmd() -> bytes:
    """Restore LD2450 factory default settings (0x00A2)."""
    return _build_command(0x00A2)


def build_restart_module_cmd() -> bytes:
    """Soft-reboot LD2450 module so configuration/reset takes effect (0x00A3)."""
    return _build_command(0x00A3)


def build_set_baudrate_cmd(baud_index: int = 7) -> bytes:
    """Set LD2450 UART baudrate (0x00A1: 1=9600, ..., 7=256000)."""
    return _build_command(0x00A1, int(baud_index).to_bytes(2, "little"))


def extract_command_ack(
    buf: bytes | bytearray, expected_cmd: int
) -> tuple[bool, bytes] | None:
    """Find and parse an LD2450 ACK packet for expected_cmd in buf."""
    target_ack = expected_cmd | 0x0100
    pos = 0
    n = len(buf)
    while pos < n:
        idx = buf.find(CMD_HEADER, pos)
        if idx < 0 or idx + 10 > n:
            return None
        body_len = int.from_bytes(buf[idx + 4 : idx + 6], "little")
        if body_len < 2 or body_len > 64:
            pos = idx + 1
            continue
        end_idx = idx + 6 + body_len + 4
        if end_idx > n:
            return None
        if buf[end_idx - 4 : end_idx] != CMD_FOOTER:
            pos = idx + 1
            continue
        ack_cmd = int.from_bytes(buf[idx + 6 : idx + 8], "little")
        if ack_cmd == target_ack and body_len >= 4:
            status = int.from_bytes(buf[idx + 8 : idx + 10], "little")
            extra = bytes(buf[idx + 10 : idx + 6 + body_len])
            return (status == 0, extra)
        pos = end_idx
    return None


def parse_firmware_version(extra: bytes) -> str:
    """Format LD2450 0x00A0 firmware version payload into readable string."""
    if len(extra) >= 8:
        return (
            f"V{extra[3]}.{extra[2]:02x}."
            f"{extra[7]:02x}{extra[6]:02x}{extra[5]:02x}{extra[4]:02x}"
        )
    return extra.hex() or "unknown"
