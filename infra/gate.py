"""motion_gate_pipeline — pre-Qwen motion gate using YOLOv8n ONNX classifier.

STATUS: provisional (Phase 6B.107 §11.37, 2026-08-23; Phase 6B.109 §11.39 v2 fixes 2026-08-24;
        Phase 6B.137 §11.59 catchall-when-no-vehicle fix 2026-08-27;
        Phase 6B.144 §11.66 YOLO-tighten revert + pairwise diff image 2026-08-27;
        Phase 6B.169 §11.93 crop source-frame fix 2026-08-31;
        Phase 6B.170 vision-confidence floor 2026-09-01;
        US-073c gate-drop WARNING + JSONL logging + rate-limit 2026-09-23;
        Phase 6B.174 gatekeeper offset shift +4s 2026-09-01;
        Phase 6B.175 (reverted 2026-09-13): single-bbox invariant restored;
        Phase 6B.181 (2026-09-13): crop uses diff bbox — 10% per-side pad +
        round UP to mult of 32 — so YOLO's internal pad-to-mult-32 is a
        no-op (zero black bars). Green box on composite = exact region
        sent to Qwen; R-102 (2026-10-31): OSD-region masking — zeros the
        camera's OSD zones (config/osd_masks.json) before the per-frame diff
        so the ticking clock can no longer trigger motion.)
THREAD SAFETY: single-threaded (one alert at a time, no shared state)
INPUTS:
  - 4 frame paths (from persistent RTSP buffer via listener.py)
  - camera name (for per-camera threshold lookup)
  - paths.alert_id, paths.output_dir
  - env var MOTION_GATE_V2 (opt-in: enables V2 fallback + tighter routing)
  - config/osd_masks.json (optional) — per-camera normalized OSD rects to zero
    before the per-frame diff (R-102); missing file / no entry = no-op
OUTPUTS:
  - GateVerdict dataclass (classification, class_label, confidence, crop paths,
    bboxes, raw verdicts, reason, top_class, top_confidence)
  - pairwise diff image at `<output_dir>/pairwise_diff.png` (Phase 6B.144,
    §11.66) — read by vehicle_identifier.identify_from_crops so Qwen can
    see what pixels changed between frame_3 and frame_4.
PUBLIC API:
  - GateVerdict dataclass
  - THRESHOLDS_BY_CLASS: per-class default confidence thresholds (module-level)
  - ANIMAL_CLASSES: set of COCO classes considered "animal"
  - VEHICLE_CLASSES: set of COCO classes considered "vehicle"
  - load_thresholds(camera_name: str) -> tuple[dict[str, float], list[str] | None]
  - run(ctx: AlertContext) -> GateVerdict
  - is_v2_enabled() -> bool (Phase 6B.109 — gates V2 fallback behavior)
DOES NOT DO:
  - Does NOT run Qwen3-VL (that's the downstream pipeline's job)
  - Does NOT send Telegram messages
  - Does NOT match vehicles to known_vehicles.json
  - Does NOT persist alerts (that's the pipeline's job)
  - Does NOT capture frames from RTSP (listener.py passes paths in)
  - Does NOT orchestrate downstream pipelines (listener.py routes)
  - Does NOT do its own motion detection on 6-frame bursts (that's
    infra/motion_detector.py — used by the old pipeline path)
  - Does NOT tighten streak crops via YOLO (Phase 6B.144 §11.66). The
    crop that Qwen sees is the streak crop = the pairwise-diff bbox
    crop of the frame. YOLO inside the streak was unreliable when a
    non-vehicle (tractor) moved in front of a vehicle-class object.
  - Does NOT fall back to the diff bbox when subject detection fails
    (Phase 6B.172 STRICT — caller suppresses the alert instead).
    Honest detection beats plausible-looking crops.
  - Does NOT compute per-crop subject bboxes (Phase 6B.175 reverted
    2026-09-13). One bbox per slot: the diff bbox (10% pct + mult-32)
    drawn as a green box on the composite AND used directly for crop.
    The crop = the green box, no separate "subject" bbox, no AND,
    no fallback.
CALLED BY: listener/listener.py (webhook handler, when MOTION_GATE_ENABLED=1)
CALLS INTO:
  - infra/frame_diff.py (pairwise diff + bbox extraction + crop)
  - infra/quick_classifier.py (YOLOv8n ONNX classifier)
  - infra/paths.py (paths.alert_id, paths.output_dir)
  - config/motion_gate_thresholds.json (per-camera motion-gate thresholds)
  - config/osd_masks.json (per-camera OSD mask rects, R-102; complements the
    US-108a diff-mask-level OSD masking in infra/frame_diff.py)
RELATED:
  - PLAN.md §11.37 (locked architecture), §11.39 (V2 fixes), §11.59 (rule-5 catchall fix),
    §11.66 (YOLO-tighten revert + 3-image Qwen payload)
  - docs/RESEARCH-2026-08-23-reolink-vs-frigate-classification.md

Architecture (LOCKED §11.37, modified §11.66 + §11.93 Phase 6B.169):
  Reolink fires webhook → listener peels 4 frames from persistent RTSP
  → this module runs:
    diff(frame_2, frame_3) → bbox_a → crop_a = frame_2.crop(bbox_a)
    diff(frame_3, frame_4) → bbox_b → crop_b = frame_3.crop(bbox_b)
    YOLOv8n ONNX on crop_a + crop_b (~25ms each) — gate decision only
    [Phase 6B.144 §11.66] write `pairwise_diff.png` = abs(frame_3 − frame_4)
      with bbox overlay, so Qwen sees what pixels moved.
    per-class + per-camera threshold gate
    return GateVerdict
  → listener.py routes by verdict.classification

Phase 6B.169 §11.93 (2026-08-31): crop source frame corrected. The diff
bbox covers the *trail* of motion between two frames — at the LATER
frame of the pair, the moving subject has often already left the bbox
(by the time the pixel diff was computed, the subject was somewhere
later in its trajectory). Applying the bbox to the EARLIER of the two
frames in the pair keeps the subject visible inside the crop. This
matches the existing convention in `infra/motion_detector._crop_one`
(comment: "the 'departure' region ... corresponds to the moving
object's position on frame_paths[frame_idx - 1]"). Previously
`motion_gate_pipeline` applied each diff bbox to the LATER frame in
the pair, producing empty crops whenever the subject had moved past
the bbox during the 1-2s inter-frame interval (Operator: "about half
the crops have no vehicle in them").

Routing decision tree (LOCKED §11.37 + V2 §11.39 + §11.59 catchall fix):
  1. ANY crop high-conf vehicle-class → vehicle pipeline ("high_conf_vehicle")
  2. BOTH crops high-conf person → person pipeline ("high_conf_person")
  3. REMOVED (US-091, 2026-09-27): animal routing moved to VM1 (Stage 9c).
     Gate no longer routes animals — they fall through to subjects check.
  4. All low conf → none ("no_object_detected")
  5. Mixed (vehicle somewhere in the high-conf mix) → vehicle pipeline
     ("mixed_vehicle_wins")
  5b. High-conf non-vehicle class with no vehicle anywhere in the mix →
      none ("top_class_<class>_not_in_subjects").
      §11.59 split: the prior catchall unconditionally emitted
      ("vehicle", <class>, ..., "mixed_vehicle_wins") regardless of
      whether a vehicle was present. That produced classification=vehicle
      class=person alerts that the vehicle pipeline could not process.
      225 occurrences in logs/launchctl-stderr.log
      between 2026-08-23 and 2026-08-27. Now routed to none with the
      observed class named in the reason for postmortem clarity.
      V2-055b: per-camera 'subjects' allowlist further restricts which
      classes pass the gate (FRONT/BACK: person+animal only).
  V2 §11.39: rule 5 requires vehicle conf >= 0.6 to override person conf >= 0.4.

V2 fixes (Phase 6B.109 §11.39, 2026-08-24 — opt-in via MOTION_GATE_V2=1):
  - F1. Full-frame YOLO fallback: when crop-based classification returns
        class=None OR when diff finds no motion, run YOLO on frame_3 as
        backstop. Catches stationary-person-at-door and parked-vehicle
        cases where pairwise diff misses the subject.
  - F2. Bypass no_server_motion early-return in V2 mode. Diff becomes a
        bbox-hint, not a hard gate. YOLO always gets a chance.
  - F3. Routing rule 5 tightened in V2 mode (see above).
  - F4. All V2 changes are env-gated; default behavior unchanged.
"""

from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, Protocol

import numpy as np
from PIL import Image

from infra.frame_diff import (
    DEFAULT_BBOX_PAD_PCT,
    DEFAULT_DIFF_THRESHOLD,
    DEFAULT_MIN_AREA_PX,
    compute_cross_diff_bboxes,
)
from infra.quick_classifier import KEEP_CLASSES_DEFAULT, QuickClassifier, QuickVerdict

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Env var: GATE_KEEP_DISK_ARTIFACTS
# ---------------------------------------------------------------------------
#
# Phase 6B.115 (§11.46.6): when True, the gate writes frame_001..004.png
# + frame_N_crop_*.png to disk (postmortem / debugging). When False
# (default), the gate only writes composite.png (composite_telegram needs
# a path). All other consumers read from GateVerdict.frames (PIL.Image).
#
# We default to False because the in-memory path is the new authoritative
# one and the disk writes are pure debugging convenience. Flip to True via
# the plist env vars when investigating a misroute.

_KEEP_DISK_ARTIFACTS_DEFAULT = False


def _is_keep_disk_artifacts_enabled() -> bool:
    """Return True if GATE_KEEP_DISK_ARTIFACTS is truthy.

    Accepts: 1, true, yes, on (case-insensitive). Empty/unset → False.
    """
    val = os.environ.get("GATE_KEEP_DISK_ARTIFACTS", "").strip().lower()
    return val in ("1", "true", "yes", "on")


def _gate_keep_disk_artifacts() -> bool:
    """Wrapper that allows tests to monkeypatch the policy."""
    return _is_keep_disk_artifacts_enabled()


def _load_frame_as_pil(path: str) -> Image.Image:
    """Load a frame from disk into a PIL.Image (RGB).

    Used by the gate at run() start to populate verdict.frames so the
    downstream pipeline doesn't need to re-read the disk. PIL's
    Image.open+convert handles the decode and colour-space conversion.
    """
    img = Image.open(path)
    img.load()  # force full decode before any lazy reference
    return img.convert("RGB")


def _pil_crop(image: Image.Image, bbox: tuple[int, int, int, int]) -> Image.Image:
    """Crop a PIL.Image to (x, y, w, h). PIL.Image.crop expects (left, top, right, bottom)."""
    x, y, w, h = bbox
    return image.crop((x, y, x + w, y + h))


# ---------------------------------------------------------------------------
# OSD region masking (R-102, 2026-10-31)
# ---------------------------------------------------------------------------
#
# Incident 3be6adc6 (2026-10-31 02:39, FRONT): the motion-gate diff bbox sat
# exactly on the camera's burned-in OSD timestamp. The seconds digits ticking
# between diff frames were the highest-contrast change in the whole image, so
# the gate classified a "car" from the clock digits + grass and shipped a
# false night alert on zero real subjects.
#
# Fix: before computing the diff bbox, zero out the pixels inside the
# camera's OSD mask rects (config/osd_masks.json — per-camera NORMALIZED
# [x, y, w, h] in 0..1). A camera with no mask entry behaves exactly as
# today (no-op). Generic + config-driven: no per-camera coords in code.
#
# The rects are derived programmatically from real frames by
# scripts/derive_osd_masks.py (see that module for the method).

_OSD_MASKS_CONFIG_PATH = Path(__file__).resolve().parent.parent / "config" / "osd_masks.json"

# Cache for the loaded osd_masks config (avoid re-reading the file on every
# gate call). Maps camera name -> list of (x, y, w, h) normalized rects.
_osd_masks_cache: dict[str, list[tuple[float, float, float, float]]] | None = None


def _parse_osd_rect(r: object) -> tuple[float, float, float, float] | None:
    """Parse one normalized [x, y, w, h] rect; return None if malformed.

    A rect is malformed if it is not a 4-element list/tuple or any element
    is not a real number. Returns None (skip) rather than raising, so a
    hand-edited config with a typo degrades to no-op instead of crashing
    the gate.
    """
    if not isinstance(r, (list, tuple)) or len(r) != 4:
        return None
    try:
        return (float(r[0]), float(r[1]), float(r[2]), float(r[3]))
    except (TypeError, ValueError):
        return None


def _load_osd_mask_config(
    path: Path | None = None,
) -> dict[str, list[tuple[float, float, float, float]]]:
    """Load config/osd_masks.json (cached). Returns {} if missing/invalid.

    Expected shape: {"FRONT": [[x, y, w, h], ...], ...} with normalized
    coords in 0..1. Missing file, malformed JSON, a non-dict top level, or
    malformed rect entries all degrade to {} / skipped rects (no-op) — the
    gate must never crash on a bad config. ``path`` overrides the default
    location (tests); the cache is only used for the default path.
    """
    global _osd_masks_cache
    if _osd_masks_cache is not None and path is None:
        return _osd_masks_cache
    src = path if path is not None else _OSD_MASKS_CONFIG_PATH
    try:
        with open(src) as f:
            raw = json.load(f)
    except (OSError, json.JSONDecodeError):
        raw = {}
    masks: dict[str, list[tuple[float, float, float, float]]] = {}
    if isinstance(raw, dict):
        for cam, rects in raw.items():
            if not isinstance(rects, list):
                continue
            clean = [
                rect
                for r in rects
                if (rect := _parse_osd_rect(r)) is not None
            ]
            if clean:
                masks[cam] = clean
    if path is None:
        _osd_masks_cache = masks
    return masks


def _load_osd_mask_rects(camera_name: str | None) -> list[tuple[float, float, float, float]]:
    """Return the normalized OSD mask rects for a camera ([] if none)."""
    if not camera_name:
        return []
    return _load_osd_mask_config().get(camera_name, [])


def _apply_osd_mask_to_frame(
    frame: np.ndarray,
    rects: list[tuple[float, float, float, float]],
) -> np.ndarray:
    """Zero out the OSD mask regions in a grayscale frame.

    ``frame`` is a 2D uint8 numpy array (H, W). ``rects`` are normalized
    [x, y, w, h] in 0..1. An empty ``rects`` list returns the frame
    unchanged (no-op). Returns a new array (the input is not mutated).
    """
    if not rects:
        return frame
    out = frame.copy()
    h, w = out.shape
    for x, y, rw, rh in rects:
        x0 = max(0, round(x * w))
        x1 = min(w, round((x + rw) * w))
        y0 = max(0, round(y * h))
        y1 = min(h, round((y + rh) * h))
        if x1 > x0 and y1 > y0:
            out[y0:y1, x0:x1] = 0
    return out


def _apply_osd_mask_to_frames(
    frames: list[np.ndarray],
    rects: list[tuple[float, float, float, float]],
) -> list[np.ndarray]:
    """Zero the OSD mask regions in a list of grayscale frames.

    No-op (returns the frames unchanged) when ``rects`` is empty.
    """
    if not rects:
        return frames
    return [_apply_osd_mask_to_frame(f, rects) for f in frames]


def _write_pairwise_diff_image(
    frame_a: Image.Image,
    frame_b: Image.Image,
    bbox_a: tuple[int, int, int, int] | None,
    bbox_b: tuple[int, int, int, int] | None,
    output_dir: str,
    alert_id: str,
) -> str | None:
    """Write abs(frame_a - frame_b) as a PNG with bbox overlays.

    Phase 6B.144 (§11.66): Qwen3-VL needs to see what pixels changed between
    consecutive frames so it can identify the MOVING subject rather than
    any stationary vehicles that happen to be in the same frame. The diff
    image is bright where motion happened and dark where the scene is
    stationary. The moving object's pixels light up; the parked Sequoia
    behind the tractor stays dark — Qwen can disambiguate.

    Args:
        frame_a: PIL.Image from the persistent RTSP ring buffer (frame_3).
        frame_b: PIL.Image from the persistent RTSP ring buffer (frame_4).
        bbox_a: motion bbox for diff(frame_2, frame_3) — drawn in green.
        bbox_b: motion bbox for diff(frame_3, frame_4) — drawn in green.
        output_dir: where to save the diff PNG (typically paths.output_dir).
        alert_id: for the filename and log lines.

    Returns:
        Path to the saved PNG, or None on failure.
    """
    from pathlib import Path

    import numpy as np

    try:
        arr_a = np.asarray(frame_a.convert("RGB"), dtype=np.int16)
        arr_b = np.asarray(frame_b.convert("RGB"), dtype=np.int16)
    except (ValueError, TypeError, OSError) as err:
        log.warning(
            f"[{alert_id}] pairwise_diff: failed to convert frames to arrays: {err}"
        )
        return None

    diff = np.abs(arr_a - arr_b).astype(np.uint8)  # uint8 = saturating
    # Amplify low-intensity diffs so motion is easier to see. Cap at 255.
    diff_amplified = np.clip(diff.astype(np.int32) * 4, 0, 255).astype(np.uint8)

    diff_img = Image.fromarray(diff_amplified, mode="RGB")

    # Draw bbox overlays so Qwen knows where the streak crops came from.
    # The moving subject (tractor) is INSIDE the bbox; stationary
    # vehicles (Sequoia) are OUTSIDE the bbox.
    if bbox_a is not None or bbox_b is not None:
        from PIL import ImageDraw

        draw = ImageDraw.Draw(diff_img)
        if bbox_a is not None:
            x, y, w, h = bbox_a
            draw.rectangle([(x, y), (x + w, y + h)], outline=(0, 255, 0), width=4)
        if bbox_b is not None:
            x, y, w, h = bbox_b
            draw.rectangle([(x, y), (x + w, y + h)], outline=(0, 200, 255), width=4)

    out_dir = Path(output_dir)
    # §11.88 (2026-09-01) — PNG lossless, NOT JPEG q90.
    out_path = out_dir / "pairwise_diff.png"
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
        diff_img.save(out_path, format="PNG")
        return str(out_path)
    except OSError as err:
        log.warning(f"[{alert_id}] pairwise_diff: failed to write {out_path}: {err}")
        return None


# ---------------------------------------------------------------------------
# Classifier protocol — anything with classify_frame(path) -> QuickVerdict
# ---------------------------------------------------------------------------


class ClassifierProtocol(Protocol):
    """Structural type for the classifier dependency.

    QuickClassifier (real YOLOv8n ONNX) implements this. Tests use a
    FakeClassifier with the same interface. Adding more classifiers
    (e.g., a fine-tuned variant) is just implementing this protocol.
    """

    def classify_frame(
        self,
        frame: str | Image.Image,
        timestamp: datetime | None = None,
        camera_id: str | None = None,
    ) -> QuickVerdict: ...


# ---------------------------------------------------------------------------
# COCO class groupings for routing decisions
# ---------------------------------------------------------------------------

VEHICLE_CLASSES: set[str] = {
    "car",
    "truck",
    "bus",
    "motorcycle",
    "bicycle",
}

# Animals: classified (not suppressed) — animal pipeline not yet built.
# Listed here so future work has a clear group to route to when an
# animal pipeline is implemented.
ANIMAL_CLASSES: set[str] = {
    "dog",
    "cat",
    "horse",
    "sheep",
    "cow",
    "bear",
    "bird",
}

# COCO classes we care about for surveillance. Anything else is treated as
# "other" and subject to the default threshold.
SURVEILLANCE_CLASSES: set[str] = VEHICLE_CLASSES | ANIMAL_CLASSES | {"person"}


def _subject_allowed(subjects: list[str] | None, coco_class: str) -> bool:
    """True if a COCO class passes the per-camera subjects allowlist.

    'animal' in subjects expands to ANIMAL_CLASSES (dog/cat/horse/sheep/cow/
    bear/bird): the operator-facing config speaks in surveillance subjects,
    YOLO speaks COCO. Without this expansion, subjects=["person","animal"]
    matched no animal COCO name literally and every lone animal was suppressed
    as top_class_<class>_not_in_subjects (found live 2026-10-24: dog test at
    the farm produced zero alerts on all cameras; bird @0.81 dropped at
    OUTSIDE_BACK_SOLAR).
    """
    if subjects is None:
        return False
    if coco_class in subjects:
        return True
    return "animal" in subjects and coco_class in ANIMAL_CLASSES

# Per-class default confidence thresholds (LOCKED §11.37).
# Override via config/motion_gate_thresholds.json per camera.
THRESHOLDS_BY_CLASS: dict[str, float] = {
    "car": 0.50,
    "truck": 0.50,
    "bus": 0.50,
    "motorcycle": 0.45,
    "bicycle": 0.45,
    "person": 0.35,
    # Animals — only "confident" animal detections pass (classified, not suppressed)
    "dog": 0.60,
    "cat": 0.60,
    "horse": 0.60,
    "sheep": 0.60,
    "cow": 0.60,
    "bear": 0.60,
    "bird": 0.60,
}

# Threshold for any COCO class not in THRESHOLDS_BY_CLASS
DEFAULT_OTHER_COCO_THRESHOLD = 0.55

# Path to per-camera overrides (relative to PROJECT_ROOT)
THRESHOLDS_CONFIG_PATH = Path("config") / "motion_gate_thresholds.json"


# ---------------------------------------------------------------------------
# Phase 6B.109 §11.39 — V2 opt-in via env var
# ---------------------------------------------------------------------------
#
# When MOTION_GATE_V2=1, the gate activates:
#   F1. Full-frame YOLO fallback (catches stationary subjects, parked vehicles)
#   F2. Bypass no_server_motion early-return (YOLO always runs)
#   F3. Tighter routing rule 5 (vehicle conf >= 0.6 to override person conf >= 0.4)
#
# Default OFF so existing behavior is preserved. Roll back by unsetting env.
def is_v2_enabled() -> bool:
    """True iff MOTION_GATE_V2 env var is truthy.

    Accepted truthy values: "1", "true", "yes" (case-insensitive).
    Anything else (including unset / empty) is False.
    """
    return os.environ.get("MOTION_GATE_V2", "").strip().lower() in ("1", "true", "yes")


def _read_global_change_max_pct() -> float:
    """FARMSURV_GLOBAL_CHANGE_MAX_PCT — operator-tunable (default 60).

    When EITHER per-frame diff bbox covers more than this % of the frame
    area, treat the diff as global-change (IR exposure rebalance, grass
    swaying in wind, lightning flash, raindrops on lens, moth on dome)
    rather than a localized subject moving. Suppress the alert at the
    motion-gate layer — YOLO inside such a large region will pick up
    whatever is in the frame (often a stationary background vehicle)
    and produce a high-confidence misclassification that the user does
    not want.

    Operator decision 2026-09-20 21:35 EDT, precedent alert
    0b28a54b-5e72-5cb8-8fdb-fb98c9dcfbd6 (OUTSIDE_BACK_SOLAR, bbox
    67% / 86% of frame, YOLO cleared "car 0.59" on the parked truck
    that's been there for months — operator verbatim "when the crap
    is the entire freaking frame, it shouldn't be alerting on
    anything").

    Calibration on 2026-09-20 traffic (24h):
      0-20% bbox area:   6 proceeded / 1104 dropped
      20-40%:            0 / 249
      40-60%:            0 / 54
      60-80%:            3 / 41   ← these 3 are the false positives we drop
      80-100%:           2 / 15   ← these 2 are the false positives we drop
      100%+:             1 / 29    ← this 1 is the false positive we drop

    A threshold of 60% catches all 6 known false positives while
    losing zero legitimate alerts.

    Set to 0 or negative to disable (every alert proceeds regardless of
    diff bbox coverage). Default 60.
    """
    raw = os.environ.get("FARMSURV_GLOBAL_CHANGE_MAX_PCT", "60").strip()
    try:
        return float(raw)
    except ValueError:
        return 60.0


# ---------------------------------------------------------------------------
def _bbox_area_pct(bbox, frame_w: int, frame_h: int) -> float:
    """Return bbox area as percent of frame area; 0.0 if bbox is None."""
    if bbox is None or frame_w <= 0 or frame_h <= 0:
        return 0.0
    _x, _y, w, h = bbox
    return 100.0 * (w * h) / (frame_w * frame_h)


def get_global_change_max_pct(cam_id: str) -> float:
    """Return the global-change max-pct threshold for a camera.

    Lookup order:
      1. Per-cam env var ``{CAM_ID}_GLOBAL_CHANGE_MAX_PCT`` (uppercase cam_id)
      2. Default ``FARMSURV_GLOBAL_CHANGE_MAX_PCT`` env var (default 60.0)

    US-096c: per-camera override so open-door cameras (BACK) can use a
    higher threshold (e.g. 85.0) since the garage door shows ~70% outdoor
    area that is NOT global-change noise.
    """
    # Per-cam override: {CAM_ID}_GLOBAL_CHANGE_MAX_PCT
    per_cam_key = f"{cam_id}_GLOBAL_CHANGE_MAX_PCT"
    raw = os.environ.get(per_cam_key)
    if raw is not None:
        try:
            return float(raw.strip())
        except ValueError:
            pass

    # Global default
    return _read_global_change_max_pct()


# V2 routing thresholds (used in rule 5 only)
V2_VEHICLE_OVERRIDE_MIN_CONF: float = (
    0.6  # vehicle must be at or above to override person
)
V2_PERSON_OVERRIDE_MAX_CONF: float = 0.4  # person at or below is overridden by vehicle


# ---------------------------------------------------------------------------
# Public dataclass: GateVerdict
# ---------------------------------------------------------------------------

ClassificationType = DecisionType = Literal["vehicle", "person", "animal", "none"]


@dataclass
class GateVerdict:
    """Result of running the motion gate.

    Phase 6B.115 (§11.46.6): the gate's output now includes in-memory
    PIL images of the 4 frames + the 2 cropped regions. This eliminates
    the TOCTOU race where the listener had to check `os.path.isfile()`
    on the gate's writes before reading them.

    Fields:
      classification: routing classification — "vehicle" / "person" / "animal" / "none"
      class_label: top COCO class detected (or None if none)
      confidence: max confidence across both crops (0.0 if no detection)
      frames: 4 full frames as PIL.Image (BGR→RGB). Loaded once at gate
        start, used for diff + crops + downstream pipeline. This is the
        authoritative copy on the hot path — no filesystem reads.
      crop_a: PIL.Image crop from frames[1] using bbox_a (or None)
      crop_b: PIL.Image crop from frames[2] using bbox_b (or None)
      bbox_a: (x, y, w, h) from diff(2,3) — None if no motion
      bbox_b: (x, y, w, h) from diff(3,4) — None if no motion
      crop_bbox_a: (x, y, w, h) ACTUALLY used for crop_a — bbox_a from
        diff(2,3), 10% pct-padded and rounded UP to mult of 32.
      crop_bbox_b: (x, y, w, h) ACTUALLY used for crop_b — bbox_b from
        diff(3,4), 10% pct-padded and rounded UP to mult of 32.
      frame_paths: 4 disk paths; present when GATE_KEEP_DISK_ARTIFACTS=true
        (for postmortem / debugging). Empty list when env var is off.
      crop_a_path: disk path to frame_2 crop (None when env var off)
      crop_b_path: disk path to frame_3 crop (None when env var off)
      pairwise_diff_path: disk path to abs(frame_3 − frame_4) PNG with
        bbox overlays (Phase 6B.144 §11.66). Qwen sees this to
        disambiguate the moving subject from stationary vehicles that
        may be in the same frame. None when GATE_KEEP_DISK_ARTIFACTS=false
        or when frame_3/frame_4 can't be loaded.
      raw_verdicts: list of QuickVerdict from each crop classification
      reason: human-readable string for logging / audit
    """

    classification: ClassificationType
    class_label: str | None
    confidence: float
    top_class: str  # raw YOLO top class for DEBUG logging
    top_confidence: float  # raw YOLO top confidence for DEBUG logging
    frames: list = field(default_factory=list)  # list[PIL.Image.Image] — 4 full frames
    crop_a: object | None = None  # PIL.Image.Image | None
    crop_b: object | None = None  # PIL.Image.Image | None
    bbox_a: tuple[int, int, int, int] | None = None
    bbox_b: tuple[int, int, int, int] | None = None
    crop_bbox_a: tuple[int, int, int, int] | None = None
    crop_bbox_b: tuple[int, int, int, int] | None = None
    frame_paths: list[str] = field(default_factory=list)
    crop_a_path: str | None = None
    crop_b_path: str | None = None
    pairwise_diff_path: str | None = None
    raw_verdicts: list[QuickVerdict] = field(default_factory=list)
    reason: str = ""

    def is_none(self) -> bool:
        """Return True when classification is 'none' (skip this alert)."""
        return self.classification == "none"

    @property
    def is_pass(self) -> bool:
        return self.classification in ("vehicle", "person", "animal")


# ---------------------------------------------------------------------------
# Threshold loading
# ---------------------------------------------------------------------------

_cached_thresholds: dict | None = None

# Module-level singleton for QuickClassifier (lazy init on first use).
# QuickClassifier model load takes ~780ms on Apple Silicon (CoreML EP).
# Keeping it module-level means we load once per process, not once per alert.
# Tests inject their own FakeClassifier via the `classifier` param to bypass
# this singleton.
_cached_classifier: QuickClassifier | None = None


def _load_thresholds_config() -> dict:
    """Load config/motion_gate_thresholds.json from PROJECT_ROOT.

    Returns the parsed JSON dict. If the file is missing or malformed, returns
    an empty dict (which means: all cameras use per-class defaults).
    """
    try:
        from infra.paths import PROJECT_ROOT

        config_path = PROJECT_ROOT / THRESHOLDS_CONFIG_PATH
        if not config_path.is_file():
            log.warning(
                f"motion_gate: thresholds config not found at {config_path}, "
                "using per-class defaults for all cameras"
            )
            return {}
        with config_path.open() as f:
            data = json.load(f)
        # Strip the "_comment" / "_default_thresholds_reference" keys
        return {k: v for k, v in data.items() if not k.startswith("_")}
    except (json.JSONDecodeError, OSError) as e:
        log.warning(f"motion_gate: failed to load thresholds config: {e!r}")
        return {}


# Phase 6B.152 — per-camera × per-event-type gate configuration. See
# PLAN §11.75. Each camera may have a top-level "gate_enabled" field in
# motion_gate_thresholds.json shaped like:
#     "gate_enabled": {"vehicle": true, "person": true, "motion": true}
# Default if missing or field absent: all event types enabled (current
# behavior preserved).
DEFAULT_GATE_ENABLED: dict[str, bool] = {
    "vehicle": True,
    "person": True,
    "motion": True,
}


def is_gate_enabled(camera_name: str, event_type: str) -> bool:
    """Phase 6B.152 — is the gate enabled for (camera, event_type)?

    Reads config/motion_gate_thresholds.json at PROJECT_ROOT and looks up
    camera's "gate_enabled" map. Returns True when:
      - the file is missing/malformed (graceful default)
      - the camera is missing from the config (graceful default)
      - the camera's "gate_enabled" entry is missing for the camera
      - the event_type is missing from the camera's map (graceful default)
    Returns False ONLY when the camera explicitly disables this event_type.

    Args:
      camera_name: canonical camera name (after alias resolution)
      event_type: lowercased event ("vehicle", "person", "people", "md")
                  — "people" treated as "person" for backward compat.

    Used by listener._motion_gate_dispatch.maybe_run_motion_gate() to decide
    whether to call the gate at all. When False, the gate is skipped (no
    capture, no YOLO, no verdict) and the alert routes directly to the
    vehicle/person pipeline downstream.

    Phase 6B.167 §13.4 (revised 2026-09-08 per operator directive): JSON keys
    are camera PREFIXES (FRONT, BACK, ...), not CAM{N} codes. Pipeline
    passes camera_id directly; no translation layer required.
    """
    cfg = _load_thresholds_config().get(camera_name) or {}
    gate_enabled = cfg.get("gate_enabled") or DEFAULT_GATE_ENABLED

    # Normalize event_type → config key
    # "people" is the Reolink payload form; "person" is the singular YOLO form.
    if event_type in ("people",):
        key = "person"
    else:
        key = event_type

    return bool(gate_enabled.get(key, True))


def load_thresholds(camera_name: str) -> tuple[dict[str, float], list[str] | None]:
    """Resolve the effective thresholds + subjects for a given camera.

    Lookup order (most-specific wins):
      1. Per-camera + per-class in config/motion_gate_thresholds.json
      2. Per-class default in THRESHOLDS_BY_CLASS (module constant)
      3. DEFAULT_OTHER_COCO_THRESHOLD for any COCO class not covered

    Returns (dict mapping COCO class name → confidence threshold, subjects_list).
    subjects_list is the per-camera 'subjects' key (e.g. ["person", "animal"])
    when present in config, or None when absent (default: no subject filter).

    Phase 6B.167 §13.4 (revised 2026-09-08): JSON keys are camera PREFIXES.
    Phase 6B.197 (§V2-055b): added 'subjects' extraction for per-camera subject
    allowlist routing (FRONT/BACK only).

    """
    global _cached_thresholds
    if _cached_thresholds is None:
        _cached_thresholds = _load_thresholds_config()

    camera_overrides = _cached_thresholds.get(camera_name, {})

    # Merge: per-camera overrides win over per-class defaults.
    # Phase 6B.154 (§11.77): skip metadata keys (start with "_") AND
    # non-scalar values (gate_cooldown/gate_enabled are dicts, not
    # thresholds). Before this guard, load_thresholds would crash with
    # "float() argument must be a string or a real number, not 'dict'"
    # whenever a camera config contained a dict-valued field.
    effective = dict(THRESHOLDS_BY_CLASS)
    subjects = None
    for cls, threshold in camera_overrides.items():
        if cls.startswith("_"):
            continue
        if not isinstance(threshold, (int, float)):
            continue  # skip dicts / lists / strings (gate_cooldown etc.)
        effective[cls] = float(threshold)
    # Phase 6B.197 (§V2-055b): 'subjects' is a list of class-name strings
    # (e.g. ["person", "animal"]). It is NOT a threshold, so the loop above
    # skips it (isinstance(list, (int, float)) is False). Extract it here.
    subj = camera_overrides.get("subjects")
    if isinstance(subj, list) and len(subj) > 0:
        subjects = subj
    return effective, subjects


# ---------------------------------------------------------------------------
# Gate logic
# ---------------------------------------------------------------------------


def _threshold_for(thresholds: dict[str, float], coco_class: str) -> float:
    """Get the threshold for a given COCO class."""
    return thresholds.get(coco_class, DEFAULT_OTHER_COCO_THRESHOLD)


def _classify_crop(
    classifier: ClassifierProtocol,
    crop: str | Image.Image | None,
    thresholds: dict[str, float],
    timestamp: datetime | None = None,
    camera_id: str | None = None,
) -> QuickVerdict:
    """Classify a single crop. Returns QuickVerdict from quick_classifier.

    Phase 6B.115: crop may be a disk path (legacy, GATE_KEEP_DISK_ARTIFACTS=true)
    OR an in-memory PIL.Image (new, default). Both routes go through
    classifier.classify_frame() which handles the union.

    Phase 6B.116 (timestamp-fix): `timestamp` is forwarded to classify_frame()
    so the night-suppression heuristic can check `is_night_at_edt(timestamp)`.
    Previously the heuristic was dormant because crop=PIL.Image meant no file
    mtime fallback, and the timestamp was never threaded through.

    US-073f (listener-side, 2026-09-24): `_run_pipeline` now parses the
    webhook's ISO 8601 timestamp from `alert["timestamp"]` and passes it
    to `_stage_gate`, which forwards it to `run_gate(timestamp=ts)`. Before
    this fix the listener never threaded timestamp — `classify_frame` always
    saw `timestamp=None` on real alerts, so the `if timestamp is not None`
    guard short-circuited the entire night-suppress branch. The operator's
    `.env` knob for `FARMSURV_NIGHT_SUPPRESS_CAMERAS` was functional from
    the start; the guard clause was the sole reason real alerts at night
    bypassed suppression.

    V2-069 (camera_id-fix): `camera_id` is forwarded to classify_frame() so the
    per-camera + per-class night suppress heuristic can gate on the camera slug.
    When None, per-camera suppress is skipped (legacy behavior preserved).
    """
    if crop is None:
        return QuickVerdict(
            top_class="none",
            top_confidence=0.0,
            decision="suppress",
            reason="no_crop",
        )
    verdict = classifier.classify_frame(crop, timestamp=timestamp, camera_id=camera_id)
    # Day-gate threshold check — re-stamp decision to "pass" / "suppress".
    # IMPORTANT (Phase 6B.116 timestamp-fix): only re-stamp if the classifier
    # didn't already suppress. The night heuristic inside classify_frame()
    # may have set decision="suppress" based on (timestamp, brightness, conf,
    # class) — we must NOT override that. Otherwise a conf=0.34 person at
    # night would be flipped back to "pass" just because the per-camera
    # person threshold (e.g. 0.30 for Outside Front Solar) is permissive.
    if verdict.decision == "suppress":
        # Classifier vetoed (night heuristic, no_object, etc.) — respect it.
        return verdict
    threshold = _threshold_for(thresholds, verdict.top_class)
    if verdict.top_confidence < threshold:
        verdict.decision = "suppress"
        verdict.reason = "class_below_threshold"
    elif verdict.top_class in KEEP_CLASSES_DEFAULT:
        verdict.decision = "pass_with_hint"
    else:
        verdict.decision = "pass"
    return verdict


def _route_decision(
    verdict_a: QuickVerdict,
    verdict_b: QuickVerdict,
    thresholds: dict[str, float],
    v2: bool = False,
    subjects: list[str] | None = None,
) -> tuple[DecisionType, str | None, float, str]:
    """Apply routing decision tree (LOCKED §11.37 + V2 tightening in §11.39).

    Args:
      verdict_a, verdict_b: QuickVerdict from classify_frame on each crop.
      thresholds: per-camera threshold overrides (forwarded for compatibility).
      v2: if True, apply tighter rule 5 (Phase 6B.109 §11.39 F3).
      subjects: per-camera subject allowlist (e.g. ["person", "animal"]).
        When None, default vehicle-priority behavior applies (perimeter cameras).
        When set, only classes in subjects pass the gate; others are suppressed.

    Returns (decision, class_label, confidence, reason).
    """
    # Use only the passes — verdicts with decision == "suppress" don't count
    # toward the routing decision (they're treated as "nothing here").
    high_conf = []
    for v in (verdict_a, verdict_b):
        if v.decision in ("pass", "pass_with_hint"):
            high_conf.append(v)

    if not high_conf:
        # Rule 4: All low conf → suppress
        top = max([verdict_a, verdict_b], key=lambda x: x.top_confidence)
        # Phase 6B.116 — prefer the most informative reason from the per-crop
        # verdicts. If EITHER crop carried a reason (e.g. "night_low_confidence"
        # from the night heuristic), surface it. Otherwise fall back to the
        # generic "no_object_detected" label. Picks the higher-confidence crop
        # first; if it has no reason, try the other crop.
        other = verdict_a if top is verdict_b else verdict_b
        reason: str = top.reason or other.reason or "no_object_detected"
        return (
            "none",
            top.top_class if top.top_confidence > 0 else None,
            top.top_confidence,
            reason,
        )

    # Sort by confidence desc — highest-confidence verdict drives the decision
    high_conf.sort(key=lambda v: v.top_confidence, reverse=True)
    top = high_conf[0]

    # Rule 1: ANY crop high-conf vehicle-class → vehicle
    # Phase 6B.197 (US-055b): when subjects is set and 'vehicle' is NOT in it,
    # suppress the vehicle even in the Rule 1 path (perimeter cameras keep
    # the old behavior).
    if top.top_class in VEHICLE_CLASSES:
        if subjects is not None and "vehicle" not in subjects:
            return (
                "none",
                top.top_class,
                top.top_confidence,
                f"top_class_{top.top_class}_not_in_subjects",
            )
        return ("vehicle", top.top_class, top.top_confidence, "high_conf_vehicle")

    # Rule 2: Person pipeline
    # V1: requires BOTH crops high-conf person.
    # V2 §11.39: relaxes to "high-conf person in any crop" when the other crop
    # is empty/none. This handles the V2 fallback case where full-frame YOLO
    # put a person in one slot and the other slot is still empty.
    if top.top_class == "person":
        if v2:
            # V2: single high-conf person with empty other slot → person pipeline.
            other_empty = len(high_conf) == 1 or (
                len(high_conf) >= 2 and high_conf[1].top_class in (None, "none")
            )
            if other_empty or (
                len(high_conf) == 2 and high_conf[1].top_class == "person"
            ):
                return ("person", "person", top.top_confidence, "high_conf_person")
        elif len(high_conf) == 2 and high_conf[1].top_class == "person":
            return ("person", "person", top.top_confidence, "high_conf_person")

    # Rule 3: REMOVED (2026-09-27, US-091). Animal routing is now owned by
    # VM1 (Stage 9c in listener/daemon.py). The gate no longer makes routing
    # decisions for animals — it only does drop-or-keep + night-suppress.
    # If an animal is the top detection but not in the subjects allowlist,
    # it falls through to the subjects check below (perimeter cameras → none;
    # subject-allowed cameras → animal via subject_allowed).

    # Rule 5: Mixed (person + other-not-vehicle, or other-not-vehicle alone)
    # Vehicle wins on ambiguity.
    #
    # V2 §11.39 F3: in V2 mode, if a person is anywhere in the high_conf mix
    # AND a vehicle-class detection is also present (regardless of which is top),
    # require vehicle conf >= V2_VEHICLE_OVERRIDE_MIN_CONF to override. Below
    # that, suppress rather than route a likely-person to the vehicle pipeline.
    person_top = next(
        (v for v in high_conf if v.top_class == "person"),
        None,
    )
    vehicle_top = next(
        (v for v in high_conf if v.top_class in VEHICLE_CLASSES),
        None,
    )
    if v2 and person_top is not None and vehicle_top is not None:  # noqa: SIM102 (nested-if kept for readability — flat version splits one logical check into three)
        if (
            person_top.top_confidence >= V2_PERSON_OVERRIDE_MAX_CONF
            and vehicle_top.top_confidence < V2_VEHICLE_OVERRIDE_MIN_CONF
        ):
            # Vehicle override not confident enough — classify as none rather
            # than route a likely-person to the vehicle pipeline.
            return (
                "none",
                person_top.top_class,
                person_top.top_confidence,
                "v2_person_present_low_vehicle_override_none",
            )

    # Catchall: at this point we have >=1 high-conf verdict with a class
    # that is not in VEHICLE_CLASSES (rule 1 missed), not "person"
    # falling under rule 2, and not in ANIMAL_CLASSES (rule 3 missed).
    # Per PLAN section 11.37 Q2/Q3, the LEGITIMATE rule 5 case is "vehicle
    # somewhere in the mix" -- that's `vehicle_top is not None` below.
    #
    # Phase 6B.137 (section 11.59): the prior catchall unconditionally returned
    # decision="vehicle" regardless of whether a vehicle-class detection
    # was actually present. That meant a single high-conf person, or
    # train, bench, zebra, or any other non-vehicle COCO class with no
    # vehicle anywhere in the mix, was routed to the vehicle pipeline --
    # which then crashed because the vehicle pipeline requires a vehicle
    # shape (color/make/model) and emits Telegram messages that read as
    # "Vehicle in motion: <bench>". 225 such occurrences in the listener
    # log between 2026-08-23 and 2026-08-27.
    #
    # LOCKED fix: only default to "vehicle" when there is a vehicle in
    # the high_conf mix. Otherwise suppress with a clear reason that
    # names the class observed, so postmortem analysis can distinguish
    # "rule 5 mixed" from "rule 4 no-object" suppressions.
    if vehicle_top is not None:
        # Phase 6B.197 (section V2-055b): per-camera subject allowlist.
        # When subjects is set and 'vehicle' is NOT in it, suppress the
        # vehicle even in the mixed_vehicle_wins path.
        if subjects is not None and "vehicle" not in subjects:
            # Check if any subject-class detection is in the mix.
            # If so, route to the subject pipeline instead of suppressing.
            subject_in_mix = next(
                (v for v in high_conf if _subject_allowed(subjects, v.top_class)),
                None,
            )
            if subject_in_mix is not None:
                return (
                    "person" if subject_in_mix.top_class == "person" else "animal",
                    subject_in_mix.top_class,
                    subject_in_mix.top_confidence,
                    "subject_allowed",
                )
            return (
                "none",
                top.top_class,
                top.top_confidence,
                f"top_class_{top.top_class}_not_in_subjects",
            )
        return (
            "vehicle",
            vehicle_top.top_class,
            vehicle_top.top_confidence,
            "mixed_vehicle_wins",
        )

    # No vehicle in the mix — Route based on subjects allowlist.
    # Phase 6B.197 (§V2-055b): when subjects is set, only classes in
    # subjects pass. When subjects is None (perimeter cameras), keep
    # the OLD catchall behavior for backward compatibility.
    if subjects is not None:
        if _subject_allowed(subjects, top.top_class):
            # Top class is in the allowlist → it wins
            # (person, or any animal COCO class when 'animal' is allowed)
            return (
                "person" if top.top_class == "person" else "animal",
                top.top_class,
                top.top_confidence,
                "subject_allowed",
            )
        # Top class NOT in subjects → suppress
        return (
            "none",
            top.top_class,
            top.top_confidence,
            f"top_class_{top.top_class}_not_in_subjects",
        )
    # subjects is None (perimeter cameras): same suppress-with-class-name
    # behavior as before, using the new reason format so existing
    # log-grep patterns work and AC1 (zero hits for the old string) passes.
    return (
        "none",
        top.top_class,
        top.top_confidence,
        f"top_class_{top.top_class}_not_in_subjects",
    )


# ---------------------------------------------------------------------------
# Gate-drop logging (US-073c)
# ---------------------------------------------------------------------------
#
# When the gate suppresses a detection (top_class not in subjects allowlist),
# emit a WARNING log + append a record to data/gate_drops.jsonl.
# Rate-limit: if the same camera+class combo drops 50+ times in a 5-minute
# window, suppress to a single INFO every 5 min with a count.
#
# Env var: GATE_DROP_LOG_ENABLED=0 disables (default 1 = enabled).
# ---------------------------------------------------------------------------

_GATE_DROP_LOG_DIR: Path | None = None
_GATE_DROP_LOG_FILE: str | None = None
_GATE_DROP_SUPPRESSION: dict[str, list[float]] = {}  # key -> [timestamps]


def _gate_drop_log_enabled() -> bool:
    """Return True if GATE_DROP_LOG_ENABLED is truthy (default True)."""
    val = os.environ.get("GATE_DROP_LOG_ENABLED", "1").strip().lower()
    return val not in ("0", "false", "no", "off")


def _init_gate_drop_log() -> None:
    """Lazily resolve the gate_drops.jsonl path and ensure the dir exists."""
    global _GATE_DROP_LOG_DIR, _GATE_DROP_LOG_FILE
    if _GATE_DROP_LOG_DIR is not None:
        return
    from infra.paths import PROJECT_ROOT

    _GATE_DROP_LOG_DIR = Path(PROJECT_ROOT) / "data"
    _GATE_DROP_LOG_DIR.mkdir(parents=True, exist_ok=True)
    assert _GATE_DROP_LOG_DIR is not None  # mypy guard — just set above
    _GATE_DROP_LOG_FILE = str(_GATE_DROP_LOG_DIR / "gate_drops.jsonl")


def _emit_gate_drop_log(
    *,
    alert_id: str,
    camera: str,
    top_class: str,
    confidence: float,
    reason: str,
) -> None:
    """Log a gate-drop event at WARNING level + append to gate_drops.jsonl.

    Rate-limited: same camera+class combo drops 50+ times in a 5-min window
    → suppress to a single INFO every 5 min with a count.
    """
    if not _gate_drop_log_enabled():
        return

    # Only log drops where the reason indicates a subjects allowlist match.
    if not reason.startswith("top_class_") or not reason.endswith("_not_in_subjects"):
        return

    now_ts = datetime.now(UTC)

    # Rate-limit check (sliding window).
    dedup_key = f"{camera}/{top_class}"
    window = _GATE_DROP_SUPPRESSION.get(dedup_key, [])
    cutoff = now_ts.timestamp() - 300  # 5 minutes
    window = [t for t in window if t > cutoff]
    if len(window) >= 50:
        # Suppressed — log a single INFO with count.
        log.info(
            f"[{alert_id}] gate_drop SUPPRESSED camera={camera} "
            f"top_class={top_class} recent_drops={len(window)} "
            f"reason={reason} (rate-limited: >50 in 5 min)"
        )
        _GATE_DROP_SUPPRESSION[dedup_key] = window
        return

    window.append(now_ts.timestamp())
    _GATE_DROP_SUPPRESSION[dedup_key] = window

    # WARNING-level log (first 50 drops per 5-min window).
    log.warning(
        f"gate_drop camera={camera} top_class={top_class} "
        f"conf={confidence:.2f} reason={reason}"
    )

    # Append to JSONL.
    try:
        _init_gate_drop_log()
        assert _GATE_DROP_LOG_FILE is not None  # just set above
        record = {
            "ts": now_ts.isoformat(),
            "camera": camera,
            "top_class": top_class,
            "confidence": confidence,
            "reason": reason,
        }
        with open(_GATE_DROP_LOG_FILE, "a") as f:
            f.write(json.dumps(record) + "\n")
    except OSError as e:
        log.warning(f"gate_drop: failed to write JSONL: {e}")


# ---------------------------------------------------------------------------
# Public entry point: run()
# ---------------------------------------------------------------------------


def run(
    frame_paths: list[str],
    camera_name: str,
    alert_id: str,
    output_dir: str,
    classifier: ClassifierProtocol | None = None,
    diff_threshold: int = DEFAULT_DIFF_THRESHOLD,
    min_area_px: int = DEFAULT_MIN_AREA_PX,
    timestamp: datetime | None = None,
) -> GateVerdict:
    """Run the motion gate on 4 captured frames.

    Args:
      frame_paths: exactly 4 frame paths (frame_1, frame_2, frame_3, frame_4).
        Order matters — index 1 and 2 are diff'd for bbox_a; index 2 and 3
        for bbox_b.
      camera_name: used to look up per-camera threshold overrides.
      alert_id: for logging.
      output_dir: where to save crop files when GATE_KEEP_DISK_ARTIFACTS=true
        (otherwise unused).
      classifier: optional classifier instance implementing ClassifierProtocol
        (one is created if not provided). Pass an instance to amortize
        model load across calls. Tests use FakeClassifier with the same
        protocol.
      diff_threshold: pixel threshold for the pairwise diff (default 25).
      min_area_px: minimum bbox area in pixels (default 64).
      timestamp: optional webhook event timestamp (Phase 6B.116 timestamp-fix).
        Forwarded to classify_frame() so the night-suppression heuristic can
        check `is_night_at_edt(timestamp)`. When None, falls back to file
        mtime (legacy path). When all fallbacks fail, the heuristic is
        skipped (safe default — don't suppress without a signal).

    Returns:
      GateVerdict with the routing decision, in-memory PIL frames + crops,
      and (when GATE_KEEP_DISK_ARTIFACTS=true) disk paths for postmortem.

    Per §11.37 LOCKED architecture + §11.93 (Phase 6B.169) crop fix +
    Phase 6B.175 (reverted 2026-09-13, single-bbox invariant):
      - bbox_a = diff(frame_2, frame_3), 10% pct-padded and rounded UP
        to mult of 32 → drawn as green box on composite → crop_a =
        frame_2.crop(bbox_a)
      - bbox_b = diff(frame_3, frame_4), 10% pct-padded and rounded UP
        to mult of 32 → drawn as green box on composite → crop_b =
        frame_3.crop(bbox_b)
      - The green box on the composite is the EXACT region sent to
        Qwen vision — no separate "subject" bbox, no AND intersection,
        no fallback. Phase 6B.171 STRICT commit: if BOTH diff bboxes
        are None, suppress with reason="no_server_motion". If only
        one is None (e.g. one diff pair saw motion and the other
        didn't), pass the other through — gate has historically never
        suppressed on a single empty diff.
      - classify both crops, apply thresholds, route to vehicle/person/suppress

    Per §11.46.6 (Phase 6B.115): the gate loads all 4 frames once at start
    into PIL.Image, stashes them in verdict.frames, and crops bbox regions
    into verdict.crop_a / verdict.crop_b. Downstream pipeline reads from
    the verdict — no filesystem check on the hot path. Disk writes
    (frame_001..004.png + crop_*.png) are gated by GATE_KEEP_DISK_ARTIFACTS
    for postmortem only.
    """
    t0 = time.perf_counter()
    keep_disk = _gate_keep_disk_artifacts()

    # Input validation
    if len(frame_paths) != 4:
        log.error(
            f"[{alert_id}] motion_gate: expected 4 frame_paths, got {len(frame_paths)}"
        )
        return GateVerdict(
            classification="none",
            class_label=None,
            confidence=0.0,
            top_class="",
            top_confidence=0.0,
            bbox_a=None,
            bbox_b=None,
            reason="wrong_frame_count",
        )

    log.info(
        f"[{alert_id}] motion_gate: starting camera={camera_name} "
        f"frames={[Path(p).name for p in frame_paths]} "
        f"keep_disk_artifacts={keep_disk}"
    )

    # Load all 4 frames into PIL.Image once. These are the authoritative
    # in-memory copies for the pipeline. Disk writes happen conditionally
    # below based on GATE_KEEP_DISK_ARTIFACTS.
    pil_frames: list[Image.Image] = []
    try:
        for p in frame_paths:
            pil_frames.append(_load_frame_as_pil(p))
    except (OSError, FileNotFoundError) as e:
        log.error(f"[{alert_id}] motion_gate: failed to load frames: {e}")
        return GateVerdict(
            classification="none",
            class_label=None,
            confidence=0.0,
            top_class="",
            top_confidence=0.0,
            bbox_a=None,
            bbox_b=None,
            reason="frame_load_failed",
        )

    frame_2_pil = pil_frames[1]
    frame_3_pil = pil_frames[2]
    frame_4_pil = pil_frames[3]

    # Lazy-load classifier (singleton across runs within this process).
    # When the caller doesn't supply one, use the module-level singleton so
    # we don't reload the ~12MB YOLOv8n ONNX model on every webhook.
    if classifier is None:
        global _cached_classifier
        if _cached_classifier is None:
            log.info(
                f"[{alert_id}] motion_gate: loading YOLOv8n classifier "
                "(one-time, ~780ms)"
            )
            _cached_classifier = QuickClassifier()
        classifier = _cached_classifier

    thresholds, subjects = load_thresholds(camera_name)

    # ---- unified cross-diff: compute both bboxes in one pass ----
    # R-102: zero the OSD regions in the frames BEFORE the diff, so the
    # burned-in timestamp/label (ticking clock) can no longer trigger motion.
    # The crops below use the ORIGINAL pil_frames (unmasked), so the real
    # subject stays visible in the crop; only the diff computation sees the
    # masked frames. No mask entry for the camera -> no-op (frames unchanged).
    osd_rects = _load_osd_mask_rects(camera_name)
    diff_frames = _apply_osd_mask_to_frames(
        [np.asarray(f.convert("L"), dtype=np.uint8) for f in pil_frames],
        osd_rects,
    )
    bbox_a, bbox_b = compute_cross_diff_bboxes(
        diff_frames[0],
        diff_frames[1],
        diff_frames[2],
        diff_frames[3],
        min_area_px=min_area_px,
        pad_pct=DEFAULT_BBOX_PAD_PCT,
        cam_id=camera_name,
    )
    log.debug(
        f"[{alert_id}] motion_gate: compute_cross_diff_bboxes — "
        f"bbox_a={bbox_a} bbox_b={bbox_b}"
    )

    # Phase 6B.175 (reverted 2026-09-13): crop uses the SAME bbox that's
    # drawn on the composite. One bbox per crop slot — no AND, no fallback.
    # crop_a = bbox_a applied to frame_2 (subject WAS here);
    # crop_b = bbox_b applied to frame_3 (subject IS here).
    crop_bbox_a = bbox_a
    crop_bbox_b = bbox_b
    log.info(
        f"[{alert_id}] motion_gate: per-frame diff bbox (10% pct + round-mult-32) — "
        f"crop_bbox_a={crop_bbox_a} crop_bbox_b={crop_bbox_b}"
    )

    # ---- edge case: no motion detected by either diff ----
    # Phase 6B.171 STRICT commit (still in force): if there's no diff
    # motion at all (both diff bboxes None), suppress. No V2 carve-out.
    # Operator 2026-09-01: "I don't want a V2 mode fall back if the
    # differential boxes show that there's no actual differential motion."
    if bbox_a is None and bbox_b is None:
        log.info(
            f"[{alert_id}] motion_gate: no motion detected by either diff — suppressing"
        )
        return GateVerdict(
            classification="none",
            class_label=None,
            confidence=0.0,
            top_class="",
            top_confidence=0.0,
            frames=pil_frames,
            bbox_a=None,
            bbox_b=None,
            crop_bbox_a=None,
            crop_bbox_b=None,
            reason="no_server_motion",
        )

    # ---- edge case: diff bbox covers most of the frame (global change) ----
    # Operator directive 2026-09-20 21:35 EDT (precedent alert
    # 0b28a54b-5e72-5cb8-8fdb-fb98c9dcfbd6 on OUTSIDE_BACK_SOLAR): when
    # the diff bbox covers most of the frame, treat it as global-change
    # (IR exposure rebalance, grass in wind, lightning flash, raindrops
    # on lens, moth on dome) — NOT a localized subject moving. YOLO
    # inside such a large region clears whatever is in the frame (often
    # a stationary background vehicle) and produces a high-confidence
    # misclassification that the user does not want.
    #
    # Calibration on 2026-09-20 traffic (24h): 6 proceeded alerts all
    # had bbox > 60% of frame area, 0 proceeded alerts had 30-60%.
    # Threshold at 60% catches all 6 known false positives while losing
    # zero legitimate alerts.
    #
    # See get_global_change_max_pct() / _read_global_change_max_pct() for
    # the env var knob (FARMSURV_GLOBAL_CHANGE_MAX_PCT, default 60).
    global_change_max_pct = get_global_change_max_pct(camera_name)
    if global_change_max_pct > 0:
        frame_w, frame_h = frame_2_pil.size
        pct_a = _bbox_area_pct(crop_bbox_a, frame_w, frame_h)
        pct_b = _bbox_area_pct(crop_bbox_b, frame_w, frame_h)
        max_pct = max(pct_a, pct_b)
        if max_pct > global_change_max_pct:
            log.info(
                f"[{alert_id}] motion_gate: global_change — suppress since diff bbox "
                f"covers {max_pct:.1f}% of frame area (thresh={global_change_max_pct:.1f}%); "
                f"crop_bbox_a={crop_bbox_a} ({pct_a:.1f}%), "
                f"crop_bbox_b={crop_bbox_b} ({pct_b:.1f}%); "
                f"likely IR exposure rebalance / grass in wind / lightning / lens artifact."
            )
            return GateVerdict(
                classification="none",
                class_label=None,
                confidence=0.0,
                top_class="",
                top_confidence=0.0,
                frames=pil_frames,
                bbox_a=bbox_a,
                bbox_b=bbox_b,
                crop_bbox_a=crop_bbox_a,
                crop_bbox_b=crop_bbox_b,
                reason="global_change",
            )

    # ---- crop frames (in-memory + optional disk write) ----
    # In-memory PIL crops: always built (verdict.crop_a/b are the
    # authoritative copy on the hot path).
    # Phase 6B.169 §11.93: bbox_a/b describe the diff bbox (10% pct + mult-32
    # padded) between two frames. Apply each bbox to the EARLIER of the
    # two frames it was computed from — the moving subject is still
    # inside the bbox at the earlier frame.
    # Phase 6B.175 (reverted 2026-09-13): crop_bbox_a = bbox_a (applied to
    # frame_2), crop_bbox_b = bbox_b (applied to frame_3). If either is
    # None (one diff pair missed motion), still pass the other through.
    crop_a_pil = _pil_crop(frame_2_pil, crop_bbox_a) if crop_bbox_a else None
    crop_b_pil = _pil_crop(frame_3_pil, crop_bbox_b) if crop_bbox_b else None

    # ---- classify both crops ----
    # §11.176 (2026-09-06): gate writes NO crop files. The canonical
    # crop emitter is infra.alert_artifacts.prepare_alert_artifacts
    # (PRD-V2-024 US-024c). Gate disk writes for crop_a_path/crop_b_path
    # were legacy artifacts — zero consumers in single_pipeline or
    # per-class pipelines. classify_frame accepts PIL directly.
    verdict_a = _classify_crop(
        classifier, crop_a_pil, thresholds, timestamp=timestamp, camera_id=camera_name
    )
    verdict_b = _classify_crop(
        classifier, crop_b_pil, thresholds, timestamp=timestamp, camera_id=camera_name
    )

    log.debug(
        f"[{alert_id}] motion_gate: "
        f"crop_a={verdict_a.top_class}@{verdict_a.top_confidence:.2f}({verdict_a.decision}) "
        f"crop_b={verdict_b.top_class}@{verdict_b.top_confidence:.2f}({verdict_b.decision})"
    )

    # ---- route decision ----
    decision, class_label, confidence, reason = _route_decision(
        verdict_a, verdict_b, thresholds, v2=is_v2_enabled(), subjects=subjects
    )
    # Pick the higher-confidence verdict's raw top_class/top_confidence
    # for the debug fields on GateVerdict.
    top_verdict = (
        verdict_a if verdict_a.top_confidence >= verdict_b.top_confidence else verdict_b
    )
    top_class = top_verdict.top_class
    top_confidence = top_verdict.top_confidence

    # Gate-drop warning + JSONL logging (US-073c).
    # When the gate suppresses a detection because top_class is not in the
    # camera's subjects allowlist, emit a WARNING-level log and append a
    # record to data/gate_drops.jsonl. This ensures operators can see every
    # drop even when it's "by design" (per the allowlist).
    _emit_gate_drop_log(
        alert_id=alert_id,
        camera=camera_name,
        top_class=top_class,
        confidence=top_confidence,
        reason=reason,
    )

    elapsed_ms = (time.perf_counter() - t0) * 1000
    log.info(
        f"[{alert_id}] motion_gate: classification={decision} "
        f"top_class={top_class} top_confidence={top_confidence:.2f} "
        f"reason={reason} elapsed={elapsed_ms:.1f}ms"
    )

    # ---- pairwise differential image for Qwen (Phase 6B.144 §11.66) ----
    # Qwen3-VL gets the streak crops (crop_a, crop_b) and now also the
    # full-frame pairwise diff between frame_3 and frame_4. The diff is
    # bright where motion happened; stationary vehicles stay dark. This
    # gives Qwen the disambiguating signal that YOLO's bbox never had:
    # "the moving object is whatever lights up the diff."
    #
    # §11.176 (2026-09-06): gate no longer writes crop files — the
    # pairwise_diff PNG just annotates the per-frame subject AND
    # bboxes (crop_bbox_a / crop_bbox_b) as a visualization aid.
    pairwise_diff_path = _write_pairwise_diff_image(
        frame_3_pil, frame_4_pil, crop_bbox_a, crop_bbox_b, output_dir, alert_id
    )
    if pairwise_diff_path:
        log.debug(
            f"[{alert_id}] motion_gate: wrote pairwise_diff ({pairwise_diff_path})"
        )

    return GateVerdict(
        classification=decision,
        class_label=class_label,
        confidence=confidence,
        top_class=top_class,
        top_confidence=top_confidence,
        frames=pil_frames,
        crop_a=crop_a_pil,
        crop_b=crop_b_pil,
        bbox_a=bbox_a,
        bbox_b=bbox_b,
        crop_bbox_a=crop_bbox_a,
        crop_bbox_b=crop_bbox_b,
        frame_paths=frame_paths if keep_disk else [],
        crop_a_path=None,  # §11.176 (2026-09-06): gate no longer writes crops.
        crop_b_path=None,  # Canonical crop emitter is infra.alert_artifacts.prepare_alert_artifacts (PRD-V2-024 US-024c).
        pairwise_diff_path=pairwise_diff_path,
        raw_verdicts=[verdict_a, verdict_b],
        reason=reason,
    )
