# tests/test_camera_metrics.py — failure modes

Per AGENTS.md (V2-080): isolated tests are permitted only with an
enumerated failure-modes document. The collector is a one-shot launchd
script; the tests below cover each way it can fail.

## Environment / config

1. `METRICS_COLLECT_ENABLED` unset → treated as OFF → exit 0, zero rows.
2. `METRICS_COLLECT_ENABLED=0` → exit 0, zero rows, zero CLI calls.
3. `METRICS_COLLECT_ENABLED=1` → collect.
4. `camera-creds.env` missing → empty camera set → exit 0, no rows.
5. `camera-creds.env` present, `.env` missing → knobs fall back to
   defaults (retention 14, interval 300).
6. `METRICS_RETENTION_DAYS` non-numeric → default 14.
7. `.env` loaded after creds file; an existing os.environ key is never
   overwritten by either file (setdefault semantics).

## reolink-cli / gateway

8. `reolink-cli` not on PATH and not in `~/.local/bin` → exit 1, no rows.
9. Gateway down → `subprocess.run` returns rc != 0 → call fails, no
   rows for that camera, run continues to next camera, exit 0.
10. Gateway hangs → `TimeoutExpired` after 15s → same as 9.
11. CLI prints non-JSON → JSONDecodeError → call fails, no rows.
12. `ok: false` payload (device error, e.g. 405 on `log list`) → no
    data rows; latency row still stored; run continues.

## Per-metric parsing

13. `config get performance` with `cpuUsedPercent=0` → retried up to 3
    times; keep max; `0,0,69` → 69 valid=1; `0,0,0,0` → 0 valid=0.
14. ``cpuUsedPercent`` key missing → API shape change, not the
    firmware quirk: no retry (shape is static per firmware), no row
    (never fabricate a 0).
15. `memUsedPercent` missing (true for both live models) → no mem row;
    no error.
16. `config get system-general` clock fields missing or non-numeric →
    no clock_drift row; no error.
17. `encode get` `main` missing → no res/fps/codec rows.
18. `info` missing firmware/cfg_version → no rows.
19. `storage status` `items` missing → no storage rows.
20. `storage status` item with unknown shape → row kept with raw JSON in
    extra (degrade, don't drop).
21. `log list` returns a list → len() as count; a dict with a
    `count`/`total`/`num`/`totalNum` int key → that value; anything
    else → no row.

## Storage

22. `data/` dir missing → created on connect.
23. Same (ts, alias, metric) written twice → INSERT OR REPLACE keeps one
    row (idempotent upsert).
24. Prune: rows older than retention cutoff deleted; newer kept. Cutoff
    is naive-local (matches the naive-local stored ts); an aware/naive
    mismatch would raise TypeError.
25. Per-camera exception (e.g. db lock) → logged, committed what we
    have, other cameras still run, exit 0.

## Security

26. Camera password never appears in argv (REOLINK_PASSWORD is env-only)
    and never in log output.
27. Camera IP never printed to stdout/stderr (log lines carry the alias,
    not the IP).

## Host format

28. `--host` is exactly `<ip>:9000` (bare IP + HTTP API port). A
    `:554`-suffixed IP would produce an invalid double-port address
    (`ip:554:9000`) — the regression this card fixes.
