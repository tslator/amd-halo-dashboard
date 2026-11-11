/* AMD Halo Dashboard — Phase 3 frontend (vanilla ES2022, no build step).
 *
 * Contract: docs/openapi.yaml. Decisions: docs/decisions.md
 *   5.2 — snapshots polled every 3 s; history every 30 s + on window change.
 *   5.3 — API returns bytes + ISO-8601 UTC; the UI formats units/times.
 *   5.4 — per-source result objects {source, ok, stale, error, timestamp, data};
 *        stale responses carry the last good value; HTTP stays 200 on
 *        collector failure, so a fetch rejection means the *backend* is
 *        unreachable (OFFLINE), while ok=false means a collector is stale.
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

const SNAPSHOT_MS = 3000;   // decision 5.2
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

/** DRAM bandwidth counter (MB/s, decimal — matches the SMU unit). */
const fmtMBs = (n) => (n == null || !Number.isFinite(n) ? '—' : `${fmtNum(n, 0)} MB/s`);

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
  inference: {
    panel: $('inference-panel'), banner: $('inference-banner'), updated: $('inference-updated'),
    render: () => renderInferenceData(),
    historyNote: $('inf-history-note'),
  },
};

// Last raw payloads, kept so panels can re-render without refetching.
const latest = { memory: null, inference: null };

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
    setBanner(p, 'offline', 'OFFLINE — cannot reach dashboard API');
  }
}

async function loadSnapshot(name) {
  try {
    applySnapshot(name, await fetchJSON(`/${name}`));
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
    applyHistory(name, await fetchJSON(`/${name}/history?window=${currentWindow}`));
  } catch {
    applyHistory(name, null);
  }
}

// ── Window selector (shared by both history charts) ────────────────────────
let currentWindow = '1h';

function initWindowSelector() {
  const sel = $('window-selector');
  sel.addEventListener('click', (ev) => {
    const btn = ev.target.closest('button[data-window]');
    if (!btn || btn.dataset.window === currentWindow) return;
    currentWindow = btn.dataset.window;
    for (const b of sel.querySelectorAll('button')) b.classList.toggle('active', b === btn);
    loadHistory('memory');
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
  const chart = name === 'memory' ? memChart : infChart;
  const pts = result.points;
  chart.data.labels = pts.map((pt) => chartLabel(pt.t, result.window));
  if (name === 'memory') {
    chart.data.datasets[0].data = pts.map((pt) => pt.used_bytes ?? null);
    chart.data.datasets[1].data = pts.map((pt) => pt.model_allocated_bytes ?? null);
    chart.data.datasets[2].data = pts.map((pt) => pt.gtt_used_bytes ?? null);
    chart.data.datasets[3].data = pts.map((pt) => pt.dram_read_mb_per_s ?? null);
    chart.data.datasets[4].data = pts.map((pt) => pt.dram_write_mb_per_s ?? null);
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

// Inference panel (bead ahd-9a7): status tile, throughput tiles, KV cache.
function renderInferenceData() {
  const d = latest.inference;
  if (!d) return;

  const badge = $('inf-status');
  const busy = d.status === 'busy';
  const known = busy || d.status === 'idle';
  badge.textContent = known ? (busy ? 'BUSY' : 'IDLE') : 'UNKNOWN';
  badge.classList.toggle('busy', busy);
  badge.classList.toggle('unknown', !known);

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
async function snapshotLoop() {
  await Promise.allSettled([loadSnapshot('memory'), loadSnapshot('inference')]);
  setTimeout(snapshotLoop, SNAPSHOT_MS);
}

async function historyLoop() {
  await Promise.allSettled([loadHistory('memory'), loadHistory('inference')]);
  setTimeout(historyLoop, HISTORY_MS);
}

// ── Boot ─────────────────────────────────────────────────────────────────────
$('api-base').textContent = API_BASE;
initWindowSelector();
initCharts();
snapshotLoop();
historyLoop();
