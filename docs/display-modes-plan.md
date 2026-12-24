# Plan: Per-Panel Display Modes — graph / gauge / compact

Status: implemented 2026-12-24 (ahd-gmc: ahd-157, ahd-uye, ahd-p54, ahd-e0h,
ahd-umq). Manual browser smoke still worth doing on the Halo itself — see the
checklist at the bottom.

## Goal

Each of the six panels can independently show one of three display types:

| Mode | Shows | Mockup |
|---|---|---|
| `graph` (default) | today's view: live readouts + Chart.js history | — |
| `gauge` | one SVG ring per metric, above the usual readouts; chart hidden | `docs/screenshots/guages-1.svg` / `guages-3.svg` |
| `compact` | the panel's metrics as concentric rings with a center readout; nothing else | `docs/screenshots/guages-2.svg` |

Selection is a third panel tool (after ⠿ and ⇔) that cycles
graph → gauge → compact → graph. Mode is browser-local, persisted in the
existing `halo-dashboard-layout` localStorage key. The backend stays
strictly read-only: **no API changes** — every ring value comes from the
live snapshot payloads already delivered over SSE.

## Approved design decisions

| Aspect | Decision |
|---|---|
| Ring technique | Hand-built SVG: background track circle + `stroke-dasharray` foreground arc rotated to 12 o'clock, round caps. No new dependency (not Chart.js doughnuts). |
| Scale policy | Fixed caps per metric for scale-less units (decision 7.8): temp 95 °C, power 120 W, disk 500 MB/s, prompt 4000 / generated 100 tok/s. Percentage metrics use their natural 0–100. Caps live in `GAUGE_CAPS` (app.js), one place to tune after on-device use. |
| Threshold colouring | Rings inherit the dashboard's warn/bad language: percentage metrics 70/85, temp 80/90 °C, power 90/110 W, KV 85/95. Warn → amber, bad → red. |
| Selector UI | Cycle button (glyph `∿` graph / `◔` gauge / `◎` compact) in `.panel-tools`; title/aria-label name the current mode and the next one. |
| Chart lifecycle | Chart.js instances stay alive; CSS hides `.chart-box`/`.chart-note`/`.chart-resize` in non-graph modes (`data-display` attribute on the panel). History polling continues unchanged, so returning to graph is instant. |
| Compact content | `.panel[data-display="compact"] .panel-body > :not(.rings-box) { display: none; }` — the banner sits outside `.panel-body`, so STALE/OFFLINE messaging works in every mode. |
| Persistence | `layout.sizes[name].display ∈ {graph, gauge, compact}`; `parseLayout` drops invalid values, default `graph` — old stored layouts migrate untouched. |
| Window selector | 1h/6h/24h/7d stays global and affects graph-mode panels only; gauge/compact show instantaneous values. |

## Ring specs per panel

| Panel | Rings (outer → inner) | Center text |
|---|---|---|
| Memory | used % of total (70/85) · model-allocated % of total · GTT % of GTT total | used % · MEMORY |
| CPU | total % (70/85) · loadavg-1m per core % · freq avg / max MHz | total % · CPU |
| Temperature | CPU (Tctl) · GPU (edge) · SSD — all 0–95 °C, warn 80 bad 90 | CPU °C · TEMP |
| Power | package W, 0–120 W, warn 90 bad 110 | W · POWER |
| Disk | util % (70/85) · read MB/s · write MB/s (0–500) | util % · DISK |
| Inference | prompt tok/s (0–4000) · generated tok/s (0–100) · KV % (warn 85 bad 95) · slots busy/total | BUSY/IDLE/UNKNOWN · model (truncated) · `n / n SLOTS` |

Null handling mirrors the tile rules: a missing metric renders an empty
track ring and an em-dash in the aria summary; the inference status falls
back to UNKNOWN when the source is degraded (decision 5.4 / ahd-3rg).

## File-by-file changes

### `frontend/app.js`
- Layout section: `DISPLAY_MODES`/`DISPLAY_GLYPHS`/`DISPLAY_NAMES`,
  `displayOf()`, `parseLayout` accepts `display`, `applyLayout` sets
  `panel.dataset.display` and syncs the button glyph, `cycleDisplay()`.
- `initLayoutControls`: third tool button (`display-mode`) + glyph sync.
- New ring section: `ringArc()` (pure clamp), `ringColor()`, `ringsSvg()`
  (pure string builder — HTML-escaped, `role="img"` aria summary),
  `gaugeSpec(name)` (per-panel spec table reading `latest`), `renderRings()`.
- Panel render closures call `renderRings(name)` after the tile renderers,
  so rings refresh on every snapshot tick.

### `frontend/index.html`
- `<div class="rings-box" id="{mem|cpu|temp|power|disk|inf}-rings">` as the
  first child of each `.panel-body`.

### `frontend/styles.css`
- `.rings-box` hidden by default, flex in gauge/compact; svg capped at
  220 px. Chart/note/resize hidden in gauge/compact; compact hides all
  other panel-body children.

### `frontend/tests/app.test.mjs`
- `parseLayout` display validation; boot default/restore; `cycleDisplay`
  round-trip; `ringArc` clamping; `ringsSvg` geometry + escaping; rings
  render only outside graph mode; inference center state.

## Automated tests

- Unit: `node --test frontend/tests/app.test.mjs` (48 cases, no deps).
- End-to-end (jsdom + mock API): `cd frontend/tests/e2e && npm install && npm test`
  — see `frontend/tests/e2e/README.md`.

## Manual smoke checklist (Halo browser)

- [ ] Cycle each panel through all three modes; reload — modes persist.
- [ ] Gauge/compact: chart, note line and resize handle gone; rings update
      on every SSE tick (~5 s).
- [ ] Return a panel to graph: chart re-renders at the correct size
      (Chart.js ResizeObserver on the un-hidden container).
- [ ] Stop the backend: STALE/OFFLINE banner + dimming visible in all three
      modes; rings keep last good values.
- [ ] Old localStorage (no `display` keys) loads unchanged; "reset layout"
      restores graph everywhere.
- [ ] Engine idle: inference rings empty, center shows IDLE.
- [ ] Narrow window (<900 px): rings scale down (`width: min(100%, 220px)`).
