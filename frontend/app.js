/* AMD Halo Dashboard — Phase 3 frontend (vanilla ES2022, no build step).
 *
 * Contract: docs/openapi.yaml. Decisions: docs/decisions.md
 *   5.1/5.2 (amended by ahd-zml) — snapshots are pushed over SSE
 *        (GET /api/v1/stream, one `snapshot` event per sampler tick); the 3 s
 *        poll survives as the automatic fallback transport. History stays
 *        polled: every 30 s + on window change.
 *   5.3 — API returns bytes + ISO-8601 UTC; the UI formats units/times.
 *   5.4 — per-source result objects {source, ok, stale, error, timestamp, data};
 *        stale responses carry the last good value; HTTP stays 200 on
 *        collector failure, so ok=false means a collector is stale. On the
 *        stream, OFFLINE is driven by the staleness watchdog (no event within
 *        max(3 x tick, 10 s) means the backend is unreachable).
 *   7.3 — vendored Chart.js, CSP-safe: no inline scripts/handlers.
 */
'use strict';

// ── API base ─────────────────────────────────────────────────────────────────
// Default: same-origin /api/v1 (nginx proxies it, decision 7.1/ahd-9cj).
// Override for local demos with ?api=http://host:port — e.g. serve the statics
// from :8021 and point at the backend at http://127.0.0.1:8777. A bare
// host:port gets /api/v1 appended automatically.
const API_BASE = (() => {
  const raw = new URLSearchParams(location.search).get('api');
  if (!raw) return '/api/v1';
  let base = raw.trim().replace(/\/+$/, '');
  if (!/\/api\/v\d+$/.test(base)) base += '/api/v1';
  return base;
})();

const SNAPSHOT_MS = 3000;   // polling-fallback cadence (decision 5.2 as amended)
const HISTORY_MS = 30000;   // history refresh cadence
const FETCH_TIMEOUT_MS = 8000;
const WINDOWS = ['1h', '6h', '24h', '7d'];

const $ = (id) => document.getElementById(id);

// ── Formatting helpers (decision 5.3: UI owns unit formatting) ─────────────
function fmtBytes(n) {
  if (n == null || !Number.isFinite(n)) return '—';
  const units = ['B', 'KiB', 'MiB', 'GiB', 'TiB', 'PiB'];
  let v = Math.abs(n), i = 0;
  while (v >= 1024 && i < units.length - 1) { v /= 1024; i += 1; }
  if (units[i] === 'B') return `${Math.round(v)} B`;
  return `${v.toFixed(1)} ${units[i]}`;
}

const fmtNum = (n, digits = 1) =>
  n == null || !Number.isFinite(n) ? '—'
    : n.toLocaleString(undefined, { maximumFractionDigits: digits, minimumFractionDigits: 0 });

const fmtInt = (n) => (n == null || !Number.isFinite(n) ? '—' : Math.round(n).toLocaleString());

/** Percentage already in 0–100 units (CPU collector convention). */
const fmtPct = (n, digits = 1) =>
  n == null || !Number.isFinite(n) ? '—' : `${n.toFixed(digits)}%`;

/** DRAM bandwidth counter (MB/s, decimal — matches the SMU unit). */
const fmtMBs = (n) => (n == null || !Number.isFinite(n) ? '—' : `${fmtNum(n, 0)} MB/s`);

/** Temperature in degC (hwmon convention, ahd-88y). */
const fmtDegC = (n) => (n == null || !Number.isFinite(n) ? '—' : `${fmtNum(n, 1)} °C`);

/** Power in watts (decimal W, ahd-88y). */
const fmtW = (n) => (n == null || !Number.isFinite(n) ? '—' : `${fmtNum(n, 1)} W`);

/** Local wall-clock HH:MM:SS from an ISO-8601 UTC timestamp. */
function fmtLocalTime(iso) {
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? '—'
    : d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false });
}

/** Same, forced to UTC — used for the STALE banner, which the spec labels UTC. */
function fmtUtcTime(iso) {
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? '—' : d.toISOString().slice(11, 19);
}

/** Chart x-axis tick label in local time; day included for the 7 d window. */
function chartLabel(iso, win) {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return '';
  const hm = d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', hour12: false });
  return win === '7d' ? `${d.getMonth() + 1}/${d.getDate()} ${hm}` : hm;
}

// ── Fetch client ─────────────────────────────────────────────────────────────
async function fetchJSON(path) {
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), FETCH_TIMEOUT_MS);
  try {
    const res = await fetch(API_BASE + path, { cache: 'no-store', signal: ctrl.signal });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    return await res.json();
  } finally {
    clearTimeout(timer);
  }
}

// ── Panel state machine (error contract, decision 5.4) ─────────────────────
// Three visible states per panel:
//   ok       — banner hidden, body full opacity
//   STALE    — collector failed; body holds last good values, dimmed
//   OFFLINE  — backend unreachable; body holds last rendered values, dimmed
// Panels are never blanked on error.
const panels = {
  memory: {
    panel: $('memory-panel'), banner: $('memory-banner'), updated: $('memory-updated'),
    render: () => { renderMemoryData(); renderRings('memory'); },
    historyNote: $('mem-history-note'),
  },
  cpu: {
    panel: $('cpu-panel'), banner: $('cpu-banner'), updated: $('cpu-updated'),
    render: () => { renderCpuData(); renderRings('cpu'); },
    historyNote: $('cpu-history-note'),
  },
  temperature: {
    panel: $('temp-panel'), banner: $('temp-banner'), updated: $('temp-updated'),
    render: () => { renderTempData(); renderRings('temperature'); },
    historyNote: $('temp-history-note'),
    route: 'temp', // REST path segment differs from the source name (ahd-88y.5)
  },
  power: {
    panel: $('power-panel'), banner: $('power-banner'), updated: $('power-updated'),
    render: () => { renderPowerData(); renderRings('power'); },
    historyNote: $('power-history-note'),
  },
  disk: {
    panel: $('disk-panel'), banner: $('disk-banner'), updated: $('disk-updated'),
    render: () => { renderDiskData(); renderRings('disk'); },
    historyNote: $('disk-history-note'),
  },
  inference: {
    panel: $('inference-panel'), banner: $('inference-banner'), updated: $('inference-updated'),
    render: () => { renderInferenceData(); renderRings('inference'); },
    historyNote: $('inf-history-note'),
  },
};

/** REST path segment for a source name (only `temperature` differs). */
const routeOf = (name) => panels[name].route ?? name;

// Last raw payloads, kept so panels can re-render without refetching.
const latest = {
  memory: null, cpu: null, temperature: null, power: null, disk: null, inference: null,
};

// Per-source degraded flag (ok=false stale, or the API is unreachable).
// Panels that show a *state* rather than a measurement must not present a
// last-good value as current (ahd-3rg).
const degraded = {
  memory: false, cpu: false, temperature: false, power: false, disk: false, inference: false,
};

function setBanner(p, kind, text) {
  if (kind === 'ok') {
    p.banner.hidden = true;
    p.banner.textContent = '';
    p.panel.classList.remove('dim');
  } else {
    p.banner.hidden = false;
    p.banner.textContent = text;
    p.banner.className = `banner ${kind}`;
    p.panel.classList.add('dim');
  }
}

/** Apply a snapshot SourceStatus envelope (+data) to a panel. */
function applySnapshot(name, result) {
  const p = panels[name];
  if (result && typeof result === 'object' && 'ok' in result) {
    degraded[name] = !result.ok;
    if (result.ok) {
      setBanner(p, 'ok');
    } else {
      const when = fmtUtcTime(result.timestamp);
      const err = result.error ? ` — ${result.error}` : '';
      setBanner(p, 'stale', `STALE — last reading ${when} UTC${err}`);
    }
    if (result.timestamp) p.updated.textContent = `updated ${fmtLocalTime(result.timestamp)}`;
    if (result.data) {
      latest[name] = result.data;
      p.render();
    }
  } else {
    degraded[name] = true;
    setBanner(p, 'offline', 'OFFLINE — cannot reach dashboard API');
    // Re-render the last good payload so state badges fall back to UNKNOWN
    // instead of freezing on their last value (ahd-3rg).
    if (latest[name]) p.render();
  }
}

async function loadSnapshot(name) {
  try {
    applySnapshot(name, await fetchJSON(`/${routeOf(name)}`));
  } catch {
    applySnapshot(name, null); // keep last rendered values, dim the panel
  }
}

function applyHistory(name, result) {
  const p = panels[name];
  const note = p.historyNote;
  if (result && result.ok && Array.isArray(result.points)) {
    note.textContent = `history ${result.window} · ${result.points.length} pts · ${fmtLocalTime(result.timestamp)}`;
    note.classList.remove('error');
    updateHistoryChart(name, result);
  } else {
    // Keep the previous chart data on screen; just annotate.
    note.textContent = 'history unavailable';
    note.classList.add('error');
  }
}

async function loadHistory(name) {
  try {
    applyHistory(name, await fetchJSON(`/${routeOf(name)}/history?window=${currentWindow}`));
  } catch {
    applyHistory(name, null);
  }
}

// ── Window selector (shared by all history charts) ─────────────────────────
let currentWindow = '1h';

function initWindowSelector() {
  const sel = $('window-selector');
  sel.addEventListener('click', (ev) => {
    const btn = ev.target.closest('button[data-window]');
    if (!btn || btn.dataset.window === currentWindow) return;
    currentWindow = btn.dataset.window;
    for (const b of sel.querySelectorAll('button')) b.classList.toggle('active', b === btn);
    loadHistory('memory');
    loadHistory('cpu');
    loadHistory('temperature');
    loadHistory('power');
    loadHistory('disk');
    loadHistory('inference');
  });
}

// ── Panel layout: order, span, chart height (ahd-4g6) ──────────────────────
// Layout state is browser-local (localStorage) — the backend stays read-only.
// The pure functions (parseLayout/applyLayout) are unit-tested in
// frontend/tests; DOM wiring (drag, resize) is manual-smoke only (decision 8.1).
const LAYOUT_KEY = 'halo-dashboard-layout';
const PANEL_ORDER_DEFAULT = ['memory', 'cpu', 'temperature', 'power', 'disk', 'inference'];
const CHART_H_DEFAULT = 240;   // keep in sync with .chart-box in styles.css
const CHART_H_MIN = 120;
const CHART_H_MAX = 900;

// Per-panel display modes (ahd-gmc): graph = Chart.js history (default),
// gauge = one SVG ring per metric + the usual readouts, compact = the panel's
// metrics as concentric rings with a center readout (mockups
// docs/screenshots/guages-*.svg). Mode is browser-local like the rest of the
// layout; the backend never sees it.
const DISPLAY_MODES = ['graph', 'gauge', 'compact'];
const DISPLAY_GLYPHS = { graph: '∿', gauge: '◔', compact: '◎' };
const DISPLAY_NAMES = { graph: 'history graph', gauge: 'ring gauges', compact: 'concentric rings' };

const chartBoxes = {
  memory: $('mem-chart-box'), cpu: $('cpu-chart-box'), temperature: $('temp-chart-box'),
  power: $('power-chart-box'), disk: $('disk-chart-box'), inference: $('inf-chart-box'),
};
const ringsBoxes = {
  memory: $('mem-rings'), cpu: $('cpu-rings'), temperature: $('temp-rings'),
  power: $('power-rings'), disk: $('disk-rings'), inference: $('inf-rings'),
};
const panelHeads = {
  memory: $('memory-head'), cpu: $('cpu-head'), temperature: $('temp-head'),
  power: $('power-head'), disk: $('disk-head'), inference: $('inference-head'),
};
// Filled by initLayoutControls(); applyLayout keeps glyphs in sync.
const displayBtns = {};

const displayOf = (name) => {
  const s = layout.sizes[name];
  return s && DISPLAY_MODES.includes(s.display) ? s.display : 'graph';
};

const clampChartH = (h) => Math.min(CHART_H_MAX, Math.max(CHART_H_MIN, Math.round(h)));

function defaultLayout() {
  return { order: PANEL_ORDER_DEFAULT.slice(), sizes: {} };
}

/** Parse persisted JSON into a validated layout: unknown panel ids dropped,
 *  missing panels appended in default order, values clamped. Never throws. */
function parseLayout(raw) {
  let obj = null;
  try { obj = typeof raw === 'string' ? JSON.parse(raw) : null; } catch { obj = null; }
  const order = [];
  if (obj && Array.isArray(obj.order)) {
    for (const id of obj.order) {
      if (PANEL_ORDER_DEFAULT.includes(id) && !order.includes(id)) order.push(id);
    }
  }
  for (const id of PANEL_ORDER_DEFAULT) if (!order.includes(id)) order.push(id);
  const sizes = {};
  const src = obj && typeof obj.sizes === 'object' && obj.sizes !== null ? obj.sizes : {};
  for (const id of PANEL_ORDER_DEFAULT) {
    const s = src[id];
    if (!s || typeof s !== 'object') continue;
    const out = {};
    if (s.span === 2) out.span = 2;
    if (Number.isFinite(s.chartH)) out.chartH = clampChartH(s.chartH);
    if (DISPLAY_MODES.includes(s.display)) out.display = s.display;
    if (out.span || out.chartH || out.display) sizes[id] = out;
  }
  return { order, sizes };
}

/** Push layout state into the DOM: reorder panels (appendChild moves the
 *  whole node, so Chart instances inside the canvases are untouched),
 *  toggle full-width spans, apply saved chart heights, set the display mode
 *  (CSS attribute selectors do the actual show/hide per mode). */
function applyLayout(state) {
  const grid = $('grid');
  for (const name of state.order) {
    const el = panels[name].panel;
    grid.appendChild(el);
    const s = state.sizes[name] || {};
    el.classList.toggle('span-2', s.span === 2);
    chartBoxes[name].style.height = `${s.chartH ?? CHART_H_DEFAULT}px`;
    const mode = DISPLAY_MODES.includes(s.display) ? s.display : 'graph';
    el.dataset.display = mode;
    const btn = displayBtns[name];
    if (btn) {
      btn.textContent = DISPLAY_GLYPHS[mode];
      const label = `Display: ${DISPLAY_NAMES[mode]} — click for ${DISPLAY_NAMES[DISPLAY_MODES[(DISPLAY_MODES.indexOf(mode) + 1) % DISPLAY_MODES.length]]}`;
      btn.title = label;
      btn.setAttribute('aria-label', label);
    }
  }
}

let layout = defaultLayout();

function saveLayout() {
  try { localStorage.setItem(LAYOUT_KEY, JSON.stringify(layout)); } catch { /* private mode */ }
}

function loadLayout() {
  let raw = null;
  try { raw = localStorage.getItem(LAYOUT_KEY); } catch { raw = null; }
  layout = parseLayout(raw);
  applyLayout(layout);
}

function resetLayout() {
  try { localStorage.removeItem(LAYOUT_KEY); } catch { /* ignore */ }
  layout = defaultLayout();
  applyLayout(layout);
}

/** Replace the panel order, apply to the DOM, persist. */
function setPanelOrder(order) {
  layout.order = order;
  applyLayout(layout);
  saveLayout();
}

/** Keyboard move: shift a panel delta positions in the order. */
function nudgePanel(name, delta) {
  const order = layout.order.slice();
  const i = order.indexOf(name);
  const j = i + delta;
  if (i < 0 || j < 0 || j >= order.length) return;
  order.splice(i, 1);
  order.splice(j, 0, name);
  setPanelOrder(order);
}

/** Drag-drop move: insert `dragged` before/after `target` in the order. */
function placePanel(dragged, target, before) {
  if (dragged === target) return;
  const order = layout.order.filter((n) => n !== dragged);
  const idx = order.indexOf(target);
  if (idx < 0) return;
  order.splice(before ? idx : idx + 1, 0, dragged);
  setPanelOrder(order);
}

/** Flip a panel between half-width and full-width (span 2). */
function setPanelSpan(name) {
  const cur = { ...(layout.sizes[name] || {}) };
  if (cur.span === 2) delete cur.span; else cur.span = 2;
  if (Object.keys(cur).length) layout.sizes[name] = cur; else delete layout.sizes[name];
  applyLayout(layout);
  saveLayout();
}

/** Persisted chart-box height (clamped); also applies it immediately. */
function setChartHeight(name, h) {
  const cur = { ...(layout.sizes[name] || {}) };
  cur.chartH = clampChartH(h);
  layout.sizes[name] = cur;
  chartBoxes[name].style.height = `${cur.chartH}px`;
  saveLayout();
}

/** Cycle a panel graph → gauge → compact → graph; persist and redraw rings. */
function cycleDisplay(name) {
  const cur = { ...(layout.sizes[name] || {}) };
  cur.display = DISPLAY_MODES[(DISPLAY_MODES.indexOf(displayOf(name)) + 1) % DISPLAY_MODES.length];
  layout.sizes[name] = cur;
  applyLayout(layout);
  saveLayout();
  renderRings(name);
}

// ── Layout controls: grip, span toggle, chart resize handle (ahd-4g6) ──────
// Built in JS (no inline handlers, decision 7.3). The grip is the drag
// source; panels are drop targets. Alt+arrow on a focused grip is the
// keyboard equivalent.
let dragName = null; // panel name currently being dragged, or null

function makeTool(cls, label, glyph) {
  const b = document.createElement('button');
  b.type = 'button';
  b.classList.add(cls);
  b.setAttribute('aria-label', label);
  b.title = label;
  b.textContent = glyph;
  return b;
}

function initLayoutControls() {
  for (const name of PANEL_ORDER_DEFAULT) {
    const panelEl = panels[name].panel;
    const head = panelHeads[name];
    const box = chartBoxes[name];

    const tools = document.createElement('div');
    tools.classList.add('panel-tools');
    const grip = makeTool('grip', `Move ${name} panel (drag, or Alt+arrow keys)`, '⠿');
    grip.draggable = true;
    const spanBtn = makeTool('span-toggle', `Toggle full width for ${name} panel`, '⇔');
    const dispBtn = makeTool('display-mode', `Display: ${DISPLAY_NAMES[displayOf(name)]}`, DISPLAY_GLYPHS[displayOf(name)]);
    tools.appendChild(grip);
    tools.appendChild(spanBtn);
    tools.appendChild(dispBtn);
    displayBtns[name] = dispBtn;
    head.appendChild(tools);
    applyLayout(layout); // sync the new button's glyph/title with the stored mode

    const handle = document.createElement('div');
    handle.classList.add('chart-resize');
    handle.setAttribute('role', 'separator');
    handle.setAttribute('aria-label', `Resize ${name} history chart`);
    panelEl.appendChild(handle);

    spanBtn.addEventListener('click', () => setPanelSpan(name));
    dispBtn.addEventListener('click', () => cycleDisplay(name));

    // ── HTML5 drag & drop ───────────────────────────────────────────────
    grip.addEventListener('dragstart', (ev) => {
      dragName = name;
      panelEl.classList.add('dragging');
      const dt = ev.dataTransfer;
      if (dt) {
        dt.effectAllowed = 'move';
        try { dt.setData('text/plain', name); } catch { /* older engines */ }
        if (typeof dt.setDragImage === 'function') dt.setDragImage(panelEl, 20, 20);
      }
    });
    grip.addEventListener('dragend', () => {
      dragName = null;
      panelEl.classList.remove('dragging');
      for (const n of PANEL_ORDER_DEFAULT) panels[n].panel.classList.remove('drop-target');
    });
    panelEl.addEventListener('dragover', (ev) => {
      if (!dragName || dragName === name) return;
      ev.preventDefault();
      if (ev.dataTransfer) ev.dataTransfer.dropEffect = 'move';
      panelEl.classList.add('drop-target');
    });
    panelEl.addEventListener('dragleave', () => panelEl.classList.remove('drop-target'));
    panelEl.addEventListener('drop', (ev) => {
      ev.preventDefault();
      panelEl.classList.remove('drop-target');
      if (!dragName || dragName === name) return;
      // Dragging "up" the order inserts before the target, dragging "down"
      // inserts after — the intuitive grid-reorder heuristic.
      const before = layout.order.indexOf(dragName) > layout.order.indexOf(name);
      placePanel(dragName, name, before);
    });

    // ── keyboard move: Alt+arrow on the focused grip ────────────────────
    grip.addEventListener('keydown', (ev) => {
      if (!ev.altKey) return;
      const delta = { ArrowUp: -1, ArrowLeft: -1, ArrowDown: 1, ArrowRight: 1 }[ev.key];
      if (delta === undefined) return;
      ev.preventDefault();
      nudgePanel(name, delta);
    });

    // ── chart-height drag: pointer events on the handle ─────────────────
    handle.addEventListener('pointerdown', (ev) => {
      ev.preventDefault();
      if (typeof handle.setPointerCapture === 'function') handle.setPointerCapture(ev.pointerId);
      const startY = ev.clientY;
      const startH = parseFloat(box.style.height) || CHART_H_DEFAULT;
      const move = (e) => {
        box.style.height = `${clampChartH(startH + (e.clientY - startY))}px`;
      };
      const up = () => {
        handle.removeEventListener('pointermove', move);
        handle.removeEventListener('pointerup', up);
        handle.removeEventListener('pointercancel', up);
        setChartHeight(name, parseFloat(box.style.height) || CHART_H_DEFAULT);
      };
      handle.addEventListener('pointermove', move);
      handle.addEventListener('pointerup', up);
      handle.addEventListener('pointercancel', up);
    });
  }
}

// ── Charts (Chart.js, vendored) ─────────────────────────────────────────────
Chart.defaults.color = '#8b98a8';
Chart.defaults.borderColor = 'rgba(255,255,255,0.07)';
Chart.defaults.font.family = 'system-ui, "Segoe UI", Roboto, Ubuntu, sans-serif';
Chart.defaults.font.size = 11;

const lineStyle = (color) => ({
  borderColor: color,
  backgroundColor: color,
  borderWidth: 1.6,
  pointRadius: 0,
  pointHitRadius: 8,
  tension: 0.15,
  spanGaps: false, // nulls (engine idle / missing metric) leave gaps
});

function baseOptions(scales, tooltipLabel) {
  return {
    responsive: true,
    maintainAspectRatio: false,
    animation: false,
    normalized: true,
    interaction: { mode: 'index', intersect: false },
    plugins: {
      legend: { labels: { boxWidth: 12, boxHeight: 12 } },
      tooltip: { callbacks: { label: tooltipLabel } },
    },
    scales: {
      x: { ticks: { maxTicksLimit: 8, autoSkip: true, maxRotation: 0 }, grid: { display: false } },
      ...scales,
    },
  };
}

let memChart = null;
let cpuChart = null;
let tempChart = null;
let powerChart = null;
let diskChart = null;
let infChart = null;

function initCharts() {
  memChart = new Chart($('mem-chart'), {
    type: 'line',
    data: {
      labels: [],
      datasets: [
        { label: 'Used', data: [], ...lineStyle('#e0a63d') },
        { label: 'Model allocated', data: [], ...lineStyle('#4da3ff') },
        { label: 'GTT mapped', data: [], ...lineStyle('#e05d6f') },
        { label: 'DRAM read', data: [], yAxisID: 'y1', ...lineStyle('#3fb97f'), borderDash: [4, 3] },
        { label: 'DRAM write', data: [], yAxisID: 'y1', ...lineStyle('#8b6fc8'), borderDash: [4, 3] },
      ],
    },
    options: baseOptions(
      {
        y: { beginAtZero: true, ticks: { callback: (v) => `${(v / 2 ** 30).toFixed(1)} GiB` } },
        y1: {
          beginAtZero: true, position: 'right', grid: { drawOnChartArea: false },
          title: { display: true, text: 'MB/s' },
        },
      },
      (ctx) => (ctx.dataset.yAxisID === 'y1'
        ? `${ctx.dataset.label}: ${fmtMBs(ctx.parsed.y)}`
        : `${ctx.dataset.label}: ${fmtBytes(ctx.parsed.y)}`),
    ),
  });

  cpuChart = new Chart($('cpu-chart'), {
    type: 'line',
    data: {
      labels: [],
      datasets: [
        // Max first: fill '+1' shades the band down to the Min dataset below it.
        { label: 'Core max', data: [], ...lineStyle('#e05d6f'), fill: '+1',
          backgroundColor: 'rgba(224, 93, 111, 0.15)', borderWidth: 1 },
        { label: 'Core min', data: [], ...lineStyle('#8b98a8'), borderWidth: 1 },
        { label: 'Core avg', data: [], ...lineStyle('#4da3ff') },
        { label: 'Total', data: [], ...lineStyle('#e0a63d') },
      ],
    },
    options: baseOptions(
      {
        y: { min: 0, max: 100, ticks: { callback: (v) => `${v}%` } },
      },
      (ctx) => `${ctx.dataset.label}: ${fmtNum(ctx.parsed.y, 1)} %`,
    ),
  });

  tempChart = new Chart($('temp-chart'), {
    type: 'line',
    data: {
      labels: [],
      datasets: [
        { label: 'CPU (Tctl)', data: [], ...lineStyle('#e05d6f') },
        { label: 'GPU (edge)', data: [], ...lineStyle('#4da3ff') },
        // SSD is best-effort hardware: hidden until the window has data
        // (an all-null series would only add an empty legend entry).
        { label: 'SSD', data: [], ...lineStyle('#3fb97f'), borderDash: [4, 3], hidden: true },
      ],
    },
    options: baseOptions(
      {
        y: { title: { display: true, text: '°C' }, ticks: { callback: (v) => `${v}°` } },
      },
      (ctx) => `${ctx.dataset.label}: ${fmtNum(ctx.parsed.y, 1)} °C`,
    ),
  });

  powerChart = new Chart($('power-chart'), {
    type: 'line',
    data: {
      labels: [],
      datasets: [
        { label: 'Package', data: [], ...lineStyle('#e0a63d'), fill: true,
          backgroundColor: 'rgba(224, 166, 61, 0.12)' },
      ],
    },
    options: baseOptions(
      {
        y: { beginAtZero: true, title: { display: true, text: 'W' },
          ticks: { callback: (v) => `${v} W` } },
      },
      (ctx) => `${ctx.dataset.label}: ${fmtNum(ctx.parsed.y, 1)} W`,
    ),
  });

  diskChart = new Chart($('disk-chart'), {
    type: 'line',
    data: {
      labels: [],
      datasets: [
        { label: 'Read', data: [], ...lineStyle('#4da3ff'), fill: true,
          backgroundColor: 'rgba(77, 163, 255, 0.12)' },
        { label: 'Write', data: [], ...lineStyle('#3fb97f'), fill: true,
          backgroundColor: 'rgba(63, 185, 127, 0.12)' },
        // Utilisation is a time-share percentage, not a rate: right axis.
        { label: 'Util', data: [], yAxisID: 'y1', ...lineStyle('#e0a63d'), borderDash: [4, 3] },
      ],
    },
    options: baseOptions(
      {
        y: { beginAtZero: true, title: { display: true, text: 'MB/s' },
          ticks: { callback: (v) => `${v} MB/s` } },
        y1: {
          beginAtZero: true, min: 0, max: 100, position: 'right',
          grid: { drawOnChartArea: false },
          ticks: { callback: (v) => `${v}%` },
        },
      },
      (ctx) => (ctx.dataset.yAxisID === 'y1'
        ? `${ctx.dataset.label}: ${fmtNum(ctx.parsed.y, 1)} %`
        : `${ctx.dataset.label}: ${fmtNum(ctx.parsed.y, 1)} MB/s`),
    ),
  });

  infChart = new Chart($('inf-chart'), {
    type: 'line',
    data: {
      labels: [],
      datasets: [
        { label: 'prompt tok/s', data: [], yAxisID: 'y', ...lineStyle('#4da3ff') },
        { label: 'generated tok/s', data: [], yAxisID: 'y', ...lineStyle('#3fb97f') },
        { label: 'KV cache', data: [], yAxisID: 'y1', ...lineStyle('#8b6fc8'), borderDash: [4, 3] },
      ],
    },
    options: baseOptions(
      {
        y: { beginAtZero: true, title: { display: true, text: 'tokens/s' } },
        y1: {
          beginAtZero: true, min: 0, max: 1, position: 'right',
          grid: { drawOnChartArea: false },
          ticks: { callback: (v) => `${Math.round(v * 100)}%` },
        },
      },
      (ctx) => (ctx.dataset.yAxisID === 'y1'
        ? `${ctx.dataset.label}: ${fmtNum(ctx.parsed.y * 100, 1)} %`
        : `${ctx.dataset.label}: ${fmtNum(ctx.parsed.y, 1)} tok/s`),
    ),
  });
}

function updateHistoryChart(name, result) {
  const chart = { memory: memChart, cpu: cpuChart, temperature: tempChart,
    power: powerChart, disk: diskChart, inference: infChart }[name];
  const pts = result.points;
  chart.data.labels = pts.map((pt) => chartLabel(pt.t, result.window));
  if (name === 'memory') {
    chart.data.datasets[0].data = pts.map((pt) => pt.used_bytes ?? null);
    chart.data.datasets[1].data = pts.map((pt) => pt.model_allocated_bytes ?? null);
    chart.data.datasets[2].data = pts.map((pt) => pt.gtt_used_bytes ?? null);
    chart.data.datasets[3].data = pts.map((pt) => pt.dram_read_mb_per_s ?? null);
    chart.data.datasets[4].data = pts.map((pt) => pt.dram_write_mb_per_s ?? null);
  } else if (name === 'cpu') {
    chart.data.datasets[0].data = pts.map((pt) => pt.core_max_pct ?? null);
    chart.data.datasets[1].data = pts.map((pt) => pt.core_min_pct ?? null);
    chart.data.datasets[2].data = pts.map((pt) => pt.core_avg_pct ?? null);
    chart.data.datasets[3].data = pts.map((pt) => pt.total_pct ?? null);
  } else if (name === 'temperature') {
    chart.data.datasets[0].data = pts.map((pt) => pt.cpu_c ?? null);
    chart.data.datasets[1].data = pts.map((pt) => pt.gpu_c ?? null);
    const ssd = pts.map((pt) => pt.ssd_c ?? null);
    chart.data.datasets[2].data = ssd;
    // SSD line only when present in this window (ahd-88y.5): the sensor is
    // best-effort, so an all-null series stays hidden rather than an empty
    // legend entry.
    chart.data.datasets[2].hidden = !ssd.some((v) => v != null);
  } else if (name === 'power') {
    chart.data.datasets[0].data = pts.map((pt) => pt.package_w ?? null);
  } else if (name === 'disk') {
    // History stores raw bytes/s (decision 5.3); the chart axis is decimal MB/s.
    chart.data.datasets[0].data = pts.map((pt) =>
      (pt.read_bytes_per_s == null ? null : pt.read_bytes_per_s / 1e6));
    chart.data.datasets[1].data = pts.map((pt) =>
      (pt.write_bytes_per_s == null ? null : pt.write_bytes_per_s / 1e6));
    chart.data.datasets[2].data = pts.map((pt) => pt.util_pct ?? null);
  } else {
    chart.data.datasets[0].data = pts.map((pt) => pt.prompt_tokens_per_s ?? null);
    chart.data.datasets[1].data = pts.map((pt) => pt.generated_tokens_per_s ?? null);
    chart.data.datasets[2].data = pts.map((pt) => pt.kv_cache_usage_ratio ?? null);
  }
  chart.update('none');
}

// ── Ring renderer + per-panel gauge specs (ahd-gmc) ─────────────────────────
// Hand-built SVG (no library): background track circle + a dasharray
// foreground arc rotated to 12 o'clock — the technique in
// docs/screenshots/guages-1/2/3.svg. ringsSvg() is a pure string builder so
// the geometry is unit-testable; renderRings() only injects it.
const RING_COLORS = {
  track: '#29313a', blue: '#4da3ff', green: '#3fb97f',
  amber: '#e0a63d', red: '#e05d6f', purple: '#8b6fc8',
};
const RING_TEXT = '#dbe2ea';
const RING_SUBTEXT = '#8b98a8';

// Fixed caps for metrics without a natural maximum (docs/display-modes-plan.md):
// one documented constant per unit, easy to tune after on-device use.
const GAUGE_CAPS = {
  temp_c: 95, power_w: 120, disk_mbps: 500, prompt_tps: 4000, gen_tps: 100,
};

const escXml = (s) => String(s).replace(/[&<>"']/g,
  (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

/** Ring fill fraction 0..1; null/invalid values or a non-positive max -> 0. */
function ringArc(value, max) {
  if (!Number.isFinite(value) || !Number.isFinite(max) || max <= 0) return 0;
  return Math.min(1, Math.max(0, value / max));
}

/** Threshold colouring: absolute warn/bad values on the metric's own scale. */
function ringColor(spec) {
  const v = spec.value;
  if (!Number.isFinite(v)) return spec.color ?? RING_COLORS.blue;
  if (spec.bad != null && v >= spec.bad) return RING_COLORS.red;
  if (spec.warn != null && v >= spec.warn) return RING_COLORS.amber;
  return spec.color ?? RING_COLORS.blue;
}

/** Build the <svg> for {rings:[{value,max,warn,bad,color,label,text}],
 *  center:[{text,size,fill,weight}]}. Outer ring first, then inward. */
function ringsSvg(spec, size = 180) {
  const rings = spec.rings;
  const n = rings.length;
  const thickness = Math.max(8, 13 - n);
  const gap = 4;
  const c = size / 2;
  const outer = c - thickness / 2 - 2;
  const parts = [];
  rings.forEach((ring, i) => {
    const r = outer - i * (thickness + gap);
    if (r <= thickness) return; // panel too crowded for its rings: drop the innermost
    const circ = 2 * Math.PI * r;
    const frac = ringArc(ring.value, ring.max);
    const track = `<circle cx="${c}" cy="${c}" r="${r}" fill="none" stroke="${RING_COLORS.track}" stroke-width="${thickness}"/>`;
    const arc = `<circle cx="${c}" cy="${c}" r="${r}" fill="none" stroke="${ringColor(ring)}" `
      + `stroke-width="${thickness}" stroke-linecap="round" `
      + `stroke-dasharray="${(frac * circ).toFixed(1)} ${circ.toFixed(1)}" `
      + `transform="rotate(-90 ${c} ${c})"/>`;
    parts.push(track, arc);
  });
  const center = spec.center ?? [];
  center.forEach((ln, i) => {
    const y = c + (i - (center.length - 1) / 2) * (ln.size + 4) + ln.size * 0.35;
    parts.push(`<text x="${c}" y="${y.toFixed(1)}" text-anchor="middle" fill="${ln.fill ?? RING_TEXT}" `
      + `font-size="${ln.size}" font-weight="${ln.weight ?? 500}">${escXml(ln.text)}</text>`);
  });
  const aria = rings.map((r) => `${r.label}: ${r.text ?? '—'}`).join(', ');
  return `<svg viewBox="0 0 ${size} ${size}" role="img" aria-label="${escXml(aria)}">`
    + parts.join('') + '</svg>';
}

/** Per-panel ring specs read from the last good snapshot (ahd-e0h).
 *  Nulls render as empty rings + em-dash text, mirroring the tile rules. */
function gaugeSpec(name) {
  const d = latest[name];
  if (!d) return { rings: [], center: [{ text: '—', size: 22, fill: RING_SUBTEXT }] };
  if (name === 'memory') {
    const total = Number.isFinite(d.total_bytes) && d.total_bytes > 0 ? d.total_bytes : null;
    const pct = total != null && Number.isFinite(d.used_bytes) ? (d.used_bytes / total) * 100 : null;
    return {
      rings: [
        { value: d.used_bytes, max: total, warn: total != null ? total * 0.7 : null,
          bad: total != null ? total * 0.85 : null, color: RING_COLORS.green,
          label: 'Memory used', text: fmtPct(pct) },
        { value: d.model_allocated_bytes, max: total, color: RING_COLORS.blue,
          label: 'Model allocated', text: fmtBytes(d.model_allocated_bytes) },
        { value: d.gtt_used_bytes,
          max: Number.isFinite(d.gtt_total_bytes) && d.gtt_total_bytes > 0 ? d.gtt_total_bytes : null,
          color: RING_COLORS.purple, label: 'GTT mapped', text: fmtBytes(d.gtt_used_bytes) },
      ],
      center: [
        { text: pct == null ? '—' : `${pct.toFixed(0)}%`, size: 26 },
        { text: 'MEMORY', size: 10, fill: RING_SUBTEXT },
      ],
    };
  }
  if (name === 'cpu') {
    const pct = Number.isFinite(d.total_pct) ? d.total_pct : null;
    const cores = Number.isFinite(d.core_count) && d.core_count > 0 ? d.core_count : null;
    const loadPct = cores != null && Number.isFinite(d.loadavg_1m)
      ? Math.min(100, (d.loadavg_1m / cores) * 100) : null;
    const freqMax = Number.isFinite(d.freq_max_mhz) && d.freq_max_mhz > 0 ? d.freq_max_mhz : null;
    return {
      rings: [
        { value: pct, max: 100, warn: 70, bad: 85, color: RING_COLORS.green,
          label: 'CPU total', text: fmtPct(pct) },
        { value: loadPct, max: 100, warn: 70, bad: 85, color: RING_COLORS.amber,
          label: 'Load avg 1m', text: fmtNum(d.loadavg_1m, 2) },
        { value: d.freq_avg_mhz, max: freqMax, color: RING_COLORS.purple,
          label: 'Freq avg', text: freqMax == null ? '—' : `${fmtNum(d.freq_avg_mhz, 0)} MHz` },
      ],
      center: [
        { text: pct == null ? '—' : `${pct.toFixed(0)}%`, size: 26 },
        { text: 'CPU', size: 10, fill: RING_SUBTEXT },
      ],
    };
  }
  if (name === 'temperature') {
    const temp = (v, label, color) => ({ value: v, max: GAUGE_CAPS.temp_c, warn: 80, bad: 90,
      color, label, text: fmtDegC(v) });
    return {
      rings: [
        temp(d.cpu_temp_c, 'CPU (Tctl)', RING_COLORS.red),
        temp(d.gpu_temp_c, 'GPU (edge)', RING_COLORS.blue),
        temp(d.ssd_temp_c, 'SSD', RING_COLORS.green),
      ],
      center: [
        { text: Number.isFinite(d.cpu_temp_c) ? `${fmtNum(d.cpu_temp_c, 0)}°` : '—', size: 26 },
        { text: 'TEMP', size: 10, fill: RING_SUBTEXT },
      ],
    };
  }
  if (name === 'power') {
    return {
      rings: [{ value: d.power_w, max: GAUGE_CAPS.power_w, warn: 90, bad: 110,
        color: RING_COLORS.amber, label: 'Package power', text: fmtW(d.power_w) }],
      center: [
        { text: Number.isFinite(d.power_w) ? `${fmtNum(d.power_w, 0)} W` : '—', size: 24 },
        { text: 'POWER', size: 10, fill: RING_SUBTEXT },
      ],
    };
  }
  if (name === 'disk') {
    const read = Number.isFinite(d.read_bytes_per_s) ? d.read_bytes_per_s / 1e6 : null;
    const write = Number.isFinite(d.write_bytes_per_s) ? d.write_bytes_per_s / 1e6 : null;
    return {
      rings: [
        { value: d.util_pct, max: 100, warn: 70, bad: 85, color: RING_COLORS.amber,
          label: 'Utilisation', text: fmtPct(d.util_pct) },
        { value: read, max: GAUGE_CAPS.disk_mbps, color: RING_COLORS.blue,
          label: 'Read', text: fmtMBs(read) },
        { value: write, max: GAUGE_CAPS.disk_mbps, color: RING_COLORS.green,
          label: 'Write', text: fmtMBs(write) },
      ],
      center: [
        { text: fmtPct(d.util_pct, 0), size: 26 },
        { text: 'DISK', size: 10, fill: RING_SUBTEXT },
      ],
    };
  }
  // inference: the guages-2.svg layout — throughput / KV / slots rings with
  // the engine state as center text.
  const busy = d.status === 'busy';
  const known = !degraded.inference && (busy || d.status === 'idle');
  const status = known ? (busy ? 'BUSY' : 'IDLE') : 'UNKNOWN';
  let ratio = Number.isFinite(d.kv_cache_usage_ratio) ? d.kv_cache_usage_ratio : null;
  if (ratio == null && Number.isFinite(d.kv_cache_tokens)
      && Number.isFinite(d.kv_cache_total_tokens) && d.kv_cache_total_tokens > 0) {
    ratio = d.kv_cache_tokens / d.kv_cache_total_tokens;
  }
  const kvPct = ratio == null ? null : ratio * 100;
  const slots = Number.isFinite(d.slots) && d.slots > 0 ? d.slots : null;
  const model = d.model ?? '—';
  return {
    rings: [
      { value: d.prompt_tokens_per_s, max: GAUGE_CAPS.prompt_tps, color: RING_COLORS.blue,
        label: 'Prompt tok/s', text: fmtNum(d.prompt_tokens_per_s, 1) },
      { value: d.generated_tokens_per_s, max: GAUGE_CAPS.gen_tps, color: RING_COLORS.green,
        label: 'Generated tok/s', text: fmtNum(d.generated_tokens_per_s, 1) },
      { value: kvPct, max: 100, warn: 85, bad: 95, color: RING_COLORS.purple,
        label: 'KV cache', text: fmtPct(kvPct) },
      { value: d.in_flight, max: slots, color: RING_COLORS.amber,
        label: 'Slots busy', text: `${fmtInt(d.in_flight)} / ${fmtInt(d.slots)}` },
    ],
    center: [
      { text: status, size: 15, weight: 700,
        fill: !known ? RING_SUBTEXT : busy ? RING_COLORS.amber : RING_COLORS.green },
      { text: model.length > 16 ? `${model.slice(0, 15)}…` : model, size: 10, fill: RING_SUBTEXT },
      { text: `${fmtInt(d.in_flight)} / ${fmtInt(d.slots)} SLOTS`, size: 10, fill: RING_SUBTEXT },
    ],
  };
}

/** Redraw a panel's rings for its current display mode (no-op in graph). */
function renderRings(name) {
  const box = ringsBoxes[name];
  if (displayOf(name) === 'graph') {
    box.innerHTML = '';
    return;
  }
  box.innerHTML = ringsSvg(gaugeSpec(name));
}

// ── Panel renderers ──────────────────────────────────────────────────────────
// Memory panel (bead ahd-584): gauge + model-allocated breakdown.
// Reads the last good payload from `latest`; never blanks on error.
function renderMemoryData() {
  const d = latest.memory;
  if (!d) return;

  const total = d.total_bytes;
  const used = d.used_bytes;
  const pct = Number.isFinite(total) && total > 0 && Number.isFinite(used)
    ? (used / total) * 100 : null;

  const fill = $('mem-gauge-fill');
  fill.style.width = pct == null ? '0%' : `${Math.min(100, pct).toFixed(1)}%`;
  fill.classList.toggle('warn', pct != null && pct >= 70 && pct < 85);
  fill.classList.toggle('bad', pct != null && pct >= 85);
  $('mem-pct').textContent = pct == null ? '—' : `${pct.toFixed(1)}%`;
  $('mem-used-total').textContent = `${fmtBytes(used)} used / ${fmtBytes(total)} total`;

  $('mem-available').textContent = fmtBytes(d.available_bytes);

  const model = $('mem-model');
  if (d.model_allocated_bytes == null) {
    // Valid idle state per the contract (spike 1): engine not running.
    model.textContent = 'engine not running';
    model.classList.add('muted');
  } else {
    model.textContent = fmtBytes(d.model_allocated_bytes);
    model.classList.remove('muted');
  }
  // A null split is ambiguous on its own (engine down vs. unreadable smaps),
  // so the API names the reason (ahd-4ug).
  const splitErr = typeof d.model_split_error === 'string' ? d.model_split_error : null;
  for (const [id, value] of [['mem-file', d.model_file_backed_bytes],
                             ['mem-anon', d.model_anonymous_bytes]]) {
    const el = $(id);
    const has = Number.isFinite(value);
    el.textContent = has ? fmtBytes(value) : (splitErr ? 'unavailable' : '—');
    el.classList.toggle('muted', !has);
    if (splitErr && !has) el.title = splitErr;
    else el.removeAttribute('title');
  }
  const splitNote = $('mem-split-note');
  splitNote.hidden = splitErr == null;
  if (splitErr != null) splitNote.textContent = splitErr;

  // GPU-side slice (ahd-krq): GTT is the driver-mapped GPU footprint in
  // system RAM — complementary to the RSS numbers above, never summed.
  const gtt = $('mem-gtt');
  if (d.gtt_used_bytes == null) {
    gtt.textContent = '—';
  } else {
    gtt.textContent = Number.isFinite(d.gtt_total_bytes) && d.gtt_total_bytes > 0
      ? `${fmtBytes(d.gtt_used_bytes)} / ${fmtBytes(d.gtt_total_bytes)}`
      : fmtBytes(d.gtt_used_bytes);
  }
  $('mem-gpu').textContent = fmtBytes(d.model_gpu_bytes);
  $('mem-dram').textContent = d.dram_read_mb_per_s == null && d.dram_write_mb_per_s == null
    ? '—'
    : `${fmtMBs(d.dram_read_mb_per_s)} / ${fmtMBs(d.dram_write_mb_per_s)}`;
}

// CPU panel (bead ahd-kx5.5): total-usage gauge, per-core strip, loadavg /
// split / frequency tiles. Nulls (collector warm-up tick) render as em-dashes.
function renderCpuData() {
  const d = latest.cpu;
  if (!d) return;

  const pct = Number.isFinite(d.total_pct) ? d.total_pct : null;
  const fill = $('cpu-gauge-fill');
  fill.style.width = pct == null ? '0%' : `${Math.min(100, pct).toFixed(1)}%`;
  fill.classList.toggle('warn', pct != null && pct >= 70 && pct < 85);
  fill.classList.toggle('bad', pct != null && pct >= 85);
  $('cpu-pct').textContent = pct == null ? '—' : `${pct.toFixed(1)}%`;
  $('cpu-sub').textContent = Number.isFinite(d.core_count)
    ? `${d.core_count} cores · avg ${fmtPct(d.core_avg_pct)} · ` +
      `min ${fmtPct(d.core_min_pct)} / max ${fmtPct(d.core_max_pct)}`
    : '—';

  $('cpu-load').textContent =
    `${fmtNum(d.loadavg_1m, 2)} / ${fmtNum(d.loadavg_5m, 2)} / ${fmtNum(d.loadavg_15m, 2)}`;
  $('cpu-split').textContent =
    `${fmtPct(d.user_pct)} / ${fmtPct(d.system_pct)} / ${fmtPct(d.iowait_pct)}`;
  $('cpu-steal').textContent = fmtPct(d.steal_pct);
  $('cpu-freq').textContent = d.freq_avg_mhz == null && d.freq_max_mhz == null
    ? '—'
    : `${fmtNum(d.freq_avg_mhz, 0)} / ${fmtNum(d.freq_max_mhz, 0)} MHz`;

  // Per-core bars: rebuild the strip only when the core count changes,
  // then update each bar's inline width and warn/bad colour class.
  const strip = $('cpu-strip');
  const cores = Array.isArray(d.per_core_pct) ? d.per_core_pct : [];
  if (strip.children.length !== cores.length) {
    strip.textContent = '';
    for (let i = 0; i < cores.length; i += 1) {
      const bar = document.createElement('div');
      bar.className = 'core-bar';
      const barFill = document.createElement('div');
      barFill.className = 'core-bar-fill';
      bar.appendChild(barFill);
      strip.appendChild(bar);
    }
  }
  cores.forEach((v, i) => {
    const has = Number.isFinite(v);
    const barFill = strip.children[i].firstChild;
    barFill.style.width = has ? `${Math.min(100, Math.max(0, v)).toFixed(1)}%` : '0%';
    barFill.classList.toggle('warn', has && v >= 70 && v < 85);
    barFill.classList.toggle('bad', has && v >= 85);
    strip.children[i].title = `core ${i}: ${fmtPct(v)}`;
  });
}

// Temperature panel (bead ahd-88y.5): CPU (Tctl) / GPU (edge) / SSD tiles.
// Nulls are valid states per the contract (sensor absent), rendered as
// em-dashes; the STALE/OFFLINE state machine is shared via applySnapshot.
function renderTempData() {
  const d = latest.temperature;
  if (!d) return;
  $('temp-cpu').textContent = fmtDegC(d.cpu_temp_c);
  $('temp-gpu').textContent = fmtDegC(d.gpu_temp_c);
  $('temp-ssd').textContent = fmtDegC(d.ssd_temp_c);
}

// Power panel (bead ahd-88y.5): package-W tile plus the hwmon file that
// answered (snapshot-only diagnostic per the contract).
function renderPowerData() {
  const d = latest.power;
  if (!d) return;
  $('power-w').textContent = fmtW(d.power_w);
  $('power-source').textContent = d.power_source ?? '—';
}

// Disk panel (bead ahd-zn1.4): partition graphic + I/O tiles.
//
// The graphic is one horizontal bar per physical disk, bar width scaled to
// the largest disk; each partition is absolutely positioned by
// start/size_bytes, so the x-axis is real disk space and unallocated gaps
// stay visible as plain background. The DOM is rebuilt only when the device
// set changes (same guard as the CPU core strip), then fills/labels update
// in place — a 3 s tick must not churn the tooltips.
let diskSig = null;
const diskHeads = new Map(); // disk device -> { model, size, badge }
const diskParts = new Map(); // partition device -> { seg, fill, label }

const diskSignature = (d) => (d.disks ?? [])
  .map((dk) => `${dk.device}:${(dk.partitions ?? []).map((p) => p.device).join(',')}`)
  .join('|');

const diskUsedPct = (p) => (Number.isFinite(p.total_bytes) && p.total_bytes > 0
  && Number.isFinite(p.used_bytes))
  ? (p.used_bytes / p.total_bytes) * 100 : null;

function diskPartTitle(p) {
  const bits = [p.device];
  if (p.fstype) bits.push(p.fstype);
  if (Number.isFinite(p.total_bytes) && Number.isFinite(p.used_bytes)) {
    bits.push(`${fmtBytes(p.used_bytes)} / ${fmtBytes(p.total_bytes)}`);
  }
  if (Number.isFinite(p.inodes_total) && Number.isFinite(p.inodes_used)) {
    bits.push(`inodes ${fmtInt(p.inodes_used)} / ${fmtInt(p.inodes_total)}`);
  }
  return bits.join(' · ');
}

function buildDiskGraphic(d) {
  const graphic = $('disk-graphic');
  graphic.textContent = ''; // DOM semantics: clears children
  diskHeads.clear();
  diskParts.clear();
  const disks = d.disks ?? [];
  const max = Math.max(1, ...disks.map((dk) =>
    (Number.isFinite(dk.size_bytes) ? dk.size_bytes : 0)));
  for (const disk of disks) {
    const row = document.createElement('div');
    row.className = 'disk-row';
    const head = document.createElement('div');
    head.className = 'disk-head';
    const headRefs = {};
    for (const key of ['model', 'size', 'badge']) {
      const span = document.createElement('span');
      span.className = `disk-${key}`;
      head.appendChild(span);
      headRefs[key] = span;
    }
    row.appendChild(head);

    const bar = document.createElement('div');
    bar.className = 'disk-bar';
    bar.style.width = Number.isFinite(disk.size_bytes) && disk.size_bytes > 0
      ? `${((disk.size_bytes / max) * 100).toFixed(2)}%` : '100%';
    for (const p of disk.partitions ?? []) {
      const fits = Number.isFinite(p.start_bytes) && Number.isFinite(p.size_bytes)
        && Number.isFinite(disk.size_bytes) && disk.size_bytes > 0;
      if (!fits) continue; // unplaceable geometry: skip the segment, keep the tile
      const seg = document.createElement('div');
      seg.className = 'disk-part';
      seg.style.left = `${((p.start_bytes / disk.size_bytes) * 100).toFixed(2)}%`;
      seg.style.width = `${((p.size_bytes / disk.size_bytes) * 100).toFixed(2)}%`;
      const fill = document.createElement('div');
      fill.className = 'disk-part-fill';
      const label = document.createElement('span');
      label.className = 'disk-part-label';
      seg.appendChild(fill);
      seg.appendChild(label);
      bar.appendChild(seg);
      diskParts.set(p.device, { seg, fill, label });
    }
    row.appendChild(bar);
    graphic.appendChild(row);
    diskHeads.set(disk.device, headRefs);
  }
}

function renderDiskData() {
  const d = latest.disk;
  if (!d) return;

  const sig = diskSignature(d);
  if (sig !== diskSig) {
    diskSig = sig;
    buildDiskGraphic(d);
  }
  for (const disk of d.disks ?? []) {
    const head = diskHeads.get(disk.device);
    if (head) {
      head.model.textContent = disk.model || disk.device;
      head.size.textContent = fmtBytes(disk.size_bytes);
      head.badge.textContent = disk.rotational ? 'HDD' : 'SSD';
      head.badge.classList.toggle('hdd', Boolean(disk.rotational));
    }
    for (const p of disk.partitions ?? []) {
      const ref = diskParts.get(p.device);
      if (!ref) continue;
      const pct = diskUsedPct(p);
      ref.fill.style.width = pct == null ? '0%' : `${Math.min(100, pct).toFixed(1)}%`;
      ref.fill.classList.toggle('warn', pct != null && pct >= 70 && pct < 85);
      ref.fill.classList.toggle('bad', pct != null && pct >= 85);
      const mp = Array.isArray(p.mountpoints) && p.mountpoints.length
        ? p.mountpoints[0] : p.device;
      ref.label.textContent = pct == null ? mp : `${mp} ${pct.toFixed(0)}%`;
      ref.seg.title = diskPartTitle(p);
    }
  }

  // I/O tiles: nulls are the collector warm-up state (first poll), em-dash.
  $('disk-read').textContent = d.read_bytes_per_s == null
    ? '—' : fmtMBs(d.read_bytes_per_s / 1e6);
  $('disk-write').textContent = d.write_bytes_per_s == null
    ? '—' : fmtMBs(d.write_bytes_per_s / 1e6);
  $('disk-iops').textContent = d.read_iops == null && d.write_iops == null
    ? '—' : `${fmtNum(d.read_iops, 0)} / ${fmtNum(d.write_iops, 0)}`;
  $('disk-util').textContent = fmtPct(d.util_pct);
  $('disk-await').textContent = d.await_read_ms == null && d.await_write_ms == null
    ? '—' : `${fmtNum(d.await_read_ms, 1)} / ${fmtNum(d.await_write_ms, 1)} ms`;
}

// Inference panel (bead ahd-9a7): status tile, throughput tiles, KV cache.
function renderInferenceData() {
  const d = latest.inference;
  if (!d) return;

  const badge = $('inf-status');
  const busy = d.status === 'busy';
  const known = !degraded.inference && (busy || d.status === 'idle');
  badge.textContent = known ? (busy ? 'BUSY' : 'IDLE') : 'UNKNOWN';
  badge.classList.toggle('busy', busy && known);
  badge.classList.toggle('unknown', !known);
  badge.title = known
    ? 'queue state from the engine /health counters'
    : 'engine unreachable — last known state, not current';

  $('inf-model').textContent = d.model ?? '—';
  const va = d.version_api, ve = d.version_engine;
  $('inf-versions').textContent = va == null && ve == null
    ? 'versions unknown'
    : `api ${va ?? '?'} · engine ${ve ?? '?'}`;
  $('inf-inflight').textContent = fmtInt(d.in_flight);
  $('inf-queued').textContent = fmtInt(d.queued);
  $('inf-slots').textContent = fmtInt(d.slots);

  $('inf-prompt-ts').textContent = fmtNum(d.prompt_tokens_per_s, 1);
  $('inf-gen-ts').textContent = fmtNum(d.generated_tokens_per_s, 1);

  // KV cache: prefer the reported ratio; derive from token counts if absent.
  let ratio = Number.isFinite(d.kv_cache_usage_ratio) ? d.kv_cache_usage_ratio : null;
  if (ratio == null && Number.isFinite(d.kv_cache_tokens) &&
      Number.isFinite(d.kv_cache_total_tokens) && d.kv_cache_total_tokens > 0) {
    ratio = d.kv_cache_tokens / d.kv_cache_total_tokens;
  }
  $('kv-fill').style.width = ratio == null ? '0%' : `${Math.min(100, Math.max(0, ratio * 100)).toFixed(1)}%`;
  const tokens = Number.isFinite(d.kv_cache_tokens) && Number.isFinite(d.kv_cache_total_tokens)
    ? `${fmtInt(d.kv_cache_tokens)} / ${fmtInt(d.kv_cache_total_tokens)} tokens`
    : '—';
  $('kv-text').textContent = ratio == null ? tokens : `${tokens} (${(ratio * 100).toFixed(1)}%)`;

  $('inf-pcache').textContent = fmtBytes(d.prompt_cache_bytes);
}

// ── Polling loops (self-scheduling: no overlap if a request hangs) ─────────
// snapshotLoop is the polling fallback: it runs only while the stream client
// has dropped to polling (ahd-zml), never alongside a healthy stream.
let pollingEnabled = false;

async function snapshotLoop() {
  if (!pollingEnabled) return;
  await Promise.allSettled([
    loadSnapshot('memory'), loadSnapshot('cpu'), loadSnapshot('temperature'),
    loadSnapshot('power'), loadSnapshot('disk'), loadSnapshot('inference'),
  ]);
  if (pollingEnabled) setTimeout(snapshotLoop, SNAPSHOT_MS);
}

function startSnapshotPolling() {
  if (pollingEnabled) return;
  pollingEnabled = true;
  snapshotLoop();
}

function stopSnapshotPolling() {
  pollingEnabled = false;
}

async function historyLoop() {
  await Promise.allSettled([
    loadHistory('memory'), loadHistory('cpu'), loadHistory('temperature'),
    loadHistory('power'), loadHistory('disk'), loadHistory('inference'),
  ]);
  setTimeout(historyLoop, HISTORY_MS);
}

// ── SSE snapshot stream (ahd-zml, decision 5.1 as amended) ──────────────────
// Contract: docs/openapi.yaml GET /api/v1/stream — one `snapshot` event per
// sampler tick (~5 s), data = StreamSnapshot {tick, time, sources}; `sources`
// is an array of the same SourceStatus envelopes as the REST routes, so the
// 5.4 panel state machine applies unchanged. Heartbeats are SSE comment lines
// (`: ping`) which EventSource does not surface, so freshness is judged by
// snapshot events alone (watchdog below).
const STREAM_URL = API_BASE + '/stream';
const SAMPLE_INTERVAL_MS = 5000;                    // sampler tick (decision 4.2)
const STREAM_STALE_MS = Math.max(3 * SAMPLE_INTERVAL_MS, 10000);
const STREAM_MAX_ERRORS = 3;   // consecutive errors with no event -> polling fallback
const STREAM_RETRY_MS = 60000; // while on fallback, retry the stream at this cadence
const SOURCE_NAMES = ['memory', 'cpu', 'temperature', 'power', 'disk', 'inference'];

const transportEl = $('transport');
function setTransport(mode) {
  if (transportEl) transportEl.textContent = `transport: ${mode}`;
}

class StreamClient {
  constructor(url) {
    this.url = url;
    this.es = null;
    this.lastEventAt = 0;
    this.consecutiveErrors = 0;
    this.onPollingFallback = false;
    this.retryTimer = null;
  }

  start() {
    this.open();
    setInterval(() => this.checkFreshness(), 1000);
  }

  open() {
    clearTimeout(this.retryTimer);
    this.es = new EventSource(this.url);
    this.lastEventAt = Date.now(); // grace period until the first tick arrives
    this.es.addEventListener('snapshot', (ev) => this.onSnapshot(ev));
    this.es.addEventListener('error', () => this.onError());
    // On error, EventSource reconnects by itself; we only intervene via the
    // watchdog (stalled connection) or the error threshold (startFallback).
  }

  onSnapshot(ev) {
    let snap = null;
    try { snap = JSON.parse(ev.data); } catch { return; } // malformed event: ignore
    this.lastEventAt = Date.now();
    this.consecutiveErrors = 0;

    // Contract: sources is an array keyed by `source`; accept a plain map too.
    const map = {};
    const src = snap && snap.sources;
    if (Array.isArray(src)) {
      for (const env of src) {
        if (env && typeof env === 'object' && env.source) map[env.source] = env;
      }
    } else if (src && typeof src === 'object') {
      Object.assign(map, src);
    }
    for (const name of SOURCE_NAMES) applySnapshot(name, map[name] ?? null);

    if (this.onPollingFallback) this.stopFallback();
    setTransport('stream');
  }

  onError() {
    this.consecutiveErrors += 1;
    if (this.consecutiveErrors >= STREAM_MAX_ERRORS) this.startFallback();
  }

  // Watchdog: replaces the old "fetch rejected means OFFLINE" rule. A stream
  // can die silently (half-open TCP, frozen proxy), so no event within
  // STREAM_STALE_MS drives the OFFLINE path and forces a reconnect; repeated
  // stalls count like errors so a stuck stream eventually falls back.
  checkFreshness() {
    if (this.onPollingFallback || !this.es) return;
    if (Date.now() - this.lastEventAt <= STREAM_STALE_MS) return;
    for (const name of SOURCE_NAMES) applySnapshot(name, null);
    this.consecutiveErrors += 1;
    if (this.consecutiveErrors >= STREAM_MAX_ERRORS) this.startFallback();
    else this.forceReconnect();
  }

  forceReconnect() {
    if (this.es) this.es.close();
    this.open();
  }

  startFallback() {
    if (this.es) { this.es.close(); this.es = null; }
    this.consecutiveErrors = 0;
    if (!this.onPollingFallback) {
      this.onPollingFallback = true;
      setTransport('polling');
      startSnapshotPolling();
    }
    // Keep polling until the stream actually delivers an event again, so
    // there is never a gap between transports.
    clearTimeout(this.retryTimer);
    this.retryTimer = setTimeout(() => this.open(), STREAM_RETRY_MS);
  }

  stopFallback() {
    this.onPollingFallback = false;
    clearTimeout(this.retryTimer);
    stopSnapshotPolling();
  }
}

const stream = new StreamClient(STREAM_URL);

// A frozen/backgrounded tab silently drops streams and EventSource retry is
// opaque, so on re-show, if our last event is stale, refresh everything now
// and reconnect rather than waiting for the watchdog.
document.addEventListener('visibilitychange', () => {
  if (document.visibilityState !== 'visible') return;
  if (Date.now() - stream.lastEventAt <= STREAM_STALE_MS) return;
  for (const name of SOURCE_NAMES) {
    loadSnapshot(name);
    loadHistory(name);
  }
  if (!stream.onPollingFallback) stream.forceReconnect();
});

// ── Boot ─────────────────────────────────────────────────────────────────────
$('api-base').textContent = API_BASE;
setTransport('stream');
initWindowSelector();
loadLayout();            // ahd-4g6: before initCharts so saved chart heights apply first
initLayoutControls();
initCharts();
$('reset-layout').addEventListener('click', resetLayout);
stream.start();
historyLoop();
