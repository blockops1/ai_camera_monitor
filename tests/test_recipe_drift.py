"""test_recipe_drift — tests for the camera recipe drift audit (2026-12-12).

Covers infra.daily_status_report:
  evaluate_cam_recipe  (pure comparison)
  _cli_detect          (gateway subprocess boundary)
  get_recipe_drift     (orchestration, mocked subprocess/httpx)
  render_html          (FAIL-only section)

No real network calls. Fixtures are generic fleet values, not operator sites.
"""
from __future__ import annotations

import json
import subprocess
from unittest.mock import MagicMock, patch

import pytest


def _obs(**over):
    """A compliant observed dict; override fields via kwargs."""
    base = {
        "motion_en": True, "motion_sens": 25,
        "ai_person": 50, "ai_vehicle": 50, "ai_dog_cat": 30, "ai_stay": 2,
        "main_fps": 2,
    }
    base.update(over)
    return base


class TestEvaluateCamRecipe:
    def test_compliant_camera_has_no_drift(self):
        from infra.daily_status_report import evaluate_cam_recipe
        assert evaluate_cam_recipe("OFS", _obs(), True) == []

    def test_motion_sens_drift_detected(self):
        """The 2026-12-12 failure mode: sens reverted 25 -> 10."""
        from infra.daily_status_report import evaluate_cam_recipe
        drift = evaluate_cam_recipe("OFS", _obs(motion_sens=10), True)
        assert any("motion_sens=10 want 25" in d for d in drift)

    def test_motion_disabled_detected(self):
        from infra.daily_status_report import evaluate_cam_recipe
        drift = evaluate_cam_recipe("OFS", _obs(motion_en=False), True)
        assert any("motion_en" in d for d in drift)

    def test_ai_slider_drift_detected(self):
        from infra.daily_status_report import evaluate_cam_recipe
        drift = evaluate_cam_recipe("OFS", _obs(ai_vehicle=40), True)
        assert any("ai_vehicle=40 want 50" in d for d in drift)

    def test_ai_stay_drift_detected(self):
        from infra.daily_status_report import evaluate_cam_recipe
        drift = evaluate_cam_recipe("OFS", _obs(ai_stay=5), True)
        assert any("ai_stay=5 want 2" in d for d in drift)

    def test_unreadable_value_fails(self):
        """Silent (unreachable camera) is NOT compliant."""
        from infra.daily_status_report import evaluate_cam_recipe
        obs = {k: None for k in ("motion_en", "motion_sens", "ai_person",
                                "ai_vehicle", "ai_pet", "ai_stay",
                                "main_fps")}
        drift = evaluate_cam_recipe("OFS", obs, None)
        assert len(drift) == 8  # 6 slider keys + main_fps + webhook unreadable
        assert any("webhook unreadable" in d for d in drift)

    def test_webhook_false_fails(self):
        from infra.daily_status_report import evaluate_cam_recipe
        drift = evaluate_cam_recipe("OFS", _obs(), False)
        assert any("webhook slot0" in d for d in drift)

    def test_per_camera_baseline_back_and_obs_not_flagged(self):
        """BACK=36 and OBS=26 are accepted baselines, not drift."""
        from infra.daily_status_report import evaluate_cam_recipe
        assert evaluate_cam_recipe("BACK", _obs(motion_sens=36), True) == []
        assert evaluate_cam_recipe("OBS", _obs(motion_sens=26), True) == []

    def test_front_is_on_fleet_25(self):
        """FRONT raised 1->25 with operator ok 2026-12-12; drift at FRONT
        is still flagged if it changes."""
        from infra.daily_status_report import evaluate_cam_recipe
        assert evaluate_cam_recipe("FRONT", _obs(motion_sens=25), True) == []
        assert any("motion_sens" in d
                   for d in evaluate_cam_recipe("FRONT", _obs(motion_sens=10), True))

    def test_unknown_alias_flagged(self):
        from infra.daily_status_report import evaluate_cam_recipe
        drift = evaluate_cam_recipe("GHOST", _obs(), True)
        assert any("no recipe entry" in d for d in drift)


class TestCliDetect:
    def test_returns_data_on_ok(self):
        from infra.daily_status_report import _cli_detect
        cp = subprocess.CompletedProcess(
            args=[], returncode=0,
            stdout=json.dumps({"ok": True, "data": {"sensitivity": 25, "enable": True}}),
            stderr="")
        with patch("infra.daily_status_report.subprocess.run", return_value=cp), \
             patch("infra.daily_status_report.REOLINK_CLI") as cli:
            cli.exists.return_value = True
            out = _cli_detect("10.0.0.1", "pw", ["motion", "get"])
        assert out == {"sensitivity": 25, "enable": True}

    def test_none_on_nonzero_rc(self):
        from infra.daily_status_report import _cli_detect
        cp = subprocess.CompletedProcess(args=[], returncode=2, stdout="", stderr="boom")
        with patch("infra.daily_status_report.subprocess.run", return_value=cp), \
             patch("infra.daily_status_report.REOLINK_CLI") as cli:
            cli.exists.return_value = True
            assert _cli_detect("10.0.0.1", "pw", ["motion", "get"]) is None

    def test_none_without_password(self):
        from infra.daily_status_report import _cli_detect
        with patch("infra.daily_status_report.REOLINK_CLI") as cli:
            cli.exists.return_value = True
            assert _cli_detect("10.0.0.1", "", ["motion", "get"]) is None


def _fake_run_generator(motion_sens=25):
    """subprocess.run stand-in answering detect motion/ai calls."""
    def fake_run(cmd, **kw):
        cmd_s = " ".join(cmd)
        if "motion get" in cmd_s:
            payload = {"ok": True, "data": {"enable": True, "sensitivity": motion_sens}}
        elif "encode get" in cmd_s:
            payload = {"ok": True, "data": {"main": {
                "width": 2304, "height": 1296, "fps": 2, "codec": "H.265"}}}
        elif "ai get" in cmd_s:
            t = "person"
            if "--type vehicle" in cmd_s:
                t = "vehicle"
            elif "--type dog_cat" in cmd_s:
                t = "dog_cat"
            sens = {"person": 50, "vehicle": 50, "dog_cat": 30}[t]
            payload = {"ok": True, "data": {"sensitivity": sens, "stayTime": 2}}
        else:
            payload = {"ok": False}
        return subprocess.CompletedProcess(args=cmd, returncode=0,
                                          stdout=json.dumps(payload), stderr="")
    return fake_run


class TestGetRecipeDrift:
    def _patched(self, motion_sens=25, webhook=True):
        """Context manager patching all I/O boundaries of get_recipe_drift
        for one OFS camera. ExitStack: if any patch fails to start, the
        ones already started are still unwound (a leaked subprocess.run
        patch poisons every later test — hit 2026-12-12)."""
        import contextlib
        import infra.daily_status_report as m

        @contextlib.contextmanager
        def cm():
            with contextlib.ExitStack() as st:
                st.enter_context(patch.object(m, "CAMS", return_value=[
                    {"alias": "OFS", "ip": "10.0.0.1", "label": "t",
                     "model": "RLC-510A"}]))
                st.enter_context(patch.object(m, "_get_shared_cam_password",
                                             return_value="pw"))
                st.enter_context(patch.object(m.subprocess, "run",
                                             side_effect=_fake_run_generator(motion_sens)))
                cli = MagicMock()
                cli.exists.return_value = True
                st.enter_context(patch.object(m, "REOLINK_CLI", cli))
                st.enter_context(patch.object(m, "_cam_webhook_ok",
                                             return_value=webhook))
                yield
        return cm()

    def test_compliant_fleet_zero_fail(self):
        from infra.daily_status_report import get_recipe_drift
        with self._patched():
            out = get_recipe_drift()
        assert out["fail"] == 0
        assert out["cams"][0]["ok"] is True

    def test_drifting_camera_counted(self):
        from infra.daily_status_report import get_recipe_drift
        with self._patched(motion_sens=10):
            out = get_recipe_drift()
        assert out["fail"] == 1
        assert any("motion_sens=10 want 25" in d for d in out["cams"][0]["drift"])

    def test_webhook_wipe_counted(self):
        """The October OFP failure mode: update silently wiped the webhook."""
        from infra.daily_status_report import get_recipe_drift
        with self._patched(webhook=False):
            out = get_recipe_drift()
        assert out["fail"] == 1
        assert any("webhook" in d for d in out["cams"][0]["drift"])

    def test_off_switch_disables_audit(self):
        import infra.daily_status_report as m
        with patch.object(m, "RECIPE_AUDIT_ENABLED", False):
            out = m.get_recipe_drift()
        assert out == {"fail": 0, "cams": []}


class TestRenderDriftSection:
    def _report(self, cams, fail):
        """Minimal report carrying every key render_html indexes directly."""
        return {
            "generated_at": "2026-12-12T12:00:00",
            "listener": {"pid": None, "ports": {}, "all_ports_up": False},
            "cams": [],
            "webhooks_24h": {},
            "errors_24h": 0,
            "disk": {},
            "error_taxonomy": {},
            "alert_coverage": {},
            "error_histogram_24h": [],
            "cam_health": {},
            "history_24h": {},
            "recipe_drift": {"fail": fail, "cams": cams},
        }

    def test_fail_row_rendered_with_bad_class(self):
        from infra.daily_status_report import render_html
        report = self._report(
            [{"alias": "OFS", "ok": False,
              "drift": ["motion_sens=10 want 25"],
              "observed": {"motion_sens": 10, "ai_person": 50,
                          "ai_vehicle": 50, "ai_dog_cat": 30, "webhook": True}}],
            fail=1)
        html = render_html(report)
        assert "Camera recipe drift" in html
        assert "FAIL: motion_sens=10 want 25" in html
        assert "class='bad'" in html

    def test_ok_row_rendered_green(self):
        from infra.daily_status_report import render_html
        report = self._report(
            [{"alias": "OFS", "ok": True, "drift": [],
              "observed": {"motion_sens": 25, "ai_person": 50,
                          "ai_vehicle": 50, "ai_dog_cat": 30, "webhook": True}}],
            fail=0)
        html = render_html(report)
        assert "Camera recipe drift" in html
        assert ">ok</td>" in html
        assert "FAIL" not in html.split("Camera recipe drift")[1].split("</table>")[0]
