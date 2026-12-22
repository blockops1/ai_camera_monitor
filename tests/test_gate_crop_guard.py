"""
test_gate_crop_guard.py — single-crop proceed rule + null gate_verdict guard.

Card t_220a3107 (2026-12-17, operator-approved "Go"). Two fixes in
listener/daemon.py, both exercised here through the real ``_run_pipeline``
orchestrator with every stage function mocked at the daemon namespace:

1. Single-crop proceed rule (Change 1). The old guard
   ``if a_p is None or b_p is None:`` dropped the event with
   dropped="no_crops" BEFORE vm1/vm2 ran. Evidence: event
   cf9e5870-4fce-4445-bc13-b8b2ab2fcbca (2026-12-16 12:59 OFS, gate
   car 0.82 reason=high_conf_vehicle, crop_bbox_a=None,
   crop_bbox_b=(1575,728,256,128)) — a real high-confidence vehicle alert
   discarded over a missing crop A. New rule: exactly one crop + a gate
   high-conf vehicle call -> proceed to VM1 with the available crop
   (duplicated into both VM slots — the night_rescue precedent,
   infra/night_rescue.py:141-143). Both crops missing -> still drop.
   Single-crop NON-vehicle events -> still drop (conservative, operator
   scope).

2. Null-verdict guard (Change 2). night_rescue (US-111a) returns a
   gate_result with ``gate_verdict=None`` and ``status="ok"``;
   ``_run_pipeline`` dereferenced it through ``_min_subject_floor_gate``
   -> ``AttributeError: 'NoneType' object has no attribute
   'crop_bbox_a'`` (77 occurrences 2026-12-10..14, each crashed alert
   silently lost: no event.json, HTTP 200 {"status":"error"}). Now the
   None verdict is guarded: recorded as a clean no_crops drop instead of
   crashing. See docs/diagnostics/2026-12-14-crop-burst.md.

AC (run from the repo root):
    .venv/bin/python -m pytest tests/test_gate_crop_guard.py -q --no-header
"""
from __future__ import annotations

import pytest

from infra.gate import GateVerdict

# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


@pytest.fixture()
def _alert() -> dict:
    """Minimal v2 alert dict for _run_pipeline."""
    return {
        "id": "test-alert-0001",
        "camera_id": "OUTSIDE_FRONT_SOLAR",
        "camera_label": "OFS",
        "classification": "motion",
        "timestamp": "2026-12-16T17:59:37+00:00",
    }


def _gate_result(
    classification: str,
    reason: str,
    crop_bbox_a,
    crop_bbox_b,
) -> dict:
    """Build a gate_result dict in the shape _stage_gate returns.

    ``classification``/``reason`` drive the gsum the single-crop exception
    inspects; the crop bboxes mirror what the gate logged for the event.
    """
    verdict = GateVerdict(
        classification=classification,
        class_label=classification,
        confidence=0.82,
        top_class=classification,
        top_confidence=0.82,
        crop_bbox_a=crop_bbox_a,
        crop_bbox_b=crop_bbox_b,
        reason=reason,
    )
    return {
        "status": "ok",
        "gate_verdict": verdict,
        "gsum": {
            "classification": classification,
            "class_label": classification,
            "confidence": 0.82,
            "reason": reason,
        },
    }


@pytest.fixture()
def _pipeline_mocks(tmp_path, monkeypatch):
    """Patch every stage function _run_pipeline calls; record invocations.

    Returns ``(calls, paths)`` where ``calls`` is a dict of recorded
    arguments per stage and ``paths`` holds the fake artifact paths.
    """
    import listener.daemon as daemon_mod

    crop_a = tmp_path / "crop_a.png"
    crop_b = tmp_path / "crop_b.png"
    composite = tmp_path / "composite.png"
    crop_b.write_bytes(b"fake-png-b")
    composite.write_bytes(b"fake-png-composite")
    paths = {"a": str(crop_a), "b": str(crop_b), "composite": str(composite)}

    calls: dict = {
        "vm1": [], "vm2": [], "tg1": [], "tg2": [], "tg3": [],
        "match": [], "events": [], "records": [], "suppress": [],
    }

    monkeypatch.setattr(
        daemon_mod, "stage_load_frames",
        lambda alert: [
            "frame_001.png", "frame_002.png", "frame_003.png", "frame_004.png",
        ],
    )

    def _record_alert_run():
        calls["records"].append(True)

    def _record_suppress():
        calls["suppress"].append(True)

    def _write_event(alert_id, camera_id, frames, gate_result, vm1_result,
                     started_at, dropped=None, **kwargs):
        calls["events"].append({"alert_id": alert_id, "dropped": dropped})

    monkeypatch.setattr(daemon_mod, "_record_alert_run", _record_alert_run)
    monkeypatch.setattr(daemon_mod, "record_suppress_unverified", _record_suppress)
    monkeypatch.setattr(daemon_mod, "_write_event", _write_event)

    def _vm1(a, b):
        calls["vm1"].append((a, b))
        return {
            "class": "vehicle", "confidence": "likely", "subclass": None,
            "count": None, "face_visible": None, "notes": "",
        }

    def _vm2(mode, a, b):
        calls["vm2"].append((mode, a, b))
        # better_crop != "neither" so the R-103 crop-veto gate passes.
        return {"better_crop": "crop_a", "make": "toyota", "color": "white"}

    def _tg1(verdict, vm1_result, a, b, composite_path, camera_label, alert):
        calls["tg1"].append((a, b, composite_path))
        return {"caption": "tg1", "photos": []}

    def _tg2(mode, vm2_result, a, b, camera_label, alert):
        calls["tg2"].append((a, b))
        return {"caption": "tg2", "photos": [a, b]}

    def _match(mode, vm2_result, camera_label, crop_a_path):
        calls["match"].append((mode, crop_a_path))
        return {"matched": False}

    def _tg3(mode, match_result, vm2_result, a, b, camera_label, alert):
        calls["tg3"].append((a, b))
        return {"caption": "tg3", "photos": []}

    monkeypatch.setattr(daemon_mod, "stage_verify_class_vm1", _vm1)
    monkeypatch.setattr(daemon_mod, "stage_detail_class_vm2", _vm2)
    monkeypatch.setattr(daemon_mod, "stage_build_tg1", _tg1)
    monkeypatch.setattr(daemon_mod, "stage_build_tg2", _tg2)
    monkeypatch.setattr(daemon_mod, "stage_perform_match", _match)
    monkeypatch.setattr(daemon_mod, "stage_build_tg3", _tg3)
    monkeypatch.setattr(
        daemon_mod, "stage_cooldown_check",
        lambda camera_id, classification: {"status": "proceed"},
    )
    monkeypatch.setattr(
        daemon_mod, "stage_apply_baseline_override",
        lambda alert, vm1_result, camera_id, dt: alert,
    )

    # night_corroborate: deliver (True) so the flow reaches the later stages.
    # Patch the module attribute (daemon references it as
    # ``night_corroborate.night_corroborate`` — resolved at call time).
    import infra.night_corroborate as nc_mod
    monkeypatch.setattr(nc_mod, "night_corroborate", lambda *a, **k: True)

    return calls, paths


def _run_with(
    _pipeline_mocks, _alert, gate_result, artifacts,
):
    """Patch _stage_gate + stage_prepare_artifacts, run _run_pipeline."""
    import listener.daemon as daemon_mod

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(daemon_mod, "_stage_gate", lambda *a, **k: gate_result)
    monkeypatch.setattr(daemon_mod, "stage_prepare_artifacts", lambda *a, **k: artifacts)
    try:
        result = daemon_mod._run_pipeline(dict(_alert))
    finally:
        monkeypatch.undo()
    return result, _pipeline_mocks[0], _pipeline_mocks[1]


# ---------------------------------------------------------------------------
# Change 1 — single-crop proceed rule
# ---------------------------------------------------------------------------


def test_single_crop_high_conf_vehicle_proceeds_to_vm1(_pipeline_mocks, _alert):
    """One crop + gate high-conf vehicle call -> proceed to VM1 (not drop).

    Mirrors event cf9e5870: crop_bbox_a=None, crop_bbox_b=(1575,728,256,128),
    gate car 0.82 reason=high_conf_vehicle. The available crop (B) is
    duplicated into both VM1/VM2 slots (night_rescue precedent) so the
    vision calls never see a None path, and TG#2 receives real paths.
    """
    gate_result = _gate_result(
        "vehicle", "high_conf_vehicle", None, (1575, 728, 256, 128),
    )
    calls, paths = _pipeline_mocks
    artifacts = {
        "crop_a_path": None,               # crop A missing — the case under test
        "crop_b_path": paths["b"],
        "composite_path": paths["composite"],
    }

    result, calls, paths = _run_with(
        _pipeline_mocks, _alert, gate_result, artifacts,
    )

    # Proceeded: status ok, NOT dropped no_crops.
    assert result["status"] == "ok", f"expected proceed, got {result}"
    assert result.get("reason") != "no_crops"

    # VM1 ran exactly once with the available crop duplicated into both slots.
    assert len(calls["vm1"]) == 1
    vm1_a, vm1_b = calls["vm1"][0]
    assert vm1_a == paths["b"] and vm1_b == paths["b"], (
        f"expected crop B duplicated into both VM1 slots, got {(vm1_a, vm1_b)}"
    )

    # VM2 + TG#2 also received real (non-None) crop paths — null-safe.
    assert len(calls["vm2"]) == 1
    assert calls["vm2"][0][1] == paths["b"] and calls["vm2"][0][2] == paths["b"]
    assert len(calls["tg2"]) == 1
    assert None not in calls["tg2"][0]

    # No drop event was recorded; the final (non-dropped) event was.
    drop_events = [e for e in calls["events"] if e["dropped"] == "no_crops"]
    assert drop_events == [], f"unexpected no_crops drop: {drop_events}"
    assert any(e["dropped"] is None for e in calls["events"])


def test_both_crops_missing_still_drops(_pipeline_mocks, _alert):
    """Both crops missing -> still drop no_crops, even for a high-conf vehicle.

    The single-crop exception requires AT LEAST ONE crop; with both
    missing there is nothing for VM1 to look at, regardless of the gate
    call. The alert is recorded (event.json) rather than lost.
    """
    gate_result = _gate_result(
        "vehicle", "high_conf_vehicle", None, None,
    )
    calls = _pipeline_mocks[0]
    artifacts = {
        "crop_a_path": None,
        "crop_b_path": None,
        "composite_path": None,
    }

    result, calls, _paths = _run_with(
        _pipeline_mocks, _alert, gate_result, artifacts,
    )

    assert result["status"] == "dropped"
    assert result["reason"] == "no_crops"
    # VM1 never ran — the drop happens before stage 9.
    assert calls["vm1"] == []
    # The drop IS recorded (this is the anti-loss half of the fix).
    assert any(e["dropped"] == "no_crops" for e in calls["events"])


def test_single_crop_person_still_drops(_pipeline_mocks, _alert):
    """Single crop + NON-vehicle gate call -> still drop no_crops.

    Conservative operator scope: the proceed exception is vehicle-only.
    A person/animal event with one missing crop keeps the old behavior.
    """
    gate_result = _gate_result(
        "person", "high_conf_person", None, (1575, 728, 256, 128),
    )
    calls, paths = _pipeline_mocks
    artifacts = {
        "crop_a_path": None,
        "crop_b_path": paths["b"],
        "composite_path": paths["composite"],
    }

    result, calls, _paths = _run_with(
        _pipeline_mocks, _alert, gate_result, artifacts,
    )

    assert result["status"] == "dropped"
    assert result["reason"] == "no_crops"
    assert calls["vm1"] == []
    assert any(e["dropped"] == "no_crops" for e in calls["events"])


# ---------------------------------------------------------------------------
# Change 2 — null gate_verdict guard
# ---------------------------------------------------------------------------


def test_none_verdict_no_attribute_error(_pipeline_mocks, _alert):
    """gate_verdict=None (night_rescue path) must not raise AttributeError.

    Reproduces the crash shape from logs/daemon.log (77 occurrences
    2026-12-10..14): night_rescue returns
    {"status": "ok", "gate_verdict": None, "gsum": {...}} and the old
    code dereferenced gate_verdict.crop_bbox_a in _min_subject_floor_gate.
    The guard now records a clean no_crops drop instead of crashing, so
    the alert is no longer silently lost.
    """
    import listener.daemon as daemon_mod

    # The exact rescue-dict shape infra/night_rescue.py returns on success.
    rescue_gate_result = {
        "status": "ok",
        "reason": "night_rescue_vm1",
        "classification": "person",
        "class_label": "person",
        "confidence": 0.7,
        "gate_verdict": None,
        "gsum": {
            "classification": "person",
            "class_label": "person",
            "confidence": 0.7,
            "reason": "night_rescue_vm1",
        },
    }

    # Direct unit check: the floor gate itself no longer derefs None.
    assert daemon_mod._min_subject_floor_gate(None) is None

    calls = _pipeline_mocks[0]

    # Must not raise. (Before the fix this raised AttributeError and the
    # alert was lost with no event.json.)
    result, calls, _paths = _run_with(
        _pipeline_mocks, _alert, rescue_gate_result,
        {"crop_a_path": None, "crop_b_path": None, "composite_path": None},
    )

    # Clean recorded drop instead of a crash.
    assert result["status"] == "dropped"
    assert result["reason"] == "no_crops"
    assert any(e["dropped"] == "no_crops" for e in calls["events"]), (
        "the None-verdict alert must be recorded in event.json, not lost"
    )
    assert calls["records"], "_record_alert_run must fire (health funnel)"