# tests/test_camera_metrics_stderr_logging.py — failure modes

Per AGENTS.md (V2-080): isolated tests are permitted only with an enumerated
failure-modes document. These tests exercise the collector's CLI runner
(`_call_cli`) with a REAL fake reolink-cli subprocess (an executable shell
script, not a monkeypatched `subprocess.run`), covering the R-109 AC3
stderr-logging + credential-scrub path end to end.

## CLI invocation / subprocess

1. Fake CLI exits rc=2 (nonzero) → `_call_cli` returns `(False, None,
   latency)` and emits the warning log line (the failure is visible, not
   silently discarded).
2. Fake CLI is a real executable (`chmod 0o755`, `#!/bin/sh`) → the actual
   `subprocess.run` path runs: env is passed (REOLINK_PASSWORD set in the
   child env), stderr is captured via `capture_output=True, text=True`, and
   the return code propagates.
3. The fake CLI ignores all argv (`--gateway-addr`, `--host`, `--user`,
   `--output json`, subcommand) → the test is independent of the real gateway
   (which is down) and of `GATEWAY_ADDR` / `CAMERA_API_PORT` values.

## Credential scrubbing (the AC3 core)

4. Sentinel password (the camera `password` arg) appears verbatim in stderr →
   replaced by `[REDACTED]` via the known-secret verbatim path; the raw
   sentinel must never reach the log.
5. Surrounding (non-secret) text on the same stderr line is preserved
   unmodified (no over-scrubbing / mangling of the diagnostic).
6. The rc value (`rc=2`) and the subcommand (`encode get`) are preserved in
   the log line for diagnosis.
7. Clean stderr (no secret, e.g. the gateway-down "Connection refused" line)
   passes through unmodified -- no false drop, no `[REDACTED]` insertion.
8. `_known_secret_values` is monkeypatched to `frozenset()` so the assertion
   is hermetic: the only known secret is the sentinel we control, independent
   of the operator `.env` (loaded by conftest) which may hold live
   credentials.

## Log capture

9. The warning is captured via `caplog` on the `infra.camera_metrics_collector`
   logger at WARNING level; assertions inspect `record.getMessage()` (the
   formatted message), not the raw log args.
