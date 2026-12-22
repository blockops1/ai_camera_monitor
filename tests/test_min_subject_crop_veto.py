"""
test_min_subject_crop_veto.py — unit tests for the R-103 suppression gates
in listener/daemon.py: MIN_SUBJECT_PX floor + VLM_CROP_VETO.

Two gates, both env-driven, both dropping an alert before Telegram send:

  1. MIN_SUBJECT_PX — drop when ALL motion-gate crop bboxes have
     max(w, h) < MIN_SUBJECT_PX (default 160; 0 = OFF). Kills tiny-crop
     VLM hallucinations (incident 3be6adc6: 96x128 / 96x96 crops, vm1
     "zebra" from IR grass stripes).
  2. VLM_CROP_VETO — drop when vm2 returns better_crop == "neither" (the
     crops are abstract noise) AND no enrolled identity matched. Any
     matched identity overrides the veto (default ON; 0 = OFF).

AC3 scenarios:
  - 96px-only bboxes -> drop reason=sub_too_small
  - 200px bbox -> pass
  - MIN_SUBJECT_PX=0 -> 96px passes
  - vm2 neither + no match -> drop reason=crop_veto
  - vm2 neither + matched id -> pass
  - VLM_CROP_VETO=0 -> pass

AC3 (run from the repo root):
    .venv/bin/python -m pytest tests/test_min_subject_crop_veto.py -q --no-header
"""
from __future__ import annotations

import pytest

from infra.gate import GateVerdict


@pytest.fixture()
def _clear_r103_env(monkeypatch):
    """Ensure both R-103 env vars are unset for each test (deterministic).

    conftest's load_dotenv() may have loaded operator values from .env;
    clearing here makes each test independent of the ambient environment.
    """
    monkeypatch.delenv("MIN_SUBJECT_PX", raising=False)
    monkeypatch.delenv("VLM_CROP_VETO", raising=False)


def _gate(*bboxes) -> GateVerdict:
    """Build a GateVerdict with the given crop bboxes (0, 1, or 2).

    Only crop_bbox_a / crop_bbox_b are consumed by the floor gate, so a
    minimal GateVerdict is a valid stand-in for a real gate result.
    """
    return GateVerdict(
        classification="animal",
        class_label="zebra",
        confidence=0.79,
        top_class="zebra",
        top_confidence=0.79,
        crop_bbox_a=bboxes[0] if len(bboxes) > 0 else None,
        crop_bbox_b=bboxes[1] if len(bboxes) > 1 else None,
    )


# ---------------------------------------------------------------------------
# MIN_SUBJECT_PX floor
# ---------------------------------------------------------------------------


def test_min_subject_96px_drops(_clear_r103_env, monkeypatch):
    """96x128 + 96x96 crops, floor 160 -> drop sub_too_small (incident 3be6adc6)."""
    monkeypatch.setenv("MIN_SUBJECT_PX", "160")
    from listener.daemon import _min_subject_floor_gate

    gv = _gate((0, 0, 96, 128), (0, 0, 96, 96))
    assert _min_subject_floor_gate(gv) == "sub_too_small"


def test_min_subject_200px_passes(_clear_r103_env, monkeypatch):
    """A 200px crop (max dim >= 160) -> pass (not ALL crops too small)."""
    monkeypatch.setenv("MIN_SUBJECT_PX", "160")
    from listener.daemon import _min_subject_floor_gate

    gv = _gate((0, 0, 200, 150))
    assert _min_subject_floor_gate(gv) is None


def test_min_subject_zero_disables(_clear_r103_env, monkeypatch):
    """MIN_SUBJECT_PX=0 -> floor disabled, 96px crops pass."""
    monkeypatch.setenv("MIN_SUBJECT_PX", "0")
    from listener.daemon import _min_subject_floor_gate

    gv = _gate((0, 0, 96, 128), (0, 0, 96, 96))
    assert _min_subject_floor_gate(gv) is None


def test_min_subject_default_160(_clear_r103_env):
    """Unset MIN_SUBJECT_PX -> defaults to 160."""
    from listener.daemon import _read_min_subject_px

    assert _read_min_subject_px() == 160


def test_min_subject_no_crops_passes(_clear_r103_env, monkeypatch):
    """No crops (both None) -> floor passes (no subject to judge)."""
    monkeypatch.setenv("MIN_SUBJECT_PX", "160")
    from listener.daemon import _min_subject_floor_gate

    gv = _gate()
    assert _min_subject_floor_gate(gv) is None


# ---------------------------------------------------------------------------
# VLM_CROP_VETO
# ---------------------------------------------------------------------------


def test_crop_veto_neither_no_match_drops(_clear_r103_env, monkeypatch):
    """vm2 better_crop=neither + no match, veto ON -> drop crop_veto."""
    monkeypatch.setenv("VLM_CROP_VETO", "1")
    from listener.daemon import _crop_veto_gate

    vm2 = {"better_crop": "neither"}
    match = {"matched": False}
    assert _crop_veto_gate(vm2, match) == "crop_veto"


def test_crop_veto_neither_matched_passes(_clear_r103_env, monkeypatch):
    """vm2 neither + matched enrolled id -> veto overridden (pass)."""
    monkeypatch.setenv("VLM_CROP_VETO", "1")
    from listener.daemon import _crop_veto_gate

    vm2 = {"better_crop": "neither"}
    match = {"matched": True, "id": "truck-01", "score": 0.82}
    assert _crop_veto_gate(vm2, match) is None


def test_crop_veto_off_passes(_clear_r103_env, monkeypatch):
    """VLM_CROP_VETO=0 -> veto disabled, neither + no-match passes."""
    monkeypatch.setenv("VLM_CROP_VETO", "0")
    from listener.daemon import _crop_veto_gate

    vm2 = {"better_crop": "neither"}
    match = {"matched": False}
    assert _crop_veto_gate(vm2, match) is None


def test_crop_veto_default_on(_clear_r103_env):
    """Unset VLM_CROP_VETO -> defaults ON (True)."""
    from listener.daemon import _read_vlm_crop_veto

    assert _read_vlm_crop_veto() is True


def test_crop_veto_better_crop_a_not_vetoed(_clear_r103_env, monkeypatch):
    """vm2 better_crop=crop_a (not 'neither') -> no veto even with no match."""
    monkeypatch.setenv("VLM_CROP_VETO", "1")
    from listener.daemon import _crop_veto_gate

    vm2 = {"better_crop": "crop_a"}
    match = {"matched": False}
    assert _crop_veto_gate(vm2, match) is None
