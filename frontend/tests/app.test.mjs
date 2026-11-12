/** Frontend tests for app.js (beads ahd-88y.5: temperature + power panels).
 *
 * The frontend is a build-step-free browser script, so there is no npm test
 * runner: these tests load app.js into a `vm` context with minimal stubs for
 * the browser globals it touches (document, Chart, EventSource, fetch) and
 * exercise the panel state machine and history-chart wiring.
 *
 * Run: node --test frontend/tests/app.test.mjs
 *   (the directory form `node --test frontend/tests` does not resolve here
 *   because there is no package.json — this repo keeps the frontend build-free)
 */
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import vm from 'node:vm';

const APP_PATH = path.join(path.dirname(fileURLToPath(import.meta.url)), '..', 'app.js');

// ── Browser stubs ─────────────────────────────────────────────────────────────

class El {
  constructor(id) {
    this.id = id;
    this.hidden = false;
    this.title = '';
    this.style = {};
    this.dataset = {};
    this.children = [];
    this._text = '';
    this._classes = new Set();
    const classes = this._classes;
    this.classList = {
      add: (c) => classes.add(c),
      remove: (c) => classes.delete(c),
      contains: (c) => classes.has(c),
      toggle: (c, on) => {
        const want = on === undefined ? !classes.has(c) : Boolean(on);
        if (want) classes.add(c); else classes.delete(c);
        return want;
      },
    };
  }

  get textContent() { return this._text; }
  set textContent(v) { this._text = String(v); }
  get firstChild() { return this.children[0] ?? null; }

  addEventListener() {}
  appendChild(child) { this.children.push(child); return child; }
  querySelectorAll() { return []; }
  removeAttribute() {}
}

function makeContext() {
  const els = new Map();
  const fetchCalls = [];
  const responses = new Map(); // url -> payload (or Error to reject)

  class ChartStub {
    constructor(el, cfg) {
      this.canvasId = el.id;
      this.data = cfg.data;
      this.options = cfg.options;
      this.updates = 0;
      ChartStub.instances.push(this);
    }

    update() { this.updates += 1; }
  }
  ChartStub.instances = [];
  ChartStub.defaults = { font: {} };

  class EventSourceStub {
    constructor(url) { this.url = url; }
    addEventListener() {}
    close() {}
  }

  const context = {
    document: {
      getElementById: (id) => {
        if (!els.has(id)) els.set(id, new El(id));
        return els.get(id);
      },
      createElement: (tag) => new El(`<${tag}>`),
      addEventListener() {},
      visibilityState: 'visible',
    },
    Chart: ChartStub,
    EventSource: EventSourceStub,
    location: { search: '' },
    URLSearchParams,
    AbortController,
    structuredClone,
    console,
    // Timers are inert: the watchdog/loops must not fire during a test.
    setTimeout: () => 0,
    clearTimeout: () => {},
    setInterval: () => 0,
    clearInterval: () => {},
    fetchCalls,
    responses,
    el: (id) => context.document.getElementById(id),
  };
  context.fetch = async (url) => {
    context.fetchCalls.push(url);
    const payload = context.responses.get(url);
    if (payload instanceof Error) throw payload;
    if (payload === undefined) throw new Error(`no stub for ${url}`);
    return { ok: true, json: async () => structuredClone(payload) };
  };
  vm.createContext(context);
  vm.runInContext(readFileSync(APP_PATH, 'utf8'), context);
  // Let the boot-time historyLoop promises settle.
  return context;
}

/** Drain pending microtasks (fetch stub resolutions, applyHistory chains). */
const flush = () => new Promise((resolve) => setImmediate(resolve));

const NOW = '2026-11-12T12:00:00Z';
const envelope = (source, data, ok = true, error = null) => ({
  source, ok, stale: !ok, error, timestamp: NOW, data,
});

// ── Temperature panel ─────────────────────────────────────────────────────────

test('temperature tiles render degC and nulls as em-dashes', async (t) => {
  const ctx = makeContext();
  ctx.applySnapshot('temperature', envelope('temperature', {
    cpu_temp_c: 45.25, gpu_temp_c: 38.0, ssd_temp_c: null,
  }));
  await t.test('values', () => {
    assert.equal(ctx.el('temp-cpu').textContent, '45.3 °C');
    assert.equal(ctx.el('temp-gpu').textContent, '38 °C');
  });
  await t.test('absent SSD sensor', () => {
    assert.equal(ctx.el('temp-ssd').textContent, '—');
  });
});

test('temperature panel degrades like the existing panels', async (t) => {
  const ctx = makeContext();
  ctx.applySnapshot('temperature', envelope('temperature', { cpu_temp_c: 40 }));
  assert.equal(ctx.el('temp-banner').hidden, true);
  assert.equal(ctx.el('temp-panel').classList.contains('dim'), false);

  ctx.applySnapshot('temperature', envelope(
    'temperature', { cpu_temp_c: 40 }, false, 'hwmon sensors unreadable',
  ));
  await t.test('STALE keeps last good data and dims the panel', () => {
    assert.equal(ctx.el('temp-banner').hidden, false);
    assert.match(ctx.el('temp-banner').textContent, /^STALE .*hwmon sensors unreadable$/);
    assert.equal(ctx.el('temp-panel').classList.contains('dim'), true);
    assert.equal(ctx.el('temp-cpu').textContent, '40 °C'); // last good value stays
  });

  ctx.applySnapshot('temperature', null);
  await t.test('OFFLINE on unreachable backend', () => {
    assert.match(ctx.el('temp-banner').textContent, /^OFFLINE/);
  });
});

test('temperature snapshot route is /temp (source name differs)', async (t) => {
  const ctx = makeContext();
  ctx.responses.set('/api/v1/temp', envelope('temperature', { cpu_temp_c: 41 }));
  await ctx.loadSnapshot('temperature');
  await t.test('fetched the route, not the source name', () => {
    assert.ok(ctx.fetchCalls.includes('/api/v1/temp'), ctx.fetchCalls.join(','));
    assert.equal(ctx.el('temp-cpu').textContent, '41 °C');
  });
});

test('temperature history maps points and hides the SSD line when absent', async (t) => {
  const ctx = makeContext();
  const chart = Chart(ctx, 'temp-chart');
  ctx.responses.set('/api/v1/temp/history?window=1h', {
    ...envelope('temperature', null),
    ok: true,
    window: '1h',
    points: [
      { t: NOW, cpu_c: 40, gpu_c: 35, ssd_c: null },
      { t: NOW, cpu_c: null, gpu_c: 36, ssd_c: null },
    ],
  });
  await ctx.loadHistory('temperature');
  await t.test('cpu/gpu series map, all-null SSD stays hidden', () => {
    assert.deepEqual(chart.data.datasets[0].data, [40, null]);
    assert.deepEqual(chart.data.datasets[1].data, [35, 36]);
    assert.deepEqual(chart.data.datasets[2].data, [null, null]);
    assert.equal(chart.data.datasets[2].hidden, true);
    assert.match(ctx.el('temp-history-note').textContent, /history 1h · 2 pts/);
  });

  ctx.responses.set('/api/v1/temp/history?window=1h', {
    ...envelope('temperature', null),
    ok: true,
    window: '1h',
    points: [{ t: NOW, cpu_c: 40, gpu_c: 35, ssd_c: 42 }],
  });
  await ctx.loadHistory('temperature');
  await t.test('SSD line appears once the window has sensor data', () => {
    assert.deepEqual(chart.data.datasets[2].data, [42]);
    assert.equal(chart.data.datasets[2].hidden, false);
  });
});

// ── Power panel ───────────────────────────────────────────────────────────────

test('power tile renders watts and the hwmon source diagnostic', async (t) => {
  const ctx = makeContext();
  ctx.applySnapshot('power', envelope('power', {
    power_w: 12.34, power_source: 'power1_average',
  }));
  await t.test('values', () => {
    assert.equal(ctx.el('power-w').textContent, '12.3 W');
    assert.equal(ctx.el('power-source').textContent, 'power1_average');
  });

  ctx.applySnapshot('power', envelope('power', { power_w: null, power_source: null }));
  await t.test('nulls render as em-dashes', () => {
    assert.equal(ctx.el('power-w').textContent, '—');
    assert.equal(ctx.el('power-source').textContent, '—');
  });
});

test('power history maps package_w and annotates failures', async (t) => {
  const ctx = makeContext();
  const chart = Chart(ctx, 'power-chart');
  ctx.responses.set('/api/v1/power/history?window=1h', {
    ...envelope('power', null),
    ok: true,
    window: '1h',
    points: [{ t: NOW, package_w: 8.5 }, { t: NOW, package_w: null }],
  });
  await ctx.loadHistory('power');
  await t.test('series mapping', () => {
    assert.deepEqual(chart.data.datasets[0].data, [8.5, null]);
  });

  ctx.responses.set('/api/v1/power/history?window=1h', new Error('boom'));
  await ctx.loadHistory('power');
  await t.test('history unavailable keeps the chart, annotates the note', () => {
    assert.equal(ctx.el('power-history-note').textContent, 'history unavailable');
    assert.ok(ctx.el('power-history-note').classList.contains('error'));
    assert.deepEqual(chart.data.datasets[0].data, [8.5, null]); // chart kept
  });
});

// ── Wiring ────────────────────────────────────────────────────────────────────

test('boot wires the new sources into the polled history loop', async () => {
  const ctx = makeContext();
  await flush();
  for (const url of ['/api/v1/temp/history?window=1h', '/api/v1/power/history?window=1h']) {
    assert.ok(ctx.fetchCalls.includes(url), `missing boot fetch for ${url}`);
  }
});

// ── helpers ───────────────────────────────────────────────────────────────────

function Chart(ctx, canvasId) {
  const chart = ctx.Chart.instances.find((c) => c.canvasId === canvasId);
  assert.ok(chart, `chart for #${canvasId} not initialised`);
  return chart;
}
