# Plan: Movable & Resizable Dashboard Panels

Status: implemented 2026-12-10 (ahd-4g6.1–.6 closed). Manual browser smoke
still worth doing on the Halo itself: drag reorder, Alt+arrow, span toggle,
chart-height drag, reload persistence, reset, narrow window.

## Goal

Let the user rearrange and resize the six data panels (Memory, CPU,
Temperature, Power, Disk, Inference) in the dashboard, with the layout
remembered per browser. Backend stays strictly read-only: no API changes.

## Approved design decisions

| Aspect | Decision |
|---|---|
| Move | Drag a grip handle in each panel header (native HTML5 DnD) + Alt+arrow keyboard moves for accessibility. Panels reorder as real DOM nodes (keeps tab order sane). |
| Resize — width | Per-panel span toggle: ½ width ↔ full width (`grid-column: span 2`). Grid stays tidy; no free-pixel chaos. |
| Resize — height | Pointer-drag handle at the bottom of each chart sets the `.chart-box` height in px (clamped ~120–900 px). Chart.js re-renders automatically via its ResizeObserver (`responsive: true, maintainAspectRatio: false` already set in `baseOptions()`). |
| Persistence | One `localStorage` key `halo-dashboard-layout` → `{"order": ["memory","cpu",...], "sizes": {"memory": {"span": 2, "chartH": 320}, ...}}`, validated against the six known panel ids on load. "Reset layout" button in the topbar clears it. |
| Backend | No changes (read-only posture preserved). |

## Current state (assessed 2026-12-10)

- `frontend/styles.css` `.grid`: fixed 2-column grid (`1fr 1fr`), single
  column below 900 px; panel heights content-driven; `.chart-box` fixed at
  240 px.
- `frontend/index.html`: six static `<section class="panel">` elements in
  fixed DOM order; no drag/resize/layout code anywhere.
- No `localStorage` usage in the repo today.
- CSP (`deploy/nginx/halo-dashboard.conf`): `style-src 'self' 'unsafe-inline'`
  → JS-set inline styles are allowed. Decision 7.3 forbids inline handlers:
  all listeners must be wired in `app.js`.
- Chart.js (vendored) auto-resizes to its container — no manual
  `chart.resize()` plumbing needed.

## File-by-file changes

### `frontend/index.html`
- Grip handle (`<button class="grip" aria-label="move panel">`) and a
  span-toggle button in each `.panel-head`.
- Resize handle (`<div class="chart-resize">`) after each `.chart-box`.
- "Reset layout" button in `.topbar .controls`.
- Attributes only — no inline handlers (decision 7.3).

### `frontend/styles.css`
- `.panel.span-2 { grid-column: 1 / -1; }`.
- Grip + span-toggle styling (muted until hover, `cursor: grab`);
  `.panel.dragging` and `.grid.drop-target` affordances.
- `.chart-resize`: ~8 px full-width strip, `cursor: ns-resize`,
  `touch-action: none`.
- `@media (max-width: 900px)`: single column, spans ignored, drag
  affordances hidden.
- `.chart-box` keeps `height: 240px` default; persisted heights applied as
  inline styles.

### `frontend/app.js` (new `layout` section, ~250 lines)
- Pure, testable core: `serializeLayout()`, `parseLayout(json)` (drops
  unknown ids, clamps `chartH` to 120–900 px, `span` to 1|2),
  `applyLayout(state)` (reorders DOM via `insertBefore`, sets classes and
  inline heights).
- DnD: `dragstart/dragover/drop/dragend` on panels + grips; reorder DOM on
  drop, persist.
- Keyboard: grip focused + Alt+arrow moves the panel before/after its
  neighbor, persist.
- Span toggle: click flips span, persists.
- Chart-height drag: `pointerdown/move/up` on the resize handle adjusts the
  chart-box height live; persist on pointerup.
- Boot: `applyLayout(parseLayout(localStorage.getItem(KEY)))` **before**
  `initCharts()` so charts initialize at saved sizes; reset button clears
  storage and restores defaults.
- Guard: skip drag on coarse-pointer / single-column layouts.

### `frontend/tests/` (extend `app.test.mjs` or add `layout.test.mjs`)
- Extend the `vm` stubs with a `localStorage` shim and `insertBefore` /
  `parent` on `El`.
- Test the pure functions: serialize/parse round-trip, unknown-id rejection,
  clamping, `applyLayout` reorders DOM and sets span/height styles, reset
  clears storage.
- Drag/pointer mechanics stay manual (decision 8.1: no browser e2e).

### Docs
- New row in `docs/decisions.md`: layout state is browser-local
  (localStorage), backend stays read-only.
- README: one line — panels can be rearranged and resized; layout is
  remembered per browser.

## Sequencing

1. Layout state core (pure functions + persistence) + tests
2. Apply-on-boot + reset button
3. Span toggle + chart-height drag
4. Drag-and-drop + keyboard moves
5. Responsive guards, docs, manual smoke

## Risks / notes

- Chart.js handles all chart re-rendering on container resize (verified
  against Chart.js docs: ResizeObserver on the canvas parent).
- Reordering moves whole DOM nodes, so Chart instances inside canvases are
  untouched.
- The panel dim/banner state machine (decision 5.4) is orthogonal and
  unaffected.
- Layout degrades gracefully below 900 px: single column, spans ignored.
