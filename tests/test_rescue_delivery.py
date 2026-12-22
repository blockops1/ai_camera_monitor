"""
test_rescue_delivery.py — night-rescue delivery + crop persistence.

Card t_6ca909a5 (operator-approved 2026-12-17). The night_rescue feature
(US-111a) has never delivered an alert since it shipped: person/animal
rescues crashed on the null gate_verdict (fixed to recorded drops in
e28f1fe / card t_220a3107), and vehicle rescues are suppressed by US-114a
corroboration (operator decision 2026-12-17: suppression stays). Evidence:
docs/diagnostics/2026-12-14-crop-burst.md.

Change 1 — rescue delivery path: infra/night_rescue.py returns the
generated crop paths (crop_a_path / crop_b_path) + the bbox in the rescue
result dict; listener/daemon.py consumes them for the rescue-shaped
result: persist + build alert artifacts (composite) and deliver through
the SAME downstream stages as normal alerts. VM1 is NOT re-run (the
rescue dict carries the VM1 answer).

Change 2 — crop persistence for audit: rescue crops are persisted under
the event frame dir (data/frames/<cam>/<alert_id>/crop_a.png +
crop_b.png) for BOTH delivered and US-114a-suppressed rescues — the
suppressed-rescue crops are the evidence base for the vehicle-suppression
(flare audit) review. Suppression semantics are UNCHANGED.

Pinned test names (card body):
  - test_rescue_result_carries_crop_paths
  - test_rescue_alert_builds_artifacts_and_delivers
  - test_suppressed_rescue_persists_crops
  - test_normal_alert_path_unaffected

AC (run from the repo root):
    .venv/bin/python -m pytest tests/test_rescue_delivery.py -q --no-header
"""
from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_UTC_NIGHT = datetime(2026, 1, 15, 3, 0, 0, tzinfo=UTC)


def _write_png(path: Path, size: tuple[int, int] = (320, 240),
               box: tuple[int, int, int, int] | None = None) -> Path:
    """Write a real PNG. ``box`` draws a bright rect so consecutive frames
    with different box positions produce a non-empty cumulative diff."""
    from PIL import Image, ImageDraw

    img = Image.new("RGB", size, color=(20, 20, 20))
    if box is not None:
        x, y, w, h = box
        ImageDraw.Draw(img).rectangle([x, y, x + w, y + h], fill=(220, 220, 220))
    path.parent.mkdir(parents=True, exist_ok=True)
    img.save(str(path), format="PNG")
    return path


def _make_frames(tmp_path: Path, n: int = 4) -> list[str]:
    """n real frame PNGs with a box that moves down-right per frame."""
    frames = []
    for i in range(n):
        p = _write_png(
            tmp_path / "frames" / f"frame_{i:03d}.png",
            box=(40 + i * 10, 30 + i * 8, 80, 60),
        )
        frames.append(str(p))
    return frames


def _rescue_gate_result(crop_a: str, crop_b: str,
                        classification: str = "person",
                        confidence: float = 0.7) -> dict:
    """Rescue-shaped gate_result in the shape _stage_gate returns after a
    successful night_rescue + corroboration pass (post-t_6ca909a5 shape:
    carries crop_a_path / crop_b_path / bbox)."""
    return {
        "status": "ok",
        "reason": "night_rescue_vm1",
        "classification": classification,
        "class_label": classification,
        "confidence": confidence,
        "gate_verdict": None,
        "gsum": {
            "classification": classification,
            "class_label": classification,
            "confidence": confidence,
            "reason": "night_rescue_vm1",
        },
        "crop_a_path": crop_a,
        "crop_b_path": crop_b,
        "bbox": (40, 30, 80, 60),
    }


def _alert(alert_id: str, frames: list[str]) -> dict:
    return {
        "id": alert_id,
        "camera_id": "TEST_CAM",
        "camera_label": "Test Cam",
        "classification": "motion",
        "timestamp": "2026-01-15T03:00:00+00:00",
        "frames": frames,
    }


@pytest.fixture()
def _stage_mocks(monkeypatch):
    """Patch every downstream stage _run_pipeline calls AFTER the rescue
    branch; record invocations. The rescue artifact helpers
    (_prepare_rescue_artifacts) stay REAL -- they do the actual crop
    persistence + composite render under test."""
    import listener.daemon as daemon_mod

    calls: dict = {
        "vm1": [], "vm2": [], "tg1": [], "tg2": [], "tg3": [],
        "match": [], "events": [], "records": [], "suppress": [],
        "prepare_artifacts": [], "rescue_artifacts": [],
    }

    # US-114a corroboration (stage 10b second gate): deliver. Patch the
    # daemon's OWN module binding (same fresh-per-test identity reason as
    # _event_dir's data_dir_for redirect).
    monkeypatch.setattr(
        daemon_mod.night_corroborate, "night_corroborate",
        lambda *a, **k: True,
    )

    def _vm1(a, b):
        calls["vm1"].append((a, b))
        return {"class": "vehicle", "confidence": "likely", "subclass": None,
                "count": None, "face_visible": None, "notes": ""}

    def _vm2(mode, a, b):
        calls["vm2"].append((mode, a, b))
        return {"better_crop": "crop_a", "make": "toyota", "color": "white"}

    def _tg1(verdict, vm1_result, a, b, composite_path, camera_label, alert):
        calls["tg1"].append({
            "verdict": verdict, "vm1_result": vm1_result,
            "a": a, "b": b, "composite": composite_path,
        })
        return {"caption": "tg1", "photos": [composite_path] if composite_path else []}

    def _tg2(mode, vm2_result, a, b, camera_label, alert):
        calls["tg2"].append((a, b))
        return {"caption": "tg2", "photos": [a, b]}

    def _match(mode, vm2_result, camera_label, crop_a_path):
        calls["match"].append((mode, crop_a_path))
        return {"matched": False}

    def _tg3(mode, match_result, vm2_result, a, b, camera_label, alert):
        calls["tg3"].append((a, b))
        return {"caption": "tg3", "photos": []}

    def _prepare_artifacts(verdict, camera_id, alert_id):
        calls["prepare_artifacts"].append((verdict, camera_id, alert_id))
        return dict(calls.get("prepare_artifacts_result") or {
            "crop_a_path": None, "crop_b_path": None, "composite_path": None,
        })

    # Capture the REAL rescue-artifacts helper in a closure (no module
    # attribute pollution): record the invocation, then delegate.
    _real_rescue_artifacts = daemon_mod._prepare_rescue_artifacts

    def _rescue_artifacts(gate_result, frames, camera_id, alert_id):
        calls["rescue_artifacts"].append((gate_result, camera_id, alert_id))
        return _real_rescue_artifacts(
            gate_result, frames, camera_id, alert_id
        )

    def _write_event(alert_id, camera_id, frames, gate_result, vm1_result,
                     started_at, dropped=None, **kwargs):
        calls["events"].append({"alert_id": alert_id, "dropped": dropped})

    monkeypatch.setattr(daemon_mod, "stage_verify_class_vm1", _vm1)
    monkeypatch.setattr(daemon_mod, "stage_detail_class_vm2", _vm2)
    monkeypatch.setattr(daemon_mod, "stage_build_tg1", _tg1)
    monkeypatch.setattr(daemon_mod, "stage_build_tg2", _tg2)
    monkeypatch.setattr(daemon_mod, "stage_perform_match", _match)
    monkeypatch.setattr(daemon_mod, "stage_build_tg3", _tg3)
    monkeypatch.setattr(
        daemon_mod, "stage_prepare_artifacts", _prepare_artifacts,
    )
    monkeypatch.setattr(
        daemon_mod, "stage_cooldown_check",
        lambda camera_id, classification: {"status": "proceed"},
    )
    monkeypatch.setattr(
        daemon_mod, "stage_apply_baseline_override",
        lambda alert, vm1_result, camera_id, dt: alert,
    )
    monkeypatch.setattr(daemon_mod, "_write_event", _write_event)
    monkeypatch.setattr(daemon_mod, "_record_alert_run",
                        lambda: calls["records"].append(True))
    monkeypatch.setattr(daemon_mod, "record_suppress_unverified",
                        lambda: calls["suppress"].append(True))
    monkeypatch.setattr(daemon_mod, "_prepare_rescue_artifacts", _rescue_artifacts)

    return calls


@pytest.fixture()
def _event_dir(tmp_path, monkeypatch):
    """Redirect the daemon's data_dir_for to a tmp event dir.

    Patches ``daemon_mod.infra_paths.data_dir_for`` -- the binding the
    code under test actually resolves -- NOT ``sys.modules["infra.paths"]``.
    Under the conftest ``_restore_infra_modules`` fresh-per-test semantics
    an infra.* module that was not imported at collection time is popped
    at every teardown and re-imported fresh by the next test, while
    ``listener.daemon`` (not managed by the guard) persists holding the
    infra_paths object from the test where it was first imported. Patching
    the canonical module can therefore miss the daemon's binding; patching
    the daemon's own binding cannot. The redirect mkdirs like the real
    ``data_dir_for`` does (``shutil.copyfile`` needs the parent to exist).
    """
    import listener.daemon as daemon_mod

    event_dir = tmp_path / "data" / "frames" / "TEST_CAM" / "evt-rescue"

    def _redirect(cam: str, aid: str):
        d = tmp_path / "data" / "frames" / cam / aid
        d.mkdir(parents=True, exist_ok=True)
        return d

    monkeypatch.setattr(daemon_mod.infra_paths, "data_dir_for", _redirect)
    return event_dir


# ---------------------------------------------------------------------------
# Change 1 — the rescue result carries the crop paths
# ---------------------------------------------------------------------------


def test_rescue_result_carries_crop_paths(tmp_path, monkeypatch):
    """night_rescue() returns crop_a_path / crop_b_path / bbox in the dict.

    Real crop generation (crop_frame_to_bbox writes real PNGs next to the
    source frames); only the night check and VM1 are mocked. The crops
    exist on disk at verify time -- that is the invariant the delivery
    path (Change 1) and the audit persistence (Change 2) depend on.
    """
    monkeypatch.setenv("FARMSURV_NIGHT_RESCUE", "1")
    monkeypatch.setenv("FARMSURV_NIGHT_RESCUE_CONF_FLOOR", "0.50")
    monkeypatch.setattr(
        "infra.night_rescue.is_night_at_edt", lambda ts: True
    )
    monkeypatch.setattr(
        "infra.night_rescue._verify_class",
        lambda a, b: {"class": "person", "confidence": 0.7},
    )

    from infra.night_rescue import night_rescue

    frames = _make_frames(tmp_path, n=2)
    result = night_rescue(
        frames=frames,
        bboxes=[(40, 30, 80, 60)],
        camera_id="TEST_CAM",
        alert_id="evt-rescue-001",
        timestamp=_UTC_NIGHT,
    )

    assert result is not None, "rescue should succeed (person 0.7 >= 0.50 floor)"
    assert result["status"] == "ok"
    assert result["classification"] == "person"

    # Change 1: the crop paths ride in the result dict ...
    crop_a = result.get("crop_a_path")
    crop_b = result.get("crop_b_path")
    assert crop_a, f"crop_a_path missing from rescue dict: {sorted(result)}"
    assert crop_b, f"crop_b_path missing from rescue dict: {sorted(result)}"

    # ... and both crops already exist on disk at verify time.
    assert Path(crop_a).is_file(), f"crop_a not on disk: {crop_a}"
    assert Path(crop_b).is_file(), f"crop_b not on disk: {crop_b}"
    # Two frames -> two distinct crops (crop_b from frames[1]).
    assert crop_a != crop_b

    # The bbox used for the crops rides along (composite outline input).
    assert result.get("bbox") == (40, 30, 80, 60)


# ---------------------------------------------------------------------------
# Change 1 — the rescue alert builds artifacts and delivers
# ---------------------------------------------------------------------------


def test_rescue_alert_builds_artifacts_and_delivers(
    tmp_path, _stage_mocks, _event_dir
):
    """A rescue-shaped event through the real _run_pipeline produces a
    DELIVERED alert with its crops (AC3).

    Synthetic rescue-shaped gate_result (gate_verdict=None, carries
    crop_a_path / crop_b_path / bbox) -> the rescue delivery branch
    persists the crops under the event frame dir as crop_a.png /
    crop_b.png, renders composite.png, synthesizes the VM1 result from
    the rescue dict (VM1 is NOT re-run), and continues through the same
    downstream stages as a normal alert (cooldown, TG#1, VM2, match,
    TG#2/TG#3, final event write).
    """
    import listener.daemon as daemon_mod

    calls = _stage_mocks
    frames = _make_frames(tmp_path, n=4)
    crop_a = _write_png(tmp_path / "rescue" / "crop_a_src.png", (64, 48))
    crop_b = _write_png(tmp_path / "rescue" / "crop_b_src.png", (64, 48))

    gate_result = _rescue_gate_result(str(crop_a), str(crop_b))
    monkeypatch_stage_gate = pytest.MonkeyPatch()
    monkeypatch_stage_gate.setattr(
        daemon_mod, "_stage_gate", lambda *a, **k: gate_result
    )

    alert = _alert("evt-rescue", frames)
    try:
        result = daemon_mod._run_pipeline(dict(alert))
    finally:
        monkeypatch_stage_gate.undo()

    # Delivered, routed on the rescue class (not the webhook's "motion").
    assert result["status"] == "ok", f"expected delivered alert, got {result}"
    assert result["classification"] == "person"
    assert result.get("reason") != "no_crops"

    # AC3: crop_a.png + composite.png on disk in the event frame dir
    # (crop_b.png too -- the audit evidence shape).
    assert (_event_dir / "crop_a.png").is_file(), "crop_a.png not persisted"
    assert (_event_dir / "crop_b.png").is_file(), "crop_b.png not persisted"
    assert (_event_dir / "composite.png").is_file(), "composite.png not rendered"

    # Persisted crops are byte-identical copies of the rescue sources.
    assert (_event_dir / "crop_a.png").read_bytes() == crop_a.read_bytes()
    assert (_event_dir / "crop_b.png").read_bytes() == crop_b.read_bytes()

    # The rescue helper ran (real persistence + composite), and the NORMAL
    # verdict-based artifact prep did NOT (gate_verdict is None).
    assert len(calls["rescue_artifacts"]) == 1
    assert calls["prepare_artifacts"] == []

    # VM1 was NOT re-run -- the rescue dict carries the VM1 answer.
    assert calls["vm1"] == [], "VM1 must not re-run on the rescue path"

    # TG#1 built with the rendered composite; the rescue classification
    # rides in the synthesized VM1 result.
    assert len(calls["tg1"]) == 1
    tg1 = calls["tg1"][0]
    assert tg1["composite"] == str(_event_dir / "composite.png")
    assert tg1["vm1_result"]["class"] == "person"
    assert tg1["vm1_result"]["confidence"] == 0.7

    # TG#2 received real (non-None) crop paths -- the persisted event-dir
    # copies, null-safe (the e28f1fe Path() crash class).
    assert len(calls["tg2"]) == 1
    tg2_a, tg2_b = calls["tg2"][0]
    assert None not in (tg2_a, tg2_b)
    assert Path(tg2_a).is_file() and Path(tg2_b).is_file()

    # Downstream stages ran on the rescue crops; the alert is recorded as
    # delivered (final event write, NOT dropped).
    assert len(calls["vm2"]) == 1
    assert Path(calls["vm2"][0][1]).is_file()  # VM2 got a real crop path
    assert len(calls["match"]) == 1
    assert len(calls["tg3"]) == 1
    assert any(e["dropped"] is None for e in calls["events"]), (
        f"final event must be written undropped: {calls['events']}"
    )
    assert calls["records"], "_record_alert_run must fire (health funnel)"
    assert calls["suppress"] == [], "delivered rescue must not count as suppression"


# ---------------------------------------------------------------------------
# Change 2 — suppressed rescues persist their crops (audit evidence)
# ---------------------------------------------------------------------------


def test_suppressed_rescue_persists_crops(tmp_path, monkeypatch, _event_dir):
    """A US-114a-suppressed (flare_suspect) rescue persists its crops.

    Runs the REAL _stage_gate: real gate verdict (classification=none),
    real night_rescue crop generation (real PNGs), real corroboration
    call site -- only the corroboration DECISION is mocked to False
    (suppress). Suppression semantics are UNCHANGED (operator decision
    2026-12-17): the alert still drops. The crops are persisted under
    the event frame dir anyway -- this is the evidence base for the
    vehicle-suppression (flare audit) review.
    """
    import listener.daemon as daemon_mod
    from infra.gate import GateVerdict

    # US-114a: suppress (flare_suspect). Semantics unchanged -- this test
    # proves the PERSISTENCE side only. Patch the daemon's OWN module
    # binding (fresh-per-test identity: see _event_dir docstring).
    monkeypatch.setattr(
        daemon_mod.night_corroborate, "night_corroborate",
        lambda *a, **k: False,
    )

    # Real gate verdict: classification=none (is_none() -> rescue branch),
    # one motion bbox available.
    verdict = GateVerdict(
        classification="none",
        class_label=None,
        confidence=0.0,
        top_class="none",
        top_confidence=0.0,
        bbox_a=(40, 30, 80, 60),
        bbox_b=None,
        reason="no_class",
    )
    monkeypatch.setattr("infra.gate.run", lambda **kwargs: verdict)

    # Real night_rescue: real crops off real frames; VM1 says vehicle 0.7.
    monkeypatch.setenv("FARMSURV_NIGHT_RESCUE", "1")
    monkeypatch.setenv("FARMSURV_NIGHT_RESCUE_CONF_FLOOR", "0.50")
    monkeypatch.setattr(
        "infra.night_rescue.is_night_at_edt", lambda ts: True
    )
    monkeypatch.setattr(
        "infra.night_rescue._verify_class",
        lambda a, b: {"class": "vehicle", "confidence": 0.7},
    )

    frames = _make_frames(tmp_path, n=2)
    gate_result = daemon_mod._stage_gate(
        frames, "TEST_CAM", "evt-rescue", _UTC_NIGHT
    )

    # Suppression semantics UNCHANGED: still a flare_suspect drop.
    assert gate_result["status"] == "dropped"
    assert gate_result["reason"] == "flare_suspect"

    # Change 2: the suppressed rescue's crops are persisted under the
    # event frame dir with the canonical names (audit evidence).
    assert (_event_dir / "crop_a.png").is_file(), (
        "suppressed rescue did not persist crop_a.png"
    )
    assert (_event_dir / "crop_b.png").is_file(), (
        "suppressed rescue did not persist crop_b.png"
    )


# ---------------------------------------------------------------------------
# Regression — the normal alert path is unaffected
# ---------------------------------------------------------------------------


def test_normal_alert_path_unaffected(tmp_path, _stage_mocks, monkeypatch):
    """A normal gate-classified alert takes the verdict path, unchanged.

    Same stage mocks as the rescue tests. The gate produced a verdict
    with crops -> _min_subject_floor_gate + stage_prepare_artifacts +
    VM1 + the single-crop guard all behave exactly as before the card:
    the rescue artifact helper is NEVER invoked, VM1 runs once, and the
    alert is delivered.
    """
    import listener.daemon as daemon_mod
    from infra.gate import GateVerdict

    calls = _stage_mocks
    frames = _make_frames(tmp_path, n=4)

    verdict = GateVerdict(
        classification="vehicle",
        class_label="car",
        confidence=0.9,
        top_class="car",
        top_confidence=0.9,
        crop_bbox_a=(200, 150, 256, 192),  # >= MIN_SUBJECT_PX default 160
        crop_bbox_b=(210, 160, 256, 192),
        bbox_a=(200, 150, 256, 192),
        bbox_b=(210, 160, 256, 192),
        reason="high_conf_vehicle",
    )
    gate_result = {
        "status": "ok",
        "gate_verdict": verdict,
        "gsum": {
            "classification": "vehicle",
            "class_label": "car",
            "confidence": 0.9,
            "reason": "high_conf_vehicle",
        },
    }
    monkeypatch.setattr(daemon_mod, "_stage_gate", lambda *a, **k: gate_result)

    artifacts = {
        "crop_a_path": str(_write_png(tmp_path / "norm" / "crop_a.png", (64, 48))),
        "crop_b_path": str(_write_png(tmp_path / "norm" / "crop_b.png", (64, 48))),
        "composite_path": str(_write_png(tmp_path / "norm" / "composite.png", (64, 48))),
    }
    # The fixture's stage_prepare_artifacts recorder returns whatever the
    # test configures here (real artifact paths for the normal path).
    calls["prepare_artifacts_result"] = artifacts

    alert = _alert("evt-normal", frames)
    result = daemon_mod._run_pipeline(dict(alert))

    assert result["status"] == "ok"
    assert result["classification"] == "vehicle"

    # Verdict path: normal artifact prep ran, rescue helper did NOT.
    assert len(calls["prepare_artifacts"]) == 1
    assert calls["rescue_artifacts"] == []

    # VM1 ran exactly once (normal path re-runs nothing -- it IS the run).
    assert len(calls["vm1"]) == 1
    assert calls["vm1"][0] == (artifacts["crop_a_path"], artifacts["crop_b_path"])

    # TG#1 got the verdict + normal composite; full downstream ran.
    assert len(calls["tg1"]) == 1
    assert calls["tg1"][0]["verdict"] is verdict
    assert calls["tg1"][0]["composite"] == artifacts["composite_path"]
    assert len(calls["vm2"]) == 1
    assert len(calls["match"]) == 1
    assert len(calls["tg3"]) == 1
    assert any(e["dropped"] is None for e in calls["events"])
    assert calls["records"]