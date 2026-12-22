"""test_r110_vision_backend_invalid — R-110: vision backend invalid-JSON.

The 2026-11-07 11:05 incident: the vision llama-server returned HTTP 200
with an empty/non-JSON body. ``_post_vision`` raised
``VisionAnalyzerError('failed to parse response')`` -> pipeline.run failed
-> the alert was dropped with a full traceback per occurrence and no
audit record (the 11:05 case: gate had classified truck 0.83 on
OUTSIDE_FRONT_SOLAR, artifacts built, good sighting lost).

AC1 retry-once: on JSONDecodeError/KeyError/IndexError parsing a 200
    response, re-issue the vision request ONCE (fresh call). If attempt 2
    parses, the pipeline proceeds; exactly 2 HTTP calls. If both attempts
    fail, raise VisionBackendInvalidError (typed subclass of
    VisionAnalyzerError, so existing generic catch sites still catch it).
    Original raw content (repr, first 200 chars) logged at DEBUG.
AC2 typed classified drop: the daemon /alert catch site logs ONE ERROR
    line with token vision_backend_invalid + alert_id + camera, no
    traceback in INFO/ERROR-level output (full traceback at DEBUG only),
    increments metric pipeline.vision_backend_invalid, and returns HTTP
    200 with reason (the alert is dropped, not an HTTP error).
Cross-ref (R-108a): the error taxonomy counts the token line as
    vision_backend_invalid; alert coverage counts it as dropped_infra.

Note: IP addresses use the RFC 5737 documentation prefix (192.0.2.0/24,
TEST-NET-1) per the test_alert_route_e2e convention.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime
from unittest.mock import patch

import pytest

import listener.daemon as daemon  # module-top import is REQUIRED (see below)
# The daemon module runs logging.basicConfig(force=True) at import time,
# which wipes root-logger handlers. Importing it inside a test body (after
# the debug_capture fixture has installed its in-memory handler) would
# silently re-install the RotatingFileHandler on the real logs/daemon.log.
# test_alert_route_e2e uses the same module-top pattern.
from infra.vision_analyzer import (
    VisionAnalyzerError,
    VisionBackendInvalidError,
    _post_vision,
)

CAMERA = "OUTSIDE_FRONT_SOLAR"
TEST_IP = "192.0.2.10"  # RFC 5737 TEST-NET-1


# ---------------------------------------------------------------------------
# Fake httpx response stand-in (no network; _post_vision reads .status_code,
# .text and .json() only).
# ---------------------------------------------------------------------------


class _FakeResponse:
    def __init__(self, status_code: int, text: str) -> None:
        self.status_code = status_code
        self.text = text

    def json(self):
        return json.loads(self.text)


def _valid_body(class_: str = "vehicle", confidence: str = "likely") -> str:
    """A well-formed llama-server 200 body with fenced JSON content."""
    content = json.dumps({"class": class_, "confidence": confidence})
    return json.dumps(
        {"choices": [{"message": {"content": f"```json\n{content}\n```"}}]}
    )


def _bad_body(text: str = "") -> str:
    """A 200 body whose content cannot be parsed (the incident shape)."""
    return json.dumps({"choices": [{"message": {"content": text}}]})


def _patch_post(responses: list[_FakeResponse]):
    """Patch httpx.post with a queue of canned responses.

    Returns (patcher, calls) — calls is a list of call kwargs so tests can
    assert exactly how many HTTP calls were issued.
    """
    calls: list[dict] = []

    def _fake_post(url, json=None, timeout=None):
        calls.append({"url": url, "json": json, "timeout": timeout})
        if not responses:
            raise AssertionError("httpx.post called more times than canned")
        return responses.pop(0)

    return patch("infra.vision_analyzer.httpx.post", side_effect=_fake_post), calls


# ---------------------------------------------------------------------------
# AC1 — retry-once at the analyzer
# ---------------------------------------------------------------------------


class TestRetryOnce:
    def test_retry_once_then_success(self):
        """Attempt 1 unparseable, attempt 2 valid -> proceeds, 2 HTTP calls."""
        patcher, calls = _patch_post(
            [_FakeResponse(200, _bad_body("")), _FakeResponse(200, _valid_body())]
        )
        with patcher:
            result = _post_vision({"model": "m"}, timeout=30.0)
        assert result == {"class": "vehicle", "confidence": "likely"}
        assert len(calls) == 2, f"expected exactly 2 HTTP calls, got {len(calls)}"

    def test_both_attempts_fail_raises_typed(self):
        """Two bad 200 responses -> VisionBackendInvalidError, 2 calls."""
        patcher, calls = _patch_post(
            [_FakeResponse(200, _bad_body("")), _FakeResponse(200, _bad_body())]
        )
        with patcher:
            with pytest.raises(VisionBackendInvalidError) as exc_info:
                _post_vision({"model": "m"}, timeout=30.0)
        assert len(calls) == 2
        assert "both attempts" in str(exc_info.value)
        # Typed subclass: existing generic VisionAnalyzerError catch sites
        # (night_rescue, quick_classifier, ...) still catch this.
        assert isinstance(exc_info.value, VisionAnalyzerError)

    def test_http_error_retried_once(self):
        """Non-200 HTTP is retried ONCE (transient stall precedent
        2026-11-12), then raises. Contract updated with the retry."""
        patcher, calls = _patch_post([_FakeResponse(500, "boom"),
                                     _FakeResponse(500, "boom")])
        with patcher, patch("time.sleep"):
            with pytest.raises(VisionAnalyzerError) as exc_info:
                _post_vision({"model": "m"}, timeout=30.0)
        assert len(calls) == 2
        assert "500" in str(exc_info.value)
        # Transport failure is NOT the classified invalid-content error.
        assert not isinstance(exc_info.value, VisionBackendInvalidError)

    def test_connection_error_retried_once(self):
        """Connection failure: retried once, then plain VisionAnalyzerError."""
        import httpx

        def _raise(*args, **kwargs):
            raise httpx.ConnectError("refused")

        with patch("infra.vision_analyzer.httpx.post", side_effect=_raise), \
                patch("time.sleep"):
            with pytest.raises(VisionAnalyzerError) as exc_info:
                _post_vision({"model": "m"}, timeout=30.0)
        assert not isinstance(exc_info.value, VisionBackendInvalidError)

    def test_raw_body_logged_at_debug(self, caplog):
        """First-attempt raw content (first 200 chars, repr) at DEBUG."""
        patcher, _ = _patch_post(
            [_FakeResponse(200, _bad_body("")), _FakeResponse(200, _valid_body())]
        )
        with caplog.at_level(logging.DEBUG, logger="infra.vision_analyzer"):
            with patcher:
                _post_vision({"model": "m"}, timeout=30.0)
        debug_msgs = [r.getMessage() for r in caplog.records if r.levelno == logging.DEBUG]
        assert any("retrying once" in m for m in debug_msgs)
        # The repr of the raw body appears in the DEBUG record args.
        retried = [r for r in caplog.records if "retrying once" in r.getMessage()]
        assert retried and repr(_bad_body(""))[:200] in str(retried[0].args)

    def test_verify_class_public_path(self, tmp_path):
        """Public verify_class() exercises the same retry-once path.

        Dummy crop files (contents irrelevant — httpx.post is patched);
        attempt 1 empty content, attempt 2 valid fenced JSON.
        """
        crop_a = tmp_path / "crop_a.jpg"
        crop_b = tmp_path / "crop_b.jpg"
        crop_a.write_bytes(b"\xff\xd8\xff fake")
        crop_b.write_bytes(b"\xff\xd8\xff fake")
        patcher, calls = _patch_post(
            [_FakeResponse(200, _bad_body("")), _FakeResponse(200, _valid_body())]
        )
        with patcher:
            result = _verify_class_via(crop_a, crop_b)
        assert result == {"class": "vehicle", "confidence": "likely"}
        assert len(calls) == 2


def _verify_class_via(crop_a, crop_b) -> dict:
    from infra.vision_analyzer import verify_class

    return verify_class(str(crop_a), str(crop_b))


# ---------------------------------------------------------------------------
# AC2 — daemon /alert catch site: classified drop
# ---------------------------------------------------------------------------


@pytest.fixture()
def _reset_metric():
    """Reset the pipeline.vision_backend_invalid metric around each test."""
    from listener.health import _clear_vision_backend_invalid

    _clear_vision_backend_invalid()
    yield
    _clear_vision_backend_invalid()


@pytest.fixture()
def debug_capture(tmp_path, monkeypatch):
    """Capture log records in-memory at DEBUG; keep production logs clean.

    Importing listener.daemon installs a RotatingFileHandler on the root
    logger at import time (logs/daemon.log). Remove it for the duration of
    the test, install a DEBUG-level in-memory handler, and redirect the
    per-alert data directory to tmp_path so no writes land in the real
    data/ tree.
    """
    import infra.frame_capture as _fc
    import infra.paths as _paths
    import infra.camera_creds as _cc

    root = logging.getLogger()
    saved_handlers = list(root.handlers)
    saved_level = root.level
    for h in saved_handlers:
        root.removeHandler(h)

    records: list[logging.LogRecord] = []

    class _Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    cap = _Capture(level=logging.DEBUG)
    root.addHandler(cap)
    root.setLevel(logging.DEBUG)

    # Per-alert data dir -> tmp (route calls infra_paths.data_dir_for).
    monkeypatch.setattr(
        _paths, "data_dir_for", lambda cam, aid: tmp_path / "data" / cam / aid
    )
    # Source-IP validation -> pass (no real camera-creds in the test env).
    monkeypatch.setattr(_cc, "validate_source_ip", lambda cam, ip: True)
    # RTSP reader registry -> fake reader with a no-op capture_around_now.
    class _FakeReader:
        def capture_around_now(self, **kwargs):
            return None

    class _FakeRegistry:
        @staticmethod
        def get(camera_id):
            return _FakeReader()

    monkeypatch.setattr(_fc, "CameraCaptureRegistry", _FakeRegistry)

    yield records

    root.removeHandler(cap)
    root.setLevel(saved_level)
    for h in saved_handlers:
        root.addHandler(h)


class TestDaemonClassifiedDrop:
    """AC2: /alert route with two bad vision responses -> classified drop."""

    PAYLOAD = {
        "type": "person",
        "alarm": {
            "type": "person",
            "time": "2026-11-07T11:05:00Z",
            "channelName": CAMERA,
            "device": CAMERA,
        },
    }

    def test_single_error_line_no_traceback(
        self, monkeypatch, tmp_path, debug_capture, _reset_metric
    ):
        from listener.health import pipeline_vision_backend_invalid

        # Dummy crops for the pipeline stub's vision call.
        crop_a = tmp_path / "crop_a.jpg"
        crop_b = tmp_path / "crop_b.jpg"
        crop_a.write_bytes(b"\xff\xd8\xff fake")
        crop_b.write_bytes(b"\xff\xd8\xff fake")

        def _r110_pipeline_stub(alert: dict) -> dict:
            # The real vision call (httpx.post patched below) — both
            # attempts return 200 with unparseable content.
            from infra.vision_analyzer import verify_class

            return verify_class(str(crop_a), str(crop_b))

        monkeypatch.setattr(daemon, "_run_pipeline", _r110_pipeline_stub)

        patcher, calls = _patch_post(
            [_FakeResponse(200, _bad_body("")), _FakeResponse(200, _bad_body())]
        )
        with patcher:
            r = daemon.app.test_client().post("/alert", json=self.PAYLOAD)

        # Dropped, not an HTTP error.
        assert r.status_code == 200
        body = r.get_json()
        assert body["status"] == "error"
        assert body["reason"] == "vision_backend_invalid"

        # Exactly 2 vision HTTP calls (retry-once), from the route path.
        assert len(calls) == 2

        # ONE ERROR line with the token + alert_id + camera.
        fmt = logging.Formatter("%(levelname)s %(name)s: %(message)s")
        error_records = [rec for rec in debug_capture if rec.levelno == logging.ERROR]
        token_lines = [
            rec for rec in error_records if "vision_backend_invalid" in rec.getMessage()
        ]
        assert len(token_lines) == 1, (
            f"expected exactly ONE token ERROR line, got "
            f"{[fmt.format(rec) for rec in token_lines]}"
        )
        msg = token_lines[0].getMessage()
        assert "alert_id=" in msg
        assert f"camera={CAMERA}" in msg
        # No traceback in the ERROR-level output.
        assert "Traceback" not in fmt.format(token_lines[0])

        # Full traceback present at DEBUG only.
        debug_records = [
            rec
            for rec in debug_capture
            if rec.levelno == logging.DEBUG and rec.exc_info is not None
        ]
        assert len(debug_records) == 1
        assert "Traceback" in fmt.format(debug_records[0])

        # Metric incremented exactly once.
        assert pipeline_vision_backend_invalid() == 1


# ---------------------------------------------------------------------------
# Cross-ref (R-108a) — taxonomy + coverage count the classified drop
# ---------------------------------------------------------------------------


_TOKEN_LINE = (
    "2026-11-07 11:05:00,123 ERROR daemon: vision_backend_invalid: "
    "alert_id=abc123 camera=OUTSIDE_FRONT_SOLAR (vision backend returned "
    "200 with unparseable content on both attempts: Expecting value: "
    "line 1 column 1 (char 0))\n"
)


class TestTaxonomyCrossRef:
    def test_taxonomy_counts_token_line(self, tmp_path):
        from infra.daily_status_report import get_error_taxonomy_24h

        log_file = tmp_path / "daemon.log"
        log_file.write_text(_TOKEN_LINE)
        tax = get_error_taxonomy_24h(log_file, now=datetime(2026, 11, 7, 12, 0, 0))
        assert tax.get("vision_backend_invalid") == 1

    def test_coverage_counts_classified_drop(self, tmp_path):
        from infra.daily_status_report import get_alert_coverage_24h

        log_file = tmp_path / "daemon.log"
        log_file.write_text(_TOKEN_LINE)
        cov = get_alert_coverage_24h(log_file, now=datetime(2026, 11, 7, 12, 0, 0))
        # The classified drop is a real delivery loss -> dropped_infra.
        assert cov["dropped_infra"] == 1
