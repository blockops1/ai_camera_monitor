"""
night_rescue.py — VM1 night-time no_class rescue (US-111a).

STATUS: new (US-111a, 2026-10-18)
THREAD SAFETY: single-threaded, no shared mutable state
IMPORT ORDER: stdlib -> third-party -> local (infra.)

INPUTS:
    - env vars: FARMSURV_NIGHT_RESCUE (0|1), FARMSURV_NIGHT_RESCUE_CONF_FLOOR,
      FARMSURV_NIGHT_RESCUE_GEOM_CHECK (0|1, default 1),
      FARMSURV_NIGHT_RESCUE_GEOM_MAX_FRAC (float, default 0.50),
      FARMSURV_NIGHT_RESCUE_VM1_SAMPLES (int 1..5, default 3, US-135)
    - frames: list[str] paths to frame images
    - bboxes: list[tuple] from motion gate / YOLO
    - camera_id: str
    - alert_id: str
    - timestamp: tz-aware UTC datetime

OUTPUTS:
    - night_rescue() -> dict | None
      Rescue dict with classification info, crop paths (crop_a_path /
      crop_b_path -- the generated crops, already on disk at verify time)
      and the bbox used (bbox), or None (drop path). The daemon consumes
      the crop paths + bbox to persist the crops under the event frame
      dir and build the delivery artifacts (card t_6ca909a5).

DOES NOT DO:
    - Gate classification (caller decides)
    - Crop generation (delegates to frame_diff.crop_frame_to_bbox)
    - Night window computation (delegates to time_of_day.is_night_at_edt)

CALLED BY:
    - listener/daemon.py _stage_gate (gate_verdict.is_none() branch)

CALLS INTO:
    - infra.frame_diff.crop_frame_to_bbox
    - infra.vision_analyzer.verify_class
    - infra.time_of_day.is_night_at_edt
"""
from __future__ import annotations

import logging
import os
import statistics
from collections import Counter
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from datetime import datetime

from PIL import Image

from infra.frame_diff import crop_frame_to_bbox as _crop_frame_to_bbox
from infra.time_of_day import is_night_at_edt
from infra.vision_analyzer import verify_class as _verify_class

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Env helpers (read at CALL time, not import time — pattern: frame_diff ~136)
# ---------------------------------------------------------------------------


def rescue_enabled() -> bool:
    """Read FARMSURV_NIGHT_RESCUE at call time.

    1 = ON (apply night rescue on gate-dropped alerts).
    0 = OFF (byte-identical drop path, pre-change behavior).

    Returns:
        True if night rescue is enabled, False otherwise.
    """
    raw = os.environ.get("FARMSURV_NIGHT_RESCUE", "0")
    return raw.strip().lower() in ("1", "on", "true")


def conf_floor() -> float:
    """Read FARMSURV_NIGHT_RESCUE_CONF_FLOOR at call time.

    Default 0.50. Minimum confidence for a rescue match.

    Returns:
        Confidence floor (float).
    """
    raw = os.environ.get("FARMSURV_NIGHT_RESCUE_CONF_FLOOR", "0.50")
    try:
        return float(raw.strip())
    except ValueError:
        return 0.50


def geom_check_enabled() -> bool:
    """Read FARMSURV_NIGHT_RESCUE_GEOM_CHECK at call time (US-134).

    1 = ON (drop rescues whose motion bbox exceeds the frame fraction cap).
    0 = OFF (kill switch -- geometry guard skipped).

    Returns:
        True if the geometry guard is enabled, False otherwise.
    """
    raw = os.environ.get("FARMSURV_NIGHT_RESCUE_GEOM_CHECK", "1")
    return raw.strip().lower() in ("1", "on", "true")


def geom_max_frac() -> float:
    """Read FARMSURV_NIGHT_RESCUE_GEOM_MAX_FRAC at call time (US-134).

    Default 0.50 (strict > drops: exactly 50% is NOT dropped).
    Bad value falls back to 0.50.

    Returns:
        Maximum allowed bbox width/height fraction of the frame (float).
    """
    raw = os.environ.get("FARMSURV_NIGHT_RESCUE_GEOM_MAX_FRAC", "0.50")
    try:
        return float(raw.strip())
    except ValueError:
        return 0.50


def vm1_samples() -> int:
    """Read FARMSURV_NIGHT_RESCUE_VM1_SAMPLES at call time (US-135).

    Number of sequential VM1 calls per night-rescue attempt. Default 3
    (Frigate-style median-of-3 score filter). Clamped to 1..5; bad value
    falls back to 3. samples=1 = legacy single-call behavior.

    Returns:
        Sample count (int in 1..5).
    """
    raw = os.environ.get("FARMSURV_NIGHT_RESCUE_VM1_SAMPLES", "3")
    try:
        n = int(raw.strip())
    except (AttributeError, ValueError):
        return 3
    if n < 1:
        return 1
    if n > 5:
        return 5
    return n


# ---------------------------------------------------------------------------
# Core API
# ---------------------------------------------------------------------------

_NIGHT_RESCUE_CLASSES = frozenset({"vehicle", "person", "animal"})

# VM1 schema enum is definite/likely/unsure (US-131). Legacy aliases kept so
# older mock/response shapes still map.
_CONF_MAP = {
    "definite": 1.0,
    "likely": 0.7,
    "unsure": 0.3,
    "unlikely": 0.0,
    "possible": 0.3,
    "very_likely": 0.9,
}


def night_rescue(
    frames: list[str],
    bboxes: list[tuple[int, int, int, int]],
    camera_id: str,
    alert_id: str,
    timestamp: datetime,
) -> dict | None:
    """Try VM1 rescue for a gate-dropped alert during night hours.

    Guard: enabled AND is_night_at_edt(timestamp) AND usable bbox in bboxes.

    If all guards pass, crops the best bbox via frame_diff, calls verify_class,
    and checks class+confidence against the floor.

    Args:
        frames: Frame file paths.
        bboxes: List of (x, y, w, h) motion bboxes.
        camera_id: Camera identifier.
        alert_id: Alert UUID.
        timestamp: UTC datetime from the webhook.

    Returns:
        Rescue dict on success, None on failure (never raises).
    """
    # Guard 1: feature flag
    if not rescue_enabled():
        return None

    # Guard 2: night check
    if not is_night_at_edt(timestamp):
        return None

    # Guard 3: usable bbox
    if not bboxes:
        return None

    # Pick the largest bbox (same heuristic as cross-diff pick_best_bbox)
    best_bbox = max(bboxes, key=lambda b: b[2] * b[3])

    frame_path = frames[0] if frames else None
    if not frame_path:
        return None

    # Guard 4 (US-134): geometry guard -- a motion bbox wider or taller than
    # the frame fraction cap (default 0.50) is a light sweep, not a subject.
    # Strict >: exactly 50% is NOT dropped. Unreadable frame -> skip check.
    if geom_check_enabled():
        try:
            with Image.open(frame_path) as _img:
                fw, fh = _img.size
        except (OSError, ValueError):
            fw = fh = 0
        if fw > 0 and fh > 0:
            bx, by, bw, bh = best_bbox
            frac = geom_max_frac()
            w_frac = bw / fw
            h_frac = bh / fh
            if w_frac > frac or h_frac > frac:
                log.info(
                    f"night_rescue_geom_drop alert_id={alert_id} camera={camera_id} "
                    f"bbox=({bx},{by},{bw},{bh}) w_frac={w_frac:.3f} "
                    f"h_frac={h_frac:.3f} reason=light_sweep"
                )
                return None

    # Generate crops
    crop_a = _crop_frame_to_bbox(frame_path, best_bbox)
    if crop_a is None:
        return None

    crop_b: str | None = None
    if len(frames) > 1:
        crop_b = _crop_frame_to_bbox(frames[1], best_bbox)

    # If crop_b is None (failed or no second frame), pass crop_a as both.
    if crop_b is None:
        crop_b = crop_a

    # Verify with VM1 -- median-of-N sampling (US-135, Frigate-style filter).
    # N sequential calls; samples=1 is the legacy single-call behavior.
    n_samples = vm1_samples()
    sample_classes: list[str] = []
    sample_confs: list[float] = []
    for _ in range(n_samples):
        try:
            result = _verify_class(crop_a, crop_b)
        except Exception:
            log.warning(
                f"night_rescue_error: verify_class failed for alert_id={alert_id} "
                f"camera={camera_id}"
            )
            return None

        cls = result.get("class", "")
        raw_conf = result.get("confidence", 0.0)

        # Handle enum-string confidence from VM1 schema ("likely" → float)
        if isinstance(raw_conf, str):
            conf = _CONF_MAP.get(raw_conf.strip().lower(), 0.0)
        else:
            try:
                conf = float(raw_conf)
            except (TypeError, ValueError):
                return None

        sample_classes.append(cls)
        sample_confs.append(conf)

    # Majority class across samples; tie -> no rescue.
    counts = Counter(sample_classes)
    top = counts.most_common()
    if len(top) > 1 and top[0][1] == top[1][1]:
        log.info(
            f"night_rescue_vm1_tie alert_id={alert_id} camera={camera_id} "
            f"classes={sample_classes} confs={sample_confs} reason=class_tie"
        )
        return None

    classification = top[0][0]
    confidence = statistics.median(sample_confs)
    floor = conf_floor()

    log.info(
        f"night_rescue_vm1_sample alert_id={alert_id} camera={camera_id} "
        f"n={n_samples} classes={sample_classes} confs={sample_confs} "
        f"majority={classification} median={confidence:.3f} floor={floor}"
    )

    if classification in _NIGHT_RESCUE_CLASSES and confidence >= floor:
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
            # Card t_6ca909a5 (Change 1): carry the generated crop paths +
            # the bbox used, so listener/daemon.py can persist the crops
            # under the event frame dir (Change 2 -- audit evidence, also
            # for US-114a-suppressed rescues), render the composite, and
            # deliver the rescue alert through the normal downstream path.
            # Both crops already exist on disk at verify time (crop_b is
            # crop_a duplicated when no second frame produced a crop --
            # lines 141-143 above).
            "crop_a_path": crop_a,
            "crop_b_path": crop_b,
            "bbox": best_bbox,
        }

    return None
