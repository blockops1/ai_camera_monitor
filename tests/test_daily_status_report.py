"""test_daily_status_report — E2E-style tests for infra.daily_status_report.

Tests the three fixed code paths:
  1. get_listener_status() port check uses listener PID (not plist label).
  2. get_per_cam_status() uses REOLINK_CLI absolute path.
  3. render_html() cam table rows get correct CSS classes.

All tests mock _run / subprocess at the boundary — no real network calls.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import sqlite3
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

# infra/__init__ import fix lives in conftest.py (runs before test collection).

# Test fixture IP for FRONT cam mocks. Override with FARM_TEST_FRONT_IP env var.
# Default is RFC 5737 reserved range -- safe for any network.
_TEST_FRONT_IP = os.environ.get("FARM_TEST_FRONT_IP", "10.0.0.21")


@pytest.fixture()
def mock_run():
    """Return a _run mock factory: caller sets return_value or side_effect.

    NOTE: get_per_cam_status uses _run() for lsof calls AND subprocess.run
    directly for reolink-cli calls. Tests that need the reolink path working
    must also patch subprocess.run at infra.daily_status_report.
    """
    mock = MagicMock()
    with patch("infra.daily_status_report._run", mock) as m:
        yield m


# -----------------------------------------------------------------------
# AC1: port check uses listener PID
# -----------------------------------------------------------------------
class TestPortCheckPid:
    def test_port_ok_when_pid_in_lsof_output(self, mock_run):
        """Listener PID is found in lsof output -> port marked up."""
        from infra.daily_status_report import get_listener_status

        pid = 75924
        lsof_out = f"COMMAND  PID USER   FD   TYPE DEVICE SIZE/OFF NODE NAME\npython3.11  {pid} farmops   10u  IPv4 0x1234      0t0 TCP *:8090 (LISTEN)\n"

        def fake_run(cmd, **kw):
            cmd_str = " ".join(cmd)
            if cmd[0] == "launchctl" and cmd[1] == "list":
                return 0, "75924 0 com.farm.surveillance.v2\n", ""
            if cmd[0] == "ps":
                return 0, "01:23:45\n", ""
            if cmd[0] == "lsof":
                # port 8090 -> PID found, port 8091 -> PID found, 8092 -> not found
                if ":8090" in cmd_str or ":8091" in cmd_str:
                    return 0, lsof_out, ""
                return 0, "COMMAND  PID USER   FD   TYPE DEVICE SIZE/OFF NODE NAME\n", ""
            return 1, "", ""

        mock_run.side_effect = fake_run
        result = get_listener_status()

        assert result["pid"] == 75924
        assert result["ports"][8090] is True
        assert result["ports"][8091] is True
        assert result["ports"][8092] is False
        assert result["all_ports_up"] is False

    def test_port_all_down_when_pid_none(self, mock_run):
        """Listener not found (pid=None) -> all ports down."""
        from infra.daily_status_report import get_listener_status

        def fake_run(cmd, **kw):
            return 1, "", ""

        mock_run.side_effect = fake_run
        result = get_listener_status()

        assert result["pid"] is None
        assert result["uptime_s"] is None
        assert result["all_ports_up"] is False


# -----------------------------------------------------------------------
# AC2: reolink-cli uses absolute path
# -----------------------------------------------------------------------
class TestReolinkCliPath:
    def test_cpu_and_encode_populated_when_cli_exists(self, mock_run, tmp_path):
        """reolink-cli call succeeds -> cpu_pct and encode_main populated."""
        from infra.daily_status_report import get_per_cam_status

        cli_path = tmp_path / ".local" / "bin" / "reolink-cli"
        cli_path.parent.mkdir(parents=True, exist_ok=True)
        cli_path.touch()

        def fake_run(cmd, **kw):
            if cmd[0] == "launchctl" and cmd[1] == "list":
                return 0, "75924 0 com.farm.surveillance.v2\n", ""
            if cmd[0] == "lsof" and "-sTCP:ESTABLISHED" in " ".join(cmd):
                return 0, f"python3.11  75924 farmops   10u  IPv6 0x1234      0t0 TCP 10.0.0.1:54321->{_TEST_FRONT_IP}:554 (ESTABLISHED)\n", ""
            return 1, "", ""

        mock_run.side_effect = fake_run

        # Build a mock subprocess.run result
        def fake_subprocess_run(cmd, **kw):
            r = MagicMock()
            r.returncode = 0
            if "performance" in " ".join(cmd):
                r.stdout = json.dumps({"data": {"value": {"cpuUsedPercent": 32}}})
            elif "encode" in " ".join(cmd):
                r.stdout = json.dumps({"data": {"main": {"width": 3840, "height": 2160, "fps": "2", "codec": "H.265"}}})
            else:
                r.stdout = ""
            return r

        with (
            patch("infra.daily_status_report.REOLINK_CLI", cli_path),
            patch("infra.daily_status_report._get_shared_cam_password", return_value="testpass"),
            patch("infra.daily_status_report.CAMS", return_value=[
                {"alias": "FRONT", "ip": _TEST_FRONT_IP, "label": "Front Door Outside", "model": "RLC-833A"},
            ]),
            patch("infra.daily_status_report._cam_connections_from_heartbeat", return_value={"FRONT": 1}),
            patch("infra.daily_status_report.subprocess.run", side_effect=fake_subprocess_run),
        ):
            results = get_per_cam_status()

        assert len(results) == 1
        assert results[0]["rtsp_conns"] == 1
        assert results[0]["cpu_pct"] == 32
        assert results[0]["encode_main"] == "3840x2160@2fps H.265"
        assert results[0]["reachable"] is True

    def test_skip_when_reolink_cli_missing(self, mock_run, tmp_path):
        """reolink-cli doesn't exist -> skip CPU/encode calls, info has nulls."""
        from infra.daily_status_report import get_per_cam_status

        missing_cli = tmp_path / ".local" / "bin" / "reolink-cli-missing"

        mock_run.side_effect = lambda cmd, **kw: (0, "", "")

        with (
            patch("infra.daily_status_report.REOLINK_CLI", missing_cli),
            patch("infra.daily_status_report._get_shared_cam_password", return_value="testpass"),
            patch("infra.daily_status_report.CAMS", return_value=[
                {"alias": "FRONT", "ip": _TEST_FRONT_IP, "label": "Front Door Outside", "model": "RLC-833A"},
            ]),
            patch("infra.daily_status_report._cam_connections_from_heartbeat", return_value={"FRONT": 1}),
        ):
            results = get_per_cam_status()

        assert len(results) == 1
        assert results[0]["cpu_pct"] is None
        assert results[0]["encode_main"] is None
        # _cam_connections_from_heartbeat is patched so _run is never called
        # (the heartbeat path bypasses lsof entirely); reolink-cli missing means
        # CPU/encode calls are skipped too.
        assert mock_run.call_count == 0


# -----------------------------------------------------------------------
# AC3: cam row CSS classes correct when data is valid
# -----------------------------------------------------------------------
class TestCamCssClass:
    def test_cam_ok_when_conns_and_cpu_valid(self):
        """Reachable cam with conns>=1, cpu<70 -> cam-ok class."""
        from infra.daily_status_report import render_html

        report = {
            "generated_at": "2026-10-12T08:00:00",
            "listener": {"pid": 75924, "uptime_s": 46800, "ports": {8090: True, 8091: True, 8092: True}, "all_ports_up": True},
            "cams": [
                {"alias": "FRONT", "ip": _TEST_FRONT_IP, "label": "Front Door Outside", "model": "RLC-833A",
                 "rtsp_conns": 1, "cpu_pct": 32, "encode_main": "3840x2160@2fps H.265", "reachable": True},
            ],
            "webhooks_24h": {"FRONT": 5, "BACK": 2, "OFG": 1, "OFP": 0, "OFS": 0, "OBS": 0, "other": 1},
            "errors_24h": 3,
            "disk": {"free_gb": 200.5, "daemon_log_mb": 45.2},
        }

        html = render_html(report)

        # The <tr> row should have cam-ok + cam-ok classes (light-green)
        assert '<tr class="cam-ok cam-ok">' in html

    def test_cam_crit_when_rtsp_zero(self):
        """RTSP conns=0 -> cam-crit class."""
        from infra.daily_status_report import render_html

        report = {
            "generated_at": "2026-10-12T08:00:00",
            "listener": {"pid": 75924, "uptime_s": 46800, "ports": {8090: True, 8091: True, 8092: True}, "all_ports_up": True},
            "cams": [
                {"alias": "FRONT", "ip": _TEST_FRONT_IP, "label": "Front Door Inside", "model": "RLC-833A",
                 "rtsp_conns": 0, "cpu_pct": 32, "encode_main": "3840x2160@2fps H.265", "reachable": True},
            ],
            "webhooks_24h": {"FRONT": 5, "BACK": 2, "OFG": 1, "OFP": 0, "OFS": 0, "OBS": 0, "other": 1},
            "errors_24h": 3,
            "disk": {"free_gb": 200.5, "daemon_log_mb": 45.2},
        }

        html = render_html(report)
        assert 'class="cam-crit cam-ok"' in html

    def test_cam_unknown_when_cpu_null(self):
        """cpu_pct=None -> cam-unknown class for CPU column."""
        from infra.daily_status_report import render_html

        report = {
            "generated_at": "2026-10-12T08:00:00",
            "listener": {"pid": 75924, "uptime_s": 46800, "ports": {8090: True, 8091: True, 8092: True}, "all_ports_up": True},
            "cams": [
                {"alias": "FRONT", "ip": _TEST_FRONT_IP, "label": "Front Door Outside", "model": "RLC-833A",
                 "rtsp_conns": 1, "cpu_pct": None, "encode_main": None, "reachable": False},
            ],
            "webhooks_24h": {"FRONT": 5, "BACK": 2, "OFG": 1, "OFP": 0, "OFS": 0, "OBS": 0, "other": 1},
            "errors_24h": 3,
            "disk": {"free_gb": 200.5, "daemon_log_mb": 45.2},
        }

        html = render_html(report)
        assert "cam-unknown" in html


# -----------------------------------------------------------------------
# Fixture log path for 24h parsing tests.
# -----------------------------------------------------------------------
_FIXTURE_LOG = os.path.join(
    os.path.dirname(__file__), "fixtures", "daily_status_report.log"
)


# -----------------------------------------------------------------------
# 24h history parsing tests.
# -----------------------------------------------------------------------
# Shared time anchor for 24h parsing tests — fixture data spans 2026-10-17 22:12
# to 2026-10-18 20:12, so a 24h window anchored here captures everything.
_TEST_NOW = dt.datetime(2026, 10, 18, 21, 0, 0)


class TestPerCam24h:
    def test_per_cam_24h_returns_six_cams(self):
        """Fixture log produces data for all 6 aliases."""
        from infra.daily_status_report import get_per_cam_24h

        result = get_per_cam_24h(path=Path(_FIXTURE_LOG), now=_TEST_NOW)

        assert len(result) == 6
        for alias in ["FRONT", "BACK", "OFG", "OFP", "OFS", "OBS"]:
            assert alias in result

    def test_per_cam_24h_uptime_calculation(self):
        """FRONT has 24 healthy=True out of 24 -> 100%. OFP has 4/5 -> 80%."""
        from infra.daily_status_report import get_per_cam_24h

        result = get_per_cam_24h(path=Path(_FIXTURE_LOG), now=_TEST_NOW)

        assert result["FRONT"]["uptime_pct"] == 100.0
        assert result["OFP"]["uptime_pct"] == 80.0

    def test_per_cam_24h_reconnects_count(self):
        """OFP has >= 1 reconnect (cumulative delta)."""
        from infra.daily_status_report import get_per_cam_24h

        result = get_per_cam_24h(path=Path(_FIXTURE_LOG), now=_TEST_NOW)

        assert result["OFP"]["reconnects"] >= 1
        # Other cams have 0 reconnects
        for alias in ["FRONT", "BACK", "OFG", "OFS", "OBS"]:
            assert result[alias]["reconnects"] == 0


class TestVision24h:
    def test_vision_24h_counts(self):
        """Fixture log has 0 vision_analyzer 200 OK + 0 timeouts."""
        from infra.daily_status_report import get_vision_24h

        result = get_vision_24h(path=Path(_FIXTURE_LOG), now=_TEST_NOW)

        assert isinstance(result, dict)
        assert "ok" in result
        assert "timeout" in result


class TestTelegram24h:
    def test_telegram_24h_counts(self):
        """Fixture log has 2 telegram 200 OK + 2 telegram ERROR lines."""
        from infra.daily_status_report import get_telegram_24h

        result = get_telegram_24h(path=Path(_FIXTURE_LOG), now=_TEST_NOW)

        assert result["success"] == 2
        assert result["error"] == 2


class TestErrorBreakdown24h:
    def test_error_breakdown_categorizes(self):
        """Fixture log has TimeoutError, VisionAnalyzerError, KeyError."""
        from infra.daily_status_report import get_error_breakdown_24h

        result = get_error_breakdown_24h(path=Path(_FIXTURE_LOG), now=_TEST_NOW)

        assert "TimeoutError" in result
        assert result["TimeoutError"] >= 2
        # VisionAnalyzerError should be captured
        assert "VisionAnalyzerError" in result
        assert "KeyError" in result


class TestListenerRestartCount24h:
    def test_listener_restart_count(self):
        """Fixture log has 4 lines containing 'bootstrap' (2 restarts x 2 lines each)."""
        from infra.daily_status_report import get_listener_restart_count_24h

        count = get_listener_restart_count_24h(path=Path(_FIXTURE_LOG), now=_TEST_NOW)

        assert count == 4


# -----------------------------------------------------------------------
# AC5: "Last 24 hours" section appears before current-state section.
# -----------------------------------------------------------------------
class TestHtmlSectionOrder:
    def test_last_24h_before_current_state(self):
        """'Last 24 hours' header appears before 'Current state' in HTML."""
        from infra.daily_status_report import render_html

        report = {
            "generated_at": "2026-10-16T03:00:00",
            "listener": {"pid": 12345, "uptime_s": 10800, "ports": {8090: True, 8091: True, 8092: True}, "all_ports_up": True},
            "cams": [{"alias": "FRONT", "ip": "10.0.0.21", "label": "Front Door Outside", "model": "RLC-833A", "rtsp_conns": 1, "cpu_pct": 32, "encode_main": "3840x2160@2fps H.265", "reachable": True}],
            "webhooks_24h": {"FRONT": 5, "BACK": 2, "OFG": 1, "OFP": 0, "OFS": 0, "OBS": 0, "other": 0},
            "errors_24h": 3,
            "disk": {"free_gb": 200.5, "daemon_log_mb": 45.2},
            "history_24h": {
                "per_cam": {a: {"uptime_pct": 100.0, "reconnects": 0, "frames_processed": 100000} for a in ["FRONT", "BACK", "OFG", "OFP", "OFS", "OBS"]},
                "vision": {"ok": 10, "timeout": 2},
                "telegram": {"success": 5, "error": 0},
                "errors": {},
                "restarts": 1,
            },
        }

        html = render_html(report)

        h24_pos = html.find("Last 24 hours")
        cs_pos = html.find("Current state")
        assert h24_pos != -1, "Last 24 hours section missing"
        assert cs_pos != -1, "Current state section missing"
        assert h24_pos < cs_pos, "Last 24 hours section must appear BEFORE current state"

    def test_html_contains_per_cam_table_in_24h(self):
        """Per-cam table in 24h section has 6 rows."""
        from infra.daily_status_report import render_html

        report = {
            "generated_at": "2026-10-16T03:00:00",
            "listener": {"pid": 12345, "uptime_s": 10800, "ports": {8090: True, 8091: True, 8092: True}, "all_ports_up": True},
            "cams": [{"alias": "FRONT", "ip": "10.0.0.21", "label": "Front Door Outside", "model": "RLC-833A", "rtsp_conns": 1, "cpu_pct": 32, "encode_main": "3840x2160@2fps H.265", "reachable": True}],
            "webhooks_24h": {"FRONT": 5, "BACK": 2, "OFG": 1, "OFP": 0, "OFS": 0, "OBS": 0, "other": 0},
            "errors_24h": 3,
            "disk": {"free_gb": 200.5, "daemon_log_mb": 45.2},
            "history_24h": {
                "per_cam": {a: {"uptime_pct": 99.0, "reconnects": 3, "frames_processed": 150000} for a in ["FRONT", "BACK", "OFG", "OFP", "OFS", "OBS"]},
                "vision": {"ok": 10, "timeout": 2},
                "telegram": {"success": 5, "error": 0},
                "errors": {},
                "restarts": 0,
            },
        }

        html = render_html(report)

        # Each alias should appear in a table row in the 24h section
        for alias in ["FRONT", "BACK", "OFG", "OFP", "OFS", "OBS"]:
            assert f"<td>{alias}</td>" in html

    def test_no_lsof_in_cam_connection_path(self):
        """lsof does not appear as a command in _cam_connections_from_heartbeat."""
        import inspect

        from infra.daily_status_report import _cam_connections_from_heartbeat

        src = inspect.getsource(_cam_connections_from_heartbeat)
        # The docstring may mention lsof in prose; only the code path matters.
        # Check that no subprocess call with 'lsof' exists.
        assert 'lsof"' not in src and "'lsof'" not in src, "_cam_connections_from_heartbeat must not call lsof"

    def test_port_css_uses_ok_bad_based_on_bound_state(self):
        """Port CSS class depends on bound state, not hardcoded to bad."""
        from infra.daily_status_report import render_html

        report = {
            "generated_at": "2026-10-16T03:00:00",
            "listener": {"pid": 12345, "uptime_s": 10800, "ports": {8090: True, 8091: True, 8092: False}, "all_ports_up": False},
            "cams": [],
            "webhooks_24h": {},
            "errors_24h": 0,
            "disk": {"free_gb": 200.5, "daemon_log_mb": 45.2},
            "history_24h": {
                "per_cam": {a: {"uptime_pct": 100.0, "reconnects": 0, "frames_processed": 0} for a in ["FRONT", "BACK", "OFG", "OFP", "OFS", "OBS"]},
                "vision": {"ok": 0, "timeout": 0},
                "telegram": {"success": 0, "error": 0},
                "errors": {},
                "restarts": 0,
            },
        }

        html = render_html(report)

        # Port 8090 is up -> should have port-ok
        assert 'port-ok">:8090' in html
        # Port 8092 is down -> should have port-bad
        assert 'port-bad">:8092' in html


# -----------------------------------------------------------------------
# Untimestamped heartbeat markers (US-115b fix).
# -----------------------------------------------------------------------
class TestUntimestampedHeartbeatMarkers:
    def test_cut_lines_keeps_untimestamped_marker_lines(self):
        """_cut_lines retains untimestamped lines matching heartbeat markers."""
        from infra.daily_status_report import _cut_lines, _HEARTBEAT_MARKERS

        lines = [
            "2026-10-18 20:12:26 INFO some regular line",
            "camera_health: id=FRONT healthy=True secs_since_last_frame=0.3 frames=112000 reconnects=0",
            "listener_health: uptime=24h+5m pid=7669 port=8090",
            "telegram_health: configured=True bot_username=@farmwatch_bot",
            "vision_health: up=True model=qwen3-vl-8b",
            "api_health: port=8092 bound=True",
            "mcp_health: port=8091 bound=True",
            "cleanup_health: alive=True",
            "alerts_last_10m: count=43",
            "TRACE traceback continuation: should be DROPPED",
            "  File '/path/to/module.py', line 42: indented continuation",
        ]

        result = _cut_lines(lines, now=_TEST_NOW)

        # All heartbeat markers kept
        assert any("camera_health:" in l for l in result)
        assert any("listener_health:" in l for l in result)
        assert any("telegram_health:" in l for l in result)
        assert any("vision_health:" in l for l in result)
        assert any("api_health:" in l for l in result)
        assert any("mcp_health:" in l for l in result)
        assert any("cleanup_health:" in l for l in result)
        assert any("alerts_last_10m:" in l for l in result)

        # Non-marker untimestamped lines dropped
        assert not any("TRACE traceback" in l for l in result)
        assert not any("indented continuation" in l for l in result)

        # Timestamped line within window kept
        assert any("some regular line" in l for l in result)

    def test_mixed_fixture_returns_nonzero_heartbeat_counts(self):
        """Fixture with mixed timestamped + untimestamped markers returns > 0."""
        from infra.daily_status_report import get_per_cam_24h, get_vision_24h, get_telegram_24h

        per_cam = get_per_cam_24h(path=Path(_FIXTURE_LOG), now=_TEST_NOW)
        # At least 4 of 6 aliases should have data (cameras with untimestamped
        # entries at the end of the fixture)
        cams_with_data = sum(
            1 for a in ["FRONT", "BACK", "OFG", "OFP", "OFS", "OBS"]
            if per_cam[a]["frames_processed"] > 0
        )
        assert cams_with_data >= 4, f"Expected >= 4 cams with data, got {cams_with_data}"

        vision = get_vision_24h(path=Path(_FIXTURE_LOG), now=_TEST_NOW)
        assert isinstance(vision["ok"], int)
        assert isinstance(vision["timeout"], int)

        telegram = get_telegram_24h(path=Path(_FIXTURE_LOG), now=_TEST_NOW)
        assert telegram["success"] > 0
        assert telegram["error"] > 0


class TestPipelineFunnel24h:
    """get_pipeline_funnel_24h reads data/events/*/event.json stage records."""

    def _mk_event(self, root, aid, camera, gate_cls, vm1, vm2, dropped, started_at):
        import json
        d = root / aid
        d.mkdir(parents=True)
        ev = {
            "alert_id": aid,
            "camera_id": camera,
            "started_at": started_at,
            "finished_at": started_at,
            "gate": {"classification": gate_cls},
            "vm1": vm1,
            "vm2": vm2,
            "dropped": dropped,
        }
        (d / "event.json").write_text(json.dumps(ev))

    def test_funnel_stage_counts(self, tmp_path, monkeypatch):
        from infra.daily_status_report import get_pipeline_funnel_24h
        import infra.daily_status_report as R

        monkeypatch.setattr(R, "EVENTS_DIR", tmp_path)
        now = dt.datetime(2026, 10, 23, 8, 0, 0)
        in_ts = "2026-10-23T06:00:00+02:00"   # inside 24h window (local 06:00+02 == 04:00 UTC)
        out_ts = "2026-10-21T06:00:00+02:00"  # outside window

        # OFP: 2 evaluated, 1 gate pass -> vm1+vm2 shipped
        self._mk_event(tmp_path, "a1", "OUTSIDE_FRONT_POWER", "other", None, None, "gate_dropped", in_ts)
        self._mk_event(tmp_path, "a2", "OUTSIDE_FRONT_POWER", "person", {"class": "person"}, {"attributes": {}}, None, in_ts)
        # FRONT: gate pass, VM1 ran, VM2 dropped vm1_unsure
        self._mk_event(tmp_path, "b1", "FRONT", "vehicle", {"class": "car"}, None, "vm1_unsure", in_ts)
        # outside window — must not count
        self._mk_event(tmp_path, "c1", "FRONT", "person", {"class": "person"}, {"attributes": {}}, None, out_ts)
        # unknown camera_id — ignored
        self._mk_event(tmp_path, "d1", "UNKNOWN_CAM", "person", {"class": "person"}, {"attributes": {}}, None, in_ts)

        res = get_pipeline_funnel_24h(now=now)
        assert res["OFP"] == {"evaluated": 2, "gate_pass": 1, "vm1": 1, "vm2": 1, "shipped": 1}
        assert res["FRONT"] == {"evaluated": 1, "gate_pass": 1, "vm1": 1, "vm2": 0, "shipped": 0}
        assert res["BACK"]["evaluated"] == 0

    def test_funnel_missing_dir(self, tmp_path, monkeypatch):
        from infra.daily_status_report import get_pipeline_funnel_24h
        import infra.daily_status_report as R

        monkeypatch.setattr(R, "EVENTS_DIR", tmp_path / "nope")
        res = get_pipeline_funnel_24h(now=dt.datetime(2026, 10, 23, 8, 0, 0))
        assert res["FRONT"] == {"evaluated": 0, "gate_pass": 0, "vm1": 0, "vm2": 0, "shipped": 0}


class TestCutLinesTimestampInheritance:
    """Untimestamped heartbeat lines inherit the preceding header timestamp.

    Regression for the 2026-10-23 defect where continuation lines were kept
    unconditionally, so 'last 24h' parsers silently scanned the whole log tail.
    """

    def test_stale_continuation_dropped(self):
        from infra.daily_status_report import _cut_lines
        now = dt.datetime(2026, 10, 23, 8, 0, 0)
        lines = [
            "2026-10-20 10:00:00,123 INFO listener.health: health: heartbeat:",
            "camera_health: id=FRONT healthy=True secs_since_last_frame=1 frames=99999 reconnects=0",
            "2026-10-23 07:00:00,123 INFO listener.health: health: heartbeat:",
            "camera_health: id=BACK healthy=True secs_since_last_frame=1 frames=12345 reconnects=0",
        ]
        out = _cut_lines(lines, 24, now=now)
        assert any("id=BACK" in l for l in out)
        assert not any("id=FRONT" in l for l in out)

    def test_fresh_continuation_kept(self):
        from infra.daily_status_report import _cut_lines
        now = dt.datetime(2026, 10, 23, 8, 0, 0)
        lines = [
            "2026-10-23 06:00:00,123 INFO listener.health: health: heartbeat:",
            "camera_health: id=FRONT healthy=True secs_since_last_frame=1 frames=99 reconnects=0",
        ]
        out = _cut_lines(lines, 24, now=now)
        assert any("id=FRONT" in l for l in out)

class TestReadLogWindow:
    """Rotation-aware window reader (regression: 2026-10-24 webhook undercount)."""

    def test_walks_rotated_files_to_cover_window(self, tmp_path):
        from infra.daily_status_report import _read_log_window
        now = dt.datetime.now()
        fresh = now.strftime("%Y-%m-%d %H:%M:%S")
        old = (now - dt.timedelta(hours=30)).strftime("%Y-%m-%d %H:%M:%S")
        (tmp_path / "daemon.log").write_text(f"{fresh} INFO current: live line\n")
        (tmp_path / "daemon.log.1").write_text(
            f"{old} INFO rotated: old line\n{fresh} INFO rotated tail\n"
        )
        lines = _read_log_window(tmp_path / "daemon.log", hours=24)
        assert any("old line" in l for l in lines)
        assert any("live line" in l for l in lines)

    def test_stops_once_cutoff_covered(self, tmp_path):
        from infra.daily_status_report import _read_log_window
        now = dt.datetime.now()
        fresh = now.strftime("%Y-%m-%d %H:%M:%S")
        old = (now - dt.timedelta(hours=30)).strftime("%Y-%m-%d %H:%M:%S")
        (tmp_path / "daemon.log").write_text(f"{fresh} INFO a\n")
        (tmp_path / "daemon.log.1").write_text(
            f"{old} INFO b\n{fresh} INFO c\n"
        )
        (tmp_path / "daemon.log.2").write_text("NEVER-READ marker line\n")
        lines = _read_log_window(tmp_path / "daemon.log", hours=24)
        # .1 oldest line predates the cutoff -> .2 must not be opened
        assert not any("NEVER-READ" in l for l in lines)
        assert any("INFO b" in l for l in lines)


# ---------------------------------------------------------------------------
# R-108b: camera latency/health from the metrics collector DB.
# ---------------------------------------------------------------------------
_METRICS_DDL = (
    "CREATE TABLE metrics("
    " ts TEXT NOT NULL, alias TEXT NOT NULL, metric TEXT NOT NULL,"
    " value REAL, extra TEXT, valid INTEGER NOT NULL DEFAULT 1,"
    " PRIMARY KEY (ts, alias, metric))"
)
# Fixed anchor so the 24h cutoff is deterministic across the suite.
_HEALTH_NOW = dt.datetime(2026, 11, 7, 18, 0, 0)


def _make_metrics_db(tmp_path, rows):
    """Create a temp metrics DB (collector schema) seeded with ``rows``.

    rows: iterable of (ts, alias, metric, value, extra, valid) tuples.
    """
    db = tmp_path / "camera_metrics.db"
    conn = sqlite3.connect(db)
    conn.execute(_METRICS_DDL)
    conn.executemany(
        "INSERT INTO metrics (ts, alias, metric, value, extra, valid)"
        " VALUES (?,?,?,?,?,?)",
        rows,
    )
    conn.commit()
    conn.close()
    return db


def _ago(minutes: int) -> str:
    """ISO ts ``minutes`` minutes before _HEALTH_NOW (inside the 24h window)."""
    return (_HEALTH_NOW - dt.timedelta(minutes=minutes)).isoformat(timespec="seconds")


class TestCameraHealth24h:
    def test_medians_p95_and_flags(self, tmp_path):
        from infra.daily_status_report import get_camera_health_24h

        rows = []
        # Collector stores latency in ms; the report converts to seconds.
        # CAM_A: latency [1000,2000,3000,4000,5000] ms -> median 3.0 s
        #   (NOT > 3.0); cpu [50,50] avg 50 (NOT > 85) -> NOT flagged.
        #   p95 = 4.8 s.
        for i, v in enumerate([1000.0, 2000.0, 3000.0, 4000.0, 5000.0]):
            rows.append((_ago(100 - i), "CAM_A", "latency_system_general", v, "", 1))
        for i, v in enumerate([50.0, 50.0]):
            rows.append((_ago(90 - i), "CAM_A", "cpu", v, "", 1))
        # CAM_B: latency [4000,5000,6000] ms -> median 5.0 s (> 3.0)
        #   -> FLAGGED by latency.
        for i, v in enumerate([4000.0, 5000.0, 6000.0]):
            rows.append((_ago(80 - i), "CAM_B", "latency_system_general", v, "", 1))
        # CAM_C: latency [1000,1000] ms -> median 1.0 s (not flagged by
        #   latency); cpu [90,95] valid=1 avg 92.5 (> 85) -> FLAGGED by cpu;
        #   plus one invalid sample.
        rows.append((_ago(70), "CAM_C", "latency_system_general", 1000.0, "", 1))
        rows.append((_ago(69), "CAM_C", "latency_system_general", 1000.0, "", 1))
        rows.append((_ago(68), "CAM_C", "cpu", 90.0, "", 1))
        rows.append((_ago(67), "CAM_C", "cpu", 95.0, "", 1))
        rows.append((_ago(66), "CAM_C", "cpu", 0.0, "", 0))  # valid=0

        db = _make_metrics_db(tmp_path, rows)
        out = get_camera_health_24h(db_path=db, now=_HEALTH_NOW)

        a = out["CAM_A"]
        assert a["latency_system_general"]["median"] == pytest.approx(3.0)
        assert a["latency_system_general"]["p95"] == pytest.approx(4.8)
        assert a["cpu"]["avg"] == pytest.approx(50.0)
        assert a["flagged"] is False
        assert a["firmware"] is None
        assert a["invalid_count"] == 0

        b = out["CAM_B"]
        assert b["latency_system_general"]["median"] == pytest.approx(5.0)
        assert b["flagged"] is True
        assert b["cpu"]["avg"] is None  # graceful degradation: no cpu in window

        c = out["CAM_C"]
        assert c["cpu"]["avg"] == pytest.approx(92.5)
        assert c["flagged"] is True
        assert c["invalid_count"] == 1  # the valid=0 row

    def test_firmware_latest_and_invalid_count(self, tmp_path):
        from infra.daily_status_report import get_camera_health_24h

        rows = [
            (_ago(50), "CAM_D", "firmware", None, "v1.0", 1),
            (_ago(40), "CAM_D", "firmware", None, "v2.0", 1),  # latest wins
            (_ago(30), "CAM_D", "latency_system_general", 2000.0, "", 0),
            (_ago(20), "CAM_D", "latency_system_general", 2000.0, "", 0),
        ]
        db = _make_metrics_db(tmp_path, rows)
        out = get_camera_health_24h(db_path=db, now=_HEALTH_NOW)
        d = out["CAM_D"]
        assert d["firmware"] == "v2.0"  # latest version (ts-ordered)
        assert d["invalid_count"] == 2  # both latency samples valid=0
        assert d["latency_system_general"]["median"] is None  # no valid latency
        assert d["flagged"] is False  # no valid latency, no cpu -> not flagged

    def test_absent_db_is_no_data(self, tmp_path):
        from infra.daily_status_report import get_camera_health_24h

        missing = tmp_path / "does_not_exist.db"
        assert get_camera_health_24h(db_path=missing, now=_HEALTH_NOW) == {"no_data": True}

    def test_empty_window_is_no_data(self, tmp_path):
        from infra.daily_status_report import get_camera_health_24h

        # DB exists but its only row is 48h old (outside the 24h window).
        old_ts = (_HEALTH_NOW - dt.timedelta(hours=48)).isoformat(timespec="seconds")
        db = _make_metrics_db(
            tmp_path, [(old_ts, "CAM_A", "latency_system_general", 1.0, "", 1)]
        )
        assert get_camera_health_24h(db_path=db, now=_HEALTH_NOW) == {"no_data": True}


class TestCameraHealthRenderText:
    def _report(self, cam_health):
        return {
            "generated_at": "2026-11-07T18:00:00",
            "listener": {"pid": 1, "uptime_s": 3600, "ports": {8090: True}, "all_ports_up": True},
            "cams": [],
            "webhooks_24h": {},
            "errors_24h": 0,
            "disk": {"free_gb": 200.5, "daemon_log_mb": 45.2},
            "error_taxonomy": {},
            "alert_coverage": {"GO": 1, "suppress_expected": 0, "suppress_lowconf": 0, "dropped_infra": 0, "total": 1, "coverage": 1.0},
            "error_histogram_24h": [0] * 24,
            "cam_health": cam_health,
            "history_24h": {"per_cam": {}, "funnel": {}, "vision": {}, "telegram": {}, "errors": {}, "restarts": 0},
        }

    def test_camera_section_header_and_degradation(self):
        from infra.daily_status_report import render_text

        report = self._report(
            {
                "CAM_A": {
                    "latency_system_general": {"median": 5.6, "p95": 10.3},
                    "latency_encode": {"median": 5.5},
                    "cpu": {"avg": None},
                    "firmware": None,
                    "invalid_count": 0,
                    "flagged": True,
                }
            }
        )
        text = render_text(report)
        assert "Camera health (24h)" in text
        assert "CAM_A" in text
        assert "5.60s" in text  # median latency rendered
        assert "n/a" in text  # cpu + firmware degrade gracefully
        assert "FLAG" in text  # flagged camera marked

    def test_no_data_renders_placeholder(self):
        from infra.daily_status_report import render_text

        text = render_text(self._report({"no_data": True}))
        assert "collector: no data" in text


# ---------------------------------------------------------------------------
# R-108a: error taxonomy + alert coverage + hourly histogram
# ---------------------------------------------------------------------------

_TAX_NOW = dt.datetime(2026, 11, 8, 12, 0, 0)


def _write_log(tmp_path, lines):
    p = tmp_path / "daemon.log"
    p.write_text("\n".join(lines) + "\n")
    return p


class TestErrorTaxonomy24h:
    """AC1: one event per class in the fixture log -> exact counts."""

    FIXTURE = [
        # frames_unavailable: TimeoutError at stage_load_frames (11-04 burst shape)
        "2026-11-08 06:00:00,100 ERROR daemon: pipeline.run failed for alert",
        "Traceback (most recent call last):",
        '  File "/app/listener/daemon.py", line 502, in _run_pipeline',
        "    frames = stage_load_frames(alert)",
        '  File "/app/listener/pipeline.py", line 122, in stage_load_frames',
        "    raise TimeoutError()",
        "TimeoutError",
        # vision_backend_timeout: VisionAnalyzerError raised in _post_vision
        "2026-11-08 07:00:00,100 ERROR daemon: pipeline.run failed for alert",
        "Traceback (most recent call last):",
        '  File "/app/infra/vision_analyzer.py", line 160, in _post_vision',
        '    raise VisionAnalyzerError(f"llama-server connection failed: {exc}")',
        "infra.vision_analyzer.VisionAnalyzerError: llama-server connection failed: timed out",
        # vision_backend_invalid: R-110 classified drop (single ERROR line)
        "2026-11-08 08:00:00,100 ERROR daemon: vision_backend_invalid: alert_id=aaaa-1 camera=FRONT (vision backend returned 200 with unparseable content on both attempts)",
        # telegram_api: TG# send failure
        "2026-11-08 09:00:00,100 ERROR daemon: tg-send: alert_id=bbbb-2 TG#1 unexpected ConnectTimeout: _ssl.c:999: The handshake operation timed out",
        # parse_error: JSONDecodeError outside the vision path
        "2026-11-08 10:00:00,100 ERROR daemon: webhook payload parse failed",
        "Traceback (most recent call last):",
        '  File "/app/infra/webhook.py", line 40, in parse',
        '    raise JSONDecodeError("Expecting value", s, err.value) from None',
        "json.decoder.JSONDecodeError: Expecting value: line 1 column 1 (char 0)",
        # database: sqlite3.* exception
        "2026-11-08 10:30:00,100 ERROR daemon: event record write failed",
        "Traceback (most recent call last):",
        '  File "/app/infra/event_record.py", line 80, in write_event_record',
        '    conn.execute("INSERT INTO events VALUES (1)")',
        "sqlite3.OperationalError: database is locked",
        # gate_suppression: expected drop (INFO, not a fault)
        "2026-11-08 11:00:00,100 INFO daemon: pipeline: dropped alert_id=cccc-3 camera=FRONT classification=none top_class='' top_confidence=0.0 reason=no_class",
        # other: first exception name as hint
        "2026-11-08 11:30:00,100 ERROR daemon: api_server: run() raised",
        "Traceback (most recent call last):",
        '  File "/app/infra/api_server.py", line 20, in run',
        '    raise ValueError("bad config value")',
        "ValueError: bad config value",
    ]

    def test_one_event_per_class_exact_counts(self, tmp_path):
        from infra.daily_status_report import get_error_taxonomy_24h

        p = _write_log(tmp_path, self.FIXTURE)
        res = get_error_taxonomy_24h(path=p, now=_TAX_NOW)
        assert res == {
            "frames_unavailable": 1,
            "vision_backend_timeout": 1,
            "vision_backend_invalid": 1,
            "telegram_api": 1,
            "parse_error": 1,
            "database": 1,
            "gate_suppression": 1,
            "other(ValueError)": 1,
        }

    def test_dotted_timeout_name_still_frames(self, tmp_path):
        # concurrent.futures tracebacks may end in the dotted name; the class
        # must remain frames_unavailable (rsplit on the final exception line).
        from infra.daily_status_report import get_error_taxonomy_24h

        lines = [
            "2026-11-08 06:00:00,100 ERROR daemon: pipeline.run failed for alert",
            "Traceback (most recent call last):",
            '  File "/app/listener/pipeline.py", line 130, in stage_load_frames',
            "    fut.result(timeout=5)",
            "concurrent.futures.TimeoutError",
        ]
        p = _write_log(tmp_path, lines)
        res = get_error_taxonomy_24h(path=p, now=_TAX_NOW)
        assert res == {"frames_unavailable": 1}

    def test_outside_window_excluded(self, tmp_path):
        from infra.daily_status_report import get_error_taxonomy_24h

        lines = [
            # 31h before _TAX_NOW -> outside the 24h window
            "2026-11-07 05:00:00,100 ERROR daemon: api_server: run() raised",
            "ValueError: stale",
        ]
        p = _write_log(tmp_path, lines)
        assert get_error_taxonomy_24h(path=p, now=_TAX_NOW) == {}


class TestCoverageFromCounts:
    """AC2: formula + WARN threshold on synthetic counts."""

    def test_formula_and_warn_threshold(self):
        from infra.daily_status_report import _coverage_from_counts

        # 80/100 -> 80.0%, below 90 -> WARN
        r = _coverage_from_counts(80, 10, 5, 5)
        assert (r["go"], r["suppress_expected"],
                r["suppress_lowconf"], r["dropped_infra"]) == (80, 10, 5, 5)
        assert r["coverage_pct"] == 80.0
        assert r["warn"] is True

        # exactly 90.0% -> not below 90 -> no WARN
        r = _coverage_from_counts(90, 5, 3, 2)
        assert r["coverage_pct"] == 90.0
        assert r["warn"] is False

        # 95/100 -> no WARN
        r = _coverage_from_counts(95, 2, 2, 1)
        assert r["coverage_pct"] == 95.0
        assert r["warn"] is False

        # 1 of 3 -> 1 decimal: 33.3, WARN
        r = _coverage_from_counts(1, 1, 1, 0)
        assert r["coverage_pct"] == 33.3
        assert r["warn"] is True

        # zero denominator -> 0.0, WARN (nothing delivered)
        r = _coverage_from_counts(0, 0, 0, 0)
        assert r["coverage_pct"] == 0.0
        assert r["warn"] is True


class TestAlertCoverage24h:
    """AC2: bucketing from a synthetic log."""

    FIXTURE = [
        # a1: proceed, no drops -> GO
        "2026-11-08 06:00:00,100 INFO daemon: pipeline: proceeded alert_id=a1 camera=FRONT classification=vehicle top_class='car' top_confidence=0.90",
        # a2: proceed then gate drop -> suppress_expected
        "2026-11-08 06:05:00,100 INFO daemon: pipeline: proceeded alert_id=a2 camera=FRONT classification=person top_class='person' top_confidence=0.80",
        "2026-11-08 06:05:30,100 INFO daemon: pipeline: dropped alert_id=a2 camera=FRONT reason=vm1_unsure",
        # a3: proceed then low confidence -> suppress_lowconf
        "2026-11-08 06:10:00,100 INFO daemon: pipeline: proceeded alert_id=a3 camera=BACK classification=animal top_class='bear' top_confidence=0.30",
        "2026-11-08 06:10:20,100 INFO infra.gate: [a3] motion_gate: classification=none top_class=bear top_confidence=0.30 reason=night_low_confidence elapsed=1200.0ms",
        # a4: no frames -> suppress_expected
        "2026-11-08 06:15:00,100 INFO daemon: suppress_unverified: no frames captured for alert_id=a4 camera=OFS",
        # a5: quiet hours -> suppress_expected
        "2026-11-08 06:20:00,100 INFO daemon: quiet-hours: alert_id=a5 camera=OBS slot=TG#1 suppressed",
        # a6: proceed + TG failure, never delivered -> dropped_infra
        "2026-11-08 06:25:00,100 INFO daemon: pipeline: proceeded alert_id=a6 camera=FRONT classification=vehicle top_class='car' top_confidence=0.95",
        "2026-11-08 06:26:00,100 ERROR daemon: tg-send: alert_id=a6 TG#1 unexpected ConnectError: [Errno 54] Connection reset by peer",
        # a7: proceed + TG failure + later delivery -> GO
        "2026-11-08 06:30:00,100 INFO daemon: pipeline: proceeded alert_id=a7 camera=FRONT classification=vehicle top_class='car' top_confidence=0.95",
        "2026-11-08 06:31:00,100 ERROR daemon: tg-send: alert_id=a7 TG#1 unexpected ConnectError: [Errno 54] Connection reset by peer",
        "2026-11-08 06:32:00,100 INFO daemon: tg-send: alert_id=a7 TG#2 chat=home method=sendMessage sources=1 converted=0 upload=0 response=HTTP 200",
        # a8: infra drop at the vision stage (no proceed line — 11-04 shape)
        "2026-11-08 06:35:00,100 ERROR daemon: vision_backend_invalid: alert_id=a8 camera=FRONT (vision backend returned 200 with unparseable content on both attempts)",
        # a9: infra drop, pipeline.run failed (no proceed line)
        "2026-11-08 06:40:00,100 ERROR daemon: pipeline.run failed for alert",
    ]

    def test_buckets_from_fixture_log(self, tmp_path):
        from infra.daily_status_report import get_alert_coverage_24h

        p = _write_log(tmp_path, self.FIXTURE)
        res = get_alert_coverage_24h(path=p, now=_TAX_NOW)
        assert res["go"] == 2                 # a1, a7
        assert res["suppress_expected"] == 3  # a2 (gate), a4 (no frames), a5 (quiet)
        assert res["suppress_lowconf"] == 1   # a3
        assert res["dropped_infra"] == 3      # a6 (TG-fail-only), a8 (vbi), a9 (pipeline.run failed)
        assert res["coverage_pct"] == 22.2    # 2/(2+3+1+3) = 22.222 -> 22.2
        assert res["warn"] is True


class TestErrorHistogram24h:
    """AC3: 24-col hourly histogram of ERROR events; bursts localize to hour."""

    def test_buckets_localize_burst(self, tmp_path):
        from infra.daily_status_report import get_error_histogram_24h

        lines = [
            # 3-event burst in hour 06
            "2026-11-08 06:01:00,100 ERROR daemon: pipeline.run failed for alert",
            "2026-11-08 06:15:00,100 ERROR daemon: pipeline.run failed for alert",
            "2026-11-08 06:59:59,100 ERROR daemon: pipeline.run failed for alert",
            # 1 in hour 10
            "2026-11-08 10:00:00,100 ERROR daemon: vision_backend_invalid: alert_id=x camera=FRONT (unparseable)",
            # INFO gate drop -> not an error, not counted
            "2026-11-08 11:00:00,100 INFO daemon: pipeline: dropped alert_id=y camera=FRONT reason=no_class",
        ]
        p = _write_log(tmp_path, lines)
        buckets = get_error_histogram_24h(path=p, now=_TAX_NOW)
        assert len(buckets) == 24
        assert buckets[6] == 3
        assert buckets[10] == 1
        assert sum(buckets) == 4
        assert [c for c in buckets if c] == [3, 1]


class TestR108aRenderText:
    """AC4: the dry-run body carries the new sections."""

    def test_sections_present_and_warn_prefix(self):
        from infra.daily_status_report import render_text

        hist = [0] * 6 + [3] + [0] * 3 + [1] + [0] * 13
        assert len(hist) == 24
        report = {
            "generated_at": "2026-11-08 12:00:00",
            "listener": {"pid": 1234},
            "webhooks_24h": {"webhook": 10, "other": 0},
            "errors_24h": 4,
            "alert_coverage": {
                "go": 2, "suppress_expected": 3, "suppress_lowconf": 1,
                "dropped_infra": 3, "coverage_pct": 22.2, "warn": True,
            },
            "error_taxonomy": {"frames_unavailable": 3, "other(ValueError)": 1},
            "error_histogram_24h": hist,
            "cam_health": {},
        }
        text = render_text(report)
        assert "Alert coverage" in text
        assert "Error taxonomy" in text
        assert "Error histogram" in text
        assert "WARN <90%" in text
        assert "06:3 10:1" in text  # compact non-zero buckets


# -----------------------------------------------------------------------
# US-119: camera main-stream fps drift check in the recipe audit
# -----------------------------------------------------------------------
class TestRecipeDriftFps:
    def _obs(self, **over):
        base = {
            "motion_en": True, "motion_sens": 25,
            "ai_person": 50, "ai_vehicle": 50, "ai_dog_cat": 30,
            "ai_stay": 2, "main_fps": 2,
        }
        base.update(over)
        return base

    def test_expected_main_fps_is_2(self):
        from infra.daily_status_report import EXPECTED_MAIN_FPS
        assert EXPECTED_MAIN_FPS == 2

    def test_recipe_drift_flags_fps_mismatch(self):
        """The 2026-11-11 failure mode: firmware reset main stream 2 -> 15."""
        from infra.daily_status_report import evaluate_cam_recipe
        drift = evaluate_cam_recipe("OFS", self._obs(main_fps=15), True)
        assert "main_fps=15 want 2" in drift

    def test_recipe_drift_fps_ok_at_2(self):
        from infra.daily_status_report import evaluate_cam_recipe
        assert evaluate_cam_recipe("OFS", self._obs(main_fps=2), True) == []

    def test_recipe_drift_fps_unreadable_fails(self):
        from infra.daily_status_report import evaluate_cam_recipe
        drift = evaluate_cam_recipe("OFS", self._obs(main_fps=None), True)
        assert any("main_fps unreadable" in d for d in drift)
