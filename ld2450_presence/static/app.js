(() => {
  const TARGET_COLORS = {
    1: "#34d399",
    2: "#60a5fa",
    3: "#f472b6",
  };

  const EVENT_LABELS = {
    ENTER: "进入有人",
    RESUME_ACTIVE: "恢复活动",
    HOLD_START: "静止保持",
    EXIT: "离开无人",
  };

  let latestSnapshot = null;
  let configHydrated = false;
  let audioEnabled = false;
  let lastOccupied = null;
  let lastState = null;
  let cachedEvents = [];
  let majorEventsOnly = false;
  let eventSource = null;
  let serverStopped = false;
  let toastTimer = null;
  let isDrawingExitZone = false;
  let dragStartPx = null;
  let dragCurrentPx = null;
  let lastRadarGeom = null;
  let autoDoorState = null;

  // 60fps smooth interpolation state & spatial activity heatmap
  const animTargets = new Map();
  let lastAnimTs = 0;
  let heatmapEnabled = false;
  const HM_COLS = 48;
  const HM_ROWS = 30;
  const HM_CELL_MM = 250;
  const heatmapGrid = new Float32Array(HM_COLS * HM_ROWS);
  let heatmapMaxVal = 1.0;

  function accumulateHeatmap(targets) {
    if (!targets || !targets.length) return;
    for (const t of targets) {
      const cx = Math.floor((t.x_mm + 6000) / HM_CELL_MM);
      const cy = Math.floor(t.y_mm / HM_CELL_MM);
      for (let dy = -1; dy <= 1; dy++) {
        const ry = cy + dy;
        if (ry < 0 || ry >= HM_ROWS) continue;
        for (let dx = -1; dx <= 1; dx++) {
          const rx = cx + dx;
          if (rx < 0 || rx >= HM_COLS) continue;
          const weight = dx === 0 && dy === 0 ? 1.0 : 0.35;
          const idx = ry * HM_COLS + rx;
          const next = Math.min(300.0, heatmapGrid[idx] + weight);
          heatmapGrid[idx] = next;
          if (next > heatmapMaxVal) heatmapMaxVal = next;
        }
      }
    }
  }

  function clearHeatmap() {
    heatmapGrid.fill(0);
    heatmapMaxVal = 1.0;
  }

  function syncAnimTargets(snap) {
    const rows = buildDisplayTargets(snap);
    const aliveKeys = new Set();
    for (const t of rows) {
      const key =
        t.track_status === "HOLD" && t.anchor_id
          ? `hold_${t.anchor_id}`
          : `slot_${t.slot}_${t.track_status}`;
      aliveKeys.add(key);
      const existing = animTargets.get(key);
      if (existing) {
        existing.tx = t.x_mm;
        existing.ty = t.y_mm;
      } else {
        animTargets.set(key, { rx: t.x_mm, ry: t.y_mm, tx: t.x_mm, ty: t.y_mm });
      }
    }
    for (const key of animTargets.keys()) {
      if (!aliveKeys.has(key)) animTargets.delete(key);
    }
  }

  const $ = (id) => document.getElementById(id);

  function getTheme() {
    return document.documentElement.dataset.theme === "light" ? "light" : "dark";
  }

  function applyTheme(theme) {
    const t = theme === "light" ? "light" : "dark";
    document.documentElement.dataset.theme = t;
    localStorage.setItem("ld2450_theme", t);
    $("themeToggleBtn").textContent = t === "light" ? "🌙 深色" : "☀ 浅色";
    if (latestSnapshot) {
      drawRadar(latestSnapshot);
      drawWifiSparkline(latestSnapshot.wifi || {});
    }
  }

  function getCanvasTheme() {
    if (getTheme() === "light") {
      return {
        sectorTop: "rgba(14, 165, 233, 0.12)",
        sectorBottom: "rgba(14, 165, 233, 0.02)",
        gridLine: "rgba(15, 23, 42, 0.10)",
        gridText: "rgba(71, 85, 105, 0.78)",
        labelBg: "rgba(255, 255, 255, 0.90)",
        labelBorder: "rgba(15, 23, 42, 0.14)",
        labelText: "#0f172a",
        wifiBand: "rgba(2, 132, 199, 0.10)",
        wifiLine: "#0284c7",
        wifiFillTop: "rgba(2, 132, 199, 0.24)",
        wifiFillBot: "rgba(2, 132, 199, 0.01)",
        originRing: "#0284c7",
      };
    }
    return {
      sectorTop: "rgba(56, 189, 248, 0.10)",
      sectorBottom: "rgba(56, 189, 248, 0.015)",
      gridLine: "rgba(148, 163, 184, 0.15)",
      gridText: "rgba(148, 163, 184, 0.72)",
      labelBg: "rgba(13, 18, 26, 0.86)",
      labelBorder: "rgba(255, 255, 255, 0.14)",
      labelText: "#eef2f7",
      wifiBand: "rgba(56, 189, 248, 0.10)",
      wifiLine: "#38bdf8",
      wifiFillTop: "rgba(56, 189, 248, 0.26)",
      wifiFillBot: "rgba(56, 189, 248, 0.01)",
      originRing: "#38bdf8",
    };
  }

  function showToast(msg) {
    const el = $("toast");
    el.textContent = msg;
    el.classList.add("show");
    if (toastTimer) clearTimeout(toastTimer);
    toastTimer = setTimeout(() => el.classList.remove("show"), 2600);
  }

  function sizeHiDpiCanvas(canvas) {
    const rect = canvas.getBoundingClientRect();
    const cssW = Math.max(200, Math.round(rect.width || canvas.clientWidth || 640));
    const cssH = Math.max(90, Math.round(rect.height || canvas.clientHeight || 360));
    const dpr = Math.min(2.5, window.devicePixelRatio || 1);
    const needW = Math.round(cssW * dpr);
    const needH = Math.round(cssH * dpr);
    if (canvas.width !== needW || canvas.height !== needH) {
      canvas.width = needW;
      canvas.height = needH;
    }
    const ctx = canvas.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    return { ctx, w: cssW, h: cssH };
  }

  function playChime(occupied) {
    if (!audioEnabled) return;
    try {
      const ctx = new (window.AudioContext || window.webkitAudioContext)();
      const osc = ctx.createOscillator();
      const gain = ctx.createGain();
      osc.type = "sine";
      osc.frequency.value = occupied ? 660 : 420;
      gain.gain.setValueAtTime(0.07, ctx.currentTime);
      gain.gain.exponentialRampToValueAtTime(0.001, ctx.currentTime + 0.25);
      osc.connect(gain);
      gain.connect(ctx.destination);
      osc.start();
      osc.stop(ctx.currentTime + 0.25);
    } catch (_) {}
  }

  function formatTime(ts) {
    if (!ts) return "--";
    const d = new Date(ts * 1000);
    return d.toLocaleTimeString("zh-CN", { hour12: false });
  }

  async function refreshPorts(selectedPort) {
    try {
      const res = await fetch("/api/ports");
      const data = await res.json();
      const sel = $("cfgPort");
      const current = selectedPort || sel.value || "AUTO";
      sel.innerHTML = '<option value="AUTO">自动识别 CH340</option>';
      for (const p of data.ports || []) {
        const opt = document.createElement("option");
        opt.value = p.device;
        opt.textContent = p.is_ch340
          ? `${p.device} - ${p.description} (CH340)`
          : `${p.device} - ${p.description}`;
        sel.appendChild(opt);
      }
      sel.value = current;
      if (sel.value !== current) {
        sel.value = "AUTO";
      }
    } catch (_) {}
  }

  function formatRelativeTime(ts) {
    if (!ts) return "";
    const diff = Math.max(0, Math.round(Date.now() / 1000 - ts));
    if (diff < 5) return "刚刚";
    if (diff < 60) return `${diff}秒前`;
    if (diff < 3600) return `${Math.floor(diff / 60)}分钟前`;
    return `${Math.floor(diff / 3600)}小时前`;
  }

  async function fetchEvents() {
    try {
      const res = await fetch("/api/events");
      const data = await res.json();
      cachedEvents = data.events || [];
      renderEvents(cachedEvents);
    } catch (_) {}
  }

  function renderEvents(events) {
    const container = $("eventList");
    const filtered = majorEventsOnly
      ? events.filter((ev) => ev.event === "ENTER" || ev.event === "EXIT")
      : events;

    $("eventSummaryHint").textContent = majorEventsOnly
      ? `仅显示进出事件 (${filtered.length})`
      : `全部状态变更 (${filtered.length})`;

    if (!filtered.length) {
      container.innerHTML = '<div class="empty-state">暂无匹配的状态变更记录</div>';
      return;
    }
    container.innerHTML = filtered
      .slice(0, 40)
      .map(
        (ev, idx) => `
        <div class="event-item${idx === 0 ? " is-latest" : ""}">
          <div class="event-main">
            <span class="event-dot dot-${ev.event}"></span>
            <div>
              <span class="event-tag tag-${ev.event}">${EVENT_LABELS[ev.event] || ev.event}</span>
              <span class="event-detail">${ev.detail || ""}</span>
            </div>
          </div>
          <div class="event-time-col">
            <span class="event-time">${formatTime(ev.timestamp)}</span>
            <span class="event-rel">${formatRelativeTime(ev.timestamp)}</span>
          </div>
        </div>`
      )
      .join("");
  }

  function syncExitModeUI() {
    const enabled = $("exitZoneEnabled").checked;
    const side = $("exitSide") ? $("exitSide").value : "zone";
    const isZone = side === "zone";
    const isAngle = side === "left" || side === "right";
    $("exitZoneFields").classList.toggle("hidden", !enabled);
    if ($("exitRectGroup")) {
      $("exitRectGroup").classList.toggle("hidden", !isZone);
      $("exitRectGroup").style.display = isZone ? "" : "none";
    }
    if ($("exitAngleField")) {
      $("exitAngleField").classList.toggle("hidden", !isAngle);
      $("exitAngleField").style.display = isAngle ? "" : "none";
    }
    if ($("drawExitZoneBtn")) {
      $("drawExitZoneBtn").classList.toggle("hidden", !(enabled && isZone));
      $("drawExitZoneBtn").style.display = enabled && isZone ? "" : "none";
    }
  }

  function hydrateConfigForm(cfg) {
    if (!cfg) return;
    $("cfgMode").value = cfg.mode || "hardware";
    refreshPorts(cfg.preferred_port || "AUTO");
    const detectAll = cfg.detect_all_targets !== false;
    $("detectAllTargets").checked = detectAll;
    $("roomZoneFields").classList.toggle("hidden", detectAll);
    $("roomXMin").value = cfg.room_zone.x_min_mm;
    $("roomXMax").value = cfg.room_zone.x_max_mm;
    $("roomYMin").value = cfg.room_zone.y_min_mm;
    $("roomYMax").value = cfg.room_zone.y_max_mm;
    $("holdSeconds").value = cfg.hold_seconds;
    $("enterFrames").value = cfg.enter_confirm_frames;
    $("wifiFusionEnabled").checked = cfg.wifi_fusion_enabled !== false;
    $("wifiTriggerDb").value = cfg.wifi_trigger_db ?? 1.5;
    $("exitZoneEnabled").checked = Boolean(cfg.exit_zone_enabled);
    if ($("exitSide")) $("exitSide").value = cfg.exit_side || "zone";
    if ($("exitSideAngle")) $("exitSideAngle").value = cfg.exit_side_angle_deg ?? 45;
    $("exitXMin").value = cfg.exit_zone.x_min_mm;
    $("exitXMax").value = cfg.exit_zone.x_max_mm;
    $("exitYMin").value = cfg.exit_zone.y_min_mm;
    $("exitYMax").value = cfg.exit_zone.y_max_mm;
    $("exitHoldSeconds").value = cfg.exit_hold_seconds;
    $("stationaryHoldSeconds").value = cfg.stationary_hold_seconds;
    $("stationaryHoldSeconds").disabled = false;
    if ($("doorwayEntryConservation")) {
      $("doorwayEntryConservation").checked = cfg.doorway_entry_conservation !== false;
    }
    $("webhookUrl").value = cfg.webhook_url || "";
    syncExitModeUI();
    if ($("kalmanEnabled")) {
      $("kalmanEnabled").checked = cfg.kalman_enabled !== false;
      if ($("mirrorX")) $("mirrorX").checked = cfg.mirror_x !== false;
      $("mountYawDeg").value = cfg.mount_yaw_deg ?? 0;
      $("mountOffsetX").value = cfg.mount_offset_x_mm ?? 0;
      $("mountOffsetY").value = cfg.mount_offset_y_mm ?? 0;
    }
  }

  function updateStatusUI(snap) {
    latestSnapshot = snap;
    if (snap.precision && $("clutterStatusHint")) {
      const p = snap.precision;
      if (p.calibrating) {
        $("clutterStatusHint").textContent = `⏳ 正在学习空房底噪（剩余 ${p.remaining_seconds}s，请保持无人）`;
      } else {
        $("clutterStatusHint").textContent = `静态屏蔽点：${p.clutter_point_count} 个 · 已滤除鬼影 ${p.filtered_clutter} / 合并分裂 ${p.merged_splits}`;
      }
    }
    if (snap.doorway_learner && $("doorwayLearnHint")) {
      const dl = snap.doorway_learner;
      if (dl.ready && dl.suggested_zone) {
        const z = dl.suggested_zone;
        $("doorwayLearnHint").textContent = `✅ 已学习到门口（置信度 ${dl.confidence}%，样本 ${dl.sample_count}）：X(${z.x_min_mm}~${z.x_max_mm}) Y(${z.y_min_mm}~${z.y_max_mm})`;
      } else {
        $("doorwayLearnHint").textContent = `门口自动学习中：已采集 ${dl.sample_count || 0} 个进出样本（需至少 3 次进出）`;
      }
    }
    const occ = snap.occupancy;
    const ser = snap.serial;
    const card = $("presenceCard");
    card.classList.remove("state-active", "state-hold", "state-vacant");

    const activeCnt = occ.active_target_count ?? occ.target_count ?? 0;
    const holdCnt = occ.holding_target_count ?? 0;
    const totalCnt = occ.target_count ?? 0;

    if (occ.state === "OCCUPIED_ACTIVE") {
      card.classList.add("state-active");
      if (occ.detection_modality === "wifi_blind_zone") {
        $("presenceLabel").textContent = "室内有人（Wi-Fi 盲区感知到活动）";
        $("presenceSub").textContent =
          "雷达扇区内无运动目标，但 Wi-Fi 捕捉到室内信号扰动";
      } else if (occ.crowd_saturated) {
        $("presenceLabel").textContent = `室内至少 ${Math.max(totalCnt, 3)}+ 人（3+ 人同时活跃）`;
        $("presenceSub").textContent =
          `雷达 3 个动态通道已满载（活动中 3+ / 保持 ${holdCnt}），可能有更多人在同时移动`;
      } else if (occ.detection_modality === "dual_fusion") {
        $("presenceLabel").textContent = `室内有人（雷达 ${totalCnt} 人 + Wi-Fi 波动活跃）`;
        $("presenceSub").textContent =
          "毫米波定位与 Wi-Fi 全屋波动同时活跃（可能含扇区外人员活动）";
      } else {
        $("presenceLabel").textContent = `室内共有 ${totalCnt} 人`;
        $("presenceSub").textContent =
          holdCnt > 0
            ? `活动中 ${activeCnt} 人，静止保持 ${holdCnt} 人（未从门口离开不抹除）`
            : `正在实时追踪 ${activeCnt} 个活动目标`;
      }
      $("holdRemaining").textContent = "--";
    } else if (occ.state === "OCCUPIED_HOLD") {
      card.classList.add("state-hold");
      $("presenceLabel").textContent =
        occ.detection_modality === "wifi_blind_zone"
          ? "室内有人 · Wi-Fi 盲区保持中"
          : `室内有人 · 静止保持中 (${totalCnt} 人)`;
      $("presenceSub").textContent = occ.last_disappear_in_exit_zone
        ? "目标在门口区消失，等待快速离开确认"
        : "目标当前静止或暂离扇区，正在维持有人状态";
      $("holdRemaining").textContent =
        occ.infinite_hold || occ.hold_remaining_seconds < 0
          ? "需从门口离开"
          : `${occ.hold_remaining_seconds.toFixed(1)}s`;
    } else {
      card.classList.add("state-vacant");
      $("presenceLabel").textContent = "室内无人";
      $("presenceSub").textContent = "监控区内未检测到人员";
      $("holdRemaining").textContent = "--";
    }

    $("targetCount").textContent = occ.crowd_saturated
      ? `${Math.max(totalCnt, 3)}+ (3+ / ${holdCnt})`
      : `${totalCnt} (${activeCnt} / ${holdCnt})`;
    $("occupiedDuration").textContent = `${occ.occupied_duration_seconds.toFixed(1)}s`;

    if (lastOccupied !== null && lastOccupied !== occ.occupied) {
      playChime(occ.occupied);
    }
    if (lastState !== null && lastState !== occ.state) {
      fetchEvents();
    }
    lastOccupied = occ.occupied;
    lastState = occ.state;

    // Serial telemetry & dynamic topbar pill
    $("serialPort").textContent = ser.port || "--";
    $("serialBaud").textContent = String(ser.baudrate || "--");
    $("serialFps").textContent = `${Number(ser.fps || 0).toFixed(1)} Hz`;
    $("serialFrames").textContent = String(ser.valid_frames || 0);
    $("serialBytes").textContent = `${ser.bytes_received || 0} B`;
    $("serialDropped").textContent = `${ser.dropped_bytes || 0} B`;
    $("hardwareModeInfo").textContent =
      (ser.hardware_info && ser.hardware_info.note) || "--";

    const topPill = $("topSerialPill");
    if (ser.connected) {
      topPill.textContent = `${ser.port || "--"} · ${ser.baudrate} · ${Number(ser.fps || 0).toFixed(1)}Hz`;
    } else {
      topPill.textContent = "硬件未连接";
    }

    const badge = $("serialBadge");
    if (ser.connected && ser.valid_frames > 0) {
      badge.className = "pill pill-ok";
      badge.textContent = ser.mode === "simulator" ? "模拟运行" : "数据正常";
    } else if (ser.connected) {
      badge.className = "pill pill-warn";
      badge.textContent = "已连接/待帧";
    } else {
      badge.className = "pill pill-muted";
      badge.textContent = "未连接";
    }

    const diag = $("diagnosticBanner");
    diag.textContent = ser.diagnostic || "";
    diag.className = "diag-banner";
    if (ser.valid_frames > 0 && ser.fps > 1) {
      diag.classList.add("ok");
    } else if (ser.connected && ser.bytes_received === 0) {
      diag.classList.add("warn");
    }

    renderTargetCards(snap);
    accumulateHeatmap(snap.targets || []);
    syncAnimTargets(snap);
    updateWifiUI(snap.wifi || {});
    stepAutoDoorCalibration(snap);
  }

  function updateWifiUI(wifi) {
    const badge = $("wifiBadge");
    if (!wifi || !wifi.connected) {
      $("wifiMeta").textContent = "本机 Wi-Fi 未连接（仅雷达单模态运行）";
      $("wifiRssi").textContent = "--";
      $("wifiBaseline").textContent = "--";
      $("wifiP2p").textContent = "--";
      $("wifiScore").textContent = "--";
      badge.className = "pill pill-muted";
      badge.textContent = "未连接";
      drawWifiSparkline(wifi);
      return;
    }

    const bandText = wifi.band ? `${wifi.band} Ch${wifi.channel}` : "";
    $("wifiMeta").textContent =
      `SSID: ${wifi.ssid || "--"} · ${bandText} · ${wifi.interface_desc || "WLAN"}`;
    $("wifiRssi").textContent = `${wifi.rssi_dbm} dBm`;
    $("wifiBaseline").textContent =
      wifi.baseline_dbm !== null && wifi.baseline_dbm !== undefined
        ? `${Number(wifi.baseline_dbm).toFixed(1)} dBm`
        : "--";
    $("wifiP2p").textContent = `${Number(wifi.p2p_db || 0).toFixed(1)} dB`;
    $("wifiScore").textContent = Number(wifi.motion_score || 0).toFixed(2);

    if (wifi.motion_active) {
      badge.className = "pill pill-warn";
      badge.textContent = "检测到空间波动";
    } else {
      badge.className = "pill pill-ok";
      badge.textContent = "信号平稳";
    }
    drawWifiSparkline(wifi);
  }

  function drawWifiSparkline(wifi) {
    const canvas = $("wifiCanvas");
    if (!canvas) return;
    const { ctx, w, h } = sizeHiDpiCanvas(canvas);
    const theme = getCanvasTheme();
    ctx.clearRect(0, 0, w, h);

    const hist = (wifi && wifi.history) || [];
    if (hist.length < 2) {
      ctx.fillStyle = theme.gridText;
      ctx.font = "12px Segoe UI, Microsoft YaHei, sans-serif";
      ctx.fillText("等待 Wi-Fi RSSI 采样波形...", 16, h / 2 + 4);
      return;
    }

    const vals = hist.map((p) => p.rssi);
    const baseline =
      wifi.baseline_dbm !== null && wifi.baseline_dbm !== undefined
        ? Number(wifi.baseline_dbm)
        : vals[vals.length - 1];
    const thr = Number(wifi.trigger_db || 1.5);
    const minV = Math.min(...vals, baseline - Math.max(4, thr + 2));
    const maxV = Math.max(...vals, baseline + Math.max(4, thr + 2));
    const span = Math.max(6, maxV - minV);

    const padX = 14;
    const padY = 14;
    const toY = (v) => padY + ((maxV - v) / span) * (h - padY * 2);
    const toX = (i) => padX + (i / Math.max(1, hist.length - 1)) * (w - padX * 2);

    // Threshold band
    const yTop = toY(baseline + thr);
    const yBot = toY(baseline - thr);
    ctx.fillStyle = theme.wifiBand;
    ctx.fillRect(padX, yTop, w - padX * 2, Math.max(2, yBot - yTop));

    // Baseline dashed line
    const yBase = toY(baseline);
    ctx.strokeStyle = theme.gridText;
    ctx.setLineDash([5, 4]);
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.moveTo(padX, yBase);
    ctx.lineTo(w - padX, yBase);
    ctx.stroke();
    ctx.setLineDash([]);

    // Area fill under RSSI curve
    const lineColor = wifi.motion_active ? "#f59e0b" : theme.wifiLine;
    const grad = ctx.createLinearGradient(0, padY, 0, h - padY);
    grad.addColorStop(
      0,
      wifi.motion_active ? "rgba(245, 158, 11, 0.28)" : theme.wifiFillTop
    );
    grad.addColorStop(
      1,
      wifi.motion_active ? "rgba(245, 158, 11, 0.01)" : theme.wifiFillBot
    );

    ctx.beginPath();
    vals.forEach((v, idx) => {
      const x = toX(idx);
      const y = toY(v);
      if (idx === 0) ctx.moveTo(x, y);
      else ctx.lineTo(x, y);
    });
    ctx.lineTo(toX(vals.length - 1), h - padY);
    ctx.lineTo(toX(0), h - padY);
    ctx.closePath();
    ctx.fillStyle = grad;
    ctx.fill();

    // Waveform stroke
    ctx.strokeStyle = lineColor;
    ctx.lineWidth = 2;
    ctx.beginPath();
    vals.forEach((v, idx) => {
      const x = toX(idx);
      const y = toY(v);
      if (idx === 0) ctx.moveTo(x, y);
      else ctx.lineTo(x, y);
    });
    ctx.stroke();

    // Latest live dot
    const lastX = toX(vals.length - 1);
    const lastY = toY(vals[vals.length - 1]);
    ctx.fillStyle = lineColor;
    ctx.beginPath();
    ctx.arc(lastX, lastY, 4, 0, Math.PI * 2);
    ctx.fill();

    ctx.fillStyle = theme.gridText;
    ctx.font = "11px Segoe UI, Microsoft YaHei, sans-serif";
    ctx.fillText(
      `基线 ${baseline.toFixed(1)} dBm (±${thr.toFixed(1)} dB 触发带)`,
      16,
      17
    );
  }

  function buildDisplayTargets(snap) {
    const tracked = (snap.occupancy && snap.occupancy.tracked_targets) || [];
    const seenSlots = new Set();
    const out = [];
    for (const t of tracked) {
      if (t.track_status === "ACTIVE") {
        seenSlots.add(t.slot);
      }
      out.push(t);
    }
    for (const raw of snap.targets || []) {
      if (!seenSlots.has(raw.slot)) {
        seenSlots.add(raw.slot);
        out.push({
          ...raw,
          track_status: "RAW_OUT_OF_ZONE",
          hold_remaining_seconds: 0,
        });
      }
    }
    return out;
  }

  function renderTargetCards(snap) {
    const container = $("targetCards");
    const rows = buildDisplayTargets(snap);
    if (!rows.length) {
      container.innerHTML =
        '<div class="empty-state">当前扇区内无运动目标（人员静坐时若处于保持期将维持有人状态）</div>';
      return;
    }
    container.innerHTML = rows
      .map((t, idx) => {
        const isHold = t.track_status === "HOLD";
        const displayNum = idx + 1;
        const color = isHold ? "#f59e0b" : "#38bdf8";
        const title = `目标 ${displayNum}`;
        let statusTag = '<span class="pill pill-ok">活动中</span>';
        if (isHold) {
          statusTag =
            Number(t.hold_remaining_seconds) < 0
              ? '<span class="pill pill-warn">室内保持中</span>'
              : `<span class="pill pill-warn">静止保持 ${Number(t.hold_remaining_seconds || 0).toFixed(0)}s</span>`;
        } else if (t.track_status === "RAW_OUT_OF_ZONE") {
          statusTag = '<span class="pill pill-muted">监控区外</span>';
        }
        const removeBtn =
          isHold && t.anchor_id
            ? `<button type="button" class="btn btn-ghost btn-sm remove-anchor-btn" data-anchor-id="${t.anchor_id}" title="单独移除此静止锚点" style="padding:1px 6px;margin-left:6px;line-height:1.2;">×</button>`
            : "";
        return `
        <div class="target-chip">
          <div class="target-chip-head">
            <span><i class="lg-dot" style="background:${color}"></i>${title}</span>
            <span style="display:inline-flex;align-items:center;">${statusTag}${removeBtn}</span>
          </div>
          <div class="target-chip-body">
            <div>距离 / 方位<strong>${(t.distance_mm / 1000).toFixed(2)} m · ${t.angle_deg}°</strong></div>
            <div>坐标 (X, Y)<strong>${t.x_mm}, ${t.y_mm} mm</strong></div>
            <div>径向速度<strong>${t.speed_cms} cm/s</strong></div>
          </div>
        </div>`;
      })
      .join("");
  }

  function drawRoundRect(ctx, x, y, w, h, r) {
    ctx.beginPath();
    ctx.roundRect(x, y, w, h, r);
  }

  function drawRadar(snap) {
    const canvas = $("radarCanvas");
    if (!canvas) return;
    const { ctx, w, h } = sizeHiDpiCanvas(canvas);
    const theme = getCanvasTheme();
    ctx.clearRect(0, 0, w, h);

    const originX = w / 2;
    const originY = h - 30;
    const maxY = 7000;
    const maxX = 5800;
    const scaleY = (h - 52) / maxY;
    const scaleX = (w - 48) / (2 * maxX);
    const scale = Math.min(scaleX, scaleY);
    lastRadarGeom = { originX, originY, scale, w, h };
    const toPx = (xMm, yMm) => [originX + xMm * scale, originY - yMm * scale];

    // Translucent ±60° FOV sector cone
    const maxRadiusPx = 7000 * scale;
    const sectorGrad = ctx.createRadialGradient(
      originX,
      originY,
      10,
      originX,
      originY,
      maxRadiusPx
    );
    sectorGrad.addColorStop(0, theme.sectorTop);
    sectorGrad.addColorStop(1, theme.sectorBottom);

    ctx.beginPath();
    ctx.moveTo(originX, originY);
    ctx.arc(originX, originY, maxRadiusPx, -Math.PI * 0.8333, -Math.PI * 0.1667);
    ctx.closePath();
    ctx.fillStyle = sectorGrad;
    ctx.fill();

    // Optional spatial activity heatmap clipped cleanly inside the ±60° sector
    if (heatmapEnabled && heatmapMaxVal > 1.0) {
      ctx.save();
      ctx.beginPath();
      ctx.moveTo(originX, originY);
      ctx.arc(originX, originY, maxRadiusPx, -Math.PI * 0.8333, -Math.PI * 0.1667);
      ctx.closePath();
      ctx.clip();
      const cellPx = HM_CELL_MM * scale;
      const denom = Math.max(4.0, heatmapMaxVal);
      for (let ry = 0; ry < HM_ROWS; ry++) {
        for (let rx = 0; rx < HM_COLS; rx++) {
          const val = heatmapGrid[ry * HM_COLS + rx];
          if (val < 0.6) continue;
          const ratio = Math.min(1.0, val / denom);
          const xMm = -6000 + (rx + 0.5) * HM_CELL_MM;
          const yMm = (ry + 0.5) * HM_CELL_MM;
          const [cx, cy] = toPx(xMm, yMm);
          const rad = Math.max(8, cellPx * 1.45);
          const hue = Math.round(205 - ratio * 195); // cyan -> green -> amber -> red
          const alpha = 0.08 + ratio * 0.42;
          const g = ctx.createRadialGradient(cx, cy, 0, cx, cy, rad);
          g.addColorStop(0, `hsla(${hue}, 92%, 56%, ${alpha.toFixed(3)})`);
          g.addColorStop(1, `hsla(${hue}, 92%, 56%, 0)`);
          ctx.fillStyle = g;
          ctx.beginPath();
          ctx.arc(cx, cy, rad, 0, Math.PI * 2);
          ctx.fill();
        }
      }
      ctx.restore();
    }

    // Grid arcs (1m..7m)
    ctx.strokeStyle = theme.gridLine;
    ctx.fillStyle = theme.gridText;
    ctx.font = "11px Segoe UI, Microsoft YaHei, sans-serif";
    ctx.lineWidth = 1;

    for (let r = 1000; r <= 7000; r += 1000) {
      ctx.beginPath();
      ctx.arc(originX, originY, r * scale, -Math.PI * 0.8333, -Math.PI * 0.1667);
      ctx.stroke();
      const [, ly] = toPx(0, r);
      ctx.fillText(`${r / 1000}m`, originX + 6, ly + 13);
    }

    // Azimuth lines
    for (const deg of [-60, -30, 0, 30, 60]) {
      const rad = (deg * Math.PI) / 180;
      const ex = 7000 * Math.sin(rad);
      const ey = 7000 * Math.cos(rad);
      const [px, py] = toPx(ex, ey);
      ctx.beginPath();
      ctx.moveTo(originX, originY);
      ctx.lineTo(px, py);
      ctx.stroke();

      if (deg !== 0) {
        const [lx, ly] = toPx(7250 * Math.sin(rad), 7250 * Math.cos(rad));
        ctx.fillText(`${deg > 0 ? "+" : ""}${deg}°`, lx - 14, ly + 4);
      }
    }

    // Custom room zone rectangle
    const rz = snap.config && snap.config.room_zone;
    if (rz && snap.config.detect_all_targets === false) {
      const [x1, y1] = toPx(rz.x_min_mm, rz.y_max_mm);
      const [x2, y2] = toPx(rz.x_max_mm, rz.y_min_mm);
      ctx.fillStyle = "rgba(56, 189, 248, 0.08)";
      ctx.strokeStyle = "rgba(56, 189, 248, 0.65)";
      ctx.lineWidth = 1.5;
      ctx.fillRect(x1, y1, x2 - x1, y2 - y1);
      ctx.strokeRect(x1, y1, x2 - x1, y2 - y1);
    }

    // Optional exit boundary (custom rectangle OR left/right scan-line sector OR far edge)
    if (snap.config && snap.config.exit_zone_enabled) {
      const side = snap.config.exit_side || "zone";
      const thr = Number(snap.config.exit_side_threshold_mm ?? 1800);
      const angDeg = Number(snap.config.exit_side_angle_deg ?? 45);
      ctx.fillStyle = "rgba(251, 191, 36, 0.14)";
      ctx.strokeStyle = "rgba(251, 191, 36, 0.9)";
      ctx.lineWidth = 2;
      ctx.setLineDash([6, 4]);
      if (side === "left") {
        const rPx = 7000 * scale;
        const aOuter = -Math.PI / 2 - (60 * Math.PI) / 180;
        const aInner = -Math.PI / 2 - (angDeg * Math.PI) / 180;
        ctx.beginPath();
        ctx.moveTo(originX, originY);
        ctx.arc(originX, originY, rPx, aOuter, aInner, false);
        ctx.closePath();
        ctx.fill();
        const [lx, ly] = toPx(7000 * Math.sin((-angDeg * Math.PI) / 180), 7000 * Math.cos((-angDeg * Math.PI) / 180));
        ctx.beginPath();
        ctx.moveTo(originX, originY);
        ctx.lineTo(lx, ly);
        ctx.stroke();
      } else if (side === "right") {
        const rPx = 7000 * scale;
        const aInner = -Math.PI / 2 + (angDeg * Math.PI) / 180;
        const aOuter = -Math.PI / 2 + (60 * Math.PI) / 180;
        ctx.beginPath();
        ctx.moveTo(originX, originY);
        ctx.arc(originX, originY, rPx, aInner, aOuter, false);
        ctx.closePath();
        ctx.fill();
        const [rx, ry] = toPx(7000 * Math.sin((angDeg * Math.PI) / 180), 7000 * Math.cos((angDeg * Math.PI) / 180));
        ctx.beginPath();
        ctx.moveTo(originX, originY);
        ctx.lineTo(rx, ry);
        ctx.stroke();
      } else if (side === "far") {
        const [x1, y1] = toPx(-6000, 7500);
        const [x2, y2] = toPx(6000, thr);
        ctx.fillRect(x1, y1, x2 - x1, y2 - y1);
        ctx.beginPath();
        ctx.moveTo(x1, y2);
        ctx.lineTo(x2, y2);
        ctx.stroke();
      } else if (snap.config.exit_zone) {
        const ez = snap.config.exit_zone;
        const [x1, y1] = toPx(ez.x_min_mm, ez.y_max_mm);
        const [x2, y2] = toPx(ez.x_max_mm, ez.y_min_mm);
        ctx.fillRect(x1, y1, x2 - x1, y2 - y1);
        ctx.strokeRect(x1, y1, x2 - x1, y2 - y1);
      }
      ctx.setLineDash([]);
    }

    // Learned static clutter suppression zones
    const clutterPts =
      (snap.config && snap.config.clutter_suppression_enabled !== false && snap.config.clutter_points) || [];
    for (const cp of clutterPts) {
      const [cx, cy] = toPx(cp.x_mm, cp.y_mm);
      const rPx = Math.max(8, (cp.radius_mm || 350) * scale);
      ctx.fillStyle = "rgba(148, 163, 184, 0.14)";
      ctx.strokeStyle = "rgba(148, 163, 184, 0.55)";
      ctx.lineWidth = 1.2;
      ctx.setLineDash([3, 3]);
      ctx.beginPath();
      ctx.arc(cx, cy, rPx, 0, Math.PI * 2);
      ctx.fill();
      ctx.stroke();
      ctx.setLineDash([]);
      ctx.fillStyle = "rgba(148, 163, 184, 0.85)";
      ctx.font = "10px Segoe UI, Microsoft YaHei, sans-serif";
      ctx.fillText("屏蔽", cx - 10, cy + 3);
    }

    // Radar origin
    ctx.fillStyle = theme.originRing;
    ctx.beginPath();
    ctx.arc(originX, originY, 5, 0, Math.PI * 2);
    ctx.fill();
    ctx.fillStyle = theme.gridText;
    ctx.fillText("LD2450 雷达原点", originX - 42, originY + 18);

    // Trails
    const trails = snap.trails || {};
    for (const [slot, pts] of Object.entries(trails)) {
      if (pts.length < 2) continue;
      ctx.strokeStyle = TARGET_COLORS[slot] || "#38bdf8";
      ctx.globalAlpha = 0.45;
      ctx.lineWidth = 2;
      ctx.beginPath();
      pts.forEach(([x, y], idx) => {
        const [px, py] = toPx(x, y);
        if (idx === 0) ctx.moveTo(px, py);
        else ctx.lineTo(px, py);
      });
      ctx.stroke();
      ctx.globalAlpha = 1.0;
    }

    // Draw tracked + raw targets (60fps interpolated positions + soft breathing halo)
    const displayTargets = buildDisplayTargets(snap);
    const pulse = 0.5 + 0.5 * Math.sin(performance.now() * 0.0045);
    displayTargets.forEach((t, idx) => {
      const key =
        t.track_status === "HOLD" && t.anchor_id
          ? `hold_${t.anchor_id}`
          : `slot_${t.slot}_${t.track_status}`;
      const anim = animTargets.get(key);
      const renderX = anim ? anim.rx : t.x_mm;
      const renderY = anim ? anim.ry : t.y_mm;
      const [px, py] = toPx(renderX, renderY);
      const isHold = t.track_status === "HOLD";
      const displayNum = idx + 1;
      const color = isHold ? "#f59e0b" : "#38bdf8";
      let badgeText = `目标 ${displayNum} · ${(t.distance_mm / 1000).toFixed(2)}m`;

      if (isHold) {
        ctx.strokeStyle = "#f59e0b";
        ctx.lineWidth = 2;
        ctx.setLineDash([4, 3]);
        ctx.beginPath();
        ctx.arc(px, py, 12, 0, Math.PI * 2);
        ctx.stroke();
        ctx.setLineDash([]);
        badgeText =
          Number(t.hold_remaining_seconds) < 0
            ? `目标 ${displayNum} · 室内保持`
            : `目标 ${displayNum} · 保持 ${Number(t.hold_remaining_seconds || 0).toFixed(0)}s`;
      } else {
        // Smooth breathing pulse halo
        ctx.fillStyle = color;
        ctx.globalAlpha = 0.14 + 0.12 * pulse;
        ctx.beginPath();
        ctx.arc(px, py, 13 + 5 * pulse, 0, Math.PI * 2);
        ctx.fill();
        ctx.globalAlpha = 1.0;

        ctx.fillStyle = color;
        ctx.beginPath();
        ctx.arc(px, py, 6.5, 0, Math.PI * 2);
        ctx.fill();
        ctx.strokeStyle = "#ffffff";
        ctx.lineWidth = 1.6;
        ctx.stroke();
      }

      // Pill callout staying within canvas bounds
      ctx.font = "600 11px Segoe UI, Microsoft YaHei, sans-serif";
      const tw = ctx.measureText(badgeText).width;
      const bw = tw + 14;
      const bh = 20;
      const bx = Math.min(w - bw - 8, Math.max(8, px + 11));
      const by = Math.min(h - bh - 8, Math.max(8, py - 24));
      drawRoundRect(ctx, bx, by, bw, bh, 6);
      ctx.fillStyle = theme.labelBg;
      ctx.fill();
      ctx.strokeStyle = theme.labelBorder;
      ctx.lineWidth = 1;
      ctx.stroke();
      ctx.fillStyle = theme.labelText;
      ctx.fillText(badgeText, bx + 7, by + 13.5);
    });

    // Live drag-to-select doorway preview
    if (isDrawingExitZone) {
      let hint = "按住左键拖拽框选门口（10mm 精度，ESC 取消）";
      if (dragStartPx && dragCurrentPx) {
        const p1 = pxToRadarMm(dragStartPx.x, dragStartPx.y);
        const p2 = pxToRadarMm(dragCurrentPx.x, dragCurrentPx.y);
        if (p1 && p2) {
          hint = `X: ${Math.min(p1.xMm, p2.xMm)}~${Math.max(p1.xMm, p2.xMm)} mm | Y: ${Math.min(p1.yMm, p2.yMm)}~${Math.max(p1.yMm, p2.yMm)} mm`;
        }
      } else if (dragCurrentPx) {
        const cur = pxToRadarMm(dragCurrentPx.x, dragCurrentPx.y);
        if (cur) hint = `当前指针: X=${cur.xMm} mm, Y=${cur.yMm} mm`;
      }
      ctx.font = "600 11px Segoe UI, Microsoft YaHei, sans-serif";
      const hw = Math.max(280, ctx.measureText(hint).width + 24);
      ctx.fillStyle = theme.labelBg;
      ctx.strokeStyle = "rgba(251, 191, 36, 0.65)";
      ctx.lineWidth = 1;
      drawRoundRect(ctx, 12, 12, hw, 26, 8);
      ctx.fill();
      ctx.stroke();
      ctx.fillStyle = "#fbbf24";
      ctx.fillText(hint, 22, 29);

      if (dragStartPx && dragCurrentPx) {
        const rx = Math.min(dragStartPx.x, dragCurrentPx.x);
        const ry = Math.min(dragStartPx.y, dragCurrentPx.y);
        const rw = Math.abs(dragCurrentPx.x - dragStartPx.x);
        const rh = Math.abs(dragCurrentPx.y - dragStartPx.y);
        ctx.fillStyle = "rgba(251, 191, 36, 0.20)";
        ctx.strokeStyle = "#fbbf24";
        ctx.lineWidth = 2;
        ctx.setLineDash([6, 4]);
        ctx.fillRect(rx, ry, rw, rh);
        ctx.strokeRect(rx, ry, rw, rh);
        ctx.setLineDash([]);
      }
    }
  }

  function markServerStoppedUI(msg) {
    $("sseBadge").className = "pill pill-muted";
    $("sseBadge").textContent = "服务已停止";
    $("topSerialPill").textContent = "已释放串口";
    $("serialBadge").className = "pill pill-muted";
    $("serialBadge").textContent = "已断开";
    $("diagnosticBanner").className = "diag-banner warn";
    $("diagnosticBanner").textContent = msg;
  }

  function connectStream() {
    if (serverStopped) return;
    if (eventSource) {
      eventSource.close();
    }
    const badge = $("sseBadge");
    eventSource = new EventSource("/api/stream");
    eventSource.onopen = () => {
      badge.className = "pill pill-ok";
      badge.textContent = "实时推送中";
    };
    eventSource.addEventListener("shutdown", () => {
      serverStopped = true;
      eventSource.close();
      markServerStoppedUI(
        "监测服务已停止，串口已释放。下次使用请双击“启动监测.bat”。"
      );
      showToast("监测服务已停止");
    });
    eventSource.onmessage = (ev) => {
      try {
        const snap = JSON.parse(ev.data);
        if (!configHydrated && snap.config) {
          hydrateConfigForm(snap.config);
          configHydrated = true;
        }
        updateStatusUI(snap);
      } catch (_) {}
    };
    eventSource.onerror = () => {
      if (serverStopped) return;
      badge.className = "pill pill-warn";
      badge.textContent = "重连中...";
    };
  }

  // Segmented tabs
  document.querySelectorAll(".seg-tab").forEach((btn) => {
    btn.addEventListener("click", () => {
      const targetId = btn.dataset.tab;
      document.querySelectorAll(".seg-tab").forEach((b) => b.classList.remove("active"));
      document.querySelectorAll(".tab-panel").forEach((p) => p.classList.remove("active"));
      btn.classList.add("active");
      $(targetId).classList.add("active");
      if (targetId === "tab-events") {
        fetchEvents();
      }
    });
  });

  function setDrawExitMode(enabled) {
    isDrawingExitZone = enabled;
    dragStartPx = null;
    dragCurrentPx = null;
    const btn = $("drawExitZoneBtn");
    const canvas = $("radarCanvas");
    btn.classList.toggle("btn-active", enabled);
    btn.textContent = enabled ? "✕ 取消框选" : "⌖ 框选门口区";
    canvas.classList.toggle("drawing-mode", enabled);
    if (latestSnapshot) drawRadar(latestSnapshot);
  }

  function pxToRadarMm(px, py) {
    if (!lastRadarGeom) return null;
    const { originX, originY, scale } = lastRadarGeom;
    const snap10 = (v) => Math.round(v / 10) * 10;
    const xMm = Math.max(-6000, Math.min(6000, snap10((px - originX) / scale)));
    const yMm = Math.max(0, Math.min(7500, snap10((originY - py) / scale)));
    return { xMm, yMm };
  }

  function stepAutoDoorCalibration(snap) {
    if (!autoDoorState) return;
    const now = Date.now();
    const rawTargets = snap.targets || [];
    if (rawTargets.length > 0) {
      const t = rawTargets[0];
      autoDoorState.samples.push({ x: t.x_mm, y: t.y_mm, ts: now });
      if (autoDoorState.samples.length > 12) autoDoorState.samples.shift();
      autoDoorState.lastSeenTs = now;
      autoDoorState.sawTarget = true;
    } else if (autoDoorState.sawTarget && now - autoDoorState.lastSeenTs >= 1500) {
      const tail = autoDoorState.samples.slice(-5);
      const xs = tail.map((p) => p.x);
      const ys = tail.map((p) => p.y);
      const pad = 350;
      const xMin = Math.max(-6000, Math.min(...xs) - pad);
      const xMax = Math.min(6000, Math.max(...xs) + pad);
      const yMin = Math.max(0, Math.min(...ys) - pad);
      const yMax = Math.min(7500, Math.max(...ys) + pad);

      stopAutoDoorCalibration();
      $("exitZoneEnabled").checked = true;
      $("exitZoneFields").classList.remove("hidden");
      $("exitXMin").value = xMin;
      $("exitXMax").value = xMax;
      $("exitYMin").value = yMin;
      $("exitYMax").value = yMax;
      $("configForm").requestSubmit();
      showToast(`已自动确认门口区：X(${xMin}~${xMax}) Y(${yMin}~${yMax})`);
      return;
    }

    if (now > autoDoorState.deadline) {
      stopAutoDoorCalibration();
      showToast("自动识别超时，请确保走出房门并完全离开雷达视野");
    }
  }

  function stopAutoDoorCalibration() {
    autoDoorState = null;
    const btn = $("autoDoorBtn");
    btn.classList.remove("btn-active");
    btn.textContent = "🚪 自动识别门口";
  }

  if ($("autoDoorBtn")) {
    $("autoDoorBtn").addEventListener("click", () => {
      if (autoDoorState) {
        stopAutoDoorCalibration();
        showToast("已取消自动识别门口");
        return;
      }
      autoDoorState = {
        samples: [],
        sawTarget: false,
        lastSeenTs: Date.now(),
        deadline: Date.now() + 20000,
      };
      const btn = $("autoDoorBtn");
      btn.classList.add("btn-active");
      btn.textContent = "⏳ 请走出房门...";
      showToast("请在 20 秒内从屋内正常走出房门，系统将自动锁定门口位置");
    });
  }

  if ($("captureDoorBtn")) {
    $("captureDoorBtn").addEventListener("click", () => {
      const rawTargets = (latestSnapshot && latestSnapshot.targets) || [];
      if (!rawTargets.length) {
        showToast("当前未检测到活动目标，请先走到门口稍微晃动再点此按钮");
        return;
      }
      const t = rawTargets[0];
      const half = 450;
      $("exitZoneEnabled").checked = true;
      $("exitZoneFields").classList.remove("hidden");
      $("exitXMin").value = Math.max(-6000, t.x_mm - half);
      $("exitXMax").value = Math.min(6000, t.x_mm + half);
      $("exitYMin").value = Math.max(0, t.y_mm - half);
      $("exitYMax").value = Math.min(7500, t.y_mm + half);
      $("configForm").requestSubmit();
      showToast(`已以 (${t.x_mm}, ${t.y_mm}) 为中心设为门口区`);
    });
  }

  $("drawExitZoneBtn").addEventListener("click", () => {
    setDrawExitMode(!isDrawingExitZone);
  });

  if ($("heatmapToggleBtn")) {
    $("heatmapToggleBtn").addEventListener("click", () => {
      heatmapEnabled = !heatmapEnabled;
      $("heatmapToggleBtn").classList.toggle("btn-active", heatmapEnabled);
      if ($("heatmapClearBtn")) {
        $("heatmapClearBtn").classList.toggle("hidden", !heatmapEnabled);
        $("heatmapClearBtn").style.display = heatmapEnabled ? "" : "none";
      }
      showToast(heatmapEnabled ? "已开启房间活动热力图" : "已关闭活动热力图");
    });
  }

  if ($("heatmapClearBtn")) {
    $("heatmapClearBtn").addEventListener("click", () => {
      clearHeatmap();
      showToast("已清空活动热力图");
    });
  }

  if ($("resetAnchorsBtn")) {
    $("resetAnchorsBtn").addEventListener("click", async () => {
      try {
        const res = await fetch("/api/reset_anchors", { method: "POST" });
        const data = await res.json();
        showToast(data.message || "已重置人数统计");
      } catch (_) {
        showToast("重置失败");
      }
    });
  }

  $("targetCards").addEventListener("click", async (e) => {
    const btn = e.target.closest(".remove-anchor-btn");
    if (!btn) return;
    const anchorId = Number(btn.dataset.anchorId);
    if (!anchorId) return;
    try {
      const res = await fetch("/api/remove_anchor", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ anchor_id: anchorId }),
      });
      const data = await res.json();
      showToast(data.message || "已移除该锚点");
    } catch (_) {
      showToast("移除锚点失败");
    }
  });

  window.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && isDrawingExitZone) {
      setDrawExitMode(false);
    }
  });

  $("radarCanvas").addEventListener("mousedown", (e) => {
    if (!isDrawingExitZone || e.button !== 0) return;
    const rect = e.currentTarget.getBoundingClientRect();
    dragStartPx = { x: e.clientX - rect.left, y: e.clientY - rect.top };
    dragCurrentPx = { ...dragStartPx };
    if (latestSnapshot) drawRadar(latestSnapshot);
  });

  window.addEventListener("mousemove", (e) => {
    if (!isDrawingExitZone) return;
    const rect = $("radarCanvas").getBoundingClientRect();
    const x = e.clientX - rect.left;
    const y = e.clientY - rect.top;
    if (!dragStartPx && (x < 0 || x > rect.width || y < 0 || y > rect.height)) return;
    dragCurrentPx = {
      x: Math.max(0, Math.min(rect.width, x)),
      y: Math.max(0, Math.min(rect.height, y)),
    };
    if (latestSnapshot) drawRadar(latestSnapshot);
  });

  window.addEventListener("mouseup", () => {
    if (!isDrawingExitZone || !dragStartPx || !dragCurrentPx) return;
    const wPx = Math.abs(dragCurrentPx.x - dragStartPx.x);
    const hPx = Math.abs(dragCurrentPx.y - dragStartPx.y);
    const p1 = pxToRadarMm(dragStartPx.x, dragStartPx.y);
    const p2 = pxToRadarMm(dragCurrentPx.x, dragCurrentPx.y);
    setDrawExitMode(false);

    if (!p1 || !p2 || wPx < 10 || hPx < 10) {
      showToast("框选区域过小，请按住拖拽出一个矩形");
      return;
    }

    $("exitZoneEnabled").checked = true;
    $("exitZoneFields").classList.remove("hidden");
    $("exitXMin").value = Math.min(p1.xMm, p2.xMm);
    $("exitXMax").value = Math.max(p1.xMm, p2.xMm);
    $("exitYMin").value = Math.min(p1.yMm, p2.yMm);
    $("exitYMax").value = Math.max(p1.yMm, p2.yMm);
    $("configForm").requestSubmit();
    showToast("门口区已框选并自动保存");
  });

  $("eventFilterBtn").addEventListener("click", () => {
    majorEventsOnly = !majorEventsOnly;
    $("eventFilterBtn").textContent = majorEventsOnly ? "仅看进出" : "全部状态";
    $("eventFilterBtn").classList.toggle("btn-active", majorEventsOnly);
    renderEvents(cachedEvents);
  });

  $("themeToggleBtn").addEventListener("click", () => {
    applyTheme(getTheme() === "light" ? "dark" : "light");
  });

  $("detectAllTargets").addEventListener("change", (e) => {
    $("roomZoneFields").classList.toggle("hidden", e.target.checked);
  });

  $("exitZoneEnabled").addEventListener("change", () => {
    syncExitModeUI();
  });

  if ($("exitSide")) {
    $("exitSide").addEventListener("change", () => {
      syncExitModeUI();
    });
  }

  if ($("strictDoorwayExit")) {
    $("strictDoorwayExit").addEventListener("change", (e) => {
      $("stationaryHoldSeconds").disabled = e.target.checked;
    });
  }

  $("refreshPortsBtn").addEventListener("click", () => {
    refreshPorts();
    showToast("已刷新串口列表");
  });

  $("audioToggleBtn").addEventListener("click", () => {
    audioEnabled = !audioEnabled;
    $("audioToggleBtn").textContent = audioEnabled ? "🔔 提示音：开" : "🔔 提示音：关";
  });

  $("radarInitBtn").addEventListener("click", async () => {
    try {
      const res = await fetch("/api/radar_init", { method: "POST" });
      const data = await res.json();
      showToast(data.message || "已下发雷达重置指令");
    } catch (_) {
      showToast("下发指令失败");
    }
  });

  $("stopServerBtn").addEventListener("click", async () => {
    if (!confirm("确定要停止监测服务并释放串口吗？之后可双击“启动监测.bat”重新开启。")) {
      return;
    }
    serverStopped = true;
    if (eventSource) {
      eventSource.close();
    }
    try {
      await fetch("/api/shutdown", { method: "POST" });
    } catch (_) {}
    markServerStoppedUI(
      "监测服务已安全停止，串口已释放。下次使用请双击文件夹内的“启动监测.bat”。"
    );
    showToast("服务已安全停止");
  });

  if ($("clutterCalibrateBtn")) {
    $("clutterCalibrateBtn").addEventListener("click", async () => {
      try {
        const res = await fetch("/api/clutter_calibrate", { method: "POST" });
        const data = await res.json();
        showToast(data.message || "已启动空房底噪学习");
      } catch (_) {
        showToast("启动底噪学习失败");
      }
    });
  }

  if ($("clutterClearBtn")) {
    $("clutterClearBtn").addEventListener("click", async () => {
      try {
        const res = await fetch("/api/clutter_clear", { method: "POST" });
        const data = await res.json();
        showToast(data.message || "已清除静态屏蔽点");
      } catch (_) {
        showToast("清除屏蔽点失败");
      }
    });
  }

  if ($("applyLearnedDoorBtn")) {
    $("applyLearnedDoorBtn").addEventListener("click", async () => {
      try {
        const res = await fetch("/api/doorway_apply", { method: "POST" });
        const data = await res.json();
        if (data.ok && data.config) {
          hydrateConfigForm(data.config);
        }
        showToast(data.message || "已应用自动学习的门口区");
      } catch (_) {
        showToast("应用门口区失败");
      }
    });
  }

  if ($("resetLearnedDoorBtn")) {
    $("resetLearnedDoorBtn").addEventListener("click", async () => {
      try {
        const res = await fetch("/api/doorway_reset", { method: "POST" });
        const data = await res.json();
        showToast(data.message || "已重置门口学习样本");
      } catch (_) {
        showToast("重置失败");
      }
    });
  }

  $("configForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    const payload = {
      mode: $("cfgMode").value,
      preferred_port: $("cfgPort").value,
      detect_all_targets: $("detectAllTargets").checked,
      room_zone: {
        x_min_mm: Number($("roomXMin").value),
        x_max_mm: Number($("roomXMax").value),
        y_min_mm: Number($("roomYMin").value),
        y_max_mm: Number($("roomYMax").value),
      },
      hold_seconds: Number($("holdSeconds").value),
      enter_confirm_frames: Number($("enterFrames").value),
      wifi_fusion_enabled: $("wifiFusionEnabled").checked,
      wifi_trigger_db: Number($("wifiTriggerDb").value),
      exit_zone_enabled: $("exitZoneEnabled").checked,
      exit_side: $("exitSide") ? $("exitSide").value : "zone",
      exit_side_angle_deg: $("exitSideAngle") ? Number($("exitSideAngle").value) : 45,
      exit_zone: {
        x_min_mm: Number($("exitXMin").value),
        x_max_mm: Number($("exitXMax").value),
        y_min_mm: Number($("exitYMin").value),
        y_max_mm: Number($("exitYMax").value),
      },
      exit_hold_seconds: Number($("exitHoldSeconds").value),
      stationary_hold_seconds: Number($("stationaryHoldSeconds").value),
      strict_doorway_exit: false,
      doorway_entry_conservation: $("doorwayEntryConservation")
        ? $("doorwayEntryConservation").checked
        : true,
      kalman_enabled: $("kalmanEnabled") ? $("kalmanEnabled").checked : true,
      mirror_x: $("mirrorX") ? $("mirrorX").checked : true,
      mount_yaw_deg: $("mountYawDeg") ? Number($("mountYawDeg").value) : 0,
      mount_offset_x_mm: $("mountOffsetX") ? Number($("mountOffsetX").value) : 0,
      mount_offset_y_mm: $("mountOffsetY") ? Number($("mountOffsetY").value) : 0,
      webhook_url: $("webhookUrl").value.trim(),
    };

    try {
      const res = await fetch("/api/config", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      const updated = await res.json();
      hydrateConfigForm(updated.config);
      updateStatusUI(updated);
      showToast("配置已保存并生效");
    } catch (_) {
      showToast("保存配置失败");
    }
  });

  window.addEventListener("resize", () => {
    if (latestSnapshot) {
      drawRadar(latestSnapshot);
      drawWifiSparkline(latestSnapshot.wifi || {});
    }
  });

  function stepRadarAnimation(nowMs) {
    if (!document.hidden && latestSnapshot) {
      const dt = lastAnimTs ? Math.min(0.1, (nowMs - lastAnimTs) / 1000) : 0.016;
      const factor = 1 - Math.exp(-dt * 14);
      for (const a of animTargets.values()) {
        a.rx += (a.tx - a.rx) * factor;
        a.ry += (a.ty - a.ry) * factor;
      }
      drawRadar(latestSnapshot);
    }
    lastAnimTs = nowMs;
    requestAnimationFrame(stepRadarAnimation);
  }

  applyTheme(localStorage.getItem("ld2450_theme") || "dark");
  refreshPorts();
  fetchEvents();
  connectStream();
  requestAnimationFrame(stepRadarAnimation);
})();
