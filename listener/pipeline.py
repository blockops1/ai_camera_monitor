"""
pipeline.py — Stages 1-13 of the 13-stage linear alert pipeline.

STATUS: stable
THREAD SAFETY: single-threaded

INPUTS:
    - alert: dict (required) — webhook alert payload

OUTPUTS:
    - return dict: {status, camera_id, classification, frames, gate,
                     vm1_result, tg1, vm2_result, tg2, match_result, tg3}
PUBLIC API:
    stage_load_frames(alert) -> list[str]
    stage_cooldown_check(camera_id, classification) -> dict
    stage_prepare_artifacts(gate_verdict, camera_id, alert_id) -> dict
    stage_verify_class_vm1(crop_a_path, crop_b_path) -> dict
    stage_build_tg1(gate_verdict, vm1_result, ..., alert) -> dict
    stage_detail_class_vm2(mode, crop_a_path, crop_b_path) -> dict
    stage_build_tg2(mode, vm2_result, ..., alert) -> dict
    stage_perform_match(mode, vm2_result) -> dict
    stage_build_tg3(mode, match_result, ..., alert) -> dict

DOES NOT DO:
    - Send Telegram messages (transport handled by listener)
    - Severity scoring (no severity fields in pipeline)
    - Per-class dispatch (single linear flow; mode dispatch in detail_class)
CALLS INTO:
    - infra.alert_artifacts: prepare_alert_artifacts() for crops + composite
    - infra.gate: run_gate() for YOLO motion gate
    - infra.pipeline_cooldown: should_suppress(), record_hit()
    - infra.vision_analyzer: verify_class(), detail_class()
    - infra.vehicle_prompt: normalize_vehicle_vm2_output() for badge->make
      promotion before scored matching (R-106)
    - infra.paths: VEHICLE_KNOWN_FILE for candidates
    - telegram_formatter.alert: build_alert_message() for TG#1
    - telegram_formatter.detail: build_detail_message() for TG#2
    - telegram_formatter.match_alert: build_match_message() for TG#3
    - vehicle_matcher: match_vehicle() for vehicle matching
    - animal_matcher: match_animal() for animal matching (stub until US-045d)
    - infra.animal_embedder: embed_image() for MegaDescriptor Tier-2 embeddings
      (US-045d wiring: embed_image → cosine vs enrolled animals)
"""

from __future__ import annotations

import concurrent.futures
import json
import logging
import time
from pathlib import Path

from animal_matcher.match import match_animal
from infra.alert_artifacts import prepare_alert_artifacts
from infra.alert_overrides_baseline import _apply_distant_vehicle_baseline_override
from infra.gate import GateVerdict
from infra.paths import PERSON_KNOWN_FILE, VEHICLE_KNOWN_FILE, data_dir_for
from infra.pipeline_cooldown import should_suppress
from infra.person_prompt import normalize_person_vm2_output
from infra.vehicle_prompt import normalize_vehicle_vm2_output
from infra.vision_analyzer import detail_class, verify_class
from person_matcher.match import match_person
from telegram_formatter.alert import build_alert_message
from telegram_formatter.detail import build_detail_message
from telegram_formatter.match_alert import build_match_message
from vehicle_matcher import match_vehicle

log = logging.getLogger(__name__)


def _load_candidates() -> list[dict]:
    """Load known-vehicle candidates from disk. Returns empty list on miss.

    Supports two formats:
    - Wrapper format: {"_anonymization_note": "...", "entries": [...]} (current US-018e)
    - Legacy format: [...]  (pre-US-018e plain list)
    """
    p = Path(VEHICLE_KNOWN_FILE)
    if not p.is_file():
        return []
    try:
        data = json.loads(p.read_text())
    except (json.JSONDecodeError, OSError):
        return []
    # Unwrap if format is {entries: [...]}
    if isinstance(data, dict) and "entries" in data:
        return data["entries"]
    if isinstance(data, list):
        return data
    return []


def _load_person_candidates() -> list[dict]:
    """Load known-person candidates from disk. Returns empty list on miss.

    Same wrapper/legacy format as _load_candidates.
    """
    p = Path(PERSON_KNOWN_FILE)
    if not p.is_file():
        return []
    try:
        data = json.loads(p.read_text())
    except (json.JSONDecodeError, OSError):
        return []
    if isinstance(data, dict) and "entries" in data:
        return data["entries"]
    if isinstance(data, list):
        return data
    return []


# ---------------------------------------------------------------------------
# Stage functions (1-10)
# ---------------------------------------------------------------------------

class NoFramesCapturedError(RuntimeError):
    """Raised when the capture future resolves (or the alert has no frames)
    but the final frame list is empty.

    This is an EXPECTED suppression (reader-not-subscribed / no frames), not
    a fault. The daemon catches it and logs at INFO with token
    ``suppress_unverified`` (R-107) instead of ERROR.
    """


def _load_frames_with_retry(frame_future) -> list[str]:
    """Wait on ``frame_future``, retrying the ring read ONCE on TimeoutError.

    The first wait uses the original 10.0 s timeout; on
    ``concurrent.futures.TimeoutError`` we retry ONCE with a bounded shorter
    second wait (half the first). The reader keeps several seconds of ring
    history, so late frames normally still land on the retry. On final
    failure we re-raise the ORIGINAL TimeoutError unchanged so the drop path
    is unchanged.
    """
    first_timeout = 10.0
    try:
        return frame_future.result(timeout=first_timeout)
    except concurrent.futures.TimeoutError as first_err:
        try:
            return frame_future.result(timeout=first_timeout / 2)
        except concurrent.futures.TimeoutError:
            raise first_err


def stage_load_frames(alert: dict) -> list[str]:
    """Stage 3: load frames from the alert payload.

    Waits on ``frame_future`` (if present) for the capture thread to finish,
    retrying the ring read ONCE on a bounded shorter second wait (R-107: the
    reader keeps several seconds of ring history, so late frames normally land
    on the retry).  Raises ``NoFramesCapturedError`` (an expected suppression,
    not a fault) if the final list is empty.  Re-raises the original
    ``concurrent.futures.TimeoutError`` unchanged if the future times out on
    both attempts.
    """
    camera_id = alert.get("camera_id", "unknown")
    alert_id = alert.get("id", "unknown")
    frame_future = alert.get("frame_future")
    if frame_future is not None:
        frames = _load_frames_with_retry(frame_future)
    else:
        frames = list(alert.get("frames", []))
    if not frames:
        raise NoFramesCapturedError(
            f"no frames captured from camera {camera_id}, refusing to process alert {alert_id}"
        )
    return frames


def stage_cooldown_check(
    camera_id: str,
    classification: str,
) -> dict:
    """Stage 7a: cooldown check after gate, before cascade1 VM1.

    Returns a 'dropped' dict if suppressed, else a 'proceed' marker.
    """
    if should_suppress(camera_id, classification, time.monotonic()):
        log.info(
            f"pipeline: dropped alert_id={camera_id} "
            f"camera={camera_id} classification={classification} "
            f"reason=cooldown_active"
        )
        return {
            "status": "dropped",
            "reason": "cooldown_active",
            "classification": classification,
        }
    return {"status": "proceed"}


def stage_prepare_artifacts(
    gate_verdict: GateVerdict,
    camera_id: str,
    alert_id: str,
) -> dict:
    """Stage 8: prepare alert artifacts (crops + composite).

    Returns a dict with crop_a_path, crop_b_path, composite_path keys.
    """
    output_dir = str(data_dir_for(camera_id, alert_id))
    artifacts = prepare_alert_artifacts(
        gate_verdict=gate_verdict,
        output_dir=output_dir,
    )
    return {
        "crop_a_path": artifacts.crop_a_path,
        "crop_b_path": artifacts.crop_b_path,
        "composite_path": artifacts.composite_path,
    }


def stage_verify_class_vm1(
    crop_a_path: str,
    crop_b_path: str,
) -> dict:
    """Stage 9: verify_class on crop paths.

    Returns the VM1 result dict.
    """
    return verify_class(crop_a_path, crop_b_path)


def stage_build_tg1(
    gate_verdict: GateVerdict,
    vm1_result: dict,
    crop_a_path: str,
    crop_b_path: str,
    composite_path: str | None,
    camera_label: str,
    alert: dict,
) -> dict:
    """Stage 10: build TG#1 alert message.

    Reconstructs an AlertArtifacts object from the path pieces and
    passes everything to the TG#1 formatter.
    """
    from infra.alert_artifacts import AlertArtifacts

    artifacts = AlertArtifacts(
        crop_a_path=crop_a_path,
        crop_b_path=crop_b_path,
        composite_path=composite_path,
    )
    return build_alert_message(
        verdict=gate_verdict,
        vm1_result=vm1_result,
        artifacts=artifacts,
        camera_label=camera_label,
        alert=alert,
    )


def stage_detail_class_vm2(
    mode: str,
    crop_a_path: str,
    crop_b_path: str,
) -> dict:
    """Stage 10b: detail_class (VM2) — mode from vm1_result["class"].

    Returns the VM2 result dict.
    """
    return detail_class(mode, crop_a_path, crop_b_path)


def stage_build_tg2(
    mode: str,
    vm2_result: dict,
    crop_a_path: str,
    crop_b_path: str,
    camera_label: str,
    alert: dict,
) -> dict:
    """Stage 11: build TG#2 detail message."""
    return build_detail_message(
        mode,
        vm2_result,
        Path(crop_a_path),
        Path(crop_b_path),
        camera_label=camera_label,
        alert=alert,
    )


def stage_perform_match(
    mode: str,
    vm2_result: dict,
    camera_label: str = "",
    crop_a_path: str = "",
) -> dict:
    """Stage 12: per-class vehicle/person/animal match.

    crop_a_path (2026-12-03 fix): the alert's crop-A file path. VM2
    results NEVER contain a crop_a_path key, so the animal branch must not
    read it from vm2_result (it always got "" -> embedder failure ->
    Finnegan-class animals could never be named), and the person branch
    needs it to enable CLIP cosine Tier-2 (without it only text tag /
    Jaccard matching ever ran).

    Returns the match result dict.
    """
    if mode == "vehicle":
        candidates = _load_candidates()
        # R-106: promote a readable badge to make before scoring so the
        # make passes can fire (alert 79d6e6cf: badge=YANMAR, make=null,
        # matched=False). The raw model output is preserved in event.json;
        # the normalizer returns a new dict and never mutates its input.
        vm2_result = normalize_vehicle_vm2_output(vm2_result)
        return match_vehicle(vm2_result, candidates)
    elif mode == "person":
        candidates = _load_person_candidates()
        # Derive flat identity_markers from the raw VM2 signature/attributes
        # (schema emits none; ruling-B tag support needs them).
        vm2_result = normalize_person_vm2_output(vm2_result)
        return match_person(vm2_result, candidates, crop_path=crop_a_path)
    elif mode == "animal":
        return match_animal(crop_a_path)
    return {"matched": False}


def stage_build_tg3(
    mode: str,
    match_result: dict,
    vm2_result: dict,
    crop_a_path: str,
    crop_b_path: str,
    camera_label: str,
    alert: dict,
) -> dict:
    """Stage 13: build TG#3 match message.

    Returns the tg3 dict. The send_match_alert responsibility has been
    moved to daemon.py (per-stage dispatch, US-050b).

    Args:
        mode: VM1 classification ('vehicle', 'person', 'animal').
        match_result: Match result dict from stage_perform_match.
        vm2_result: VM2 detail output.
        crop_a_path: Path to crop A image.
        crop_b_path: Path to crop B image.
        camera_label: Human-readable camera name.
        alert: Parent alert dict.

    Returns:
        Telegram-ready message dict with 'caption' and 'photos' keys.
    """
    if mode not in ("vehicle", "person", "animal"):
        return {}

    return build_match_message(
        match_result,
        vm2_result,
        camera_label=camera_label,
        alert=alert,
        classification=mode,
    )


def stage_apply_baseline_override(
    alert: dict,
    vision_result: dict,
    camera_name: str,
    dt,  # datetime — accepted for signature compatibility
) -> dict:
    """Stage 13b: apply distant-vehicle baseline override to the alert.

    Demotes threat_level 1 -> 0 for distant-vehicle sightings on scoped
    cameras during off-hours. Runs after TG#3 build but before the final
    result dict is returned.

    Args:
        alert: Mutable alert dict with 'threat_level' key.
        vision_result: Dict with 'top_class' and 'scene_description'.
        camera_name: Camera identifier to check against the env list.
        dt: UTC datetime (unused — signature compatibility).

    Returns:
        The alert dict (possibly modified with threat_level demoted).
    """
    return _apply_distant_vehicle_baseline_override(
        alert, vision_result, camera_name, dt
    )
