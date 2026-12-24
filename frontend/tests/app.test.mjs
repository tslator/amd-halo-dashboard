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
    this.parent = null;
    this.attributes = {};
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
  set textContent(v) {
    this._text = String(v);
    this.children.length = 0; // DOM semantics: assigning textContent drops children
  }
  get firstChild() { return this.children[0] ?? null; }

  addEventListener() {}
  removeEventListener() {}
  setAttribute(k, v) { this.attributes[k] = String(v); }
  appendChild(child) {
    // DOM semantics: appending a node that already has a parent moves it,
    // even when the parent is the same element.
    if (child.parent) {
      child.parent.children = child.parent.children.filter((c) => c !== child);
    }
    child.parent = this;
    this.children.push(child);
    return child;
  }
  querySelectorAll() { return []; }
  removeAttribute() {}
}

function makeContext(seed = {}) {
  const els = new Map();
  const fetchCalls = [];
  const responses = new Map(); // url -> payload (or Error to reject)
  const storage = new Map();   // localStorage backing (ahd-4g6)
  if (seed.layout) storage.set('halo-dashboard-layout', seed.layout);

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
    localStorage: {
      getItem: (k) => (storage.has(k) ? storage.get(k) : null),
      setItem: (k, v) => { storage.set(k, String(v)); },
      removeItem: (k) => { storage.delete(k); },
    },
    storage,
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

// ── Disk panel ────────────────────────────────────────────────────────────────

const DISK_DATA = {
  disks: [
    {
      device: '/dev/nvme0n1', model: 'Samsung SSD 990 PRO', size_bytes: 1000,
      rotational: false, removable: false,
      partitions: [
        { device: 'nvme0n1p1', start_bytes: 0, size_bytes: 100, mountpoints: ['/boot'],
          fstype: 'vfat', total_bytes: 200, used_bytes: 140,
          inodes_total: null, inodes_used: null, avail_bytes: 60 },
        { device: 'nvme0n1p2', start_bytes: 250, size_bytes: 500, mountpoints: ['/'],
          fstype: 'ext4', total_bytes: 1000, used_bytes: 900,
          inodes_total: 60000, inodes_used: 3000, avail_bytes: 100 },
      ],
    },
    {
      device: '/dev/sda', model: null, size_bytes: 500, rotational: true, removable: false,
      partitions: [
        { device: 'sda1', start_bytes: null, size_bytes: null, mountpoints: [],
          fstype: null, total_bytes: null, used_bytes: null,
          avail_bytes: null, inodes_total: null, inodes_used: null },
      ],
    },
  ],
  read_bytes_per_s: 5e6, write_bytes_per_s: 2e6, read_iops: 12.4, write_iops: 87.6,
  util_pct: 4.5, inflight: 0, await_read_ms: 0.3, await_write_ms: 1.2,
};

test('disk graphic: segment geometry, used fills, labels and tooltips', async (t) => {
  const ctx = makeContext();
  ctx.applySnapshot('disk', envelope('disk', DISK_DATA));
  const graphic = ctx.el('disk-graphic');

  await t.test('one row per disk, bar width scaled to the largest', () => {
    assert.equal(graphic.children.length, 2);
    const [row0, row1] = graphic.children;
    assert.equal(row0.children[1].style.width, '100.00%');
    assert.equal(row1.children[1].style.width, '50.00%');
  });

  await t.test('disk header: model or device + size + SSD/HDD badge', () => {
    const [row0, row1] = graphic.children;
    const [m0, s0, b0] = row0.children[0].children;
    assert.equal(m0.textContent, 'Samsung SSD 990 PRO');
    assert.equal(s0.textContent, '1000 B');
    assert.equal(b0.textContent, 'SSD');
    const [m1, , b1] = row1.children[0].children;
    assert.equal(m1.textContent, '/dev/sda'); // model null falls back to device
    assert.equal(b1.textContent, 'HDD');
    assert.equal(b1.classList.contains('hdd'), true);
  });

  await t.test('partition segments positioned by start/size', () => {
    const bar = graphic.children[0].children[1];
    assert.equal(bar.children.length, 2); // sda1 has null geometry: skipped
    const [p1, p2] = bar.children;
    assert.equal(p1.style.left, '0.00%');
    assert.equal(p1.style.width, '10.00%');
    assert.equal(p2.style.left, '25.00%');
    assert.equal(p2.style.width, '50.00%');
  });

  await t.test('used% fill with warn (>=70) / bad (>=85) thresholds', () => {
    const [p1, p2] = graphic.children[0].children[1].children;
    assert.equal(p1.children[0].style.width, '70.0%'); // 140/200
    assert.equal(p1.children[0].classList.contains('warn'), true);
    assert.equal(p1.children[0].classList.contains('bad'), false);
    assert.equal(p2.children[0].style.width, '90.0%'); // 900/1000
    assert.equal(p2.children[0].classList.contains('bad'), true);
  });

  await t.test('mountpoint label (device when unmounted) + title tooltip', () => {
    const [p1, p2] = graphic.children[0].children[1].children;
    assert.equal(p1.children[1].textContent, '/boot 70%');
    assert.equal(p2.children[1].textContent, '/ 90%');
    assert.match(p2.title, /nvme0n1p2/);
    assert.match(p2.title, /ext4/);
    assert.match(p2.title, /900 B \/ 1000 B/);
    assert.match(p2.title, /inodes/);
  });

  await t.test('I/O tiles (MB/s decimal, em-dash-free payload here)', () => {
    assert.equal(ctx.el('disk-read').textContent, '5 MB/s');
    assert.equal(ctx.el('disk-write').textContent, '2 MB/s');
    assert.equal(ctx.el('disk-iops').textContent, '12 / 88');
    assert.equal(ctx.el('disk-util').textContent, '4.5%');
    assert.equal(ctx.el('disk-await').textContent, '0.3 / 1.2 ms');
  });
});

test('disk graphic rebuilds only when the device set changes', async (t) => {
  const ctx = makeContext();
  ctx.applySnapshot('disk', envelope('disk', DISK_DATA));
  const graphic = ctx.el('disk-graphic');
  const seg = graphic.children[0].children[1].children[1];

  const second = structuredClone(DISK_DATA);
  second.disks[0].partitions[1].used_bytes = 500; // same devices, new usage
  ctx.applySnapshot('disk', envelope('disk', second));
  await t.test('same device list: DOM reused, fill updated in place', () => {
    assert.equal(graphic.children.length, 2);
    assert.equal(graphic.children[0].children[1].children[1], seg);
    assert.equal(seg.children[0].style.width, '50.0%');
  });

  const grown = structuredClone(second);
  grown.disks[0].partitions.push({
    device: 'nvme0n1p3', start_bytes: 800, size_bytes: 200, mountpoints: ['/data'],
    fstype: 'ext4', total_bytes: 100, used_bytes: 10,
    inodes_total: null, inodes_used: null, avail_bytes: 90,
  });
  ctx.applySnapshot('disk', envelope('disk', grown));
  await t.test('new partition appears: graphic rebuilt', () => {
    assert.equal(graphic.children.length, 2);
    assert.notEqual(graphic.children[0].children[1].children[1], seg);
    assert.equal(graphic.children[0].children[1].children.length, 3);
  });
});

test('disk tiles render warm-up nulls as em-dashes and degrade like other panels', async (t) => {
  const ctx = makeContext();
  const warmup = {
    disks: [], read_bytes_per_s: null, write_bytes_per_s: null, read_iops: null,
    write_iops: null, util_pct: null, inflight: null, await_read_ms: null, await_write_ms: null,
  };
  ctx.applySnapshot('disk', envelope('disk', warmup));
  await t.test('first poll: all I/O tiles em-dash', () => {
    for (const id of ['disk-read', 'disk-write', 'disk-iops', 'disk-util', 'disk-await']) {
      assert.equal(ctx.el(id).textContent, '—', id);
    }
  });

  ctx.applySnapshot('disk', envelope('disk', warmup, false, 'diskstats unreadable'));
  await t.test('STALE banner + dim via the shared state machine', () => {
    assert.equal(ctx.el('disk-banner').hidden, false);
    assert.match(ctx.el('disk-banner').textContent, /^STALE .*diskstats unreadable$/);
    assert.equal(ctx.el('disk-panel').classList.contains('dim'), true);
  });
});

test('disk history maps read/write MB/s and util on the dual axis', async (t) => {
  const ctx = makeContext();
  const chart = Chart(ctx, 'disk-chart');
  ctx.responses.set('/api/v1/disk/history?window=1h', {
    ...envelope('disk', null),
    ok: true,
    window: '1h',
    points: [
      { t: NOW, read_bytes_per_s: 2e6, write_bytes_per_s: 1e6, util_pct: 50 },
      { t: NOW, read_bytes_per_s: null, write_bytes_per_s: 3e6, util_pct: null },
    ],
  });
  await ctx.loadHistory('disk');
  await t.test('bytes/s converted to decimal MB/s; util passthrough with nulls', () => {
    assert.deepEqual(chart.data.datasets[0].data, [2, null]);
    assert.deepEqual(chart.data.datasets[1].data, [1, 3]);
    assert.deepEqual(chart.data.datasets[2].data, [50, null]);
    assert.equal(chart.data.datasets[2].yAxisID, 'y1');
    assert.equal(chart.options.scales.y1.max, 100);
    assert.match(ctx.el('disk-history-note').textContent, /history 1h · 2 pts/);
  });
});

// ── Wiring ────────────────────────────────────────────────────────────────────

test('boot wires the new sources into the polled history loop', async () => {
  const ctx = makeContext();
  await flush();
  for (const url of ['/api/v1/temp/history?window=1h', '/api/v1/power/history?window=1h',
                     '/api/v1/disk/history?window=1h']) {
    assert.ok(ctx.fetchCalls.includes(url), `missing boot fetch for ${url}`);
  }
});

test('disk snapshot route is plain /disk (no route override)', async () => {
  const ctx = makeContext();
  ctx.responses.set('/api/v1/disk', envelope('disk', { disks: [] }));
  await ctx.loadSnapshot('disk');
  assert.ok(ctx.fetchCalls.includes('/api/v1/disk'), ctx.fetchCalls.join(','));
});

// ── Panel layout (ahd-4g6) ────────────────────────────────────────────────────

const DEFAULT_ORDER = ['memory', 'cpu', 'temperature', 'power', 'disk', 'inference'];
const PANEL_DOM_IDS = {
  memory: 'memory-panel', cpu: 'cpu-panel', temperature: 'temp-panel',
  power: 'power-panel', disk: 'disk-panel', inference: 'inference-panel',
};

test('parseLayout validates and repairs persisted state', () => {
  const ctx = makeContext();
  // Arrays returned from the vm context have a foreign prototype: copy them
  // into this realm before strict deepEqual.
  const d = ctx.parseLayout(null);
  assert.deepEqual([...d.order], DEFAULT_ORDER);
  assert.deepEqual({ ...d.sizes }, {});

  const fixed = ctx.parseLayout(JSON.stringify({
    order: ['disk', 'bogus', 'disk', 'memory'],
    sizes: {
      memory: { span: 2, chartH: 5000 },
      cpu: { span: 1, chartH: -50 },
      ghost: { span: 2 },
    },
  }));
  assert.deepEqual([...fixed.order], ['disk', 'memory', 'cpu', 'temperature', 'power', 'inference']);
  assert.deepEqual({ ...fixed.sizes.memory }, { span: 2, chartH: 900 }); // chartH clamped
  assert.deepEqual({ ...fixed.sizes.cpu }, { chartH: 120 });             // span 1 dropped, chartH clamped
  assert.equal(fixed.sizes.ghost, undefined);                            // unknown panel dropped
  assert.equal(ctx.parseLayout('{not json').order.length, 6);            // malformed -> default
});

test('boot applies the default layout: order, no spans, 240px charts', () => {
  const ctx = makeContext();
  const grid = ctx.el('grid');
  assert.deepEqual(grid.children.map((c) => c.id), DEFAULT_ORDER.map((n) => PANEL_DOM_IDS[n]));
  assert.equal(ctx.el('mem-chart-box').style.height, '240px');
  assert.equal(ctx.el('memory-panel').classList.contains('span-2'), false);
});

test('boot restores a saved layout from localStorage', () => {
  const ctx = makeContext({
    layout: JSON.stringify({
      order: ['inference', 'memory', 'cpu', 'temperature', 'power', 'disk'],
      sizes: { inference: { span: 2, chartH: 400 } },
    }),
  });
  assert.equal(ctx.el('grid').children[0].id, 'inference-panel');
  assert.equal(ctx.el('inference-panel').classList.contains('span-2'), true);
  assert.equal(ctx.el('inf-chart-box').style.height, '400px');
});

test('span toggle, chart height and reset round-trip through localStorage', () => {
  const ctx = makeContext();
  ctx.setPanelSpan('memory');
  assert.equal(ctx.el('memory-panel').classList.contains('span-2'), true);
  let saved = JSON.parse(ctx.storage.get('halo-dashboard-layout'));
  assert.equal(saved.sizes.memory.span, 2);

  ctx.setChartHeight('memory', 320);
  assert.equal(ctx.el('mem-chart-box').style.height, '320px');
  saved = JSON.parse(ctx.storage.get('halo-dashboard-layout'));
  assert.deepEqual(saved.sizes.memory, { span: 2, chartH: 320 });

  ctx.setPanelSpan('memory'); // back to half width: span key removed, height kept
  assert.equal(ctx.el('memory-panel').classList.contains('span-2'), false);
  saved = JSON.parse(ctx.storage.get('halo-dashboard-layout'));
  assert.deepEqual(saved.sizes.memory, { chartH: 320 });

  ctx.resetLayout();
  assert.equal(ctx.storage.has('halo-dashboard-layout'), false);
  assert.equal(ctx.el('mem-chart-box').style.height, '240px');
  assert.equal(ctx.el('grid').children[0].id, 'memory-panel');
});

test('nudgePanel (keyboard move) reorders and persists, clamped at the edges', () => {
  const ctx = makeContext();
  ctx.nudgePanel('inference', -1);
  const ids = ctx.el('grid').children.map((c) => c.id);
  assert.deepEqual(ids, ['memory-panel', 'cpu-panel', 'temp-panel', 'power-panel',
    'inference-panel', 'disk-panel']);
  const saved = JSON.parse(ctx.storage.get('halo-dashboard-layout'));
  assert.deepEqual(saved.order, ['memory', 'cpu', 'temperature', 'power', 'inference', 'disk']);

  ctx.nudgePanel('memory', 1);
  assert.equal(ctx.el('grid').children[0].id, 'cpu-panel');
  ctx.nudgePanel('inference', -9); // out of range: no change
  assert.equal(ctx.el('grid').children[0].id, 'cpu-panel');
});

test('placePanel (drag-drop move) inserts before or after the target', () => {
  const ctx = makeContext();
  ctx.placePanel('disk', 'memory', true);
  assert.equal(ctx.el('grid').children[0].id, 'disk-panel');

  ctx.placePanel('disk', 'power', false);
  const ids = ctx.el('grid').children.map((c) => c.id);
  assert.equal(ids.indexOf('disk-panel'), ids.indexOf('power-panel') + 1);
  const saved = JSON.parse(ctx.storage.get('halo-dashboard-layout'));
  assert.equal(saved.order.indexOf('disk'), saved.order.indexOf('power') + 1);
});

test('layout controls are built into every panel head and body', () => {
  const ctx = makeContext();
  for (const name of DEFAULT_ORDER) {
    const head = ctx.el(PANEL_DOM_IDS[name].replace('-panel', '-head'));
    const tools = head.children.find((c) => c.classList.contains('panel-tools'));
    assert.ok(tools, `${name}: panel-tools appended to head`);
    assert.ok(tools.children.some((c) => c.classList.contains('grip')), `${name}: grip`);
    assert.ok(tools.children.some((c) => c.classList.contains('span-toggle')), `${name}: span toggle`);
    assert.ok(tools.children.some((c) => c.classList.contains('display-mode')), `${name}: display-mode cycle`);
    const panel = ctx.el(PANEL_DOM_IDS[name]);
    assert.ok(panel.children.some((c) => c.classList.contains('chart-resize')), `${name}: resize handle`);
  }
});

// ── Display modes: graph / gauge / compact (ahd-gmc) ──────────────────────────

test('parseLayout validates the display field', () => {
  const ctx = makeContext();
  const fixed = ctx.parseLayout(JSON.stringify({
    sizes: {
      memory: { display: 'gauge' },
      cpu: { display: 'pie' },                 // unknown mode -> dropped
      power: { display: 'compact', span: 2 },
      disk: { display: 42 },                   // non-string -> dropped
    },
  }));
  assert.deepEqual({ ...fixed.sizes.memory }, { display: 'gauge' });
  assert.equal(fixed.sizes.cpu, undefined);
  assert.deepEqual({ ...fixed.sizes.power }, { display: 'compact', span: 2 });
  assert.equal(fixed.sizes.disk, undefined);
});

test('boot applies display modes: default graph, restored from storage', () => {
  const ctx = makeContext({
    layout: JSON.stringify({ sizes: { cpu: { display: 'compact' } } }),
  });
  assert.equal(ctx.el('cpu-panel').dataset.display, 'compact');
  assert.equal(ctx.el('memory-panel').dataset.display, 'graph');
});

test('cycleDisplay cycles graph -> gauge -> compact -> graph and persists', () => {
  const ctx = makeContext();
  assert.equal(ctx.el('power-panel').dataset.display, 'graph');
  ctx.cycleDisplay('power');
  assert.equal(ctx.el('power-panel').dataset.display, 'gauge');
  assert.equal(JSON.parse(ctx.storage.get('halo-dashboard-layout')).sizes.power.display, 'gauge');
  ctx.cycleDisplay('power');
  assert.equal(ctx.el('power-panel').dataset.display, 'compact');
  ctx.cycleDisplay('power');
  assert.equal(ctx.el('power-panel').dataset.display, 'graph');
});

test('ringArc clamps to 0..1 and treats invalid input as empty', () => {
  const ctx = makeContext();
  assert.equal(ctx.ringArc(50, 100), 0.5);
  assert.equal(ctx.ringArc(-5, 100), 0);
  assert.equal(ctx.ringArc(150, 100), 1);
  assert.equal(ctx.ringArc(null, 100), 0);
  assert.equal(ctx.ringArc(10, 0), 0);
  assert.equal(ctx.ringArc(10, Number.NaN), 0);
});

test('ringsSvg draws track + arc geometry and escapes text', () => {
  const ctx = makeContext();
  const svg = ctx.ringsSvg({
    rings: [{ value: 25, max: 100, color: '#3fb97f', label: 'X', text: '25%' }],
    center: [{ text: '<script>&"', size: 20 }],
  }, 180);
  assert.match(svg, /^<svg viewBox="0 0 180 180"/);
  // one ring: thickness 12, r = 90 - 6 - 2 = 82, circ = 515.2; quarter fill = 128.8
  assert.match(svg, /stroke-dasharray="128\.8 515\.2"/);
  assert.match(svg, /transform="rotate\(-90 90 90\)"/);
  assert.match(svg, /aria-label="X: 25%"/);
  assert.ok(!svg.includes('<script'), 'center text must be escaped');
  assert.match(svg, /&lt;script&gt;&amp;&quot;/);
});

test('snapshot renders rings only outside graph mode', () => {
  const ctx = makeContext();
  ctx.applySnapshot('temperature', envelope('temperature', {
    cpu_temp_c: 81, gpu_temp_c: 40, ssd_temp_c: null,
  }));
  assert.equal(ctx.el('temp-rings').innerHTML, ''); // graph mode: nothing drawn
  ctx.cycleDisplay('temperature'); // -> gauge
  const html = ctx.el('temp-rings').innerHTML;
  assert.match(html, /^<svg/);
  assert.match(html, /CPU \(Tctl\): 81 °C/);       // aria summary of ring texts
  assert.match(html, /stroke="#e0a63d"/);          // 81 °C >= warn 80 -> amber
  assert.match(html, /stroke="#29313a"/);          // empty SSD ring keeps its track
});

test('inference rings center the engine state (compact mockup layout)', () => {
  const ctx = makeContext();
  ctx.cycleDisplay('inference');
  ctx.cycleDisplay('inference'); // -> compact
  ctx.applySnapshot('inference', envelope('inference', {
    status: 'busy', model: 'Llama-3.3-70B', slots: 4, in_flight: 4, queued: 1,
    prompt_tokens_per_s: 1752.2, generated_tokens_per_s: 30.5, kv_cache_usage_ratio: 0.913,
  }));
  const html = ctx.el('inf-rings').innerHTML;
  assert.match(html, /BUSY/);
  assert.match(html, /4 \/ 4 SLOTS/);
  assert.match(html, /Llama-3\.3-70B/);
  assert.match(html, /KV cache: 91\.3%/);
});

// ── helpers ───────────────────────────────────────────────────────────────────

function Chart(ctx, canvasId) {
  const chart = ctx.Chart.instances.find((c) => c.canvasId === canvasId);
  assert.ok(chart, `chart for #${canvasId} not initialised`);
  return chart;
}
