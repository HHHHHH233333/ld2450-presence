"""Unit tests for HLK-LD2450 binary protocol and multi-target occupancy engine."""

from ld2450_presence.occupancy import OccupancyConfig, OccupancyEngine, ZoneRect
from ld2450_presence.wifi_sensing import RuViewWifiAnalyzer, WifiSample
from ld2450_presence.protocol import (
    CMD_FOOTER,
    CMD_HEADER,
    FrameStreamParser,
    REPORT_FOOTER,
    REPORT_HEADER,
    RadarTarget,
    build_clear_zone_filter_cmd,
    build_factory_reset_cmd,
    build_restart_module_cmd,
    decode_signed16,
    extract_command_ack,
    parse_firmware_version,
    parse_report_frame,
)


def _encode_signed16(val: int) -> bytes:
    """Encode signed value in LD2450 sign-magnitude format (0x8000 = positive)."""
    if val >= 0:
        raw = 0x8000 | (val & 0x7FFF)
    else:
        raw = (-val) & 0x7FFF
    return raw.to_bytes(2, "little")


def _build_frame(targets: list[tuple[int, int, int, int]]) -> bytes:
    """Build a valid 30-byte LD2450 report frame for up to 3 targets."""
    payload = bytearray()
    for i in range(3):
        if i < len(targets):
            x, y, spd, res = targets[i]
            payload.extend(_encode_signed16(x))
            payload.extend(_encode_signed16(y))
            payload.extend(_encode_signed16(spd))
            payload.extend(res.to_bytes(2, "little"))
        else:
            payload.extend(b"\x00" * 8)
    return REPORT_HEADER + bytes(payload) + REPORT_FOOTER


def test_decode_signed16_sign_bit() -> None:
    pos = (0x8000 | 1250).to_bytes(2, "little")
    neg = (1250).to_bytes(2, "little")
    zero_neg = (0x0000).to_bytes(2, "little")
    zero_pos = (0x8000).to_bytes(2, "little")

    assert decode_signed16(pos[0], pos[1]) == 1250
    assert decode_signed16(neg[0], neg[1]) == -1250
    assert decode_signed16(zero_neg[0], zero_neg[1]) == 0
    assert decode_signed16(zero_pos[0], zero_pos[1]) == 0


def test_parse_report_frame_single_multi_and_empty() -> None:
    empty_frame = _build_frame([])
    parsed_empty = parse_report_frame(empty_frame, timestamp=100.0)
    assert parsed_empty is not None
    assert parsed_empty.targets == []

    multi_frame = _build_frame(
        [
            (-600, 1800, 35, 360),
            (1200, 2500, -50, 360),
            (0, 4000, 0, 360),
        ]
    )
    parsed_multi = parse_report_frame(multi_frame, timestamp=101.0)
    assert parsed_multi is not None
    assert len(parsed_multi.targets) == 3
    t1, t2, t3 = parsed_multi.targets
    assert (t1.slot, t1.x_mm, t1.y_mm, t1.speed_cms, t1.resolution_mm) == (
        1,
        -600,
        1800,
        35,
        360,
    )
    assert (t2.slot, t2.x_mm, t2.y_mm, t2.speed_cms) == (2, 1200, 2500, -50)
    assert (t3.slot, t3.x_mm, t3.y_mm) == (3, 0, 4000)


def test_stream_parser_resync_with_false_header() -> None:
    real_frame = _build_frame([(223, 773, 79, 360)])
    false_header_noise = b"\x11\x22" + REPORT_HEADER + b"\x00" * 5
    stream = false_header_noise + real_frame

    parser = FrameStreamParser()
    frames = parser.feed(stream[:12], timestamp=1.0)
    assert frames == []
    frames.extend(parser.feed(stream[12:], timestamp=1.1))
    assert len(frames) == 1
    assert parser.valid_frames == 1
    assert frames[0].targets[0].x_mm == 223
    assert frames[0].targets[0].y_mm == 773
    assert frames[0].targets[0].speed_cms == 79


def test_command_builders_and_ack_parser() -> None:
    clear_cmd = build_clear_zone_filter_cmd()
    assert len(clear_cmd) == 38
    assert clear_cmd[:4] == CMD_HEADER
    assert clear_cmd[-4:] == CMD_FOOTER

    reset_cmd = build_factory_reset_cmd()
    assert len(reset_cmd) == 12
    assert reset_cmd[6:8] == b"\xa2\x00"

    reboot_cmd = build_restart_module_cmd()
    assert len(reboot_cmd) == 12
    assert reboot_cmd[6:8] == b"\xa3\x00"

    # Simulate ACK for 0x00A0 firmware read with leading report noise
    fw_extra = b"\x00\x00\x04\x02\x15\x19\x10\x23"
    body = (0x01A0).to_bytes(2, "little") + (0).to_bytes(2, "little") + fw_extra
    ack_pkt = CMD_HEADER + len(body).to_bytes(2, "little") + body + CMD_FOOTER
    ack = extract_command_ack(b"\xaa\xff\x03\x00" + ack_pkt, 0x00A0)
    assert ack is not None
    ok, extra = ack
    assert ok is True
    assert parse_firmware_version(extra) == "V2.04.23101915"
    assert parse_firmware_version(b"\x00\x01\x14\x02\x12\x24\x11\x25") == "V2.14.25112412"


def _target(x: int, y: int, slot: int = 1) -> RadarTarget:
    return RadarTarget(
        slot=slot,
        x_mm=x,
        y_mm=y,
        speed_cms=10,
        resolution_mm=360,
        distance_mm=abs(y),
        angle_deg=0.0,
    )


def test_occupancy_debounce_hold_and_vacant() -> None:
    cfg = OccupancyConfig(
        detect_all_targets=False,
        room_zone=ZoneRect(-3000, 3000, 150, 6000),
        hold_seconds=10.0,
        enter_confirm_frames=3,
    )
    eng = OccupancyEngine(cfg)

    assert eng.update([_target(200, 1500)], now=10.0) is None
    assert eng.update([_target(200, 1500)], now=10.1) is None
    assert eng.state == "VACANT"

    assert eng.update([], now=10.2) is None
    assert eng.state == "VACANT"

    eng.update([_target(200, 1500)], now=11.0)
    eng.update([_target(210, 1500)], now=11.1)
    ev_enter = eng.update([_target(220, 1500)], now=11.2)
    assert ev_enter is not None and ev_enter["event"] == "ENTER"
    assert eng.state == "OCCUPIED_ACTIVE"
    assert eng.occupied is True

    ev_hold = eng.update([], now=11.3)
    assert ev_hold is not None and ev_hold["event"] == "HOLD_START"
    assert eng.state == "OCCUPIED_HOLD"
    assert eng.occupied is True

    assert eng.update([], now=20.0) is None
    assert eng.state == "OCCUPIED_HOLD"
    assert round(eng.hold_remaining_seconds, 1) == 1.2

    ev_exit = eng.update([], now=21.3)
    assert ev_exit is not None and ev_exit["event"] == "EXIT"
    assert eng.state == "VACANT"
    assert eng.occupied is False


def test_occupancy_smart_doorway_exit_zone() -> None:
    cfg = OccupancyConfig(
        detect_all_targets=False,
        room_zone=ZoneRect(-3000, 3000, 150, 6000),
        enter_confirm_frames=1,
        exit_zone_enabled=True,
        exit_zone=ZoneRect(-1500, -500, 1500, 3500),
        exit_hold_seconds=5.0,
        stationary_hold_seconds=180.0,
    )
    eng = OccupancyEngine(cfg)

    eng.update([_target(400, 1800)], now=0.0)
    assert eng.state == "OCCUPIED_ACTIVE"
    eng.update([], now=0.2)
    assert eng.state == "OCCUPIED_HOLD"
    assert eng.update([], now=20.0) is None
    assert eng.state == "OCCUPIED_HOLD"

    ev_res = eng.update([_target(-1000, 2200)], now=25.0)
    assert ev_res is not None and ev_res["event"] == "RESUME_ACTIVE"
    eng.update([], now=25.2)
    assert eng.state == "OCCUPIED_HOLD"
    assert eng.update([], now=29.0) is None
    ev_exit = eng.update([], now=30.1)
    assert ev_exit is not None and ev_exit["event"] == "EXIT"
    assert eng.state == "VACANT"


def test_multi_target_two_people_and_spatial_dedup() -> None:
    cfg = OccupancyConfig(
        detect_all_targets=True,
        hold_seconds=30.0,
        enter_confirm_frames=1,
        merge_radius_mm=600,
    )
    eng = OccupancyEngine(cfg)

    # Two people active on slots 1 and 2
    eng.update([_target(200, 1000, slot=1), _target(-1500, 2500, slot=2)], now=1.0)
    snap = eng.snapshot(1.0)
    assert snap["target_count"] == 2
    assert snap["active_target_count"] == 2
    assert snap["holding_target_count"] == 0

    # Person 2 sits still (slot 2 drops out) while Person 1 continues moving
    eng.update([_target(220, 1020, slot=1)], now=2.0)
    snap2 = eng.snapshot(2.0)
    assert snap2["target_count"] == 2
    assert snap2["active_target_count"] == 1
    assert snap2["holding_target_count"] == 1

    # Person 2 moves again, reassigned by radar to slot 3 near (-1450, 2450) -> de-duplicates stale slot 2 HOLD
    eng.update([_target(240, 1030, slot=1), _target(-1450, 2450, slot=3)], now=5.0)
    snap3 = eng.snapshot(5.0)
    assert snap3["target_count"] == 2
    assert snap3["active_target_count"] == 2
    assert snap3["holding_target_count"] == 0


def test_ruview_wifi_analyzer_calm_vs_motion_spike() -> None:
    analyzer = RuViewWifiAnalyzer(window_size=10, latch_seconds=3.5)
    t = 100.0
    for _ in range(6):
        res = analyzer.process_sample(
            WifiSample(timestamp=t, connected=True, ssid="5678", band="5 GHz", channel=149, rssi_dbm=-31),
            trigger_db=1.5,
        )
        t += 0.2
    assert res["motion_active"] is False
    assert res["p2p_db"] == 0.0

    # Human shadowing multipath swings
    for rssi in (-34, -30, -33):
        res = analyzer.process_sample(
            WifiSample(timestamp=t, connected=True, ssid="5678", band="5 GHz", channel=149, rssi_dbm=rssi),
            trigger_db=1.5,
        )
        t += 0.2
    assert res["motion_active"] is True
    assert res["motion_score"] >= 1.0

    # Calm again after window drains and latch expires (>3.5s)
    for step in range(30):
        res = analyzer.process_sample(
            WifiSample(timestamp=105.0 + step * 0.2, connected=True, ssid="5678", band="5 GHz", channel=149, rssi_dbm=-31),
            trigger_db=1.5,
        )
    assert res["motion_active"] is False


def test_dual_modality_wifi_blind_zone_presence() -> None:
    cfg = OccupancyConfig(
        detect_all_targets=True,
        hold_seconds=15.0,
        wifi_fusion_enabled=True,
    )
    eng = OccupancyEngine(cfg)

    # Radar sector empty, Wi-Fi detects blind-zone motion -> OCCUPIED_ACTIVE
    ev = eng.update([], now=10.0, wifi_motion=True)
    assert ev is not None and ev["event"] == "ENTER"
    assert eng.state == "OCCUPIED_ACTIVE"
    assert eng.detection_modality == "wifi_blind_zone"

    # Wi-Fi calms down -> holds presence in OCCUPIED_HOLD for 15s
    ev_hold = eng.update([], now=11.0, wifi_motion=False)
    assert ev_hold is not None and ev_hold["event"] == "HOLD_START"
    assert eng.state == "OCCUPIED_HOLD"
    assert eng.detection_modality == "wifi_blind_zone"

    # Still holding at +10s
    assert eng.update([], now=20.0, wifi_motion=False) is None
    assert eng.state == "OCCUPIED_HOLD"

    # Expires after 15s -> VACANT
    ev_exit = eng.update([], now=25.5, wifi_motion=False)
    assert ev_exit is not None and ev_exit["event"] == "EXIT"
    assert eng.state == "VACANT"
