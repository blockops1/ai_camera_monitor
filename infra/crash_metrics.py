"""crash_metrics — persistent crash counter for the /alert pipeline exception arm.

STATUS: stable
THREAD SAFETY: process-wide lock around the read-modify-write; atomic replace.

INPUTS:
    - record_alert_pipeline_crash(alert_id, camera_id, exc_type) — called from
      the generic ``except Exception`` arm of POST /alert (listener/daemon.py)
      whenever ``_run_pipeline`` raises.

OUTPUTS:
    - data/crash_metrics.json — per local calendar day, per local hour, per
      exception type: {"YYYY-MM-DD": {"HH": {"TimeoutError": n}}}.
      Survives process restarts (file-backed; no in-memory accumulator).
      Legacy day-granular int values ({"YYYY-MM-DD": n}, written by the
      pre-hourly version) are still READ: normalized to an internal
      "_legacy" bucket so day totals are preserved; they have no hour and
      therefore never enter the 24h report window (see daily_status_report
      get_alert_crashes_24h). Card t_8e7d8fb4, 2026-12-19 review F2/F4.

DOES NOT DO:
    - No ERROR logging of its own: the daemon handler already emits the
      ``pipeline.run failed ...`` ERROR line (with alert_id/camera/exc type).
      A second ERROR record per crash would double-count ``dropped_infra``
      in the daily report coverage math (get_alert_coverage_24h counts ERROR
      events matching that token).
    - Never raises: the counter is a visibility tool; a failed increment is
      logged at WARNING and swallowed so the /alert HTTP contract (200 +
      {"status": "error"}) is unaffected.

WHY HERE:
    The generic /alert exception arm answered HTTP 200 {"status": "error"} —
    a 339-alert silent-loss burst (Dec 5-14, all night-rescue person/animal;
    docs/diagnostics/2026-12-14-crop-burst.md) stayed invisible until manual
    log forensics. A durable counter plus the daily report FAIL-only line
    (infra/daily_status_report.py) make the next burst visible without log
    spelunking. Card t_42dbd5be, operator-approved 2026-12-17.

CALLED BY:
    - listener/daemon.py: alert() generic exception arm
    - infra/daily_status_report.py: get_alert_crashes_24h() -> FAIL-only line

PINS:
    - infra.paths.CRASH_METRICS_FILE — file location AND the paths module
      object itself are both resolved at CALL time (function-local
      ``from infra import paths``), never captured at import. tests/
      conftest.py may swap the infra.paths module object between tests
      (fresh re-imports after sibling deletions), so a module-level
      binding would pin a stale object and silently miss monkeypatched
      redirects — the exact trap that let a test write the real
      data/crash_metrics.json. Call-time resolution keeps the writer and
      the test redirect on the same object.
"""
from __future__ import annotations

import json
import logging
import os
import threading
from datetime import datetime

log = logging.getLogger(__name__)

# Process-wide lock: the webhook listener is single-threaded today, but the
# MCP/API daemon threads share the process and the lock is free for one int.
_lock = threading.Lock()

# Valid hour bucket keys ("00" .. "23") and the legacy day-granular marker.
HOUR_KEYS = frozenset(f"{h:02d}" for h in range(24))
LEGACY_HOUR = "_legacy"
UNKNOWN_TYPE = "Unknown"


def _now_local() -> datetime:
    """Current local wall time in ``paths.LOCAL_TZ`` (America/New_York).

    Resolved at call time (see PINS); tests monkeypatch this function to pin
    the date/hour bucket deterministically.
    """
    from infra import paths  # call-time resolution (see PINS above)

    return datetime.now(paths.LOCAL_TZ)


def _today_key() -> str:
    """Local calendar date key (YYYY-MM-DD) for the crash counter."""
    return _now_local().date().isoformat()


def _hour_key() -> str:
    """Local hour-of-day bucket key ("00".."23") for the crash counter."""
    return _now_local().strftime("%H")


def _metrics_path() -> str:
    """Resolve the crash-metrics file at call time (test-overridable).

    Reads ``paths.CRASH_METRICS_FILE`` on every call instead of capturing it
    at import time so monkeypatched redirects (tests) and FARMSURV_DATA_DIR
    overrides take effect for callers that imported this module earlier.
    The ``paths`` MODULE itself is also resolved per call — see PINS.
    """
    from infra import paths  # call-time resolution (see PINS above)

    return paths.CRASH_METRICS_FILE


def _normalize_day(value: object) -> dict[str, dict[str, int]]:
    """Normalize one stored day value into {hour: {exc_type: count}}.

    Accepts the hourly nested shape, and the legacy day-granular int shape
    (-> {"_legacy": {"Unknown": n}}) so pre-fix totals stay readable. Any
    malformed entries are dropped silently (tolerant read, never raises).
    """
    # Legacy day-granular int (bool is an int subclass; exclude it).
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        if value == 0:
            return {}
        return {LEGACY_HOUR: {UNKNOWN_TYPE: value}}
    out: dict[str, dict[str, int]] = {}
    if not isinstance(value, dict):
        return out
    for hour, type_counts in value.items():
        if hour not in HOUR_KEYS and hour != LEGACY_HOUR:
            continue
        if not isinstance(type_counts, dict):
            continue
        clean: dict[str, int] = {}
        for exc_type, n in type_counts.items():
            if (
                isinstance(exc_type, str)
                and isinstance(n, int)
                and not isinstance(n, bool)
                and n >= 0
            ):
                clean[exc_type] = n
        if clean:
            out[hour] = clean
    return out


def read_crash_buckets(
    metrics_path: str | None = None,
) -> dict[str, dict[str, dict[str, int]]]:
    """Read the normalized {date: {hour: {exc_type: count}}} mapping.

    {} when the file is missing, unreadable, or not a JSON object (WARNING
    logged, never raises — the daily report must still render). Legacy
    day-granular int values normalize to the ``_legacy`` bucket.
    """
    path = metrics_path or _metrics_path()
    try:
        with open(path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        log.warning(
            "crash_metrics: unreadable %s (%s) — treating as empty", path, exc
        )
        return {}
    if not isinstance(raw, dict):
        log.warning(
            "crash_metrics: %s is not a JSON object — treating as empty", path
        )
        return {}
    buckets: dict[str, dict[str, dict[str, int]]] = {}
    for day, value in raw.items():
        if not isinstance(day, str):
            continue
        normalized = _normalize_day(value)
        if normalized:
            buckets[day] = normalized
    return buckets


def read_crash_counts(metrics_path: str | None = None) -> dict[str, int]:
    """Read day totals {date: total} across all hour+type buckets.

    Legacy day-granular ints come through unchanged ({"2026-12-18": 1843}
    reads back as 1843) — totals preserved across the format change.
    """
    totals: dict[str, int] = {}
    for day, hours in read_crash_buckets(metrics_path).items():
        total = sum(
            sum(type_counts.values()) for type_counts in hours.values()
        )
        if total:
            totals[day] = total
    return totals


def record_alert_pipeline_crash(
    alert_id: str,
    camera_id: str,
    exc_type: str,
    metrics_path: str | None = None,
) -> int:
    """Increment today's hour+exception-type bucket; return today's total.

    Args:
        alert_id: the alert whose pipeline run crashed (log correlation).
        camera_id: source camera prefix (log correlation).
        exc_type: ``type(exc).__name__`` of the caught exception.
        metrics_path: test override; defaults to ``infra.paths.CRASH_METRICS_FILE``.

    The caller owns the ERROR log line (daemon /alert handler); this
    function only persists. Write is atomic (tmp + os.replace) under the
    process-wide lock so a crash mid-write cannot corrupt the file. Returns
    the local calendar day's running total (all hours/types); -1 on persist
    failure. Never raises.
    """
    path = metrics_path or _metrics_path()
    now = _now_local()
    today = now.date().isoformat()
    hour = now.strftime("%H")
    exc_name = exc_type or UNKNOWN_TYPE
    with _lock:
        try:
            buckets = read_crash_buckets(path)
            day_buckets = buckets.setdefault(today, {})
            hour_buckets = day_buckets.setdefault(hour, {})
            hour_buckets[exc_name] = hour_buckets.get(exc_name, 0) + 1
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(buckets, fh, sort_keys=True)
                fh.write("\n")
            os.replace(tmp, path)
            return sum(
                sum(type_counts.values())
                for type_counts in day_buckets.values()
            )
        except (OSError, ValueError) as exc:
            log.warning(
                "crash_metrics: failed to persist crash for alert_id=%s "
                "camera=%s exc=%s (%s)",
                alert_id,
                camera_id,
                exc_type,
                exc,
            )
            return -1
