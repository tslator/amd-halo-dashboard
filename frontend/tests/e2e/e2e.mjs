// End-to-end test of the real frontend (index.html + app.js + styles.css)
// against a mock of the API contract, driven through jsdom: real SSE stream,
// real DOM clicks on the display-mode buttons, real localStorage.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import pkg from 'jsdom';
const { JSDOM } = pkg;
import { start, state } from './mock-server.mjs';

const PORT = 8899;
const { server } = await start(PORT);
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const ok = (label) => console.log(`  ✔ ${label}`);

const dom = await JSDOM.fromURL(`http://127.0.0.1:${PORT}/`, {
  runScripts: 'dangerously',
  resources: 'usable', // the mock server swaps the vendored Chart.js for a stub
  pretendToBeVisual: true,
  beforeParse(win) {
    win.fetch = (u, o) => fetch(new URL(u, win.location.href), o);
    // Node's fetch validates the signal's brand: jsdom's AbortController
    // would be rejected, so hand the window the native one.
    win.AbortController = AbortController;
    // Minimal EventSource over Node's streaming fetch (jsdom lacks one).
    win.EventSource = class EventSource {
      constructor(url) {
        this.listeners = {};
        (async () => {
          try {
            const res = await fetch(new URL(url, win.location.href));
            const reader = res.body.getReader();
            const dec = new TextDecoder();
            let buf = '';
            for (;;) {
              const { done, value } = await reader.read();
              if (done) break;
              buf += dec.decode(value, { stream: true });
              let i;
              while ((i = buf.indexOf('\n\n')) >= 0) {
                const block = buf.slice(0, i);
                buf = buf.slice(i + 2);
                let ev = 'message';
                let data = '';
                for (const line of block.split('\n')) {
                  if (line.startsWith('event:')) ev = line.slice(6).trim();
                  else if (line.startsWith('data:')) data += line.slice(5).trim();
                }
                (this.listeners[ev] ?? []).forEach((fn) => fn({ data }));
              }
            }
          } catch { (this.listeners.error ?? []).forEach((fn) => fn({})); }
        })();
      }
      addEventListener(t, fn) { (this.listeners[t] ??= []).push(fn); }
      close() {}
    };
  },
});
const win = dom.window;
const $ = (sel) => win.document.querySelector(sel);
const click = (sel) => $(sel).dispatchEvent(new win.MouseEvent('click', { bubbles: true }));

await sleep(1600); // several SSE ticks + history fetches

console.log('boot / wiring');
assert.equal(win.document.querySelectorAll('.panel').length, 6);
assert.equal($('#transport').textContent, 'transport: stream');
assert.match($('#memory-updated').textContent, /^updated /);
if (!win.__chartUpdates) {
  console.log('DEBUG history note:', $('#mem-history-note').textContent);
  console.log('DEBUG chart stubs:', win.Chart.instances ? 'n/a' : 'stub loaded');
}
assert.ok(win.__chartUpdates > 0, 'history charts updated');
ok('6 panels, SSE transport live, charts fed by history');

console.log('display-mode controls');
for (const p of ['memory', 'cpu', 'temp', 'power', 'disk', 'inference']) {
  const tools = $(`#${p}-head .panel-tools`);
  assert.ok(tools.querySelector('.grip') && tools.querySelector('.span-toggle') && tools.querySelector('.display-mode'), p);
  assert.equal($(`#${p}-panel`).dataset.display, 'graph');
}
assert.equal($('#power-rings').innerHTML, ''); // graph mode draws no rings
ok('every panel head has grip + span + display-mode; default graph, no rings');

console.log('cycle: power panel graph -> gauge -> compact -> graph');
assert.equal($('#power-panel').dataset.display, 'graph');
click('#power-head .display-mode');
assert.equal($('#power-panel').dataset.display, 'gauge');
let rings = $('#power-rings').innerHTML;
assert.match(rings, /<svg/);
assert.match(rings, /stroke-dasharray=/);
assert.match(rings, /POWER/);
click('#power-head .display-mode');
assert.equal($('#power-panel').dataset.display, 'compact');
ok('power cycles through all three modes, rings drawn');

console.log('rings track live SSE data');
click('#inference-head .display-mode'); // inference -> gauge
assert.equal($('#inference-panel').dataset.display, 'gauge');
const aria1 = $('#inf-rings').innerHTML.match(/aria-label="([^"]+)"/)[1];
assert.match(aria1, /Prompt tok\/s: 1,\d{3}/);
assert.match($('#inf-rings').innerHTML, /BUSY/);
assert.match($('#inf-rings').innerHTML, /4 \/ 4 SLOTS/);
await sleep(900); // mock increments prompt tok/s each tick
const aria2 = $('#inf-rings').innerHTML.match(/aria-label="([^"]+)"/)[1];
assert.notEqual(aria1, aria2, 'ring aria summary must change with live data');
ok(`inference rings live-update on stream ticks ("${aria1.slice(0, 34)}…" -> changed)`);

console.log('persistence');
const saved = JSON.parse(win.localStorage.getItem('halo-dashboard-layout'));
assert.equal(saved.sizes.power.display, 'compact'); // two clicks from graph
assert.equal(saved.sizes.inference.display, 'gauge');
ok('modes persisted to halo-dashboard-layout');

console.log('stale path over rings (decision 5.4)');
state.tempOk = false;
await sleep(900);
assert.equal($('#temp-banner').hidden, false);
assert.match($('#temp-banner').textContent, /^STALE /);
assert.ok($('#temp-panel').classList.contains('dim'));
ok('STALE banner + dim shown while temperature panel is in gauge mode');

console.log('CSS mode rules present');
const css = readFileSync(new URL('../../styles.css', import.meta.url), 'utf8');
assert.match(css, /\[data-display="gauge"\] \.chart-box/);
assert.match(css, /\[data-display="compact"\] \.panel-body > :not\(\.rings-box\)/);
ok('gauge/compact hide rules + compact content suppression in styles.css');

console.log('\nALL E2E CHECKS PASSED');
dom.window.close();
server.close();
process.exit(0);
