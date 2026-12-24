// Mock of the halo-dashboard API contract (docs/openapi.yaml) + static server
// for the real frontend files. Used by the jsdom e2e test.
import { createServer } from 'node:http';
import { readFile } from 'node:fs/promises';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const FRONTEND = path.join(path.dirname(fileURLToPath(import.meta.url)), '..', '..');
const MIME = { '.html': 'text/html', '.js': 'text/javascript', '.css': 'text/css', '.svg': 'image/svg+xml' };

export const state = { tick: 0, tempOk: true };

const now = () => new Date().toISOString();

export function envelopes() {
  const t = state.tick;
  return [
    { source: 'memory', ok: true, stale: false, error: null, timestamp: now(), data: {
        total_bytes: 96 * 2 ** 30, used_bytes: (60 + (t % 20)) * 2 ** 30,
        available_bytes: 30 * 2 ** 30, model_allocated_bytes: 48 * 2 ** 30,
        model_file_backed_bytes: 40 * 2 ** 30, model_anonymous_bytes: 8 * 2 ** 30,
        model_split_error: null, gtt_used_bytes: 40 * 2 ** 30, gtt_total_bytes: 48 * 2 ** 30,
        model_gpu_bytes: 38 * 2 ** 30, dram_read_mb_per_s: 1200, dram_write_mb_per_s: 800 } },
    { source: 'cpu', ok: true, stale: false, error: null, timestamp: now(), data: {
        total_pct: 12 + (t % 30), core_count: 16, core_avg_pct: 14, core_min_pct: 2, core_max_pct: 66,
        per_core_pct: Array.from({ length: 16 }, (_, i) => (i * 7 + t) % 100),
        loadavg_1m: 3.2, loadavg_5m: 2.8, loadavg_15m: 2.1,
        user_pct: 9, system_pct: 3, iowait_pct: 0.4, steal_pct: 0,
        freq_avg_mhz: 3200, freq_max_mhz: 5100 } },
    { source: 'temperature', ok: state.tempOk, stale: !state.tempOk,
      error: state.tempOk ? null : 'hwmon sensors unreadable', timestamp: now(),
      data: { cpu_temp_c: 55 + (t % 10), gpu_temp_c: 44, ssd_temp_c: 41 } },
    { source: 'power', ok: true, stale: false, error: null, timestamp: now(), data: {
        power_w: 30 + (t % 25), power_source: 'amdgpu hwmon PPT' } },
    { source: 'disk', ok: true, stale: false, error: null, timestamp: now(), data: {
        disks: [{ device: 'nvme0', model: 'SN770', size_bytes: 1e12, rotational: false,
          partitions: [{ device: 'nvme0n1p2', fstype: 'ext4', start_bytes: 1e9, size_bytes: 9e11,
            used_bytes: 4e11, total_bytes: 9e11, inodes_used: 1e5, inodes_total: 1e7,
            mountpoints: ['/'] }] }],
        read_bytes_per_s: 12e6, write_bytes_per_s: 5e6, read_iops: 120, write_iops: 60,
        util_pct: 8.5, await_read_ms: 0.2, await_write_ms: 0.4 } },
    { source: 'inference', ok: true, stale: false, error: null, timestamp: now(), data: {
        status: 'busy', model: 'Llama-3.3-70B', version_api: 'v1', version_engine: '0.9',
        in_flight: 4, queued: 1, slots: 4,
        prompt_tokens_per_s: 1500 + t * 10, generated_tokens_per_s: 30.5,
        kv_cache_usage_ratio: 0.913, kv_cache_tokens: 91300, kv_cache_total_tokens: 100000,
        prompt_cache_bytes: 2 ** 30 } },
  ];
}

function history(source) {
  const points = [];
  for (let i = 0; i < 12; i += 1) {
    const t = new Date(Date.now() - i * 60000).toISOString();
    if (source === 'memory') points.push({ t, used_bytes: 60 * 2 ** 30, model_allocated_bytes: 48 * 2 ** 30, gtt_used_bytes: 40 * 2 ** 30, dram_read_mb_per_s: 1000, dram_write_mb_per_s: 700 });
    else if (source === 'cpu') points.push({ t, core_max_pct: 60, core_min_pct: 1, core_avg_pct: 15, total_pct: 14 });
    else if (source === 'temp') points.push({ t, cpu_c: 55, gpu_c: 44, ssd_c: null });
    else if (source === 'power') points.push({ t, package_w: 35 });
    else if (source === 'disk') points.push({ t, read_bytes_per_s: 1e7, write_bytes_per_s: 4e6, util_pct: 7 });
    else points.push({ t, prompt_tokens_per_s: 1500, generated_tokens_per_s: 30, kv_cache_usage_ratio: 0.9 });
  }
  return { source, ok: true, stale: false, error: null, timestamp: now(), window: '1h', points };
}

export function start(port = 8899) {
  const sseClients = new Set();
  const server = createServer(async (req, res) => {
    const url = new URL(req.url, 'http://x');
    const p = url.pathname;
    if (p === '/api/v1/stream') {
      res.writeHead(200, { 'content-type': 'text/event-stream', 'cache-control': 'no-store', connection: 'keep-alive' });
      sseClients.add(res);
      req.on('close', () => sseClients.delete(res));
      return;
    }
    const m = p.match(/^\/api\/v1\/(memory|cpu|temp|power|disk|inference)(\/history)?$/);
    if (m) {
      const src = m[1];
      const env = envelopes().find((e) => e.source === (src === 'temp' ? 'temperature' : src));
      res.writeHead(200, { 'content-type': 'application/json' });
      res.end(JSON.stringify(m[2] ? history(src) : env));
      return;
    }
    // static frontend files
    if (p === '/vendor/chart.umd.min.js') {
      // Chart.js is irrelevant here (no canvas in jsdom): swap the vendored
      // file for a stub so app.js boots exactly as in the browser.
      res.writeHead(200, { 'content-type': 'text/javascript' });
      res.end('window.Chart = class { constructor(el, cfg) { this.canvasId = el.id; this.data = cfg.data; }'
        + ' update() { window.__chartUpdates = (window.__chartUpdates || 0) + 1; } };'
        + 'window.Chart.defaults = { font: {} };');
      return;
    }
    const file = path.join(FRONTEND, p === '/' ? 'index.html' : p.replace(/^\//, ''));
    try {
      const body = await readFile(file);
      res.writeHead(200, { 'content-type': MIME[path.extname(file)] ?? 'application/octet-stream' });
      res.end(body);
    } catch {
      res.writeHead(404); res.end('not found');
    }
  });
  // SSE tick loop: 400 ms so the e2e test sees several ticks quickly.
  const timer = setInterval(() => {
    state.tick += 1;
    const snap = { tick: state.tick, time: now(), sources: envelopes() };
    const msg = `event: snapshot\ndata: ${JSON.stringify(snap)}\n\n`;
    for (const res of sseClients) res.write(msg);
  }, 400);
  server.on('close', () => clearInterval(timer));
  return new Promise((resolve) => server.listen(port, () => resolve({ server, port })));
}
