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
    build_set_baudrate_cmd,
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

    baud_cmd = build_set_baudrate_cmd(7)
    assert len(baud_cmd) == 14
    assert baud_cmd[6:10] == b"\xa1\x00\x07\x00"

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

    # Person walks continuously from (400, 1800) to doorway (-1000, 2200)
    ev_res = eng.update([_target(-100, 2000)], now=24.8)
    assert ev_res is not None and ev_res["event"] == "RESUME_ACTIVE"
    eng.update([_target(-1000, 2200)], now=25.0)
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


def test_strict_doorway_exit_never_expires_indoors() -> None:
    cfg = OccupancyConfig(
        detect_all_targets=True,
        enter_confirm_frames=1,
        exit_zone_enabled=True,
        exit_zone=ZoneRect(-1500, -500, 1500, 3500),
        exit_hold_seconds=5.0,
        strict_doorway_exit=True,
    )
    eng = OccupancyEngine(cfg)

    # Person enters and sits still indoors (outside exit_zone)
    eng.update([_target(300, 1800)], now=0.0)
    assert eng.state == "OCCUPIED_ACTIVE"
    eng.update([], now=1.0)
    assert eng.state == "OCCUPIED_HOLD"
    assert eng.snapshot(1.0)["infinite_hold"] is True

    # Even 10 hours later (36000s), still OCCUPIED_HOLD because they never exited through doorway
    assert eng.update([], now=36000.0) is None
    assert eng.state == "OCCUPIED_HOLD"
    assert eng.occupied is True

    # Person walks continuously into doorway exit_zone and leaves -> VACANT after 5s
    eng.update([_target(-200, 2000)], now=36000.8)
    eng.update([_target(-1000, 2200)], now=36001.0)
    assert eng.state == "OCCUPIED_ACTIVE"
    eng.update([], now=36001.2)
    assert eng.state == "OCCUPIED_HOLD"
    ev_exit = eng.update([], now=36006.5)
    assert ev_exit is not None and ev_exit["event"] == "EXIT"
    assert eng.state == "VACANT"


def test_eight_people_independent_hold_anchors() -> None:
    cfg = OccupancyConfig(
        detect_all_targets=True,
        enter_confirm_frames=1,
        exit_zone_enabled=True,
        exit_zone=ZoneRect(-1500, -500, 1500, 3500),
        exit_hold_seconds=5.0,
        strict_doorway_exit=True,
        doorway_entry_conservation=False,
        merge_radius_mm=600,
    )
    eng = OccupancyEngine(cfg)

    # 8 people walk in sequentially (all using radar slot 1) and sit at 8 distinct spots outside exit_zone
    t = 0.0
    for i in range(8):
        x = -2100 + i * 700
        y = 800 if i % 2 == 0 else 4200
        eng.update([_target(x, y, slot=1)], now=t)
        eng.update([], now=t + 0.5)
        t += 1.0

    snap = eng.snapshot(t)
    assert snap["target_count"] == 8
    assert snap["holding_target_count"] == 8
    assert eng.state == "OCCUPIED_HOLD"
    assert len(snap["tracked_targets"]) == 8


def test_precision_calibration_transform() -> None:
    from ld2450_presence.precision import PrecisionConfig, RadarPrecisionPipeline

    pipe = RadarPrecisionPipeline(
        PrecisionConfig(
            kalman_enabled=False,
            mirror_x=False,
            mount_yaw_deg=0.0,
            mount_offset_x_mm=150,
            mount_offset_y_mm=-100,
        )
    )
    out = pipe.process([_target(500, 2000, slot=1)], now_mono=1.0)
    assert len(out) == 1
    assert (out[0].x_mm, out[0].y_mm) == (650, 1900)

    pipe_mirror = RadarPrecisionPipeline(
        PrecisionConfig(kalman_enabled=False, mirror_x=True)
    )
    out_m = pipe_mirror.process([_target(500, 2000, slot=1)], now_mono=1.0)
    assert (out_m[0].x_mm, out_m[0].y_mm) == (-500, 2000)


def test_precision_clutter_learning_and_suppression() -> None:
    from ld2450_presence.precision import PrecisionConfig, RadarPrecisionPipeline

    pipe = RadarPrecisionPipeline(PrecisionConfig(kalman_enabled=False))
    pipe.start_clutter_calibration(now_mono=10.0, duration_sec=2.0)

    # Static fan ghost appears repeatedly during empty-room learning
    for i in range(5):
        pipe.process([RadarTarget(slot=1, x_mm=1200, y_mm=3000, speed_cms=5, resolution_mm=360, distance_mm=3231, angle_deg=21.8)], now_mono=10.2 + i * 0.2)

    # Finalize calibration after window expires
    pipe.process([], now_mono=12.5)
    assert len(pipe.config.clutter_points) == 1

    # Static ghost at learned spot is suppressed
    suppressed = pipe.process([RadarTarget(slot=1, x_mm=1220, y_mm=2980, speed_cms=5, resolution_mm=360, distance_mm=3220, angle_deg=22.3)], now_mono=13.0)
    assert suppressed == []
    assert pipe.stats_filtered_clutter >= 1

    # Real person walking fast through that spot is NOT suppressed
    walking = pipe.process([RadarTarget(slot=1, x_mm=1210, y_mm=3000, speed_cms=60, resolution_mm=360, distance_mm=3235, angle_deg=22.0)], now_mono=13.2)
    assert len(walking) == 1


def test_precision_split_clustering_and_gnn_slot_swap() -> None:
    from ld2450_presence.precision import PrecisionConfig, RadarPrecisionPipeline

    pipe = RadarPrecisionPipeline(
        PrecisionConfig(kalman_enabled=True, cluster_radius_mm=420)
    )

    # Frame 1: two split reflections 200mm apart -> merged into 1 target on slot 1
    out1 = pipe.process(
        [
            RadarTarget(slot=1, x_mm=500, y_mm=2000, speed_cms=10, resolution_mm=360, distance_mm=2062, angle_deg=14.0),
            RadarTarget(slot=2, x_mm=650, y_mm=2100, speed_cms=5, resolution_mm=360, distance_mm=2198, angle_deg=17.2),
        ],
        now_mono=1.0,
    )
    assert len(out1) == 1
    assert pipe.stats_merged_splits == 1
    assigned_slot = out1[0].slot

    # Frame 2: hardware swaps the same person onto slot 3 -> GNN keeps original logical slot
    out2 = pipe.process(
        [RadarTarget(slot=3, x_mm=590, y_mm=2060, speed_cms=10, resolution_mm=360, distance_mm=2143, angle_deg=16.0)],
        now_mono=1.1,
    )
    assert len(out2) == 1
    assert out2[0].slot == assigned_slot


def test_occupancy_doorway_inward_direction_guard() -> None:
    cfg = OccupancyConfig(
        detect_all_targets=True,
        room_zone=ZoneRect(-3000, 3000, 50, 5000),
        enter_confirm_frames=1,
        exit_zone_enabled=True,
        exit_zone=ZoneRect(2400, 3000, 1000, 2600),
        exit_hold_seconds=4.0,
        stationary_hold_seconds=60.0,
        strict_doorway_exit=False,
    )
    eng = OccupancyEngine(cfg)

    # Person appears in doorway walking strongly INWARD (negative vx toward room center x=0)
    eng.update(
        [_target(2600, 1800, slot=1)],
        now=10.0,
        track_velocities={1: (-600.0, 0.0)},
    )
    # Brief radar dropout right after stepping inside
    eng.update([], now=10.2, track_velocities={1: (-600.0, 0.0)})
    # Should NOT expire after exit_hold_seconds (4s); should use stationary_hold_seconds (60s)
    eng.update([], now=16.0)
    assert eng.state == "OCCUPIED_HOLD"
    assert eng.hold_remaining_seconds > 40.0


def test_occupancy_doorway_passby_vs_real_exit() -> None:
    cfg = OccupancyConfig(
        detect_all_targets=True,
        room_zone=ZoneRect(-3000, 3000, 50, 5000),
        enter_confirm_frames=1,
        exit_zone_enabled=True,
        exit_zone=ZoneRect(2400, 3000, 1000, 2600),
        exit_hold_seconds=4.0,
        stationary_hold_seconds=60.0,
        strict_doorway_exit=False,
    )
    # 1) Passing laterally across doorway (vy=500, vx=0, perpendicular to outward +x) -> NOT exit
    eng1 = OccupancyEngine(cfg)
    eng1.update([_target(2600, 1800, slot=1)], now=10.0, track_velocities={1: (0.0, 500.0)})
    eng1.update([], now=10.2, track_velocities={1: (0.0, 500.0)})
    eng1.update([], now=16.0)
    assert eng1.state == "OCCUPIED_HOLD"

    # 2) Walking clearly OUTWARD (+x toward doorway) -> fast exit after 4s
    eng2 = OccupancyEngine(cfg)
    eng2.update([_target(2600, 1800, slot=1)], now=10.0, track_velocities={1: (600.0, 0.0)})
    eng2.update([], now=10.2, track_velocities={1: (600.0, 0.0)})
    eng2.update([], now=15.0)
    assert eng2.state == "VACANT"


def test_doorway_auto_learner_clusters_entries_and_exits() -> None:
    from ld2450_presence.precision import DoorwayAutoLearner

    learner = DoorwayAutoLearner()
    t = 0.0
    # Simulate 3 walk-ins near (2600, 1800)
    for i in range(3):
        learner.update([_target(2600 + i * 40, 1800 - i * 30, slot=1)], now_mono=t)
        for k in range(1, 6):
            learner.update([_target(2000 - k * 100, 1800, slot=1)], now_mono=t + k * 0.1)
        # Clear track
        learner.update([], now_mono=t + 2.0)
        t += 8.0

    rec = learner.get_recommendation()
    assert rec["ready"] is True
    assert rec["confidence"] >= 70
    z = rec["suggested_zone"]
    assert z["x_min_mm"] <= 2600 <= z["x_max_mm"]
    assert z["y_min_mm"] <= 1800 <= z["y_max_mm"]


def test_occupancy_exit_side_right_only() -> None:
    cfg = OccupancyConfig(
        detect_all_targets=True,
        enter_confirm_frames=1,
        exit_zone_enabled=True,
        exit_side="right",
        exit_side_threshold_mm=1800,
        exit_hold_seconds=4.0,
        strict_doorway_exit=True,
    )
    eng = OccupancyEngine(cfg)

    # Person disappears on LEFT side (-2200) -> NOT an exit, stays held indefinitely
    eng.update([_target(-2200, 2000, slot=1)], now=1.0)
    eng.update([], now=1.2)
    eng.update([], now=100.0)
    assert eng.state == "OCCUPIED_HOLD"

    # Person disappears on RIGHT side (+2000 >= 1800) -> triggers 4s fast exit
    eng2 = OccupancyEngine(cfg)
    eng2.update([_target(2000, 2000, slot=1)], now=1.0)
    eng2.update([], now=1.2)
    eng2.update([], now=6.0)
    assert eng2.state == "VACANT"


def test_doorway_entry_conservation_walk_to_corner_and_back() -> None:
    cfg = OccupancyConfig(
        detect_all_targets=True,
        enter_confirm_frames=1,
        exit_zone_enabled=True,
        exit_side="left",
        exit_side_angle_deg=40.0,
        exit_hold_seconds=4.0,
        stationary_hold_seconds=36000.0,
        strict_doorway_exit=False,
        doorway_entry_conservation=True,
    )
    eng = OccupancyEngine(cfg)

    # 1) Single person walks to top-right blind corner (2300, 5000) and disappears
    eng.update([_target(2300, 5000, slot=1)], now=1.0)
    eng.update([], now=2.0)
    assert eng.snapshot(2.0)["target_count"] == 1
    assert eng.snapshot(2.0)["holding_target_count"] == 1

    # 2) Same person walks back near radar origin (100, 450) — NOT from left doorway!
    #    Must claim the top-right anchor so total count stays 1 (not 2).
    eng.update([_target(100, 450, slot=1)], now=10.0)
    snap = eng.snapshot(10.0)
    assert snap["target_count"] == 1
    assert snap["active_target_count"] == 1
    assert snap["holding_target_count"] == 0

    # 3) Person sits still near origin (1 anchor), then a 2nd person enters from LEFT scan line (-2500, 1500, -59 deg)
    eng.update([], now=11.0)
    eng.update([_target(-2500, 1500, slot=2)], now=15.0)
    snap2 = eng.snapshot(15.0)
    assert snap2["target_count"] == 2
    assert snap2["active_target_count"] == 1
    assert snap2["holding_target_count"] == 1

    # 4) Multipath ghost slot 3 spawns mid-room (2000, 4000) while person 2 is active, then disappears:
    #    Must NOT leave a permanent 3rd HoldAnchor!
    eng.update([_target(-1000, 1800, slot=2), _target(2000, 4000, slot=3)], now=16.0)
    eng.update([_target(-1000, 1800, slot=2)], now=17.0)
    snap3 = eng.snapshot(17.0)
    assert snap3["target_count"] == 2
    assert snap3["holding_target_count"] == 1


def test_door_swing_reflection_on_entry_does_not_add_second_person() -> None:
    cfg = OccupancyConfig(
        detect_all_targets=True,
        enter_confirm_frames=1,
        exit_zone_enabled=True,
        exit_side="left",
        exit_side_angle_deg=28.0,
        exit_hold_seconds=2.0,
        stationary_hold_seconds=36000.0,
        strict_doorway_exit=False,
        doorway_entry_conservation=True,
    )
    eng = OccupancyEngine(cfg)

    # Person enters from left doorway (-1500, 1500) along with swinging door reflection on slot 2 (-1200, 1400)
    eng.update(
        [_target(-1500, 1500, slot=1), _target(-1200, 1400, slot=2)],
        now=10.0,
    )
    # Person walks inside room (0, 1500); door reflection stays in doorway and then disappears when door closes
    eng.update(
        [_target(0, 1500, slot=1), _target(-1200, 1400, slot=2)],
        now=10.5,
    )
    eng.update([_target(0, 1500, slot=1)], now=11.0, track_velocities={2: (500.0, 0.0)})
    snap = eng.snapshot(11.0)
    assert snap["target_count"] == 1
    assert snap["holding_target_count"] == 0


def test_two_people_entering_back_to_back_both_counted() -> None:
    cfg = OccupancyConfig(
        detect_all_targets=True,
        enter_confirm_frames=1,
        exit_zone_enabled=True,
        exit_side="left",
        exit_side_angle_deg=28.0,
        exit_hold_seconds=6.0,
        stationary_hold_seconds=36000.0,
        strict_doorway_exit=False,
        doorway_entry_conservation=True,
    )
    eng = OccupancyEngine(cfg)

    # Person 1 enters at t=0.0 from left doorway
    eng.update([_target(-1500, 1500, slot=1)], now=0.0)
    # Person 2 enters right behind at t=1.0 (within 3s cooldown)
    eng.update([_target(-200, 1800, slot=1), _target(-1500, 1500, slot=2)], now=1.0)
    # Both walk into room interior and separate (>900mm apart) for >2s
    for k in range(1, 15):
        eng.update(
            [_target(1000, 2200, slot=1), _target(-100, 1600, slot=2)],
            now=1.0 + k * 0.2,
        )
    # Both sit down still -> both must remain held (total 2 people)
    eng.update([], now=5.0)
    snap = eng.snapshot(5.0)
    assert snap["target_count"] == 2
    assert snap["holding_target_count"] == 2
