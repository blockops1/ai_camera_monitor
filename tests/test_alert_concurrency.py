"""test_alert_concurrency — card t_42b3e675 / US-121 (review F3).

POST /alert used to run _run_pipeline() synchronously in the Flask request
thread. Under bursts (~700 webhooks/h) threads piled up (202 observed) and
30-60 s vision calls held request threads. The handler now submits the
pipeline to a module-level bounded ThreadPoolExecutor
(FARMSURV_PIPELINE_CONCURRENCY, default 4, min 1) and waits on the future:
same synchronous response, same HTTP contract (200 {"status":"ok"} on the
success path, 200 {"status":"error"} + crash counter on the exception arm).

Pinned names (card AC1):
- test_pipeline_concurrency_capped_by_worker_pool
- test_alert_success_contract_unchanged
- test_alert_exception_arm_records_crash_and_200_error
"""
from __future__ import annotations

import datetime as dt
import importlib
import json
import threading
import time
from pathlib import Path

import pytest

# Module-top import REQUIRED (r110/r107 pattern): listener.daemon runs
# logging.basicConfig(force=True) at import time; importing it inside a test
# body would re-install the RotatingFileHandler on the real logs/daemon.log.
from infra import paths as infra_paths
from listener import daemon

ALERT_ID = "alert-concurrency-test-0001"
CAMERA = "FRONT"


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def crash_file(tmp_path, monkeypatch) -> Path:
    """Redirect infra.paths.CRASH_METRICS_FILE to a tmp file for one test."""
    p = tmp_path / "crash_metrics.json"
    import infra.paths as current_paths

    monkeypatch.setattr(current_paths, "CRASH_METRICS_FILE", str(p))
    return p


@pytest.fixture()
def alert_route_env(monkeypatch, tmp_path):
    """Minimal /alert route environment (same shape as test_crash_counter).

    Patches: normalize_reolink -> fixed alert dict, validate_source_ip ->
    pass, CameraCaptureRegistry -> fake reader, data_dir_for -> tmp.
    """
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
    monkeypatch.setattr(
        daemon.infra_paths,
        "data_dir_for",
        lambda cam, aid: tmp_path / "data" / cam / aid,
    )


@pytest.fixture()
def bounded_executor(monkeypatch):
    """Factory: set FARMSURV_PIPELINE_CONCURRENCY, bind a fresh pool, clean up.

    Yields a callable taking max_workers that patches env, builds the
    executor through daemon._build_pipeline_executor() (so the env resolver
    is exercised), and monkeypatches daemon._pipeline_executor. The created
    executor is shut down on teardown.
    """
    created: list = []

    def _make(max_workers: int):
        monkeypatch.setenv("FARMSURV_PIPELINE_CONCURRENCY", str(max_workers))
        ex = daemon._build_pipeline_executor()
        created.append(ex)
        monkeypatch.setattr(daemon, "_pipeline_executor", ex)
        return ex

    yield _make
    for ex in created:
        ex.shutdown(wait=True)


# ---------------------------------------------------------------------------
# Pinned tests
# ---------------------------------------------------------------------------


def test_pipeline_concurrency_capped_by_worker_pool(
    alert_route_env, bounded_executor
):
    """PINNED (AC1): with FARMSURV_PIPELINE_CONCURRENCY=2, six concurrent
    /alert requests never run more than 2 pipeline invocations at once.

    Each stub run increments a live active counter, waits briefly for the
    pool to fill (proving real parallelism up to the cap), then returns.
    The observed peak concurrent pipeline count must be exactly the cap
    (not 1 = serialized, not 6 = unbounded request threads).
    """
    max_workers = 2
    bounded_executor(max_workers)

    lock = threading.Lock()
    active = 0
    max_active = 0

    def _pipeline(alert: dict) -> dict:
        nonlocal active, max_active
        with lock:
            active += 1
            max_active = max(max_active, active)
        # Wait up to 0.5 s for the pool to saturate; a bounded pool stalls at
        # max_workers, an unbounded one would keep climbing.
        deadline = time.monotonic() + 0.5
        while time.monotonic() < deadline:
            with lock:
                if active >= max_workers:
                    break
            time.sleep(0.005)
        time.sleep(0.05)
        with lock:
            active -= 1
        return {"status": "ok", "id": alert.get("id", "unknown")}

    monkeypatch_pipeline = daemon._run_pipeline
    daemon._run_pipeline = _pipeline
    try:
        responses = []
        errors = []

        def _post():
            try:
                resp = daemon.app.test_client().post(
                    "/alert", json={"type": "alarm", "alarm": {}}
                )
                responses.append(resp.status_code)
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=_post) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
    finally:
        daemon._run_pipeline = monkeypatch_pipeline

    assert not errors, f"request threads raised: {errors}"
    assert len(responses) == 6
    assert all(code == 200 for code in responses), responses
    assert max_active == max_workers, (
        f"expected peak concurrency {max_workers}, observed {max_active}"
    )
    assert active == 0


def test_alert_success_contract_unchanged(
    alert_route_env, bounded_executor, monkeypatch
):
    """PINNED (AC1): a successful pipeline run through the worker pool still
    returns HTTP 200 with the pipeline result JSON (synchronous contract),
    and capture_around_now still runs before the pipeline is submitted.
    """
    bounded_executor(2)

    call_order: list[str] = []

    # Track capture vs pipeline ordering through the route's own bindings.
    frame_capture = importlib.import_module("infra.frame_capture")

    class _OrderReader:
        def capture_around_now(self, **kwargs):
            call_order.append("capture")

            class _F:
                def result(self, timeout: float | None = None):
                    return [[str(Path("/tmp"))]]

            return _F()

    monkeypatch.setattr(
        frame_capture.CameraCaptureRegistry, "get", lambda cam: _OrderReader()
    )

    result_payload = {
        "id": ALERT_ID,
        "status": "ok",
        "camera_id": CAMERA,
        "classification": "vehicle",
        "frames": [],
        "gate": {"classification": "pass", "class_label": "vehicle"},
        "tg1": None,
        "tg2": None,
        "tg3": None,
    }

    def _pipeline(alert: dict) -> dict:
        call_order.append("pipeline")
        # The alert dict carries the frame future handed off by capture.
        assert alert.get("frame_future") is not None
        return result_payload

    monkeypatch.setattr(daemon, "_run_pipeline", _pipeline)
    # Keep the success tail side-effect free (no cooldown state write, no
    # cache sweep); TG helpers no-op because tg1/tg2/tg3 are None.
    monkeypatch.setattr(
        daemon.infra_pipeline_cooldown, "record_hit", lambda *a, **k: None
    )
    monkeypatch.setattr(daemon.tg_upload_cleanup, "sweep", lambda *a, **k: None)

    resp = daemon.app.test_client().post(
        "/alert", json={"type": "alarm", "alarm": {}}
    )

    assert resp.status_code == 200
    assert resp.get_json() == result_payload
    assert call_order == ["capture", "pipeline"], call_order


def test_alert_exception_arm_records_crash_and_200_error(
    crash_file, alert_route_env, bounded_executor, monkeypatch
):
    """PINNED (AC1): a pipeline exception raised inside the worker pool
    propagates through future.result() into the generic except arm: crash
    counter persisted and HTTP 200 {"status": "error"} returned unchanged.
    """
    from infra import crash_metrics

    bounded_executor(2)

    fixed = dt.datetime(2026, 12, 19, 9, 30, 0, tzinfo=infra_paths.LOCAL_TZ)
    monkeypatch.setattr(crash_metrics, "_now_local", lambda: fixed)

    def _boom(alert: dict) -> dict:
        raise ValueError("synthetic stage failure")

    monkeypatch.setattr(daemon, "_run_pipeline", _boom)

    resp = daemon.app.test_client().post(
        "/alert", json={"type": "alarm", "alarm": {}}
    )

    assert resp.status_code == 200
    assert resp.get_json() == {"status": "error"}
    assert crash_file.exists()
    counts = json.loads(crash_file.read_text())
    assert counts == {"2026-12-19": {"09": {"ValueError": 1}}}


# ---------------------------------------------------------------------------
# Env resolver bounds
# ---------------------------------------------------------------------------


def test_resolve_pipeline_concurrency_env_bounds(monkeypatch):
    """Default 4 when unset/blank; env value honored; < 1 clamps to 1;
    non-numeric falls back to the default."""
    monkeypatch.delenv("FARMSURV_PIPELINE_CONCURRENCY", raising=False)
    assert daemon._resolve_pipeline_concurrency() == 4

    monkeypatch.setenv("FARMSURV_PIPELINE_CONCURRENCY", "")
    assert daemon._resolve_pipeline_concurrency() == 4

    monkeypatch.setenv("FARMSURV_PIPELINE_CONCURRENCY", "6")
    assert daemon._resolve_pipeline_concurrency() == 6

    monkeypatch.setenv("FARMSURV_PIPELINE_CONCURRENCY", "0")
    assert daemon._resolve_pipeline_concurrency() == 1

    monkeypatch.setenv("FARMSURV_PIPELINE_CONCURRENCY", "-3")
    assert daemon._resolve_pipeline_concurrency() == 1

    monkeypatch.setenv("FARMSURV_PIPELINE_CONCURRENCY", "not-a-number")
    assert daemon._resolve_pipeline_concurrency() == 4
