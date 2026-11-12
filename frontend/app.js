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
    render: () => renderMemoryData(),
    historyNote: $('mem-history-note'),
  },
  cpu: {
    panel: $('cpu-panel'), banner: $('cpu-banner'), updated: $('cpu-updated'),
    render: () => renderCpuData(),
    historyNote: $('cpu-history-note'),
  },
  temperature: {
    panel: $('temp-panel'), banner: $('temp-banner'), updated: $('temp-updated'),
    render: () => renderTempData(),
    historyNote: $('temp-history-note'),
    route: 'temp', // REST path segment differs from the source name (ahd-88y.5)
  },
  power: {
    panel: $('power-panel'), banner: $('power-banner'), updated: $('power-updated'),
    render: () => renderPowerData(),
    historyNote: $('power-history-note'),
  },
  disk: {
    panel: $('disk-panel'), banner: $('disk-banner'), updated: $('disk-updated'),
    render: () => renderDiskData(),
    historyNote: $('disk-history-note'),
  },
  inference: {
    panel: $('inference-panel'), banner: $('inference-banner'), updated: $('inference-updated'),
    render: () => renderInferenceData(),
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
initCharts();
stream.start();
historyLoop();
