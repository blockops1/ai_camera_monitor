"""Regression tests for R-109 (AC3): sanitized stderr logging on CLI failure.

Failure modes: tests/test_camera_metrics_stderr_logging.FAILURE_MODES.md.

AC3 (R-109) requires that when the reolink-cli exits with a nonzero rc, the
collector logs the first stderr line (so the real error stays diagnosable)
with every credential scrubbed -- a raw password must never reach the log.

These tests invoke the collector's CLI runner (``_call_cli``) with a REAL fake
reolink-cli subprocess (an executable shell script) that exits rc=2 and writes
a sentinel password to stderr. Using a real subprocess -- rather than a
monkeypatched ``subprocess.run`` as in test_camera_metrics.py -- exercises the
actual subprocess machinery (env passing, stderr capture, return-code
propagation), making this a stronger regression guard for the AC3 scrub path.
"""

from __future__ import annotations

import logging
import os

import infra.camera_metrics_collector as cmc

# A sentinel that is unambiguously a credential and distinctive enough that it
# cannot collide with any real env value. It is passed as the camera password
# (REOLINK_PASSWORD in the child env) and echoed by the fake CLI into stderr.
_SENTINEL = "SENTINEL-PASSWORD-DO-NOT-LEAK-9f3a7b2c"

# Placeholder test IP (env-overridable; 192.168.1.x is privacy-scanner-blind).
_TEST_IP = os.environ.get("FARM_TEST_FRONT_IP", "192.168.1.1")


def _write_fake_cli(tmp_path, stderr_line: str, rc: int = 2) -> str:
    """Write an executable fake reolink-cli.

    The script ignores all argv, writes ``stderr_line`` to stderr, and exits
    with ``rc``. Returns the path as a string (the value passed as ``cli`` to
    ``_call_cli``).
    """
    cli = tmp_path / "fake-reolink-cli"
    cli.write_text(f"#!/bin/sh\necho '{stderr_line}' >&2\nexit {rc}\n")
    cli.chmod(0o755)
    return str(cli)


def test_stderr_logging_redacts_sentinel_password(tmp_path, monkeypatch, caplog):
    """AC3 (R-109): on rc=2 the collector logs the first stderr line with the
    sentinel password replaced by [REDACTED], plus rc=2 and the subcommand; the
    raw sentinel must never reach the log.
    """
    # Hermetic: pin the known-secret set to empty so the ONLY secret the
    # scrubber sees is the sentinel we control (the camera password arg).
    # conftest loads the operator .env into os.environ, which may hold live
    # credentials; isolating _known_secret_values keeps the assertion
    # deterministic and independent of the operator box.
    monkeypatch.setattr(cmc, "_known_secret_values", lambda: frozenset())

    stderr_line = f"error: auth failed, password {_SENTINEL} was rejected"
    cli = _write_fake_cli(tmp_path, stderr_line, rc=2)

    with caplog.at_level(logging.WARNING, logger="infra.camera_metrics_collector"):
        ok, data, _latency = cmc._call_cli(
            cli, _TEST_IP, "admin", _SENTINEL, "encode", "get"
        )

    # The call failed (rc=2) and produced no data.
    assert ok is False
    assert data is None

    joined = "\n".join(r.getMessage() for r in caplog.records)

    # rc=2 preserved for diagnosis.
    assert "rc=2" in joined
    # Sanitized subcommand preserved.
    assert "encode get" in joined
    # First stderr line present, with the sentinel replaced by [REDACTED]
    # (surrounding text preserved unmodified).
    assert "error: auth failed, password [REDACTED] was rejected" in joined
    # The raw sentinel must never reach the log.
    assert _SENTINEL not in joined


def test_stderr_logging_preserves_clean_diagnostic(tmp_path, monkeypatch, caplog):
    """AC3 (R-109): a clean stderr line (no secret) passes through unmodified --
    no false drop, no [REDACTED] insertion. The common gateway-down diagnostic
    must remain readable.
    """
    monkeypatch.setattr(cmc, "_known_secret_values", lambda: frozenset())

    stderr_line = "gateway connect failed: Connection refused (os error 61)"
    cli = _write_fake_cli(tmp_path, stderr_line, rc=2)

    with caplog.at_level(logging.WARNING, logger="infra.camera_metrics_collector"):
        ok, data, _latency = cmc._call_cli(
            cli, _TEST_IP, "admin", "some-pass", "encode", "get"
        )

    assert ok is False and data is None
    joined = "\n".join(r.getMessage() for r in caplog.records)
    # Clean diagnostic passes through verbatim; no redaction marker inserted.
    assert stderr_line in joined
    assert "[REDACTED]" not in joined
    # rc + subcommand still preserved for diagnosis.
    assert "rc=2" in joined
    assert "encode get" in joined
