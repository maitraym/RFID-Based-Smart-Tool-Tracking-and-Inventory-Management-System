const state = {
  data: null,
  ports: [],
  currentView: 'dashboard',
  sessionExpiresAtMs: 0,
  photoSlotNumber: null
};

const VIEW_META = {
  dashboard: ['Dashboard', 'Real-time USB Serial & Wi-Fi ESP32 telemetry, 10-slot tool status, and RFID access control'],
  'tool-status': ['Tool status', 'Live 10-slot reed sensor availability and registered tool inventory'],
  transactions: ['Transaction history', 'Audit trail of tool removals, returns, RFID scans, and card assignments'],
  'add-worker': ['Add worker', 'Register a new worker profile and employee code'],
  'assign-rfid': ['Assign RFID card', 'Bind or reassign RFID tags to workers'],
  'worker-directory': ['Worker directory', 'Search and manage workshop workers'],
  assignments: ['Current worker and card assignments', 'Active and revoked RFID badge mappings']
};

function esc(value) {
  return String(value ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

function fmtDateTime(iso) {
  if (!iso) return '—';
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? '—' : d.toLocaleString('en-US');
}

function fmtTime(iso) {
  if (!iso) return '—';
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? '—' : d.toLocaleTimeString('en-US');
}

function fmtUptime(ms) {
  if (typeof ms !== 'number' || Number.isNaN(ms)) return '—';
  const totalSec = Math.floor(ms / 1000);
  const h = Math.floor(totalSec / 3600);
  const m = Math.floor((totalSec % 3600) / 60);
  const s = totalSec % 60;
  return h > 0 ? `${h}h ${m}m ${s}s` : m > 0 ? `${m}m ${s}s` : `${s}s`;
}

function initials(name) {
  return (
    String(name || '?')
      .trim()
      .split(/\s+/)
      .slice(0, 2)
      .map((p) => p[0] || '')
      .join('')
      .toUpperCase() || '?'
  );
}

function showToast(msg) {
  const el = document.getElementById('toast');
  el.textContent = msg;
  el.classList.remove('hidden');
  clearTimeout(showToast._timer);
  showToast._timer = setTimeout(() => el.classList.add('hidden'), 3400);
}

async function apiJson(url, options = {}) {
  const res = await fetch(url, {
    headers: { 'Content-Type': 'application/json', ...(options.headers || {}) },
    ...options
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    throw new Error(data.error || `Request failed (${res.status})`);
  }
  return data;
}

function switchView(viewName) {
  state.currentView = viewName;
  document.querySelectorAll('.nav-item').forEach((btn) => {
    btn.classList.toggle('active', btn.dataset.view === viewName);
  });
  document.querySelectorAll('.view').forEach((sec) => {
    sec.classList.toggle('active', sec.id === `view-${viewName}`);
  });
  const [title, subtitle] = VIEW_META[viewName] || ['ToolTrack Sentinel', ''];
  document.getElementById('pageHeading').textContent = title;
  document.getElementById('pageSubheading').textContent = subtitle;
  document.getElementById('sidebar').classList.remove('open');
}

function statusPill(status) {
  const s = String(status || '').toLowerCase();
  if (s === 'active') return '<span class="pill pill-green">Active</span>';
  if (s === 'maintenance') return '<span class="pill pill-amber">Maintenance</span>';
  if (s === 'revoked' || s === 'lost' || s === 'suspended') {
    return `<span class="pill pill-rose">${esc(status)}</span>`;
  }
  return `<span class="pill pill-slate">${esc(status || 'Inactive')}</span>`;
}

function eventPill(eventType, authorized) {
  switch (eventType) {
    case 'TOOL_RETURNED':
      return '<span class="pill pill-green">TOOL RETURNED</span>';
    case 'TOOL_REMOVED':
      return authorized
        ? '<span class="pill pill-amber">TOOL REMOVED</span>'
        : '<span class="pill pill-rose">UNAUTHORIZED REMOVAL</span>';
    case 'ACCESS_GRANTED':
      return '<span class="pill pill-green">ACCESS GRANTED</span>';
    case 'ACCESS_DENIED':
      return '<span class="pill pill-rose">ACCESS DENIED</span>';
    case 'SESSION_ENDED':
      return '<span class="pill pill-slate">SESSION ENDED</span>';
    case 'CARD_ASSIGNED':
      return '<span class="pill pill-blue">CARD ASSIGNED</span>';
    case 'TOOL_UPDATED':
      return '<span class="pill pill-blue">TOOL UPDATED</span>';
    default:
      return `<span class="pill pill-slate">${esc(eventType)}</span>`;
  }
}

function availabilityRowsHtml(slots, query, filterMode = 'ALL', includeSimBtn = false) {
  const q = query.trim().toLowerCase();
  const filtered = slots.filter((s) => {
    if (filterMode === 'PRESENT' && s.present !== 1) return false;
    if (filterMode === 'REMOVED' && s.present !== 0) return false;
    if (!q) return true;
    return [s.tool_name, s.tool_code, String(s.slot_number), `gpio ${s.gpio_pin}`, s.last_handled_by]
      .join(' ')
      .toLowerCase()
      .includes(q);
  });

  if (filtered.length === 0) {
    return `<tr><td colspan="${includeSimBtn ? 10 : 9}" class="muted">No matching slots found.</td></tr>`;
  }

  return filtered
    .map((s) => {
      const slotLabel = String(s.slot_number).padStart(2, '0');
      const codeLabel = s.tool_code ? esc(s.tool_code) : '—';
      const reedText = s.present === 1 ? 'LOW' : 'HIGH';
      const availBadge =
        s.present === 1
          ? '<span class="pill pill-green">AVAILABLE · TOOL PRESENT</span>'
          : '<span class="pill pill-amber">REMOVED · TOOL NOT PRESENT</span>';
      const simCell = includeSimBtn
        ? `<td><button class="btn-outline-sm" data-sim-slot="${s.slot_number}" type="button">${
            s.present === 1 ? 'Remove' : 'Return'
          }</button></td>`
        : '';

      return `
        <tr>
          <td class="tool-name-cell">${esc(s.tool_name)}</td>
          <td>${codeLabel}</td>
          <td>${slotLabel}</td>
          <td>GPIO ${s.gpio_pin}</td>
          <td class="mono">${reedText}</td>
          <td>${availBadge}</td>
          <td>${esc(s.last_handled_by || '—')}</td>
          <td>${fmtDateTime(s.last_movement_at)}</td>
          <td>${fmtDateTime(s.last_sensor_update_at)}</td>
          ${simCell}
        </tr>
      `;
    })
    .join('');
}

function renderAvailabilityChart(history) {
  const wrap = document.getElementById('availChartWrap');
  const pts = (history || []).slice(-60);
  if (pts.length === 0) {
    wrap.innerHTML = '<div class="muted" style="padding:18px">Waiting for telemetry samples...</div>';
    return;
  }

  const w = 520;
  const h = 150;
  const padL = 34;
  const padR = 12;
  const padT = 12;
  const padB = 22;
  const innerW = w - padL - padR;
  const innerH = h - padT - padB;

  const coords = pts.map((p, idx) => {
    const x = pts.length === 1 ? padL + innerW / 2 : padL + (idx / (pts.length - 1)) * innerW;
    const val = Math.max(0, Math.min(100, Number(p.availability_pct ?? 0)));
    const y = padT + innerH - (val / 100) * innerH;
    return { x: Number(x.toFixed(1)), y: Number(y.toFixed(1)), val };
  });

  const polyPoints = coords.map((c) => `${c.x},${c.y}`).join(' ');
  const areaPoints = `${coords[0].x},${padT + innerH} ${polyPoints} ${coords[coords.length - 1].x},${padT + innerH}`;
  const latest = coords[coords.length - 1];

  document.getElementById('availCurrentBadge').textContent = `${latest.val.toFixed(1)}%`;
  document.getElementById('availChartMeta').textContent = `Last ${pts.length} samples · ${pts[pts.length - 1].present_count}/10 present`;

  wrap.innerHTML = `
    <svg viewBox="0 0 ${w} ${h}" preserveAspectRatio="none" aria-label="Availability trend chart">
      <defs>
        <linearGradient id="availGrad" x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" stop-color="#0f766e" stop-opacity="0.28"/>
          <stop offset="100%" stop-color="#0f766e" stop-opacity="0.02"/>
        </linearGradient>
      </defs>
      <line x1="${padL}" y1="${padT}" x2="${w - padR}" y2="${padT}" stroke="#e2e8f0" stroke-dasharray="3 3"/>
      <line x1="${padL}" y1="${padT + innerH / 2}" x2="${w - padR}" y2="${padT + innerH / 2}" stroke="#e2e8f0" stroke-dasharray="3 3"/>
      <line x1="${padL}" y1="${padT + innerH}" x2="${w - padR}" y2="${padT + innerH}" stroke="#cbd5e1"/>
      <text x="4" y="${padT + 4}" font-size="10" fill="#64748b">100%</text>
      <text x="10" y="${padT + innerH / 2 + 4}" font-size="10" fill="#64748b">50%</text>
      <text x="16" y="${padT + innerH + 4}" font-size="10" fill="#64748b">0%</text>
      <polygon points="${areaPoints}" fill="url(#availGrad)" />
      <polyline points="${polyPoints}" fill="none" stroke="#0f766e" stroke-width="2.4" stroke-linejoin="round" stroke-linecap="round"/>
      <circle cx="${latest.x}" cy="${latest.y}" r="4" fill="#0f766e" stroke="#ffffff" stroke-width="1.5"/>
    </svg>
  `;
}

function renderHealthChart(history) {
  const wrap = document.getElementById('healthChartWrap');
  const pts = (history || []).filter((p) => typeof p.free_heap_kb === 'number').slice(-60);
  if (pts.length === 0) {
    document.getElementById('heapCurrentBadge').textContent = '— KB';
    wrap.innerHTML = '<div class="muted" style="padding:18px">Connect ESP32 (USB COM or Wi-Fi) to stream heap memory &amp; RSSI trends.</div>';
    return;
  }

  const w = 520;
  const h = 150;
  const padL = 42;
  const padR = 12;
  const padT = 12;
  const padB = 22;
  const innerW = w - padL - padR;
  const innerH = h - padT - padB;

  const vals = pts.map((p) => p.free_heap_kb);
  const minVal = Math.max(0, Math.floor(Math.min(...vals) - 10));
  const maxVal = Math.ceil(Math.max(...vals) + 10);
  const span = Math.max(10, maxVal - minVal);

  const coords = pts.map((p, idx) => {
    const x = pts.length === 1 ? padL + innerW / 2 : padL + (idx / (pts.length - 1)) * innerW;
    const y = padT + innerH - ((p.free_heap_kb - minVal) / span) * innerH;
    return { x: Number(x.toFixed(1)), y: Number(y.toFixed(1)), val: p.free_heap_kb };
  });

  const polyPoints = coords.map((c) => `${c.x},${c.y}`).join(' ');
  const latest = coords[coords.length - 1];
  const latestRssi = pts[pts.length - 1].wifi_rssi;
  document.getElementById('heapCurrentBadge').textContent = `${latest.val.toFixed(1)} KB`;
  document.getElementById('healthChartMeta').textContent =
    latestRssi != null ? `Free Heap: ${latest.val.toFixed(1)} KB · Wi-Fi RSSI: ${latestRssi} dBm` : `Free Heap: ${latest.val.toFixed(1)} KB`;

  wrap.innerHTML = `
    <svg viewBox="0 0 ${w} ${h}" preserveAspectRatio="none" aria-label="Heap memory trend chart">
      <line x1="${padL}" y1="${padT}" x2="${w - padR}" y2="${padT}" stroke="#e2e8f0" stroke-dasharray="3 3"/>
      <line x1="${padL}" y1="${padT + innerH}" x2="${w - padR}" y2="${padT + innerH}" stroke="#cbd5e1"/>
      <text x="4" y="${padT + 4}" font-size="10" fill="#64748b">${maxVal}K</text>
      <text x="4" y="${padT + innerH + 4}" font-size="10" fill="#64748b">${minVal}K</text>
      <polyline points="${polyPoints}" fill="none" stroke="#1d4ed8" stroke-width="2.4" stroke-linejoin="round" stroke-linecap="round"/>
      <circle cx="${latest.x}" cy="${latest.y}" r="4" fill="#1d4ed8" stroke="#ffffff" stroke-width="1.5"/>
    </svg>
  `;
}

function renderLogs(data) {
  const tBox = document.getElementById('telemetryLogBox');
  const dBox = document.getElementById('debugLogBox');
  const tLogs = data.telemetry_logs || [];
  const dLogs = data.debug_logs || [];

  tBox.textContent = tLogs.length
    ? tLogs.map((e) => `[${fmtTime(e.at)}] [${e.source}] ${e.text}`).join('\n')
    : 'No telemetry packets yet.';
  dBox.textContent = dLogs.length
    ? dLogs.map((e) => `[${fmtTime(e.at)}] [${e.source}] ${e.text}`).join('\n')
    : 'No debug messages yet.';
}

function renderPortsDropdown(ports, activePort) {
  state.ports = ports || [];
  const sel = document.getElementById('comPortSelect');
  const prev = sel.value;
  const opts = ['<option value="AUTO">Auto-detect ESP32 COM Port</option>'];
  for (const p of state.ports) {
    const tag = p.is_esp32_likely ? '[ESP32] ' : '';
    const vidPid = p.vid ? ` (${p.vid}${p.pid ? ':' + p.pid : ''})` : '';
    opts.push(`<option value="${esc(p.port)}">${esc(tag + p.port + ' — ' + p.description + vidPid)}</option>`);
  }
  sel.innerHTML = opts.join('');
  if (activePort && state.ports.some((p) => p.port === activePort)) {
    sel.value = activePort;
  } else if (prev && (prev === 'AUTO' || state.ports.some((p) => p.port === prev))) {
    sel.value = prev;
  }

  const espPorts = state.ports.filter((p) => p.is_esp32_likely);
  const hint = document.getElementById('portDetectionHint');
  if (espPorts.length > 0) {
    hint.textContent = `Auto-detected ESP32 adapter: ${espPorts
      .map((p) => `${p.port} (${p.reason || p.description})`)
      .join(', ')}`;
  } else if (state.ports.length > 0) {
    hint.textContent = `Detected COM port(s): ${state.ports.map((p) => p.port).join(', ')}`;
  } else {
    hint.textContent = 'No COM ports detected. Connect ESP32 via USB cable and click Refresh.';
  }
}

function renderConnection(data) {
  const { serial, wifi, telemetry, server_info, active_session, last_unknown_card } = data;
  const serialPill = document.getElementById('serialStatePill');
  const wifiPill = document.getElementById('wifiStatePill');
  const freshnessPill = document.getElementById('freshnessPill');
  const freshnessText = document.getElementById('freshnessText');
  const sidebarDot = document.getElementById('sidebarDot');
  const sidebarLabel = document.getElementById('sidebarConnLabel');
  const sidebarMeta = document.getElementById('sidebarConnMeta');

  // Serial UI controls
  document.getElementById('connectComBtn').classList.toggle('hidden', serial.connected);
  document.getElementById('disconnectComBtn').classList.toggle('hidden', !serial.connected);
  document.getElementById('autoReconnectChk').checked = Boolean(serial.auto_reconnect);
  if (serial.baud_rate) {
    document.getElementById('baudSelect').value = String(serial.baud_rate);
  }

  if (serial.connected) {
    serialPill.className = serial.timeout_warning ? 'pill pill-amber' : 'pill pill-green';
    serialPill.textContent = serial.timeout_warning
      ? `USB: ${serial.port} (No Data ${serial.silence_sec ?? 0}s)`
      : `USB: ${serial.port} @ ${serial.baud_rate}`;
  } else if (serial.state === 'reconnecting') {
    serialPill.className = 'pill pill-amber';
    serialPill.textContent = 'USB: Reconnecting...';
  } else if (serial.occupied) {
    serialPill.className = 'pill pill-rose';
    serialPill.textContent = 'USB: Port Occupied';
  } else if (serial.state === 'error') {
    serialPill.className = 'pill pill-rose';
    serialPill.textContent = 'USB: Error';
  } else {
    serialPill.className = 'pill pill-slate';
    serialPill.textContent = 'USB: Disconnected';
  }

  if (wifi.wifi_http_online) {
    wifiPill.className = 'pill pill-green';
    wifiPill.textContent = `Wi-Fi: Online (${wifi.last_esp_ip || 'LAN'})`;
  } else if (wifi.discovery_active) {
    wifiPill.className = 'pill pill-blue';
    wifiPill.textContent = `Wi-Fi: UDP ${wifi.discovery_port} Ready`;
  } else {
    wifiPill.className = 'pill pill-slate';
    wifiPill.textContent = 'Wi-Fi: Standby';
  }

  // Freshness & overall status indicator
  const anyConnected = serial.connected || wifi.wifi_http_online;
  if (serial.occupied || serial.state === 'error') {
    freshnessPill.className = 'conn-pill error';
    freshnessText.textContent = serial.occupied ? 'COM Port Busy' : 'Serial Error';
    sidebarDot.className = 'status-indicator warn';
    sidebarLabel.textContent = serial.occupied ? 'Port Occupied' : 'Serial Error';
    sidebarMeta.textContent = serial.error || 'Check USB connection';
  } else if (telemetry.stale && telemetry.last_received_at) {
    freshnessPill.className = 'conn-pill stale';
    freshnessText.textContent = `Outdated (${telemetry.data_age_sec}s ago)`;
    sidebarDot.className = 'status-indicator warn';
    sidebarLabel.textContent = 'Data Stale';
    sidebarMeta.textContent = `Last update ${fmtTime(telemetry.last_received_at)}`;
  } else if (anyConnected) {
    freshnessPill.className = 'conn-pill online';
    const via = serial.connected && wifi.wifi_http_online
      ? `${serial.port} + Wi-Fi`
      : serial.connected
      ? `USB ${serial.port}`
      : `Wi-Fi ${wifi.last_esp_ip || 'LAN'}`;
    freshnessText.textContent = `Live · ${via}`;
    sidebarDot.className = 'status-indicator online';
    sidebarLabel.textContent = `Live (${via})`;
    sidebarMeta.textContent = `Last packet ${fmtTime(telemetry.last_received_at)}`;
  } else {
    freshnessPill.className = 'conn-pill';
    freshnessText.textContent = `Ready · Port ${server_info.port}`;
    sidebarDot.className = 'status-indicator';
    sidebarLabel.textContent = 'Disconnected';
    sidebarMeta.textContent = `Connect USB COM or Wi-Fi`;
  }

  // Warnings banner (port occupied, USB lost, read timeout, stale data)
  const warnBanner = document.getElementById('warningBanner');
  const warnTitle = document.getElementById('warningTitle');
  const warnMsg = document.getElementById('warningMessage');
  if (serial.error) {
    warnBanner.classList.remove('hidden');
    warnBanner.classList.toggle('danger', serial.occupied || serial.state === 'error');
    warnTitle.textContent = serial.occupied ? 'COM Port In Use:' : 'USB Serial Warning:';
    warnMsg.textContent = serial.error;
  } else if (serial.timeout_warning) {
    warnBanner.classList.remove('hidden', 'danger');
    warnTitle.textContent = 'Communication Timeout:';
    warnMsg.textContent = `No data received on ${serial.port} for ${serial.silence_sec}s. Verify baud rate (${serial.baud_rate}) or ESP32 power.`;
  } else if (telemetry.stale) {
    warnBanner.classList.remove('hidden', 'danger');
    warnTitle.textContent = 'Outdated Data:';
    warnMsg.textContent = `Last telemetry arrived ${telemetry.data_age_sec}s ago (threshold ${server_info.stale_timeout_sec}s).`;
  } else {
    warnBanner.classList.add('hidden');
  }

  // Counters & hardware mini-stats
  document.getElementById('packetCounters').textContent =
    `Valid: ${telemetry.valid_packets} · Invalid: ${telemetry.invalid_packets} · Corrupted: ${telemetry.corrupted_packets}`;

  document.getElementById('lastRxMeta').textContent = telemetry.last_received_at
    ? `Last received: ${fmtDateTime(telemetry.last_received_at)} via ${telemetry.source || 'ESP32'}`
    : 'Last telemetry received: Waiting for ESP32 USB Serial or Wi-Fi data';

  const heapKb = typeof telemetry.free_heap === 'number' ? `${(telemetry.free_heap / 1024).toFixed(1)} KB` : '—';
  const rfidLabel = telemetry.rfid_ok === true ? 'OK' : telemetry.rfid_ok === false ? 'CHECK WIRING' : '—';
  document.getElementById('hwChipSummary').textContent = `Heap: ${heapKb} · RFID: ${rfidLabel}`;

  document.getElementById('wifiStatsGrid').innerHTML = `
    <div class="mini-stat">
      <div class="mini-stat-label">Wi-Fi Link</div>
      <div class="mini-stat-value">${telemetry.wifi_connected ? `Connected (${esc(telemetry.wifi_ip || 'LAN')})` : 'Disconnected'}</div>
    </div>
    <div class="mini-stat">
      <div class="mini-stat-label">Signal RSSI</div>
      <div class="mini-stat-value">${telemetry.wifi_rssi != null ? `${telemetry.wifi_rssi} dBm` : '—'}</div>
    </div>
    <div class="mini-stat">
      <div class="mini-stat-label">RFID Reader</div>
      <div class="mini-stat-value">${rfidLabel}</div>
    </div>
    <div class="mini-stat">
      <div class="mini-stat-label">ESP32 Uptime</div>
      <div class="mini-stat-value">${fmtUptime(telemetry.uptime_ms)}</div>
    </div>
  `;

  // Unknown card alert
  const unknownBanner = document.getElementById('unknownCardBanner');
  const useW = document.getElementById('useUnknownForWorkerBtn');
  const useA = document.getElementById('useUnknownForAssignBtn');
  if (last_unknown_card && last_unknown_card.uid) {
    unknownBanner.classList.remove('hidden');
    document.getElementById('unknownCardUid').textContent = last_unknown_card.uid;
    document.getElementById('unknownCardTime').textContent = `(${fmtTime(last_unknown_card.scanned_at)})`;
    useW.classList.remove('hidden');
    useA.classList.remove('hidden');
  } else {
    unknownBanner.classList.add('hidden');
    useW.classList.add('hidden');
    useA.classList.add('hidden');
  }

  // Active session banner
  const sessionBanner = document.getElementById('activeSessionBanner');
  if (active_session && active_session.active) {
    sessionBanner.classList.remove('hidden');
    document.getElementById('sessionWorkerName').textContent = active_session.worker_name;
    document.getElementById('sessionWorkerMeta').textContent = ` · ${
      active_session.employee_code || 'No Code'
    } · Card ${active_session.card_uid}`;
    state.sessionExpiresAtMs = Date.parse(active_session.expires_at) || Date.now() + 120000;
    updateCountdownDisplay();
  } else {
    sessionBanner.classList.add('hidden');
    state.sessionExpiresAtMs = 0;
  }

  // LAN URLs modal box (no secrets!)
  const lanList = (server_info.lan_ips || []).length
    ? server_info.lan_ips.map((ip) => `<div>Mobile / LAN URL: <code class="mono">http://${esc(ip)}:${server_info.port}</code></div>`).join('')
    : '';
  document.getElementById('lanInfoBox').innerHTML = `
    <div><strong>Localhost Dashboard:</strong> <code class="mono">http://localhost:${server_info.port}</code></div>
    ${lanList}
    <div><strong>Wi-Fi UDP Discovery Port:</strong> ${server_info.discovery_port} · <strong>Default USB Baud:</strong> ${server_info.default_baud_rate}</div>
  `;

  renderLogs(data);
}

function updateCountdownDisplay() {
  if (!state.sessionExpiresAtMs) return;
  const rem = Math.max(0, Math.ceil((state.sessionExpiresAtMs - Date.now()) / 1000));
  document.getElementById('sessionCountdown').textContent = `${rem}s left`;
  if (rem === 0) fetchDashboard();
}

function renderDashboard(data) {
  const { stats, slots, assignments, transactions, telemetry, history } = data;
  const refreshTime = fmtTime(telemetry.last_received_at || new Date().toISOString());
  const refreshStr = `Status refreshed ${refreshTime}.`;
  const commStr = telemetry.last_received_at
    ? `Last communication: ${fmtDateTime(telemetry.last_received_at)} (${telemetry.source || 'ESP32'})`
    : 'Last communication: Waiting for USB Serial or Wi-Fi telemetry (showing stored state)';

  document.getElementById('dashRefreshMeta').textContent = refreshStr;
  document.getElementById('dashCommMeta').textContent = commStr;
  document.getElementById('toolStatusRefreshMeta').textContent = refreshStr;
  document.getElementById('toolStatusCommMeta').textContent = commStr;

  document.getElementById('kpiGrid').innerHTML = `
    <div class="kpi-card">
      <div class="kpi-label">Physical Availability</div>
      <div class="kpi-value">${stats.availability_pct.toFixed(1)}%</div>
      <div class="kpi-sub">${stats.present_count} Present · ${stats.removed_count} Removed (${stats.total_slots} slots)</div>
    </div>
    <div class="kpi-card">
      <div class="kpi-label">Registered Tools</div>
      <div class="kpi-value">${stats.registered_tools} / ${stats.total_slots}</div>
      <div class="kpi-sub">${stats.unassigned_slots} unassigned slot · Relay ${telemetry.relay_on ? 'ON' : 'OFF'}</div>
    </div>
    <div class="kpi-card">
      <div class="kpi-label">Workers &amp; RFID Cards</div>
      <div class="kpi-value">${stats.active_workers} / ${stats.total_workers}</div>
      <div class="kpi-sub">${stats.active_cards} active RFID card assignments</div>
    </div>
    <div class="kpi-card">
      <div class="kpi-label">Transaction History</div>
      <div class="kpi-value">${stats.total_transactions}</div>
      <div class="kpi-sub">Gen #${telemetry.generation ?? 0} · ${telemetry.all_ready ? '10/10 ready' : 'Monitoring'}</div>
    </div>
  `;

  renderAvailabilityChart(history);
  renderHealthChart(history);

  const dashQuery = document.getElementById('dashAvailabilitySearch').value;
  document.getElementById('dashAvailabilityBody').innerHTML = availabilityRowsHtml(slots, dashQuery, 'ALL', false);

  document.getElementById('dashAssignmentsBody').innerHTML = assignments.length
    ? assignments
        .map(
          (a) => `
      <tr>
        <td><strong>${esc(a.worker_name || 'Unlinked')}</strong></td>
        <td class="mono">${esc(a.employee_code || '—')}</td>
        <td class="mono">${esc(a.card_uid)}</td>
        <td>${statusPill(a.card_status === 'Active' && a.worker_status === 'Active' ? 'Active' : a.card_status)}</td>
        <td><button class="btn-soft-teal" data-sim-uid="${esc(a.card_uid)}" type="button">Scan</button></td>
      </tr>`
        )
        .join('')
    : '<tr><td colspan="5" class="muted">No RFID cards assigned yet.</td></tr>';

  const recentTx = transactions.slice(0, 7);
  document.getElementById('dashRecentTxBody').innerHTML = recentTx.length
    ? recentTx
        .map(
          (t) => `
      <tr>
        <td>${fmtTime(t.created_at)}</td>
        <td>${eventPill(t.event_type, t.authorized)}</td>
        <td>${t.tool_name ? `${esc(t.tool_name)} (S${t.slot_number})` : 'Cabinet'}</td>
        <td>${esc(t.worker_name || '—')}</td>
      </tr>`
        )
        .join('')
    : '<tr><td colspan="4" class="muted">No transactions recorded yet.</td></tr>';
}

function renderToolStatusAndInventory(data) {
  const { slots } = data;
  const query = document.getElementById('availabilitySearch').value;
  const filterMode = document.getElementById('slotFilterSelect').value;
  document.getElementById('availabilityBody').innerHTML = availabilityRowsHtml(slots, query, filterMode, true);

  const invSearch = document.getElementById('inventorySearch').value.trim().toLowerCase();
  const registered = slots
    .filter((s) => s.is_assigned === 1)
    .sort((a, b) => b.slot_number - a.slot_number)
    .filter((s) => {
      if (!invSearch) return true;
      return `${s.tool_name} ${s.tool_code} slot ${s.slot_number} ${s.gpio_pin}`.toLowerCase().includes(invSearch);
    });

  document.getElementById('inventoryBody').innerHTML = registered.length
    ? registered
        .map(
          (s) => `
      <tr>
        <td>${
          s.photo_url
            ? `<img class="tool-thumb" src="${esc(s.photo_url)}" alt="${esc(s.tool_name)}" />`
            : '<div class="tool-thumb-placeholder">—</div>'
        }</td>
        <td class="tool-name-cell">${esc(s.tool_name)}</td>
        <td>${esc(s.tool_code || '—')}</td>
        <td>Slot ${s.slot_number}</td>
        <td>${s.gpio_pin}</td>
        <td>${statusPill(s.status)}</td>
        <td>
          <div class="action-group">
            <button class="btn-soft-teal" data-photo-slot="${s.slot_number}" type="button">Photo</button>
            <button class="btn-soft-teal" data-edit-slot="${s.slot_number}" type="button">Edit</button>
            <button class="btn-soft-rose" data-remove-slot="${s.slot_number}" type="button">Remove</button>
          </div>
        </td>
      </tr>`
        )
        .join('')
    : '<tr><td colspan="7" class="muted">No registered tools match your search.</td></tr>';
}

function renderTransactions(data) {
  const q = document.getElementById('txSearch').value.trim().toLowerCase();
  const evFilter = document.getElementById('txEventFilter').value;

  const csvUrl = new URL('/api/transactions/export.csv', window.location.origin);
  if (q) csvUrl.searchParams.set('search', q);
  if (evFilter && evFilter !== 'ALL') csvUrl.searchParams.set('event_type', evFilter);
  document.getElementById('exportCsvLink').href = csvUrl.pathname + csvUrl.search;

  const items = data.transactions.filter((t) => {
    if (evFilter !== 'ALL' && t.event_type !== evFilter) return false;
    if (!q) return true;
    return [t.event_type, t.tool_name, t.tool_code, t.worker_name, t.employee_code, t.card_uid, t.details, t.source]
      .join(' ')
      .toLowerCase()
      .includes(q);
  });

  document.getElementById('transactionsBody').innerHTML = items.length
    ? items
        .map(
          (t) => `
      <tr>
        <td>${fmtDateTime(t.created_at)}</td>
        <td>${eventPill(t.event_type, t.authorized)}</td>
        <td>${
          t.slot_number
            ? `<strong>${esc(t.tool_name || `Slot ${t.slot_number}`)}</strong> <span class="muted">(Slot ${t.slot_number}, GPIO ${t.gpio_pin ?? '—'})</span>`
            : '<span class="muted">Cabinet Lock</span>'
        }</td>
        <td>${esc(t.worker_name || '—')}</td>
        <td class="mono">${esc(t.employee_code || '—')}</td>
        <td class="mono">${esc(t.card_uid || '—')}</td>
        <td><span class="pill pill-slate">${esc(t.source)}</span></td>
        <td class="muted">${esc(t.details || '—')}</td>
      </tr>`
        )
        .join('')
    : '<tr><td colspan="8" class="muted">No matching transactions found.</td></tr>';
}

function renderWorkersAndAssignments(data) {
  const { workers, assignments } = data;

  const recent = [...workers].sort((a, b) => b.id - a.id).slice(0, 6);
  document.getElementById('recentWorkersBody').innerHTML = recent
    .map((w) => {
      const cardText = w.cards.length ? w.cards.map((c) => c.card_uid).join(', ') : 'Unassigned';
      return `
        <tr>
          <td><strong>${esc(w.name)}</strong></td>
          <td class="mono">${esc(w.employee_code)}</td>
          <td class="mono">${esc(cardText)}</td>
          <td>${statusPill(w.status)}</td>
        </tr>`;
    })
    .join('');

  const select = document.getElementById('assignWorkerSelect');
  const prevVal = select.value;
  select.innerHTML = workers
    .map((w) => {
      const suffix = w.cards.length ? ` · Current: ${w.cards.map((c) => c.card_uid).join(', ')}` : ' · No card';
      return `<option value="${w.id}">${esc(w.name)} (${esc(w.employee_code)})${esc(suffix)}</option>`;
    })
    .join('');
  if (prevVal && workers.some((w) => String(w.id) === prevVal)) {
    select.value = prevVal;
  }

  const unassigned = workers.filter((w) => w.cards.length === 0);
  document.getElementById('unassignedWorkersBody').innerHTML = unassigned.length
    ? unassigned
        .map(
          (w) => `
      <tr>
        <td><strong>${esc(w.name)}</strong></td>
        <td class="mono">${esc(w.employee_code)}</td>
        <td>${statusPill(w.status)}</td>
        <td><button class="btn-soft-teal" data-select-assign-worker="${w.id}" type="button">Select</button></td>
      </tr>`
        )
        .join('')
    : '<tr><td colspan="4" class="muted">All workers currently have an RFID card assigned.</td></tr>';

  const quickPillsHtml = assignments.length
    ? assignments
        .map(
          (a) =>
            `<button class="btn-soft-teal mono" data-sim-uid="${esc(a.card_uid)}" type="button">${esc(
              a.card_uid
            )} · ${esc(a.worker_name || 'Unlinked')}</button>`
        )
        .join('')
    : '<span class="muted">No assigned cards</span>';
  document.getElementById('quickSimCardPills').innerHTML = quickPillsHtml;
  document.getElementById('modalQuickCards').innerHTML = quickPillsHtml;

  const wq = document.getElementById('workerSearch').value.trim().toLowerCase();
  const ws = document.getElementById('workerStatusFilter').value;
  const filteredWorkers = workers.filter((w) => {
    if (ws !== 'ALL' && w.status !== ws) return false;
    if (!wq) return true;
    const cardStr = w.cards.map((c) => c.card_uid).join(' ');
    return `${w.name} ${w.employee_code} ${w.department} ${w.role} ${cardStr}`.toLowerCase().includes(wq);
  });

  document.getElementById('workerDirectoryBody').innerHTML = filteredWorkers.length
    ? filteredWorkers
        .map((w) => {
          const cardsHtml = w.cards.length
            ? w.cards
                .map((c) => `<span class="pill ${c.status === 'Active' ? 'pill-blue' : 'pill-rose'} mono">${esc(c.card_uid)}</span>`)
                .join(' ')
            : '<span class="muted">Unassigned</span>';
          const toggleLabel = w.status === 'Active' ? 'Deactivate' : 'Activate';
          return `
        <tr>
          <td>
            <div class="worker-chip">
              <span class="avatar-circle">${esc(initials(w.name))}</span>
              <div>
                <strong>${esc(w.name)}</strong>
                ${w.phone ? `<div class="muted" style="font-size:11.5px">${esc(w.phone)}</div>` : ''}
              </div>
            </div>
          </td>
          <td class="mono">${esc(w.employee_code)}</td>
          <td>${esc(w.department)} · <span class="muted">${esc(w.role)}</span></td>
          <td>${cardsHtml}</td>
          <td>${statusPill(w.status)}</td>
          <td>${fmtDateTime(w.last_access_at)}</td>
          <td>
            <div class="action-group">
              <button class="btn-soft-teal" data-edit-worker="${w.id}" type="button">Edit</button>
              <button class="btn-soft-teal" data-assign-worker="${w.id}" type="button">Assign Card</button>
              <button class="btn-outline-sm" data-toggle-worker="${w.id}" type="button">${toggleLabel}</button>
              <button class="btn-soft-rose" data-delete-worker="${w.id}" type="button">Remove</button>
            </div>
          </td>
        </tr>`;
        })
        .join('')
    : '<tr><td colspan="7" class="muted">No matching workers found.</td></tr>';

  const aq = document.getElementById('assignmentSearch').value.trim().toLowerCase();
  const filteredAssignments = assignments.filter((a) => {
    if (!aq) return true;
    return `${a.worker_name} ${a.employee_code} ${a.card_uid} ${a.label} ${a.card_status}`.toLowerCase().includes(aq);
  });

  document.getElementById('assignViewAssignmentsBody').innerHTML = assignments.length
    ? assignments
        .map(
          (a) => `
      <tr>
        <td><strong>${esc(a.worker_name || 'Unlinked')}</strong></td>
        <td class="mono">${esc(a.employee_code || '—')}</td>
        <td class="mono"><strong>${esc(a.card_uid)}</strong></td>
        <td>${esc(a.label)}</td>
        <td>${statusPill(a.card_status)}</td>
        <td>${statusPill(a.worker_status || 'Inactive')}</td>
        <td>${fmtDateTime(a.assigned_at)}</td>
        <td>
          <div class="action-group">
            <button class="btn-soft-teal" data-sim-uid="${esc(a.card_uid)}" type="button">Test Scan</button>
            <button class="btn-outline-sm" data-toggle-card="${a.id}" type="button">${a.card_status === 'Active' ? 'Revoke' : 'Activate'}</button>
            <button class="btn-soft-rose" data-unassign-card="${a.id}" type="button">Unassign</button>
          </div>
        </td>
      </tr>`
        )
        .join('')
    : '<tr><td colspan="8" class="muted">No RFID cards assigned.</td></tr>';

  document.getElementById('assignmentsBody').innerHTML = filteredAssignments.length
    ? filteredAssignments
        .map(
          (a) => `
      <tr>
        <td>
          <div class="worker-chip">
            <span class="avatar-circle">${esc(initials(a.worker_name || '?'))}</span>
            <div>
              <strong>${esc(a.worker_name || 'Unlinked')}</strong>
              <div class="muted" style="font-size:11.5px">${esc(a.department || '')}</div>
            </div>
          </div>
        </td>
        <td class="mono">${esc(a.employee_code || '—')}</td>
        <td class="mono"><strong>${esc(a.card_uid)}</strong></td>
        <td>${esc(a.label)}</td>
        <td>${statusPill(a.card_status === 'Active' && a.worker_status === 'Active' ? 'Active' : a.card_status)}</td>
        <td>${fmtDateTime(a.last_used_at)}</td>
        <td>
          <div class="action-group">
            <button class="btn-soft-teal" data-sim-uid="${esc(a.card_uid)}" type="button">Test Scan</button>
            <button class="btn-outline-sm" data-toggle-card="${a.id}" type="button">${a.card_status === 'Active' ? 'Revoke' : 'Activate'}</button>
            <button class="btn-soft-rose" data-unassign-card="${a.id}" type="button">Remove</button>
          </div>
        </td>
      </tr>`
        )
        .join('')
    : '<tr><td colspan="7" class="muted">No matching card assignments found.</td></tr>';
}

function renderAll() {
  if (!state.data) return;
  renderConnection(state.data);
  renderDashboard(state.data);
  renderToolStatusAndInventory(state.data);
  renderTransactions(state.data);
  renderWorkersAndAssignments(state.data);
}

async function fetchDashboard() {
  try {
    state.data = await apiJson('/api/dashboard');
    renderAll();
  } catch (err) {
    showToast(`Refresh failed: ${err.message}`);
  }
}

async function refreshPorts() {
  try {
    const res = await apiJson('/api/ports');
    renderPortsDropdown(res.ports, res.serial?.port);
  } catch (err) {
    showToast(`COM scan failed: ${err.message}`);
  }
}

function openToolModal(slotNumber) {
  const { slots, server_info } = state.data;
  const slotSel = document.getElementById('mSlotNumber');
  const gpioSel = document.getElementById('mGpioPin');

  slotSel.innerHTML = slots
    .map((s) => `<option value="${s.slot_number}">Slot ${s.slot_number} (${esc(s.is_assigned ? s.tool_name : 'Unassigned')})</option>`)
    .join('');

  gpioSel.innerHTML = server_info.supported_gpio_pins.map((pin) => `<option value="${pin}">GPIO ${pin}</option>`).join('');

  const targetSlot =
    slots.find((s) => s.slot_number === Number(slotNumber)) || slots.find((s) => s.is_assigned === 0) || slots[0];

  slotSel.value = String(targetSlot.slot_number);
  gpioSel.value = String(targetSlot.gpio_pin);
  document.getElementById('mToolName').value = targetSlot.is_assigned === 1 ? targetSlot.tool_name : '';
  document.getElementById('mToolCode').value = targetSlot.tool_code || '';
  document.getElementById('mToolStatus').value = targetSlot.status === 'Unassigned' ? 'Active' : targetSlot.status;
  document.getElementById('toolModalTitle').textContent =
    targetSlot.is_assigned === 1 ? `Edit Slot ${targetSlot.slot_number}` : `Assign Tool to Slot ${targetSlot.slot_number}`;
  document.getElementById('toolModal').classList.remove('hidden');
}

function openPhotoModal(slotNumber) {
  const slot = state.data.slots.find((s) => s.slot_number === Number(slotNumber));
  if (!slot) return;
  state.photoSlotNumber = slot.slot_number;
  document.getElementById('photoModalTitle').textContent = `Photo · ${slot.tool_name} (Slot ${slot.slot_number})`;
  document.getElementById('photoFileInput').value = '';
  const wrap = document.getElementById('photoPreviewWrap');
  wrap.innerHTML = slot.photo_url
    ? `<img src="${esc(slot.photo_url)}" alt="${esc(slot.tool_name)}" />`
    : '<span class="muted">No photo uploaded yet</span>';
  document.getElementById('photoModal').classList.remove('hidden');
}

function openWorkerModal(workerId) {
  const w = state.data.workers.find((x) => x.id === Number(workerId));
  if (!w) return;
  document.getElementById('ewId').value = w.id;
  document.getElementById('ewName').value = w.name;
  document.getElementById('ewCode').value = w.employee_code;
  document.getElementById('ewDept').value = w.department;
  document.getElementById('ewRole').value = w.role;
  document.getElementById('ewPhone').value = w.phone || '';
  document.getElementById('ewStatus').value = w.status;
  document.getElementById('workerModal').classList.remove('hidden');
}

async function simulateRfid(uid) {
  try {
    const res = await apiJson('/api/simulate/rfid', {
      method: 'POST',
      body: JSON.stringify({ uid })
    });
    if (res.allowed) {
      showToast(`Access granted: ${res.worker_name} (${res.employee_code})`);
    } else {
      showToast(`Access denied (${res.uid}): ${res.reason}`);
    }
    await fetchDashboard();
  } catch (err) {
    showToast(err.message);
  }
}

function wireEvents() {
  document.getElementById('mobileMenuBtn').addEventListener('click', () => {
    document.getElementById('sidebar').classList.toggle('open');
  });

  document.querySelectorAll('.nav-item').forEach((btn) => {
    btn.addEventListener('click', () => switchView(btn.dataset.view));
  });
  document.querySelectorAll('[data-jump]').forEach((btn) => {
    btn.addEventListener('click', () => switchView(btn.dataset.jump));
  });
  document.getElementById('quickAddWorkerBtn').addEventListener('click', () => {
    switchView('add-worker');
    document.getElementById('wName').focus();
  });
  document.getElementById('quickSimBtn').addEventListener('click', () => {
    document.getElementById('simModal').classList.remove('hidden');
  });
  document.getElementById('openSimModalBtn').addEventListener('click', () => {
    document.getElementById('simModal').classList.remove('hidden');
  });

  document.querySelectorAll('[data-close-modal]').forEach((btn) => {
    btn.addEventListener('click', () => {
      document.getElementById(btn.dataset.closeModal).classList.add('hidden');
    });
  });

  // USB COM port manager events
  document.getElementById('refreshPortsBtn').addEventListener('click', async () => {
    await refreshPorts();
    showToast(`Detected ${state.ports.length} COM port(s)`);
  });

  document.getElementById('connectComBtn').addEventListener('click', async () => {
    try {
      const res = await apiJson('/api/serial/connect', {
        method: 'POST',
        body: JSON.stringify({
          port: document.getElementById('comPortSelect').value,
          baud_rate: Number(document.getElementById('baudSelect').value),
          auto_reconnect: document.getElementById('autoReconnectChk').checked,
          configure_wifi_url: document.getElementById('cfgWifiOverUsbChk').checked
        })
      });
      showToast(`Connected USB ${res.serial.port} @ ${res.serial.baud_rate}`);
      await fetchDashboard();
    } catch (err) {
      showToast(err.message);
      await fetchDashboard();
    }
  });

  document.getElementById('disconnectComBtn').addEventListener('click', async () => {
    await apiJson('/api/serial/disconnect', { method: 'POST', body: '{}' });
    showToast('USB Serial disconnected');
    await fetchDashboard();
  });

  document.getElementById('autoReconnectChk').addEventListener('change', async (e) => {
    await apiJson('/api/serial/auto-reconnect', {
      method: 'POST',
      body: JSON.stringify({ enabled: e.target.checked })
    });
  });

  document.getElementById('toggleLogsBtn').addEventListener('click', () => {
    document.getElementById('logsDrawer').classList.toggle('hidden');
  });

  const sendUsbCmd = async () => {
    const input = document.getElementById('usbCmdInput');
    const cmd = input.value.trim();
    if (!cmd) return;
    try {
      await apiJson('/api/serial/send', { method: 'POST', body: JSON.stringify({ command: cmd }) });
      input.value = '';
      showToast('Sent USB command');
    } catch (err) {
      showToast(err.message);
    }
  };
  document.getElementById('sendUsbCmdBtn').addEventListener('click', sendUsbCmd);
  document.getElementById('usbCmdInput').addEventListener('keydown', (e) => {
    if (e.key === 'Enter') {
      e.preventDefault();
      sendUsbCmd();
    }
  });

  // Search & filter bindings
  [
    'dashAvailabilitySearch',
    'availabilitySearch',
    'slotFilterSelect',
    'inventorySearch',
    'txSearch',
    'txEventFilter',
    'workerSearch',
    'workerStatusFilter',
    'assignmentSearch'
  ].forEach((id) => {
    const el = document.getElementById(id);
    el.addEventListener('input', renderAll);
    el.addEventListener('change', renderAll);
  });

  document.getElementById('assignUnknownCardBtn').addEventListener('click', () => {
    if (!state.data?.last_unknown_card) return;
    document.getElementById('assignCardUid').value = state.data.last_unknown_card.uid;
    switchView('assign-rfid');
  });
  document.getElementById('useUnknownForWorkerBtn').addEventListener('click', () => {
    if (state.data?.last_unknown_card) document.getElementById('wCardUid').value = state.data.last_unknown_card.uid;
  });
  document.getElementById('useUnknownForAssignBtn').addEventListener('click', () => {
    if (state.data?.last_unknown_card) document.getElementById('assignCardUid').value = state.data.last_unknown_card.uid;
  });

  document.getElementById('endSessionBtn').addEventListener('click', async () => {
    await apiJson('/api/session/end', { method: 'POST', body: '{}' });
    showToast('Cabinet session closed.');
    await fetchDashboard();
  });

  document.getElementById('assignSlotBtn').addEventListener('click', () => openToolModal());
  document.getElementById('mSlotNumber').addEventListener('change', (e) => openToolModal(e.target.value));

  document.getElementById('toolModalForm').addEventListener('submit', async (e) => {
    e.preventDefault();
    const slotNum = document.getElementById('mSlotNumber').value;
    try {
      await apiJson(`/api/tools/${slotNum}`, {
        method: 'PUT',
        body: JSON.stringify({
          tool_name: document.getElementById('mToolName').value,
          tool_code: document.getElementById('mToolCode').value,
          gpio_pin: Number(document.getElementById('mGpioPin').value),
          status: document.getElementById('mToolStatus').value
        })
      });
      document.getElementById('toolModal').classList.add('hidden');
      showToast(`Saved Slot ${slotNum}`);
      await fetchDashboard();
    } catch (err) {
      showToast(err.message);
    }
  });

  document.getElementById('photoFileInput').addEventListener('change', (e) => {
    const file = e.target.files[0];
    if (!file) return;
    const reader = new FileReader();
    reader.onload = () => {
      document.getElementById('photoPreviewWrap').innerHTML = `<img src="${reader.result}" alt="Preview" />`;
    };
    reader.readAsDataURL(file);
  });
  document.getElementById('uploadPhotoBtn').addEventListener('click', async () => {
    const file = document.getElementById('photoFileInput').files[0];
    if (!file || !state.photoSlotNumber) {
      showToast('Select an image file first');
      return;
    }
    const reader = new FileReader();
    reader.onload = async () => {
      try {
        await apiJson(`/api/tools/${state.photoSlotNumber}/photo`, {
          method: 'POST',
          body: JSON.stringify({ dataUrl: reader.result, filename: file.name })
        });
        document.getElementById('photoModal').classList.add('hidden');
        showToast('Tool photo updated');
        await fetchDashboard();
      } catch (err) {
        showToast(err.message);
      }
    };
    reader.readAsDataURL(file);
  });

  document.getElementById('addWorkerForm').addEventListener('submit', async (e) => {
    e.preventDefault();
    const fb = document.getElementById('addWorkerFeedback');
    fb.textContent = '';
    fb.className = 'form-feedback';
    try {
      const res = await apiJson('/api/workers', {
        method: 'POST',
        body: JSON.stringify({
          name: document.getElementById('wName').value,
          employee_code: document.getElementById('wCode').value,
          department: document.getElementById('wDept').value,
          role: document.getElementById('wRole').value,
          phone: document.getElementById('wPhone').value,
          status: document.getElementById('wStatus').value,
          card_uid: document.getElementById('wCardUid').value
        })
      });
      e.target.reset();
      document.getElementById('wDept').value = 'Maintenance';
      document.getElementById('wRole').value = 'Technician';
      fb.textContent = `Worker ${res.worker.name} (${res.worker.employee_code}) added!`;
      fb.classList.add('ok');
      showToast(`Added ${res.worker.name}`);
      await fetchDashboard();
    } catch (err) {
      fb.textContent = err.message;
      fb.classList.add('err');
    }
  });

  document.getElementById('assignCardForm').addEventListener('submit', async (e) => {
    e.preventDefault();
    const fb = document.getElementById('assignCardFeedback');
    fb.textContent = '';
    fb.className = 'form-feedback';
    try {
      const res = await apiJson('/api/cards/assign', {
        method: 'POST',
        body: JSON.stringify({
          worker_id: Number(document.getElementById('assignWorkerSelect').value),
          card_uid: document.getElementById('assignCardUid').value,
          label: document.getElementById('assignCardLabel').value,
          status: document.getElementById('assignCardStatus').value,
          force_reassign: true
        })
      });
      document.getElementById('assignCardUid').value = '';
      fb.textContent = `RFID card ${res.card.card_uid} assigned successfully!`;
      fb.classList.add('ok');
      showToast(`Assigned ${res.card.card_uid}`);
      await fetchDashboard();
    } catch (err) {
      fb.textContent = err.message;
      fb.classList.add('err');
    }
  });

  document.getElementById('workerModalForm').addEventListener('submit', async (e) => {
    e.preventDefault();
    const id = document.getElementById('ewId').value;
    try {
      await apiJson(`/api/workers/${id}`, {
        method: 'PUT',
        body: JSON.stringify({
          name: document.getElementById('ewName').value,
          employee_code: document.getElementById('ewCode').value,
          department: document.getElementById('ewDept').value,
          role: document.getElementById('ewRole').value,
          phone: document.getElementById('ewPhone').value,
          status: document.getElementById('ewStatus').value
        })
      });
      document.getElementById('workerModal').classList.add('hidden');
      showToast('Worker updated');
      await fetchDashboard();
    } catch (err) {
      showToast(err.message);
    }
  });

  document.getElementById('simScanBtn').addEventListener('click', () => {
    simulateRfid(document.getElementById('simCardInput').value);
  });

  document.body.addEventListener('click', async (e) => {
    const btn = e.target.closest('button');
    if (!btn) return;
    try {
      if (btn.dataset.simSlot) {
        await apiJson('/api/simulate/movement', {
          method: 'POST',
          body: JSON.stringify({ slot_number: Number(btn.dataset.simSlot) })
        });
        await fetchDashboard();
      } else if (btn.dataset.photoSlot) {
        openPhotoModal(btn.dataset.photoSlot);
      } else if (btn.dataset.editSlot) {
        openToolModal(btn.dataset.editSlot);
      } else if (btn.dataset.removeSlot) {
        const slot = btn.dataset.removeSlot;
        if (!confirm(`Remove tool registration from Slot ${slot}?`)) return;
        await apiJson(`/api/tools/${slot}`, { method: 'DELETE' });
        showToast(`Slot ${slot} unassigned`);
        await fetchDashboard();
      } else if (btn.dataset.simUid) {
        await simulateRfid(btn.dataset.simUid);
      } else if (btn.dataset.selectAssignWorker) {
        document.getElementById('assignWorkerSelect').value = btn.dataset.selectAssignWorker;
        document.getElementById('assignCardUid').focus();
      } else if (btn.dataset.editWorker) {
        openWorkerModal(btn.dataset.editWorker);
      } else if (btn.dataset.assignWorker) {
        switchView('assign-rfid');
        document.getElementById('assignWorkerSelect').value = btn.dataset.assignWorker;
        document.getElementById('assignCardUid').focus();
      } else if (btn.dataset.toggleWorker) {
        const w = state.data.workers.find((x) => x.id === Number(btn.dataset.toggleWorker));
        if (!w) return;
        const nextStatus = w.status === 'Active' ? 'Inactive' : 'Active';
        await apiJson(`/api/workers/${w.id}`, {
          method: 'PUT',
          body: JSON.stringify({ status: nextStatus })
        });
        showToast(`${w.name} marked ${nextStatus}`);
        await fetchDashboard();
      } else if (btn.dataset.deleteWorker) {
        const w = state.data.workers.find((x) => x.id === Number(btn.dataset.deleteWorker));
        if (!w || !confirm(`Delete worker ${w.name} (${w.employee_code})?`)) return;
        await apiJson(`/api/workers/${w.id}`, { method: 'DELETE' });
        showToast(`Removed ${w.name}`);
        await fetchDashboard();
      } else if (btn.dataset.toggleCard) {
        const card = state.data.assignments.find((x) => x.id === Number(btn.dataset.toggleCard));
        if (!card) return;
        const nextStatus = card.card_status === 'Active' ? 'Revoked' : 'Active';
        await apiJson(`/api/cards/${card.id}`, {
          method: 'PUT',
          body: JSON.stringify({ status: nextStatus })
        });
        showToast(`Card ${card.card_uid} marked ${nextStatus}`);
        await fetchDashboard();
      } else if (btn.dataset.unassignCard) {
        const card = state.data.assignments.find((x) => x.id === Number(btn.dataset.unassignCard));
        if (!card || !confirm(`Unassign RFID card ${card.card_uid}?`)) return;
        await apiJson(`/api/cards/${card.id}`, { method: 'DELETE' });
        showToast(`Unassigned ${card.card_uid}`);
        await fetchDashboard();
      }
    } catch (err) {
      showToast(err.message);
    }
  });
}

function connectLiveStream() {
  const evtSource = new EventSource('/api/events');
  evtSource.addEventListener('refresh', () => {
    fetchDashboard();
  });
  evtSource.addEventListener('log', (evt) => {
    try {
      const payload = JSON.parse(evt.data);
      if (!state.data) return;
      const listKey = payload.channel === 'telemetry' ? 'telemetry_logs' : 'debug_logs';
      if (!Array.isArray(state.data[listKey])) state.data[listKey] = [];
      state.data[listKey].push({ at: payload.at, source: payload.source, text: payload.text });
      if (state.data[listKey].length > 100) state.data[listKey].shift();
      renderLogs(state.data);
    } catch {
      // ignore malformed log event
    }
  });
}

document.addEventListener('DOMContentLoaded', async () => {
  wireEvents();
  await Promise.all([fetchDashboard(), refreshPorts()]);
  connectLiveStream();
  setInterval(updateCountdownDisplay, 1000);
  setInterval(fetchDashboard, 5000);
});
