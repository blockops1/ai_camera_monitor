"""test_crash_counter — cards t_42dbd5be + t_8e7d8fb4.

Persistent crash counter for the generic /alert exception arm + FAIL-only
daily-report line. The 339-alert silent-loss burst (Dec 5-14, all night-
rescue person/animal; docs/diagnostics/2026-12-14-crop-burst.md) stayed
invisible because the generic arm answered HTTP 200 {"status": "error"}
with no durable record.

Change 1 (listener/daemon.py, t_42dbd5be): the generic /alert exception arm
persists every crash to data/crash_metrics.json via infra.crash_metrics
(survives process restarts) and logs ERROR with alert_id + camera +
exception type. HTTP status/body UNCHANGED (card hard limit).

Change 2 (infra/daily_status_report.py): FAIL-only line — crash count > 0
in the 24h report window renders "alert_pipeline_crashes: N (FAIL)" plus a
per-exception-type split; zero renders nothing (silent-when-OK convention).

Card t_8e7d8fb4 (2026-12-19 review F2/F4): the store is now per-hour per-
exception-type per local date {"YYYY-MM-DD": {"HH": {"ExcType": n}}}; the
report collector sums only hour buckets inside the 24h window (now-24h ..
now). Legacy day-granular int values still read with totals preserved, and
never crash the report.

Pinned names (card t_8e7d8fb4 AC2):
- test_record_splits_by_exc_type_and_hour
- test_read_legacy_int_counts_preserved
- test_get_alert_crashes_24h_window_excludes_prior_calendar_day
- test_crash_line_renders_type_split
- test_legacy_counts_do_not_crash_report
"""
from __future__ import annotations

import datetime as dt
import importlib
import json
import logging
import sys
from pathlib import Path

import pytest

# Module-top imports are REQUIRED (r110/r107 pattern): listener.daemon runs
# logging.basicConfig(force=True) at import time; importing it inside a test
# body would re-install the RotatingFileHandler on the real logs/daemon.log.
from infra import paths as infra_paths
from listener import daemon

ALERT_ID = "alert-crash-test-0001"
CAMERA = "FRONT"


def _today_key() -> str:
    """Expected crash-counter date key — same source as the implementation
    (infra.crash_metrics._today_key uses paths.LOCAL_TZ)."""
    return dt.datetime.now(infra_paths.LOCAL_TZ).date().isoformat()


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def crash_file(tmp_path, monkeypatch) -> Path:
    """Redirect infra.paths.CRASH_METRICS_FILE to a tmp file for one test.

    Patches the CURRENT infra.paths object — conftest may have swapped it
    for a fresh re-import (tests/conftest.py _restore_infra_modules), and
    infra.crash_metrics resolves the module at CALL time too, so both the
    writer and this redirect land on the same object. The redirect reaches
    every caller: the daemon's bound record_alert_pipeline_crash, the
    daily-report collector, and direct reads.
    """
    p = tmp_path / "crash_metrics.json"
    import infra.paths as current_paths

    monkeypatch.setattr(current_paths, "CRASH_METRICS_FILE", str(p))
    return p


@pytest.fixture()
def alert_route_env(monkeypatch, tmp_path):
    """Minimal /alert route environment (r107/r110 pattern).

    Patches: normalize_reolink -> fixed alert dict, validate_source_ip ->
    pass, CameraCaptureRegistry -> fake reader, data_dir_for -> tmp. The
    crash-metrics redirect is the caller's job (crash_file fixture).
    """
    # The /alert route resolves both infra modules via `from infra.X import
    # ...` (the sys.modules path); import through the same path so the
    # patches land on the module objects the route will fetch.
    camera_creds = importlib.import_module("infra.camera_creds")
    frame_capture = importlib.import_module("infra.frame_capture")

    class _MockFuture:
        def result(self, timeout: float | None = None):
            return [[str(tmp_path / "frame_001.png")]]

    class _MockReader:
        def capture_around_now(self, **kwargs):
            return _MockFuture()

    monkeypatch.setattr(
        daemon,
        "normalize_reolink",
        lambda payload, source_ip: {
            "id": ALERT_ID,
            "camera_id": CAMERA,
            "camera_label": "Front Door Outside",
            "event": "motion",
        },
    )
    monkeypatch.setattr(camera_creds, "validate_source_ip", lambda cam, ip: True)
    monkeypatch.setattr(
        frame_capture.CameraCaptureRegistry, "get", lambda cam: _MockReader()
    )
    # Patch the route's OWN binding: the /alert handler resolves
    # data_dir_for through daemon.py's module-level ``infra_paths``, which
    # can be a different object than this test's import if conftest swapped
    # infra.paths between collection and now (see _restore_infra_modules).
    monkeypatch.setattr(
        daemon.infra_paths,
        "data_dir_for",
        lambda cam, aid: tmp_path / "data" / cam / aid,
    )


def _crash_report(**overrides) -> dict:
    """Synthetic report dict for the pure renderers (TestCamCssClass shape).

    render_html/render_text only bracket-access listener, cams, webhooks_24h,
    errors_24h, disk, generated_at; everything else is .get-tolerant.
    """
    report = {
        "generated_at": "2026-12-17T08:00:00",
        "listener": {
            "pid": None,
            "uptime_s": None,
            "ports": {},
            "all_ports_up": False,
        },
        "cams": [],
        "webhooks_24h": {"FRONT": 0, "other": 0},
        "errors_24h": 0,
        "disk": {"free_gb": None, "daemon_log_mb": None},
        "alert_coverage": {
            "go": 0,
            "suppress_expected": 0,
            "suppress_lowconf": 0,
            "dropped_infra": 0,
            "coverage_pct": 0.0,
            "warn": False,
        },
        "error_taxonomy": {},
        "error_histogram_24h": [0] * 24,
        "cam_health": {"no_data": True},
    }
    report.update(overrides)
    return report


# ---------------------------------------------------------------------------
# Change 1 — /alert generic exception arm: persistent crash counter
# ---------------------------------------------------------------------------


def test_exception_arm_increments_counter(
    crash_file, alert_route_env, monkeypatch
):
    """PINNED (AC1): the generic /alert exception arm persists the crash into
    today's hour+type bucket and keeps the HTTP contract (200 + {"status":
    "error"}), logging alert_id + camera + exception type at ERROR.

    Exercises the real route handler: _run_pipeline raises ValueError, the
    generic except arm catches it, persists, and answers unchanged.
    """
    from infra import crash_metrics

    fixed = dt.datetime(2026, 12, 19, 9, 30, 0, tzinfo=infra_paths.LOCAL_TZ)
    monkeypatch.setattr(crash_metrics, "_now_local", lambda: fixed)

    def _boom(alert: dict) -> dict:
        raise ValueError("synthetic stage failure")

    monkeypatch.setattr(daemon, "_run_pipeline", _boom)

    # Capture records from the daemon logger (r107 pattern).
    records: list[logging.LogRecord] = []

    class _Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    cap = _Capture(level=logging.DEBUG)
    lg = logging.getLogger("daemon")
    lg.addHandler(cap)
    lg.setLevel(logging.INFO)
    try:
        resp = daemon.app.test_client().post(
            "/alert", json={"type": "alarm", "alarm": {}}
        )
    finally:
        lg.removeHandler(cap)
        lg.setLevel(logging.NOTSET)

    # HTTP contract UNCHANGED (card hard limit): 200 + {"status": "error"}.
    assert resp.status_code == 200
    assert resp.get_json() == {"status": "error"}

    # ERROR log line carries alert_id + camera + exception type, and keeps
    # the ``pipeline.run failed`` token the daily-report coverage math uses.
    err_msgs = [r.getMessage() for r in records if r.levelno == logging.ERROR]
    assert any(
        "pipeline.run failed" in m
        and ALERT_ID in m
        and CAMERA in m
        and "ValueError" in m
        for m in err_msgs
    ), f"expected structured ERROR line, got {err_msgs}"

    # Counter persisted in the hourly+type shape: {today: {"09": {"ValueError": 1}}}.
    assert crash_file.exists()
    counts = json.loads(crash_file.read_text())
    assert counts == {"2026-12-19": {"09": {"ValueError": 1}}}
    # Day-total reader still sees 1 (legacy-compatible day total).
    assert crash_metrics.read_crash_counts() == {"2026-12-19": 1}


def test_counter_persists_across_reload(crash_file, monkeypatch):
    """PINNED (AC1): the counter is file-backed — a module reload (proxy for
    process restart; there is no in-memory accumulator) still sees the count,
    and further crashes continue the same day's total.
    """
    from infra import crash_metrics

    fixed = dt.datetime(2026, 12, 17, 10, 15, 0, tzinfo=infra_paths.LOCAL_TZ)
    monkeypatch.setattr(crash_metrics, "_now_local", lambda: fixed)

    assert (
        crash_metrics.record_alert_pipeline_crash(
            alert_id="a1", camera_id="FRONT", exc_type="AttributeError"
        )
        == 1
    )
    assert (
        crash_metrics.record_alert_pipeline_crash(
            alert_id="a2", camera_id="BACK", exc_type="AttributeError"
        )
        == 2
    )
    assert crash_metrics.read_crash_counts() == {"2026-12-17": 2}

    # Simulate a process restart: drop the module, re-import it fresh. The
    # on-disk file is the only state, so the count survives.
    saved = sys.modules.pop("infra.crash_metrics")
    try:
        fresh = importlib.import_module("infra.crash_metrics")
        fresh._now_local = lambda: fixed
        assert fresh.read_crash_counts() == {"2026-12-17": 2}
        assert (
            fresh.record_alert_pipeline_crash(
                alert_id="a3", camera_id="OFS", exc_type="RuntimeError"
            )
            == 3
        )
        assert fresh.read_crash_counts() == {"2026-12-17": 3}
    finally:
        # Restore the snapshotted module object for later tests (the daemon
        # holds a reference to the original function objects).
        sys.modules["infra.crash_metrics"] = saved


def test_record_never_raises_on_unwritable_path(crash_file):
    """The counter is a visibility tool: an unwritable metrics path must not
    raise (the /alert HTTP contract depends on the except arm completing)."""
    from infra import crash_metrics

    result = crash_metrics.record_alert_pipeline_crash(
        alert_id="a1",
        camera_id="FRONT",
        exc_type="AttributeError",
        metrics_path=str(crash_file.parent / "no" / "such" / "dir" / "x.json"),
    )
    assert result == -1  # failure sentinel; no exception


def test_read_crash_counts_tolerates_corruption(tmp_path):
    """A corrupt/unreadable metrics file reads as {} — the daily report must
    still render."""
    from infra import crash_metrics

    bad = tmp_path / "bad.json"
    bad.write_text("{not json")
    assert crash_metrics.read_crash_counts(str(bad)) == {}
    assert crash_metrics.read_crash_buckets(str(bad)) == {}
    missing = tmp_path / "missing.json"
    assert crash_metrics.read_crash_counts(str(missing)) == {}


# ---------------------------------------------------------------------------
# Card t_8e7d8fb4 — per-hour per-exception-type buckets + legacy read
# ---------------------------------------------------------------------------


def test_record_splits_by_exc_type_and_hour(crash_file, monkeypatch):
    """PINNED (AC2): record_alert_pipeline_crash increments today's hour +
    exception-type bucket; two hours and two exception types land in distinct
    buckets, and the return value is the day's running total."""
    from infra import crash_metrics

    fixed_am = dt.datetime(2026, 12, 19, 9, 30, 0, tzinfo=infra_paths.LOCAL_TZ)
    monkeypatch.setattr(crash_metrics, "_now_local", lambda: fixed_am)
    assert (
        crash_metrics.record_alert_pipeline_crash(
            alert_id="a1", camera_id="FRONT", exc_type="TimeoutError"
        )
        == 1
    )
    assert (
        crash_metrics.record_alert_pipeline_crash(
            alert_id="a2", camera_id="FRONT", exc_type="TimeoutError"
        )
        == 2
    )
    assert (
        crash_metrics.record_alert_pipeline_crash(
            alert_id="a3", camera_id="BACK", exc_type="ValueError"
        )
        == 3
    )

    fixed_pm = dt.datetime(2026, 12, 19, 14, 5, 0, tzinfo=infra_paths.LOCAL_TZ)
    monkeypatch.setattr(crash_metrics, "_now_local", lambda: fixed_pm)
    assert (
        crash_metrics.record_alert_pipeline_crash(
            alert_id="a4", camera_id="OFS", exc_type="TimeoutError"
        )
        == 4
    )

    raw = json.loads(crash_file.read_text())
    assert raw == {
        "2026-12-19": {
            "09": {"TimeoutError": 2, "ValueError": 1},
            "14": {"TimeoutError": 1},
        }
    }
    assert crash_metrics.read_crash_counts() == {"2026-12-19": 4}
    assert crash_metrics.read_crash_buckets() == raw


def test_read_legacy_int_counts_preserved(crash_file, monkeypatch):
    """PINNED (AC2/AC3): a legacy day-granular file {"2026-12-18": 1843}
    reads without error and preserves the total (1843); a new crash recorded
    on the same day keeps the legacy count and adds the hourly bucket."""
    from infra import crash_metrics

    crash_file.write_text(json.dumps({"2026-12-18": 1843}))
    assert crash_metrics.read_crash_counts() == {"2026-12-18": 1843}
    buckets = crash_metrics.read_crash_buckets()
    assert buckets == {
        "2026-12-18": {crash_metrics.LEGACY_HOUR: {"Unknown": 1843}}
    }

    # Recording on the legacy day preserves the legacy total alongside the
    # new hourly bucket (day total = 1843 + 1 = 1844).
    fixed = dt.datetime(2026, 12, 18, 15, 0, 0, tzinfo=infra_paths.LOCAL_TZ)
    monkeypatch.setattr(crash_metrics, "_now_local", lambda: fixed)
    assert (
        crash_metrics.record_alert_pipeline_crash(
            alert_id="a1", camera_id="FRONT", exc_type="TimeoutError"
        )
        == 1844
    )
    assert crash_metrics.read_crash_counts() == {"2026-12-18": 1844}


_NOW = dt.datetime(2026, 12, 19, 8, 0, 0, tzinfo=infra_paths.LOCAL_TZ)


def test_get_alert_crashes_24h_window_excludes_prior_calendar_day(crash_file):
    """PINNED (AC2): the 24h window sums ONLY hour buckets whose hour-start
    falls in (now-24h .. now) and returns total + per-type split. At
    2026-12-19 08:00 the window is 12-18 08:00 .. 12-19 08:00, so the
    12-18 early-morning bucket is excluded and the 12-19 future bucket is
    excluded."""
    from infra.daily_status_report import get_alert_crashes_24h

    crash_file.write_text(
        json.dumps(
            {
                "2026-12-18": {
                    "07": {"TimeoutError": 5},  # before cutoff 08:00 -> excluded
                    "23": {"TimeoutError": 3},  # inside window
                },
                "2026-12-19": {
                    "07": {"ValueError": 2},  # inside window
                    "08": {"TimeoutError": 1},  # at now hour -> included
                    "12": {"TimeoutError": 9},  # after now -> excluded
                },
            }
        )
    )
    data = get_alert_crashes_24h(now=_NOW)
    assert data == {
        "total": 6,
        "per_type": {"TimeoutError": 4, "ValueError": 2},
        "per_day": {"2026-12-18": 3, "2026-12-19": 3},
    }


def test_crash_line_renders_type_split():
    """PINNED (AC2): the FAIL-only line renders total plus the per-exception
    type split in both the dry-run text and the HTML; zero stays silent."""
    from infra.daily_status_report import render_html, render_text

    data = {
        "total": 5,
        "per_type": {"TimeoutError": 3, "ValueError": 2},
        "per_day": {"2026-12-18": 5},
    }
    report = _crash_report(alert_crashes=data)

    text = render_text(report)
    assert "alert_pipeline_crashes: 5 (FAIL) | TimeoutError: 3, ValueError: 2" in text

    html = render_html(report)
    assert "alert_pipeline_crashes: 5 (FAIL)" in html
    assert "Type split: TimeoutError: 3, ValueError: 2" in html
    assert "<td>TimeoutError</td>" in html
    assert "<td>ValueError</td>" in html
    assert "Alert pipeline crashes" in html

    # FAIL-only convention: zero total renders nothing.
    zero = _crash_report(
        alert_crashes={"total": 0, "per_type": {}, "per_day": {}}
    )
    assert "alert_pipeline_crashes" not in render_text(zero)
    assert "alert_pipeline_crashes" not in render_html(zero)


def test_legacy_counts_do_not_crash_report(crash_file):
    """PINNED (AC2/AC3): a legacy day-granular file {"2026-12-18": 1843}
    renders the report without raising; the legacy count has no hour so it is
    excluded from the 24h window total (crash line stays silent when the
    window has no hourly crashes)."""
    from infra.daily_status_report import (
        get_alert_crashes_24h,
        render_html,
        render_text,
    )

    crash_file.write_text(json.dumps({"2026-12-18": 1843}))
    data = get_alert_crashes_24h(now=_NOW)
    assert data == {"total": 0, "per_type": {}, "per_day": {}}

    report = _crash_report(alert_crashes=data)
    text = render_text(report)
    html = render_html(report)
    assert "alert_pipeline_crashes" not in text
    assert "alert_pipeline_crashes" not in html
    assert "Alert pipeline crashes" not in html


# ---------------------------------------------------------------------------
# Legacy t_42dbd5be render/window tests (adapted to hourly shape)
# ---------------------------------------------------------------------------


def test_daily_report_fail_line_when_nonzero(crash_file):
    """Crash count > 0 in the 24h window renders the FAIL line with type
    split; hour buckets outside the window are excluded."""
    from infra.daily_status_report import (
        get_alert_crashes_24h,
        render_html,
        render_text,
    )

    crash_file.write_text(
        json.dumps(
            {
                "2026-12-18": {
                    "09": {"TimeoutError": 1},
                    "10": {"ValueError": 2},
                },
                "2026-12-19": {"07": {"TimeoutError": 2}},
                "2026-11-01": {"09": {"TimeoutError": 9}},  # outside window
            }
        )
    )

    data = get_alert_crashes_24h(now=_NOW)
    assert data["total"] == 5
    assert data["per_type"] == {"TimeoutError": 3, "ValueError": 2}

    report = _crash_report(alert_crashes=data)

    text = render_text(report)
    assert "alert_pipeline_crashes: 5 (FAIL)" in text
    assert "TimeoutError: 3" in text and "ValueError: 2" in text

    html = render_html(report)
    assert "alert_pipeline_crashes: 5 (FAIL)" in html
    assert "<td>TimeoutError</td>" in html
    assert "Alert pipeline crashes" in html


def test_daily_report_silent_when_zero(crash_file):
    """PINNED (AC1/AC3): crash count == 0 (or the key absent entirely) ->
    no FAIL line anywhere (silent-when-OK convention)."""
    from infra.daily_status_report import (
        get_alert_crashes_24h,
        render_html,
        render_text,
    )

    # No file at all -> {} -> total 0.
    data = get_alert_crashes_24h(now=_NOW)
    assert data == {"total": 0, "per_type": {}, "per_day": {}}

    text_zero = render_text(_crash_report(alert_crashes=data))
    assert "alert_pipeline_crashes" not in text_zero
    assert "Alert pipeline crashes" not in text_zero

    html_zero = render_html(_crash_report(alert_crashes=data))
    assert "alert_pipeline_crashes" not in html_zero
    assert "Alert pipeline crashes" not in html_zero

    # Explicit zero also silent.
    text_explicit = render_text(
        _crash_report(
            alert_crashes={"total": 0, "per_type": {}, "per_day": {}}
        )
    )
    assert "alert_pipeline_crashes" not in text_explicit

    # Backward compat: an old report dict without the key renders silent.
    legacy = _crash_report()
    assert "alert_crashes" not in legacy
    assert "alert_pipeline_crashes" not in render_text(legacy)
    assert "alert_pipeline_crashes" not in render_html(legacy)


def test_crash_window_boundary(crash_file):
    """Window math on hour buckets: bucket start must be in [now-24h, now]."""
    from infra.daily_status_report import get_alert_crashes_24h

    crash_file.write_text(
        json.dumps(
            {
                "2026-12-15": {"10": {"TimeoutError": 4}},
                "2026-12-16": {"09": {"TimeoutError": 1}},
                "2026-12-17": {"07": {"ValueError": 2}},
            }
        )
    )
    # now = 2026-12-17 08:00 -> window 12-16 08:00 .. 12-17 08:00.
    data = get_alert_crashes_24h(now=_NOW.replace(day=17))
    assert data["total"] == 3
    assert data["per_type"] == {"TimeoutError": 1, "ValueError": 2}
    assert "2026-12-15" not in data["per_day"]
    # One day earlier: now = 12-16 23:00 -> window 12-15 23:00 .. 12-16 23:00.
    # 12-15 10:00 is before cutoff (excluded); 12-16 09:00 included;
    # 12-17 07:00 is in the future relative to now (excluded).
    data_prev = get_alert_crashes_24h(
        now=dt.datetime(2026, 12, 16, 23, 0, 0, tzinfo=infra_paths.LOCAL_TZ)
    )
    assert data_prev["total"] == 1
    assert "2026-12-15" not in data_prev["per_day"]
    assert "2026-12-17" not in data_prev["per_day"]
