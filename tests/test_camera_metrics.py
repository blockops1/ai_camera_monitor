"""Tests for infra/camera_metrics_collector (R-050a).

Failure modes covered: tests/test_camera_metrics.FAILURE_MODES.md.

The fake reolink-cli is a monkeypatched ``subprocess.run`` that routes
on the trailing CLI args and returns canned JSON payloads shaped like
the live gateway responses (verified against the real fleet
2026-11-02). Camera fixtures use a placeholder IP from an env var with
a generic default (AGENTS.md: never hardcode production cam IPs).
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

import pytest

import infra.camera_metrics_collector as cmc

# Placeholder test IP (env-overridable, 192.168.1.x = scanner-blind).
_TEST_IP = os.environ.get("FARM_TEST_FRONT_IP", "192.168.1.1")
_TEST_USER = "testuser"
_TEST_PASS = "testpass-not-a-real-credential"

FAKE_CAMS = {
    "front": {
        "name": "front",
        "prefix": "FRONT",
        "ip": _TEST_IP,
        "http_user": _TEST_USER,
        "http_pass": _TEST_PASS,
    },
    "ofs": {
        "name": "ofs",
        "prefix": "OUTSIDE_FRONT_SOLAR",
        "ip": os.environ.get("FARM_TEST_OFS_IP", "192.168.1.2"),
        "http_user": _TEST_USER,
        "http_pass": _TEST_PASS,
    },
}


class _FakeProc:
    def __init__(self, returncode: int, stdout: str = "", stderr: str = ""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class FakeReolinkCli:
    """Routes on the args after ``--output json``.

    ``responses`` maps an arg tuple to either a single payload (reused)
    or a list of payloads (consumed in order, last one repeats).
    ``fail`` holds arg tuples that return rc=1 (gateway-down shape).
    """

    def __init__(self, responses: dict | None = None, fail: set | None = None):
        self.responses = dict(responses or {})
        self.fail = set(fail or set())
        self.calls: list[tuple[list, dict]] = []

    def __call__(self, argv, **kwargs):
        self.calls.append((list(argv), kwargs))
        args = self._cmd(argv)
        if args in self.fail:
            return _FakeProc(1, stderr="gateway down")
        entry = self.responses.get(args)
        if entry is None:
            payload = {"ok": True, "data": {}}
        elif isinstance(entry, list):
            payload = entry.pop(0) if len(entry) > 1 else entry[0]
        else:
            payload = entry
        return _FakeProc(0, stdout=json.dumps(payload))

    @staticmethod
    def _cmd(argv: list) -> tuple:
        # args after the ``--output json`` flag+value pair
        return tuple(argv[argv.index("--output") + 2:])

    def calls_for(self, *args) -> list:
        return [c for c in self.calls if self._cmd(c[0]) == tuple(args)]


def _perf(cpu, mem=None):
    v = {"cpuUsedPercent": cpu}
    if mem is not None:
        v["memUsedPercent"] = mem
    return {"ok": True, "data": {"value": v}}


def _system_general(dt: datetime):
    return {"ok": True, "data": {"value": {
        "year": str(dt.year), "month": str(dt.month), "day": str(dt.day),
        "hour": f"{dt.hour:02d}", "minute": f"{dt.minute:02d}",
        "second": f"{dt.second:02d}",
    }}}


def _encode(width=2304, height=1296, fps=2, codec="h265"):
    return {"ok": True, "data": {
        "main": {"width": width, "height": height, "fps": fps, "codec": codec},
        "sub": {"width": 640, "height": 360, "fps": 2, "codec": codec},
    }}


def _info(fw="v3.2.0.5180", cfg="1.0.0"):
    return {"ok": True, "data": {"firmware": fw, "cfg_version": cfg}}


def _storage(items=None):
    return {"ok": True, "data": {"items": items if items is not None else []}}


def _ok_false(err=405):
    return {"ok": False, "error": {"code": err, "message": "not allowed"}}


@pytest.fixture
def fake_cli(monkeypatch):
    cli = FakeReolinkCli()
    monkeypatch.setattr("subprocess.run", cli)
    return cli


@pytest.fixture
def fake_env(monkeypatch):
    """Isolate the collector from the real .env / camera-creds.env."""
    monkeypatch.setattr(cmc, "_load_env", lambda: None)
    monkeypatch.setattr(cmc, "_camera_set", lambda: FAKE_CAMS)
    monkeypatch.setattr(cmc, "_find_reolink_cli", lambda: "/fake/reolink-cli")
    monkeypatch.delenv("METRICS_COLLECT_ENABLED", raising=False)
    monkeypatch.delenv("METRICS_RETENTION_DAYS", raising=False)


@pytest.fixture
def tmp_db(tmp_path, monkeypatch):
    db = tmp_path / "data" / "camera_metrics.db"
    monkeypatch.setattr(cmc, "DB_PATH", db)
    return db


def _rows(db: Path, metric: str | None = None, alias: str | None = None) -> list:
    conn = sqlite3.connect(str(db))
    try:
        q = "SELECT ts, alias, metric, value, extra, valid FROM metrics WHERE 1=1"
        args = []
        if metric:
            q += " AND metric = ?"
            args.append(metric)
        if alias:
            q += " AND alias = ?"
            args.append(alias)
        return conn.execute(q, args).fetchall()
    finally:
        conn.close()


def _row(db: Path, metric: str, alias: str = "FRONT"):
    rows = _rows(db, metric=metric, alias=alias)
    assert len(rows) == 1, f"expected 1 {metric} row, got {len(rows)}"
    return rows[0]


NOW = datetime(2026, 11, 3, 12, 0, 0)  # noqa: DTZ001 - fixed test fixture timestamp


# ---------------------------------------------------------------- main()


def test_kill_switch_off_exits_zero_no_rows(fake_cli, fake_env, tmp_db, monkeypatch):
    monkeypatch.setenv("METRICS_COLLECT_ENABLED", "0")
    assert cmc.main() == 0
    assert not tmp_db.exists()
    assert fake_cli.calls == []


def test_kill_switch_unset_treated_as_off(fake_cli, fake_env, tmp_db, monkeypatch):
    assert cmc.main() == 0
    assert not tmp_db.exists()
    assert fake_cli.calls == []


def test_kill_switch_on_collects(fake_cli, fake_env, tmp_db, monkeypatch):
    monkeypatch.setenv("METRICS_COLLECT_ENABLED", "1")
    fake_cli.responses = {
        ("config", "get", "performance"): _perf(42, mem=31),
        ("config", "get", "system-general"): _system_general(NOW),
        ("encode", "get"): _encode(),
        ("info",): _info(),
        ("storage", "status"): _storage(),
        ("log", "list", "--year", "2026", "--month", "11",
         "--start-day", "1", "--end-day", "3"): _ok_false(),
    }
    assert cmc.main() == 0
    metrics = {r[2] for r in _rows(tmp_db, alias="FRONT")}
    assert {"cpu", "mem", "clock_drift", "res", "fps", "codec",
            "latency_performance", "latency_system_general",
            "latency_encode"} <= metrics
    # both cameras in the env-gated set were sampled
    assert {r[1] for r in _rows(tmp_db, metric="cpu")} == {"FRONT", "OUTSIDE_FRONT_SOLAR"}


def test_missing_cli_exits_1(fake_env, tmp_db, monkeypatch):
    monkeypatch.setenv("METRICS_COLLECT_ENABLED", "1")
    monkeypatch.setattr(cmc, "_find_reolink_cli", lambda: None)
    assert cmc.main() == 1
    assert not tmp_db.exists()


def test_load_env_precedence(tmp_path, monkeypatch):
    """creds file first (setdefault), then .env, then ~/.env; existing
    os.environ keys always win."""
    (tmp_path / "camera-creds.env").write_text("REOLINK_PASSWORD=creds-pass\n")
    (tmp_path / ".env").write_text("METRICS_COLLECT_ENABLED=1\nREOLINK_PASSWORD=env-pass\n")
    home = tmp_path / "home"
    home.mkdir()
    (home / ".env").write_text("METRICS_COLLECT_ENABLED=2\nHOME_ONLY=1\n")
    monkeypatch.setattr(cmc, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.delenv("REOLINK_PASSWORD", raising=False)
    monkeypatch.delenv("METRICS_COLLECT_ENABLED", raising=False)
    monkeypatch.delenv("HOME_ONLY", raising=False)
    cmc._load_env()
    assert os.environ["REOLINK_PASSWORD"] == "creds-pass"  # creds file wins (setdefault)
    assert os.environ["METRICS_COLLECT_ENABLED"] == "1"   # .env wins over ~/.env
    assert os.environ["HOME_ONLY"] == "1"


# ------------------------------------------------------- 5-min samples


def _collect(db: Path, fake_cli, now=NOW, alias="FRONT"):
    cam = FAKE_CAMS[alias if alias in FAKE_CAMS else "front"]
    conn = cmc._connect(db)
    try:
        cmc._collect_camera(
            conn, cam["prefix"], cam["ip"], cam["http_user"], cam["http_pass"],
            now, "/fake/reolink-cli",
        )
        conn.commit()
    finally:
        conn.close()


def test_cpu_zero_retry_69(tmp_db, fake_cli):
    fake_cli.responses = {
        ("config", "get", "performance"): [_perf(0), _perf(0), _perf(69)],
        ("config", "get", "system-general"): _ok_false(),
        ("encode", "get"): _ok_false(),
    }
    _collect(tmp_db, fake_cli)
    _ts, _alias, metric, value, _extra, valid = _row(tmp_db, "cpu")
    assert (metric, value, valid) == ("cpu", 69.0, 1)
    assert len(fake_cli.calls_for("config", "get", "performance")) == 3


def test_cpu_zero_persistent_stores_valid_0(tmp_db, fake_cli):
    fake_cli.responses = {
        ("config", "get", "performance"): [_perf(0), _perf(0), _perf(0), _perf(0)],
        ("config", "get", "system-general"): _ok_false(),
        ("encode", "get"): _ok_false(),
    }
    _collect(tmp_db, fake_cli)
    _ts, _alias, metric, value, _extra, valid = _row(tmp_db, "cpu")
    assert (metric, value, valid) == ("cpu", 0.0, 0)
    assert len(fake_cli.calls_for("config", "get", "performance")) == 4


def test_cpu_nonzero_single_call(tmp_db, fake_cli):
    fake_cli.responses = {
        ("config", "get", "performance"): _perf(42),
        ("config", "get", "system-general"): _ok_false(),
        ("encode", "get"): _ok_false(),
    }
    _collect(tmp_db, fake_cli)
    _ts, _alias, _metric, value, _extra, valid = _row(tmp_db, "cpu")
    assert (value, valid) == (42.0, 1)
    assert len(fake_cli.calls_for("config", "get", "performance")) == 1


def test_cpu_key_missing_no_row_single_call(tmp_db, fake_cli):
    """A missing cpu key is an API shape change, not the firmware quirk:
    no retry (shape is static per firmware) and no fabricated row."""
    fake_cli.responses = {
        ("config", "get", "performance"):
            {"ok": True, "data": {"value": {}}},
    }
    _collect(tmp_db, fake_cli)
    assert _rows(tmp_db, metric="cpu") == []
    assert len(fake_cli.calls_for("config", "get", "performance")) == 1


def test_mem_missing_no_row(tmp_db, fake_cli):
    fake_cli.responses = {("config", "get", "performance"): _perf(10)}
    _collect(tmp_db, fake_cli)
    assert _rows(tmp_db, metric="mem") == []


def test_clock_drift_from_split_fields(tmp_db, fake_cli):
    cam_clock = NOW.replace(hour=12, minute=0, second=5)  # +5 s ahead
    fake_cli.responses = {
        ("config", "get", "performance"): _perf(10),
        ("config", "get", "system-general"): _system_general(cam_clock),
    }
    _collect(tmp_db, fake_cli)
    _ts, _alias, _metric, value, _extra, _valid = _row(tmp_db, "clock_drift")
    assert abs(value - 5.0) < 1.0


def test_clock_fields_bad_no_row(tmp_db, fake_cli):
    fake_cli.responses = {
        ("config", "get", "performance"): _perf(10),
        ("config", "get", "system-general"):
            {"ok": True, "data": {"value": {"year": "abc"}}},
    }
    _collect(tmp_db, fake_cli)
    assert _rows(tmp_db, metric="clock_drift") == []


def test_encode_get_rows(tmp_db, fake_cli):
    fake_cli.responses = {
        ("config", "get", "performance"): _perf(10),
        ("encode", "get"): _encode(width=2304, height=1296, fps=2, codec="h265"),
    }
    _collect(tmp_db, fake_cli)
    assert _row(tmp_db, "res")[4] == "2304x1296"
    assert _row(tmp_db, "fps")[3] == 2.0
    assert _row(tmp_db, "codec")[4] == "h265"


def test_latency_rows_recorded(tmp_db, fake_cli):
    fake_cli.responses = {
        ("config", "get", "performance"): _perf(10),
        ("config", "get", "system-general"): _system_general(NOW),
        ("encode", "get"): _encode(),
    }
    _collect(tmp_db, fake_cli)
    for m in ("latency_performance", "latency_system_general", "latency_encode"):
        _ts, _alias, _metric, value, _extra, _valid = _row(tmp_db, m)
        assert value >= 0.0


def test_host_format_bare_ip_plus_9000(tmp_db, fake_cli):
    fake_cli.responses = {("config", "get", "performance"): _perf(10)}
    _collect(tmp_db, fake_cli)
    argv, _kwargs = fake_cli.calls[0]
    host = argv[argv.index("--host") + 1]
    assert host == f"{_TEST_IP}:9000"
    assert not any(":554" in str(a) for a in argv)


def test_password_env_only_not_on_argv(tmp_db, fake_cli, monkeypatch):
    fake_cli.responses = {("config", "get", "performance"): _perf(10)}
    _collect(tmp_db, fake_cli)
    for argv, kwargs in fake_cli.calls:
        assert _TEST_PASS not in [str(a) for a in argv]
        assert kwargs["env"]["REOLINK_PASSWORD"] == _TEST_PASS


def test_failed_call_stops_retry_no_rows(tmp_db, fake_cli):
    """A failed performance call (gateway down) is not retried and
    stores no cpu row; the other calls still produce rows."""
    fake_cli.fail = {("config", "get", "performance")}
    fake_cli.responses = {
        ("config", "get", "system-general"): _system_general(NOW),
        ("encode", "get"): _encode(),
    }
    _collect(tmp_db, fake_cli)
    assert _rows(tmp_db, metric="cpu") == []
    assert _rows(tmp_db, metric="fps") != []
    assert len(fake_cli.calls_for("config", "get", "performance")) == 1


# ------------------------------------------------------------- sqlite


def test_upsert_idempotent(tmp_db, fake_cli):
    fake_cli.responses = {("config", "get", "performance"): _perf(10)}
    _collect(tmp_db, fake_cli, now=NOW)
    _collect(tmp_db, fake_cli, now=NOW)  # same ts
    assert len(_rows(tmp_db, metric="cpu")) == 1


def test_prune_retention(tmp_db, fake_cli):
    fake_cli.responses = {("config", "get", "performance"): _perf(10)}
    _collect(tmp_db, fake_cli, now=NOW)
    old = (NOW - timedelta(days=20)).isoformat()
    conn = cmc._connect(tmp_db)
    conn.execute(
        "INSERT INTO metrics (ts, alias, metric, value) VALUES (?, 'FRONT', 'cpu', 1.0)",
        (old,),
    )
    conn.commit()
    cmc._prune(conn, NOW, 14)
    conn.commit()
    conn.close()
    assert len(_rows(tmp_db, metric="cpu")) == 1  # only the fresh row survived


# ------------------------------------------------------- hourly / daily


def _hourly(db: Path, fake_cli, now=NOW):
    conn = cmc._connect(db)
    try:
        cmc._hourly_pass(conn, FAKE_CAMS, now, "/fake/reolink-cli")
        conn.commit()
    finally:
        conn.close()


def test_hourly_firmware_and_storage(tmp_db, fake_cli):
    fake_cli.responses = {
        ("info",): _info(fw="v3.2.0.5180", cfg="2.1.0"),
        ("storage", "status"): _storage([
            {"slot": 0, "state": "ready", "capacity": "32GB"},
        ]),
    }
    _hourly(tmp_db, fake_cli)
    assert _row(tmp_db, "firmware")[4] == "v3.2.0.5180"
    assert _row(tmp_db, "fw_cfg")[4] == "2.1.0"
    extra = json.loads(_row(tmp_db, "storage_0")[4])
    assert extra == {"state": "ready", "capacity": "32GB"}


def test_hourly_storage_unknown_shape_degrades(tmp_db, fake_cli):
    fake_cli.responses = {
        ("info",): _ok_false(),
        ("storage", "status"): _storage([{"weird": "shape"}]),
    }
    _hourly(tmp_db, fake_cli)
    extra = json.loads(_row(tmp_db, "storage_0")[4])
    assert extra == {"state": None, "capacity": '{"weird": "shape"}'}


def _daily(db: Path, fake_cli, now=NOW, retention=14):
    conn = cmc._connect(db)
    try:
        cmc._daily_pass(conn, FAKE_CAMS, now, "/fake/reolink-cli", retention)
        conn.commit()
    finally:
        conn.close()


def test_daily_alarm_count_from_list(tmp_db, fake_cli):
    fake_cli.responses = {
        ("log", "list", "--year", "2026", "--month", "11",
         "--start-day", "1", "--end-day", "3"):
            {"ok": True, "data": [1, 2, 3, 4, 5]},
    }
    _daily(tmp_db, fake_cli)
    assert _row(tmp_db, "alarms_24h")[3] == 5.0


def test_daily_alarm_count_405_no_row(tmp_db, fake_cli):
    fake_cli.responses = {
        ("log", "list", "--year", "2026", "--month", "11",
         "--start-day", "1", "--end-day", "3"): _ok_false(405),
    }
    _daily(tmp_db, fake_cli)
    assert _rows(tmp_db, metric="alarms_24h") == []
    assert _rows(tmp_db, metric="latency_log") != []


def test_daily_prunes_old_rows(tmp_db, fake_cli):
    fake_cli.responses = {
        ("log", "list", "--year", "2026", "--month", "11",
         "--start-day", "1", "--end-day", "3"): _ok_false(405),
    }
    old = (NOW - timedelta(days=30)).isoformat()
    conn = cmc._connect(tmp_db)
    conn.execute(
        "INSERT INTO metrics (ts, alias, metric, value) VALUES (?, 'FRONT', 'cpu', 1.0)",
        (old,),
    )
    conn.commit()
    conn.close()
    _daily(tmp_db, fake_cli)
    assert _rows(tmp_db, metric="cpu") == []


def test_log_list_args_are_calendar_bounds(tmp_db, fake_cli):
    fake_cli.responses = {
        ("log", "list", "--year", "2026", "--month", "11",
         "--start-day", "1", "--end-day", "3"): _ok_false(405),
    }
    _daily(tmp_db, fake_cli)
    argv, _ = fake_cli.calls[0]
    assert argv[argv.index("--start-day") + 1] == "1"
    assert argv[argv.index("--end-day") + 1] == "3"


def test_call_cli_nonzero_rc_scrubs_password_from_stderr(monkeypatch, caplog):
    """AC3 (R-109): on a nonzero rc the collector logs the first CLI stderr
    line with the camera password scrubbed. The raw secret must never reach
    the log; the subcommand (rc + command) is preserved for diagnosis.
    """
    password = "super-secret-cam-pass"
    leaky = f"error: auth failed for admin password {password}"
    monkeypatch.setattr(
        "subprocess.run",
        lambda argv, **kw: _FakeProc(2, stdout="", stderr=leaky),
    )
    with caplog.at_level(logging.WARNING, logger="infra.camera_metrics_collector"):
        ok, data, _ = cmc._call_cli(
            "/fake/reolink-cli", "192.168.1.1", "admin", password, "encode", "get"
        )
    assert ok is False and data is None
    msgs = [r.getMessage() for r in caplog.records]
    assert any("[REDACTED]" in m for m in msgs)   # scrubbed marker present
    assert all(password not in m for m in msgs)   # raw secret absent
    assert any("encode get" in m for m in msgs)   # subcommand preserved


def test_first_stderr_line_scrubs_env_cred_values(monkeypatch):
    """R-109 (AC3): known credential values from the env -- other cameras'
    passwords, REOLINK_PASSWORD -- are redacted, not just the current
    camera's password.
    """
    monkeypatch.setattr(
        cmc, "_known_secret_values",
        lambda: frozenset({"other-cam-pass", "reolink-gw-pass"}),
    )
    line = ("error: gateway saw token other-cam-pass "
            "and REOLINK_PASSWORD reolink-gw-pass")
    out = cmc._first_stderr_line(line, "current-cam-pass")
    assert "other-cam-pass" not in out
    assert "reolink-gw-pass" not in out
    assert "current-cam-pass" not in out
    assert "[REDACTED]" in out


def test_first_stderr_line_scrubs_key_value_patterns(monkeypatch):
    """R-109 (AC3): generic key=value secret patterns are redacted even when
    the value is not a known env value.
    """
    monkeypatch.setattr(cmc, "_known_secret_values", lambda: frozenset())
    out = cmc._first_stderr_line(
        "error: password=hunter2xyz token=abc123token", "")
    assert "hunter2xyz" not in out
    assert "abc123token" not in out
    assert "[REDACTED]" in out


def test_first_stderr_line_scrubs_bearer_and_auth(monkeypatch):
    """R-109 (AC3): Bearer tokens and Authorization headers are redacted
    (the token, not just the scheme word).
    """
    monkeypatch.setattr(cmc, "_known_secret_values", lambda: frozenset())
    out = cmc._first_stderr_line(
        "error: Authorization: Bearer eyJabc.def123.ghi456", "")
    assert "eyJabc.def123.ghi456" not in out
    assert "[REDACTED]" in out


def test_first_stderr_line_passthrough_clean_gateway_down(monkeypatch):
    """The common gateway-down diagnostic contains no secret; it must pass
    through unmodified (no false drop, no mangling).
    """
    monkeypatch.setattr(cmc, "_known_secret_values", lambda: frozenset())
    line = "gateway connect failed: Connection refused (os error 61)"
    assert cmc._first_stderr_line(line, "") == line


def test_first_stderr_line_drops_unscrubbable_secret(monkeypatch):
    """R-109 (AC3): if the survivor gate fires (a secret still looks live
    after scrubbing), the line is replaced by a placeholder, never logged
    raw.
    """
    monkeypatch.setattr(cmc, "_known_secret_values", lambda: frozenset())
    monkeypatch.setattr(
        cmc, "_live_secret_survives", lambda text, secrets: True)
    out = cmc._first_stderr_line("error: some unknown secret shape", "")
    assert out == "[stderr omitted: possible credentials]"


def test_first_stderr_line_empty_and_none(monkeypatch):
    """Empty / None / whitespace-only stderr yields an empty string (no
    crash, no log).
    """
    monkeypatch.setattr(cmc, "_known_secret_values", lambda: frozenset())
    assert cmc._first_stderr_line("", "pw") == ""
    assert cmc._first_stderr_line(None, "pw") == ""
    assert cmc._first_stderr_line("   \n  \n", "pw") == ""
