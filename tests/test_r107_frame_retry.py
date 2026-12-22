"""R-107: pipeline frame-capture retry + suppression severity hygiene.

AC1 (R107.1): retry-once on ``concurrent.futures.TimeoutError`` in
``stage_load_frames``.  The mock future times out once then returns frames ->
pipeline proceeds, exactly 2 attempts.  Mock times out twice ->
``TimeoutError`` still raised, drop path unchanged.

AC2 (R107.2): expected suppressions (no crops from motion gate;
reader-not-subscribed with no frames) log at INFO with token
``suppress_unverified`` and increment the ``pipeline.suppress_unverified``
metric.  Unexpected exceptions remain ERROR.

AC3 (R107.3): no regression -- the GO path is unchanged (an alert passing the
gate still ships and still writes event.json).
"""

from __future__ import annotations

import concurrent.futures
import logging
from collections.abc import Iterator

import pytest

# ---------------------------------------------------------------------------
# Mock future
# ---------------------------------------------------------------------------

class _MockFuture:
    """A mock of ``concurrent.futures.Future.result(timeout=...)``.

    ``behavior`` is a list of outcomes, one per call. Each outcome is either
    a list of frames (returned) or the string ``"timeout"`` (raises
    ``concurrent.futures.TimeoutError``).  If there are fewer outcomes than
    calls, the last outcome repeats.
    """

    def __init__(self, behavior: list) -> None:
        self._behavior = behavior
        self._calls = 0
        self._timeouts: list[float | None] = []

    def result(self, timeout: float | None = None) -> list[str]:
        self._timeouts.append(timeout)
        idx = min(self._calls, len(self._behavior) - 1)
        outcome = self._behavior[idx]
        self._calls += 1
        if outcome == "timeout":
            raise concurrent.futures.TimeoutError(f"timed out (attempt {self._calls})")
        return list(outcome)

    @property
    def call_count(self) -> int:
        return self._calls

    @property
    def timeouts(self) -> list[float | None]:
        """The ``timeout=`` value passed to each ``result()`` call."""
        return list(self._timeouts)


class _DaemonLogCapture(logging.Handler):
    """Capture records emitted on the ``daemon`` logger (R-107 tests).

    A handler attached directly to the ``daemon`` logger is deliberate
    instead of relying on ``caplog``: importing ``listener.daemon`` runs
    ``logging.basicConfig(force=True)`` which strips pytest's caplog
    handler from the ROOT logger, so caplog misses any record emitted
    after that import (order-dependent: the first test in the file to
    import the daemon loses its caplog capture). A handler on the
    ``daemon`` logger itself is unaffected by root-handler churn.
    """

    def __init__(self) -> None:
        super().__init__(level=logging.INFO)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


# ---------------------------------------------------------------------------
# Test-only: keep tests from writing to the production logs/daemon.log.
#
# Importing listener.daemon runs basicConfig(force=True) with a
# RotatingFileHandler on the root logger. Without this fixture, every
# _run_pipeline() / route call in a test appends records to the live log
# file the operator's daemon writes to (which would pollute the AC2
# before/after ERROR-count comparison).
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _no_production_log() -> Iterator[None]:
    import listener.daemon  # noqa: F401 — trigger basicConfig(force=True) first

    # The import attached a RotatingFileHandler to the root logger that
    # writes to the live logs/daemon.log. Disable it for the test duration.
    import sys as _sys
    root = logging.getLogger()
    file_handlers = [h for h in root.handlers if isinstance(h, logging.FileHandler)]
    for h in file_handlers:
        h.setLevel(logging.CRITICAL + 1)  # disable file writes for the test
    print(f"[SETUP] root={[(type(h).__name__, h.level, id(h)) for h in root.handlers]} qc_in_sysmods={'infra.quick_classifier' in __import__('sys').modules}", file=_sys.stderr)
    yield
    print(f"[TEARDOWN] root={[(type(h).__name__, h.level, id(h)) for h in root.handlers]} qc_in_sysmods={'infra.quick_classifier' in __import__('sys').modules}", file=_sys.stderr)
    for h in file_handlers:
        h.setLevel(logging.NOTSET)


# ---------------------------------------------------------------------------
# AC1 (R107.1): retry-once on TimeoutError in stage_load_frames
# ---------------------------------------------------------------------------

def test_retry_once_returns_frames() -> None:
    """AC1: mock future times out once then returns frames -> 2 attempts, frames returned."""
    from listener.pipeline import stage_load_frames

    frames = ["/tmp/frame_001.png", "/tmp/frame_002.png"]
    future = _MockFuture(["timeout", frames])
    alert = {"id": "alert-1", "camera_id": "cam-1", "frame_future": future}

    result = stage_load_frames(alert)

    assert result == frames
    assert future.call_count == 2, f"expected exactly 2 attempts, got {future.call_count}"
    # Bounded shorter second wait: first 10.0 s, retry 5.0 s (not unbounded).
    assert future.timeouts == [10.0, 5.0], (
        f"expected [10.0, 5.0] bounded waits, got {future.timeouts}"
    )


def test_timeout_twice_raises_timeouterror() -> None:
    """AC1: mock times out twice -> TimeoutError still raised, drop path unchanged."""
    from listener.pipeline import stage_load_frames

    future = _MockFuture(["timeout", "timeout"])
    alert = {"id": "alert-1", "camera_id": "cam-1", "frame_future": future}

    with pytest.raises(concurrent.futures.TimeoutError):
        stage_load_frames(alert)

    assert future.call_count == 2, f"expected exactly 2 attempts, got {future.call_count}"
    # Both waits bounded (10.0 s then 5.0 s) — no unbounded retry.
    assert future.timeouts == [10.0, 5.0], (
        f"expected [10.0, 5.0] bounded waits, got {future.timeouts}"
    )


def test_no_frame_future_uses_alert_frames() -> None:
    """AC1: no frame_future -> uses alert['frames'] directly (no retry needed)."""
    from listener.pipeline import stage_load_frames

    frames = ["/tmp/frame_001.png"]
    alert = {"id": "alert-1", "camera_id": "cam-1", "frames": frames}

    result = stage_load_frames(alert)

    assert result == frames


def test_empty_frames_raises_no_frames_captured_error() -> None:
    """AC2: empty frames (no future) -> NoFramesCapturedError (expected suppression)."""
    from listener.pipeline import NoFramesCapturedError, stage_load_frames

    alert = {"id": "alert-1", "camera_id": "cam-1", "frames": []}

    with pytest.raises(NoFramesCapturedError):
        stage_load_frames(alert)


def test_future_resolves_empty_raises_no_frames_captured_error() -> None:
    """AC2: future resolves to empty list -> NoFramesCapturedError (expected suppression)."""
    from listener.pipeline import NoFramesCapturedError, stage_load_frames

    future = _MockFuture([[]])  # resolves to empty list
    alert = {"id": "alert-1", "camera_id": "cam-1", "frame_future": future}

    with pytest.raises(NoFramesCapturedError):
        stage_load_frames(alert)


# ---------------------------------------------------------------------------
# AC2 (R107.2): severity hygiene -- no-crops path logs at INFO
# ---------------------------------------------------------------------------

def test_no_crops_logs_info_and_drops(monkeypatch: pytest.MonkeyPatch) -> None:
    """AC2: no-crops path logs at INFO with token suppress_unverified and drops."""
    import listener.daemon as daemon_mod
    from listener.daemon import _run_pipeline
    from listener.health import _clear_suppress_unverified, pipeline_suppress_unverified

    _clear_suppress_unverified()

    # Mock stage_load_frames to return non-empty frames (so no-frames path doesn't fire).
    monkeypatch.setattr(
        daemon_mod, "stage_load_frames",
        lambda alert: ["/tmp/frame_001.png"],
    )
    # Mock _stage_gate to return a gate_result with status != "dropped".
    monkeypatch.setattr(
        daemon_mod, "_stage_gate",
        lambda frames, cam, aid, ts: {
            "status": "ok",
            "reason": "motion_detected",
            "gsum": {"class_label": "car", "confidence": 0.9},
            "gate_verdict": object(),
        },
    )
    # Mock _min_subject_floor_gate to return None (floor gate doesn't drop).
    monkeypatch.setattr(daemon_mod, "_min_subject_floor_gate", lambda gate_verdict: None)
    # Mock _read_min_subject_px to return 0 (disables floor gate).
    monkeypatch.setattr(daemon_mod, "_read_min_subject_px", lambda: 0)
    # Mock stage_prepare_artifacts to return None crop paths (triggers no-crops guard).
    monkeypatch.setattr(
        daemon_mod, "stage_prepare_artifacts",
        lambda gate_verdict, cam, aid: {
            "crop_a_path": None,
            "crop_b_path": None,
        },
    )
    # Mock _write_event and _record_alert_run to avoid side effects.
    monkeypatch.setattr(daemon_mod, "_write_event", lambda *a, **k: None)
    monkeypatch.setattr(daemon_mod, "_record_alert_run", lambda: None)

    # Capture on the daemon logger directly (see _DaemonLogCapture: caplog on
    # root is unreliable here because importing listener.daemon runs
    # basicConfig(force=True), which strips the caplog handler from root).
    capture = _DaemonLogCapture()
    lg = logging.getLogger("daemon")
    lg.addHandler(capture)
    lg.setLevel(logging.INFO)
    try:
        alert = {"id": "alert-nc", "camera_id": "cam-nc", "frames": ["/tmp/frame_001.png"]}
        result = _run_pipeline(alert)
    finally:
        lg.removeHandler(capture)
        lg.setLevel(logging.NOTSET)

    # Assert the result is a dropped dict.
    assert result["status"] == "dropped"
    assert result["reason"] == "no_crops"
    # Assert the log level is INFO with the token.
    info_records = [
        r for r in capture.records
        if r.levelno == logging.INFO and "suppress_unverified" in r.getMessage()
    ]
    assert info_records, "expected an INFO record with token suppress_unverified"
    # Assert the metric was incremented exactly once.
    assert pipeline_suppress_unverified() == 1


def test_no_frames_logs_info_and_drops(monkeypatch: pytest.MonkeyPatch) -> None:
    """AC2: no-frames path (reader-not-subscribed) logs at INFO with token and drops."""
    import listener.daemon as daemon_mod
    from listener.daemon import _run_pipeline
    from listener.health import _clear_suppress_unverified, pipeline_suppress_unverified
    from listener.pipeline import NoFramesCapturedError

    _clear_suppress_unverified()

    # Mock stage_load_frames to raise NoFramesCapturedError (no frames).
    def _raise_no_frames(alert: dict) -> list[str]:
        raise NoFramesCapturedError("no frames captured")

    monkeypatch.setattr(daemon_mod, "stage_load_frames", _raise_no_frames)
    # Mock _write_event and _record_alert_run to avoid side effects.
    monkeypatch.setattr(daemon_mod, "_write_event", lambda *a, **k: None)
    monkeypatch.setattr(daemon_mod, "_record_alert_run", lambda: None)

    # Capture on the daemon logger directly (see _DaemonLogCapture).
    capture = _DaemonLogCapture()
    lg = logging.getLogger("daemon")
    lg.addHandler(capture)
    lg.setLevel(logging.INFO)
    try:
        alert = {"id": "alert-nf", "camera_id": "cam-nf"}
        result = _run_pipeline(alert)
    finally:
        lg.removeHandler(capture)
        lg.setLevel(logging.NOTSET)

    # Assert the result is a dropped dict.
    assert result["status"] == "dropped"
    assert result["reason"] == "no_frames"
    # Assert the log level is INFO with the token.
    info_records = [
        r for r in capture.records
        if r.levelno == logging.INFO and "suppress_unverified" in r.getMessage()
    ]
    assert info_records, "expected an INFO record with token suppress_unverified"
    # Assert the metric was incremented exactly once.
    assert pipeline_suppress_unverified() == 1


# ---------------------------------------------------------------------------
# AC3 (R107.3): no regression -- GO path unchanged
# ---------------------------------------------------------------------------

def test_go_path_ships_and_writes_event(monkeypatch: pytest.MonkeyPatch) -> None:
    """AC3: an alert passing the gate still ships and still writes event.json."""
    import listener.daemon as daemon_mod
    from listener.daemon import _run_pipeline
    from listener.health import _clear_suppress_unverified, pipeline_suppress_unverified

    _clear_suppress_unverified()

    # US-133: isolate this GO-path test from the night corroboration mode —
    # it must not depend on .env FARMSURV_NIGHT_CORROBORATE or the suntime
    # night window (mode=all in .env previously reached is_night_at_edt).
    monkeypatch.setattr(
        daemon_mod.night_corroborate,
        "night_corroborate",
        lambda *a, **k: True,
    )

    # Track the _write_event call.
    write_event_calls: list[dict] = []

    def _fake_write_event(*args, **kwargs):
        write_event_calls.append({"args": args, "kwargs": kwargs})

    monkeypatch.setattr(daemon_mod, "_write_event", _fake_write_event)
    monkeypatch.setattr(daemon_mod, "_record_alert_run", lambda: None)
    # Mock stage_load_frames to return non-empty frames.
    monkeypatch.setattr(
        daemon_mod, "stage_load_frames",
        lambda alert: ["/tmp/frame_001.png", "/tmp/frame_002.png"],
    )
    # Mock _stage_gate to return a gate_result with status != "dropped".
    monkeypatch.setattr(
        daemon_mod, "_stage_gate",
        lambda frames, cam, aid, ts: {
            "status": "ok",
            "reason": "motion_detected",
            "gsum": {"class_label": "car", "confidence": 0.95},
            "gate_verdict": object(),
        },
    )
    # Mock _min_subject_floor_gate to return None (floor gate doesn't drop).
    monkeypatch.setattr(daemon_mod, "_min_subject_floor_gate", lambda gate_verdict: None)
    monkeypatch.setattr(daemon_mod, "_read_min_subject_px", lambda: 0)
    # Mock stage_prepare_artifacts to return real crop paths (GO path).
    # composite_path is required: _run_pipeline reads art["composite_path"]
    # for stage_build_tg1 and the final _write_event.
    monkeypatch.setattr(
        daemon_mod, "stage_prepare_artifacts",
        lambda gate_verdict, cam, aid: {
            "crop_a_path": "/tmp/crop_a.png",
            "crop_b_path": "/tmp/crop_b.png",
            "composite_path": "/tmp/composite.png",
        },
    )
    # Mock the remaining stages to return benign results.
    monkeypatch.setattr(
        daemon_mod, "stage_verify_class_vm1",
        lambda a, b: {"status": "ok", "class_label": "car", "confidence": 0.9},
    )
    monkeypatch.setattr(
        daemon_mod, "stage_detail_class_vm2",
        lambda *a, **k: {"status": "ok"},
    )
    monkeypatch.setattr(
        daemon_mod, "stage_perform_match",
        lambda *a, **k: {"status": "ok"},
    )
    monkeypatch.setattr(
        daemon_mod, "stage_cooldown_check",
        lambda *a, **k: {"status": "ok"},
    )
    monkeypatch.setattr(
        daemon_mod, "stage_build_tg1",
        lambda *a, **k: {},
    )
    monkeypatch.setattr(
        daemon_mod, "stage_build_tg2",
        lambda *a, **k: {},
    )
    monkeypatch.setattr(
        daemon_mod, "stage_build_tg3",
        lambda *a, **k: {},
    )
    monkeypatch.setattr(
        daemon_mod, "stage_apply_baseline_override",
        lambda *a, **k: {},
    )

    alert = {
        "id": "alert-go",
        "camera_id": "cam-go",
        "frames": ["/tmp/frame_001.png", "/tmp/frame_002.png"],
    }
    capture = _DaemonLogCapture()
    lg = logging.getLogger("daemon")
    lg.addHandler(capture)
    lg.setLevel(logging.INFO)
    try:
        result = _run_pipeline(alert)
    finally:
        lg.removeHandler(capture)
        lg.setLevel(logging.NOTSET)

    # Assert the result is an ok dict (GO path).
    assert result["status"] == "ok"
    # Assert event.json was written (the GO path still writes the event).
    assert len(write_event_calls) >= 1, "expected event.json to be written on the GO path"
    # AC2/AC3: the suppression token is drop-path-only — the GO path must not
    # log it and must not increment the metric.
    token_records = [
        r for r in capture.records if "suppress_unverified" in r.getMessage()
    ]
    assert not token_records, (
        f"GO path must not log suppress_unverified, got {len(token_records)} records"
    )
    assert pipeline_suppress_unverified() == 0, (
        "GO path must not increment pipeline.suppress_unverified"
    )


# ---------------------------------------------------------------------------
# AC2 (R107.2): unexpected exceptions remain ERROR
# ---------------------------------------------------------------------------

def test_unexpected_exception_stays_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """AC2: a genuine unexpected exception still reaches the top-level handler
    and is logged at ERROR ``pipeline.run failed`` (R-107 must not downgrade
    real faults to INFO).

    Exercises the real ``/alert`` route handler: the only ``except Exception``
    around ``_run_pipeline`` is the one that logs at ERROR, so a stage raising
    ValueError must surface as an ERROR record there.
    """
    import importlib
    import sys

    import listener.daemon as daemon_mod
    from listener.daemon import app

    # Card t_42dbd5be: the generic /alert exception arm now persists a crash
    # counter (infra.crash_metrics -> data/crash_metrics.json). Redirect the
    # counter to tmp so this test cannot pollute the production data tree —
    # the daily report counts whatever lands in that file as real crashes.
    infra_paths = importlib.import_module("infra.paths")
    monkeypatch.setattr(
        infra_paths, "CRASH_METRICS_FILE", str(tmp_path / "crash_metrics.json")
    )

    # The /alert route resolves both infra modules via `from infra.X import ...`
    # (the sys.modules path). `from infra import X` resolves via the package
    # attribute, which can point at a stale module object: tests/conftest.py
    # snapshots infra.* per test, and infra.frame_capture is never imported at
    # collection time, so it is re-imported fresh (and removed from
    # sys.modules) on every test. Import through the same path the route uses
    # so the patches below land on the module objects the route will fetch.
    camera_creds = importlib.import_module("infra.camera_creds")
    frame_capture = importlib.import_module("infra.frame_capture")
    assert sys.modules["infra.camera_creds"] is camera_creds
    assert sys.modules["infra.frame_capture"] is frame_capture

    class _MockReader:
        def capture_around_now(self, **kwargs):
            return _MockFuture([["/tmp/frame_001.png"]])

    monkeypatch.setattr(
        daemon_mod,
        "normalize_reolink",
        lambda payload, source_ip: {
            "camera_id": "cam-err",
            "camera_label": "Cam Err",
            "event": "motion",
        },
    )
    monkeypatch.setattr(camera_creds, "validate_source_ip", lambda cam, ip: True)
    monkeypatch.setattr(
        frame_capture.CameraCaptureRegistry, "get", lambda cam: _MockReader()
    )

    def _boom(alert: dict) -> dict:
        raise ValueError("synthetic stage failure")

    monkeypatch.setattr(daemon_mod, "_run_pipeline", _boom)

    capture = _DaemonLogCapture()
    lg = logging.getLogger("daemon")
    lg.addHandler(capture)
    lg.setLevel(logging.INFO)
    try:
        client = app.test_client()
        resp = client.post("/alert", json={"type": "alarm", "alarm": {}})
    finally:
        lg.removeHandler(capture)
        lg.setLevel(logging.NOTSET)

    assert resp.status_code == 200
    assert resp.get_json()["status"] == "error"
    error_records = [
        r
        for r in capture.records
        if r.levelno == logging.ERROR and "pipeline.run failed" in r.getMessage()
    ]
    assert error_records, (
        "expected an ERROR 'pipeline.run failed' record for the unexpected exception"
    )
