# End-to-end display-mode test (jsdom)

Drives the **real** frontend (`index.html` + `app.js` + `styles.css`) against
a mock of the backend API contract (`docs/openapi.yaml`): a Node HTTP server
that speaks the SSE snapshot stream, the per-source REST endpoints, and the
history endpoints, then loads the dashboard into jsdom and clicks the
display-mode buttons like a user would.

Checks: boot over SSE, the three panel tools, mode cycling + ring drawing,
rings live-updating with stream ticks, localStorage persistence, the STALE
banner over rings (decision 5.4), and the gauge/compact CSS rules.

## Why this is separate from `../app.test.mjs`

The unit tests load `app.js` into a bare `vm` with hand-written stubs and
need zero dependencies (the frontend stays build-free). This test needs a
real DOM, a real fetch/SSE pipeline, and real localStorage, so it lives in
its own npm package with one dev dependency (`jsdom`). It is not part of
`node --test ../app.test.mjs`.

## Run

```bash
cd frontend/tests/e2e
npm install
npm test          # or: node e2e.mjs
```

Exits 0 with a `✔` line per check on success; throws on the first failure.

## Files

- `mock-server.mjs` — API-contract mock + static file server for `frontend/`.
  Also swaps the vendored Chart.js for a counting stub (jsdom has no canvas).
- `e2e.mjs` — the test itself. jsdom lacks `EventSource`, so it is polyfilled
  over Node's streaming `fetch` (relative URLs resolved against the page);
  the window also gets Node's native `AbortController` because Node's fetch
  rejects jsdom's.
