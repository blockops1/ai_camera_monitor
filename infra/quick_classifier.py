"""
quick_classifier.py — Fast frame-level object classifier for the motion gate.

STATUS: provisional (gate-only, not used for final alert decisions)
THREAD SAFETY: single-threaded (CoreML EP doesn't benefit from concurrency)

INPUTS:
    - frame: str (path to JPEG) or PIL.Image
    - timestamp: datetime | None — used for night/day gate (Phase 6B.116 §11.47).
        When None and frame is a path, falls back to file mtime.
    - Env vars:
        MOTION_GATE_NIGHT_CONF_FLOOR (float, default 0.40)
        MOTION_GATE_NIGHT_BRIGHTNESS_RATIO (float, default 1.5)
        MOTION_GATE_NIGHT_SUPPRESS_ENABLED (0|1, default 0) — feature flag.
        MOTION_GATE_PRIORITY_FLOOR (float, default 0.30) — §11.110:
            surveillance-class detections below this conf do not activate
            priority (treated as noise).
        FARMSURV_ORT_INTRA_OP_THREADS (int, default 2, min 1) — onnxruntime
            SessionOptions.intra_op_num_threads. Caps the per-session thread
            pool (read at session construction, not import time).

OUTPUTS:
    QuickVerdict dataclass with: top_class, top_confidence, decision,
    n_detections, raw_predictions. decision ∈ {"suppress", "pass_with_hint", "pass"}.

PUBLIC API:
    QuickClassifier(model_path, confidence_threshold, keep_classes, raw_score_threshold)
        Load YOLOv8n ONNX via onnxruntime + CoreML EP.
    classify_frame(frame, timestamp=None) -> QuickVerdict
        Run inference on a single frame. Returns gate verdict.
    classify_batch(frame_paths, timestamps=None) -> list[QuickVerdict]
        Sequential batch classification.

DOES NOT DO:
    - Run Qwen3-VL or any LLM
    - Detect motion (uses infra/motion_detector.py output)
    - Train or fine-tune the model (COCO weights only)

CALLED BY:
    - listener/motion_gate_pipeline.py: classify_frames (primary)
    - listener/_gate_aware_capture.py: QuickClassifier() factory
    - scripts/probe_quick_classifier.py
    - scripts/probe_night_reflections.py (Phase 6B.116)

CALLS INTO:
    - onnxruntime: model inference (CoreML EP on Apple Silicon)
    - PIL: image load
    - scripts.export_yolo_dynamic: pad_to_multiple_of_32 helper
    - numpy: tensor prep + brightness stats
    - numpy: NMS for duplicate detection removal
    - infra/time_of_day: is_night_at_edt() for night/day signal

RELATED:
    - infra/motion_detector.py: provides the bbox / crop this classifies
    - infra/vision_analyzer.py: receives the hint when gate passes
    - models/yolov8n.onnx: the pretrained model (COCO, ~12MB,
      sha256=b2bc52f40e8e...1589cbd, official ultralytics v8.4.0).
      Download: curl -sSL -o models/yolov8n.onnx
      https://github.com/ultralytics/assets/releases/download/v8.4.0/yolov8n.onnx
      Verify: shasum -a 256 models/yolov8n.onnx
    - PLAN.md §11.41.7 + §11.47 — night-mode gate history
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import tempfile
import urllib
import urllib.request
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

# SHA256 pins for the YOLOv8n ONNX model.
# 'official'  = ultralytics v8.4.0 release (the trusted source).
# 'operator-export' = operator's own dynamic-axes export (US-019a).
# The download path verifies against 'official'; any other hash is rejected
# unless the operator adds it via FARMSURV_YOLO_ALLOW_EXTRA_SHA.
_YOLO_SHA256_PINS: dict[str, str] = {
    "official": "b2bc52f40e8e1c532427d5bde3575a5d5b571b739fab2c6df443733ed1589cbd",
    "operator-export": "b4ee8cd940e37cb9287b29845fb7dad18b021f578884c45c02758891f19e0b3f",
}
# Allowed extra SHA256 hex digest (64 chars), read from env. Empty default.
# Lets the operator add an ad-hoc hash without code edit (e.g. fine-tuned
# model produced by a later export). Value is validated: must be exactly 64
# lowercase hex chars.
_EXTRA_SHA256_RAW = os.environ.get("FARMSURV_YOLO_ALLOW_EXTRA_SHA", "").strip()
if _EXTRA_SHA256_RAW:
    if len(_EXTRA_SHA256_RAW) == 64 and all(
        c in "0123456789abcdef" for c in _EXTRA_SHA256_RAW
    ):
        _YOLO_SHA256_PINS["extra"] = _EXTRA_SHA256_RAW
    else:
        raise RuntimeError(
            f"FARMSURV_YOLO_ALLOW_EXTRA_SHA must be 64 lowercase hex chars; "
            f"got '{_EXTRA_SHA256_RAW}' ({len(_EXTRA_SHA256_RAW)} chars)"
        )

# UTC alias kept for compat shim — PLW0127 suppressed (explicit design, not accident)
# ruff: noqa: PLW0127
UTC = UTC  # compat shim for Python 3.9 (UTC was added in 3.11)

import numpy as np
import onnxruntime as ort
from PIL import Image

from infra.env_required import _require_csv_env, _require_env_lower_bool

log = logging.getLogger("quick_classifier")

# Phase 6B.116 §11.47 — night suppression env vars.
# MOTION_GATE_NIGHT_SUPPRESS_ENABLED: operator-significant -- must be set
# explicitly (no default). Set to 1 after validation.
NIGHT_SUPPRESS_ENABLED = _require_env_lower_bool("MOTION_GATE_NIGHT_SUPPRESS_ENABLED")
# Tuning knobs with sensible defaults (override via env if needed).
NIGHT_CONF_FLOOR = float(os.environ.get("MOTION_GATE_NIGHT_CONF_FLOOR", "0.40"))
NIGHT_BRIGHTNESS_RATIO = float(
    os.environ.get("MOTION_GATE_NIGHT_BRIGHTNESS_RATIO", "1.5")
)

# COCO classes that are physically implausible for outdoor night surveillance.
# At night with high IR illumination (brightness_ratio > 1.5), the day model
# frequently fires on indoor objects / wrong classes. These are always noise.
# yolov8m shifts FPs into a higher conf band than yolov8n, so a conf-only
# heuristic misses them — class-based filtering catches them regardless of model.
NIGHT_IMPLAUSIBLE_CLASSES = frozenset({
    # Indoor furniture / fixtures
    "chair", "couch", "bed", "dining table", "toilet", "potted plant",
    # Indoor items
    "tv", "laptop", "mouse", "remote", "keyboard", "cell phone",
    "microwave", "oven", "toaster", "sink", "refrigerator", "book",
    "vase", "clock", "scissors",
    # Tableware / food
    "bottle", "wine glass", "cup", "fork", "knife", "spoon", "bowl",
    "banana", "apple", "sandwich", "orange", "broccoli", "carrot",
    "hot dog", "pizza", "donut", "cake",
    # Wrong-domain vehicles (rural surveillance property, no tracks/planes)
    "train", "airplane", "boat",
    # Sports / leisure items not relevant outdoors
    "frisbee", "skis", "snowboard", "sports ball", "kite", "skateboard",
    "surfboard", "tennis racket", "baseball bat", "baseball glove",
})

if NIGHT_SUPPRESS_ENABLED:
    log.info(
        f"quick_classifier: night suppression ENABLED "
        f"(conf_floor={NIGHT_CONF_FLOOR}, brightness_ratio={NIGHT_BRIGHTNESS_RATIO}, "
        f"implausible_classes={len(NIGHT_IMPLAUSIBLE_CLASSES)})"
    )

# V2-069: per-camera + per-class night suppress (motion-gate layer).
# These are lazy-read functions using _require_csv_env. They are NOT
# module-level constants because _load_home_env() must run first
# (see daemon.py main() -- env loaded before any infra imports).
#
# Comma-separated camera slugs; empty result is allowed (operator
# chose disable). Optional comma-separated class names; empty =
# suppress all classes on listed cameras.
def _get_suppress_cameras() -> list[str]:
    """Return the parsed FARMSURV_NIGHT_SUPPRESS_CAMERAS value from os.environ."""
    return _require_csv_env("FARMSURV_NIGHT_SUPPRESS_CAMERAS")


def _get_suppress_classes() -> list[str]:
    """Return the parsed FARMSURV_NIGHT_SUPPRESS_CLASSES value from os.environ."""
    return _require_csv_env("FARMSURV_NIGHT_SUPPRESS_CLASSES")


# Warn at import time if classes are listed but cameras is empty.
# Wrapped in try/except because _require_csv_env raises RuntimeError
# when the var is unset; if env is not loaded yet (e.g., test import
# before _load_home_env), skip the warning. The real check at runtime
# reads env fresh each call.
try:
    if not _get_suppress_cameras() and _get_suppress_classes():
        log.warning(
            f"quick_classifier: night_suppress_class_without_camera "
            f"classes={_get_suppress_classes()} cameras=[] -- no-op until cameras listed"
        )
except RuntimeError:
    # Env not loaded yet (e.g., test import or standalone script).
    # The real check at runtime will work correctly.
    pass

# COCO 80 classes (YOLOv8n output order — class index 0..79)
# Full list at https://github.com/ultralytics/ultralytics/blob/main/ultralytics/cfg/datasets/coco.yaml
COCO_NAMES: list[str] = [
    "person", "bicycle", "car", "motorcycle", "airplane", "bus", "train",
    "truck", "boat", "traffic light", "fire hydrant", "stop sign",
    "parking meter", "bench", "bird", "cat", "dog", "horse", "sheep", "cow",
    "elephant", "bear", "zebra", "giraffe", "backpack", "umbrella", "handbag",
    "tie", "suitcase", "frisbee", "skis", "snowboard", "sports ball", "kite",
    "baseball bat", "baseball glove", "skateboard", "surfboard", "tennis racket",
    "bottle", "wine glass", "cup", "fork", "knife", "spoon", "bowl", "banana",
    "apple", "sandwich", "orange", "broccoli", "carrot", "hot dog", "pizza",
    "donut", "cake", "chair", "couch", "potted plant", "bed", "dining table",
    "toilet", "tv", "laptop", "mouse", "remote", "keyboard", "cell phone",
    "microwave", "oven", "toaster", "sink", "refrigerator", "book", "clock",
    "vase", "scissors", "teddy bear", "hair drier", "toothbrush",
]

# Classes we care about for the surveillance use case. Everything else is
# treated as "noise / not a real alert" for the gate decision.
KEEP_CLASSES_DEFAULT: frozenset[str] = frozenset({
    "person", "bicycle", "car", "motorcycle", "bus", "truck",
    "cat", "dog", "horse", "sheep", "cow", "bear", "bird",
})

# §11.110 — Surveillance-class priority buckets (Phase 6B.110 §11.40).
# When multiple detections exist, the highest-confidence one wins BY DEFAULT,
# but a surveillance class with `conf >= PRIORITY_FLOOR` outranks a
# higher-confidence non-surveillance detection. Tiers (lower = higher priority):
#   0 = PERSON_CLASSES   (e.g. "person")
#   1 = VEHICLE_CLASSES  (e.g. "car", "truck")
#   2 = ANIMAL_CLASSES   (e.g. "dog", "cat", "cow")
#   3 = other            (no surveillance meaning — treated as noise)
# Union of these three = KEEP_CLASSES_DEFAULT (verified by test).
PERSON_CLASSES: frozenset[str] = frozenset({"person"})
VEHICLE_CLASSES: frozenset[str] = frozenset(
    {"bicycle", "car", "motorcycle", "bus", "truck"}
)
ANIMAL_CLASSES: frozenset[str] = frozenset(
    {"cat", "dog", "horse", "sheep", "cow", "bear", "bird"}
)


def _class_to_bucket(class_id: int) -> Literal['vehicle', 'person', 'animal', 'none']:
    """Map a COCO class_id to its surveillance bucket.

    Mapping rule: person classes → 'person', vehicle classes → 'vehicle',
    animal classes → 'animal', everything else → 'none'.
    """
    if class_id >= len(COCO_NAMES):
        return 'none'
    name = COCO_NAMES[class_id]
    if name in PERSON_CLASSES:
        return 'person'
    if name in VEHICLE_CLASSES:
        return 'vehicle'
    if name in ANIMAL_CLASSES:
        return 'animal'
    return 'none'


# Priority floor — a surveillance-class detection must clear this conf to
# activate priority. Below the floor, the detection is treated as noise
# even if it IS a surveillance class. Default 0.30 sits below
# DEFAULT_CONFIDENCE_THRESHOLD (0.40) so a 0.35-conf person beats a
# 0.85-conf non-surveillance detection via priority.
DEFAULT_PRIORITY_FLOOR = 0.30
MOTION_GATE_PRIORITY_FLOOR = float(os.environ.get(
    "MOTION_GATE_PRIORITY_FLOOR", str(DEFAULT_PRIORITY_FLOOR)
))

# Default confidence threshold below which we suppress.
# Tuned empirically on the operator's gatekeeper-camera corpus —
# see PLAN.md §11.NN (planned).
# 0.40 means: if the model isn't 40%+ sure it's one of the COCO objects
# (after NMS), suppress. Shadows and flares typically score 0.10-0.30.
DEFAULT_CONFIDENCE_THRESHOLD = 0.40

def _download_model(url: str, dest: Path) -> None:
    """Download the YOLOv8n ONNX model to *dest*, verifying SHA256 on write.

    The downloaded bytes are streamed through hashlib.sha256; the final digest
    is compared against ``_YOLO_SHA256_PINS['official']``.  A mismatch raises
    ``RuntimeError``, the corrupt file is deleted, and the download path
    refuses to load.

    Args:
        url: https URL to download.
        dest: file path to write.

    Raises:
        RuntimeError: on hash mismatch or network error.
    """
    log.info(f"quick_classifier: downloading model from {url}")
    dest.parent.mkdir(parents=True, exist_ok=True)

    # Stream the download so we hash on-the-fly without loading the full file
    # into memory (model is ~12 MB, but streaming is safer for future growth).
    expected = _YOLO_SHA256_PINS["official"]
    h = hashlib.sha256()
    chunk_size = 1024 * 1024  # 1 MiB

    try:
        req = urllib.request.Request(url, headers={"User-Agent": "farm-surveillance-v2"})
        with urllib.request.urlopen(req, timeout=300) as response, tempfile.NamedTemporaryFile(
            dir=dest.parent, delete=False, suffix=".tmp"
        ) as tmp:
            while True:
                chunk = response.read(chunk_size)
                if not chunk:
                    break
                h.update(chunk)
                tmp.write(chunk)
            tmp_path = Path(tmp.name)
    except Exception as exc:
        # Clean up partial download on any failure
        tmp_path = Path(tmp.name) if "tmp" in dir() else None
        if tmp_path and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise RuntimeError(f"quick_classifier: download failed from {url}: {exc}") from exc

    digest = h.hexdigest()
    if digest != expected:
        # Hash mismatch — delete the corrupt file and refuse to load.
        if tmp_path and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise RuntimeError(
            f"quick_classifier: SHA256 hash mismatch for downloaded model "
            f"(expected {expected}, got {digest}). The model file has been "
            f"deleted. Verify the download source. "
            f"Official: https://github.com/ultralytics/assets/releases/download/v8.4.0/yolov8n.onnx"
        )

    # Move temp file into final location (atomic on same filesystem).
    tmp_path.replace(dest)
    log.info(f"quick_classifier: model downloaded and verified (sha256={digest[:16]}...)")


def verify_model_sha256(model_path: Path) -> str:
    """Compute SHA256 of an existing model file and verify against pins.

    Checks the file against all keys in ``_YOLO_SHA256_PINS``.  Returns the
    pin name ('official', 'operator-export', or 'extra') on match, or raises
    ``RuntimeError`` with the actual digest if nothing matches.

    Args:
        model_path: path to the ONNX model file.

    Returns:
        Pin name that matched.

    Raises:
        RuntimeError: if the file's hash does not match any pin.
    """
    h = hashlib.sha256()
    with model_path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    digest = h.hexdigest()

    # Find which pin (if any) matches.
    for name, pin in _YOLO_SHA256_PINS.items():
        if digest == pin:
            log.info(f"quick_classifier: model matches pin '{name}'")
            return name

    _shown = {k: v[:16] + "..." for k, v in _YOLO_SHA256_PINS.items()}
    raise RuntimeError(
        f"quick_classifier: SHA256 hash mismatch for model at {model_path} "
        f"(got {digest}, expected one of {_shown})"
    )


# YOLOv8n dynamic-axes ONNX accepts any (h, w) where h%32==0 AND w%32==0.
# The caller pads crops via pad_to_multiple_of_32() before inference.

# Default model path (relative to project root). Official ultralytics v8.4.0:
#   curl -sSL -o models/yolov8n.onnx \
#     https://github.com/ultralytics/assets/releases/download/v8.4.0/yolov8n.onnx
# SHA256: b2bc52f40e8e1c532427d5bde3575a5d5b571b739fab2c6df443733ed1589cbd
# Verify after download:
#   shasum -a 256 models/yolov8n.onnx
DEFAULT_MODEL_PATH = "models/yolov8n.onnx"


@dataclass
class QuickVerdict:
    """Result of classify_frame().

    decision: "suppress" (gate says skip Qwen, log + drop)
              "pass_with_hint" (gate says real object, pass hint to Qwen)
              "pass" (uncertain, let Qwen decide without hint)
    top_class: best COCO class name (str)
    top_confidence: confidence of top prediction (float 0..1)
    n_detections: total number of detections above raw_threshold (int)
    raw_predictions: list of (class_name, confidence, bbox_xyxy) tuples
    reason: Phase 6B.116 — human-readable explanation of WHY the decision is
            what it is. Used by _route_decision to surface a meaningful reason
            in the operator log (motion_gate: suppressed (...)). Examples:
              - "no_object_detected" — yolov8n found nothing
              - "night_low_confidence" — night + conf < MOTION_GATE_NIGHT_CONF_FLOOR
              - "night_implausible_class" — night + class in NIGHT_IMPLAUSIBLE_CLASSES
              - "class_below_threshold" — day gate per-class threshold not met
              - None — pass / pass_with_hint (no override reason needed)
    """

    top_class: str
    top_confidence: float
    decision: str
    n_detections: int = 0
    raw_predictions: list[tuple[str, float, tuple[int, int, int, int]]] = field(default_factory=list)
    reason: str | None = None


def _ort_intra_op_threads() -> int:
    """Return the ORT intra-op thread cap from FARMSURV_ORT_INTRA_OP_THREADS.

    Default 2, minimum 1. Invalid values fall back to the default with a
    warning (never crash inference over a tuning knob).
    """
    raw = os.environ.get("FARMSURV_ORT_INTRA_OP_THREADS", "2").strip()
    try:
        n = int(raw)
    except ValueError:
        log.warning(
            f"quick_classifier: invalid FARMSURV_ORT_INTRA_OP_THREADS={raw!r}; "
            "using default 2"
        )
        return 2
    return max(1, n)


class QuickClassifier:
    """ONNX Runtime wrapper for YOLOv8n with CoreML acceleration on Apple Silicon.

    Loads the model once at construction. classify_frame() / classify_batch()
    are stateless — call them as many times as needed.

    Threading: CoreML execution provider doesn't benefit from concurrent
    inference calls. Use sequential classify_batch() rather than threading.
    """

    def __init__(
        self,
        model_path: str = DEFAULT_MODEL_PATH,
        confidence_threshold: float = DEFAULT_CONFIDENCE_THRESHOLD,
        keep_classes: frozenset[str] | None = None,
        raw_score_threshold: float = 0.25,
    ) -> None:
        """Load the ONNX model and configure gate parameters.

        Args:
            model_path: path to yolov8n.onnx file
            confidence_threshold: gate threshold for suppression (0..1)
            keep_classes: COCO classes that count as "real" detections
            raw_score_threshold: minimum score to keep a raw YOLO detection
                before NMS (lower = more candidates, slower; 0.25 is the
                Ultralytics default)
        """
        if not Path(model_path).is_file():
            # Operator 2026-09-08 directive: HARD FAIL on missing model.
            # Never silently degrade — a missing model means the gate cannot
            # run, and silently letting the gate suppress every alert would
            # mask the real problem. Log FATAL (visible in
            # logs/daemon-error.log once US-016d wires basicConfig) and exit.
            log.fatal(
                "quick_classifier: model file missing at %s. "
                "Download with: curl -sSL -o %s "
                "https://github.com/ultralytics/assets/releases/download/v8.4.0/yolov8n.onnx",
                model_path,
                model_path,
            )
            raise SystemExit(1)

        # Use CoreML execution provider if available (Apple Silicon GPU/ANE),
        # fall back to CPU otherwise. With the 640x640 letterbox preprocessor
        # in classify_frame(), CoreML compiles one plan for the canonical
        # shape and never recompiles — no shape-related crashes.
        providers = ort.get_available_providers()
        preferred = [
            p for p in ("CoreMLExecutionProvider", "CPUExecutionProvider")
            if p in providers
        ] or ["CPUExecutionProvider"]
        # Cap the onnxruntime intra-op thread pool. The default lets ORT size
        # the pool from CPU cores, which spawned ~200 threads in the listener.
        # Read the env var at construction time (not import time) so a late
        # env load still takes effect.
        intra_op = _ort_intra_op_threads()
        sess_options = ort.SessionOptions()
        sess_options.intra_op_num_threads = intra_op
        log.info(
            f"quick_classifier: loading {model_path} with providers={preferred} "
            f"intra_op_num_threads={intra_op}"
        )
        self.session = ort.InferenceSession(
            model_path, sess_options=sess_options, providers=preferred
        )
        self.input_name = self.session.get_inputs()[0].name
        self.output_name = self.session.get_outputs()[0].name

        self.confidence_threshold = confidence_threshold
        self.keep_classes = keep_classes or KEEP_CLASSES_DEFAULT
        self.raw_score_threshold = raw_score_threshold

        log.info(
            f"quick_classifier: ready "
            f"(threshold={confidence_threshold}, keep_classes={len(self.keep_classes)})"
        )

    def classify_frame(
        self,
        frame: str | Image.Image,
        timestamp: datetime | None = None,
        camera_id: str | None = None,
    ) -> QuickVerdict:
        """Run inference on a single frame and return the gate verdict.

        Args:
          frame: either a path to a JPEG file, or an in-memory PIL.Image.
            Phase 6B.115 (§11.46.6): the gate hands in PIL crops directly
            to avoid a temp-file round-trip when GATE_KEEP_DISK_ARTIFACTS=false.
          timestamp: optional datetime used for night-mode suppression
            (Phase 6B.116 §11.47). When None and frame is a path, falls back
            to the file's mtime. When None and frame is a PIL.Image, the
            day/night signal is unknown → suppression skipped.
          camera_id: optional camera slug for per-camera night suppress
            (V2-069). When None, per-camera suppress is skipped.

        Returns:
          QuickVerdict with decision ∈ {"suppress", "pass_with_hint", "pass"}
        """
        if isinstance(frame, Image.Image):
            img = frame.convert("RGB")
            frame_path = None
        else:
            frame_path = Path(frame)
            try:
                img = Image.open(frame).convert("RGB")
            except (OSError, Image.UnidentifiedImageError) as err:
                log.warning(f"quick_classifier: failed to load {frame}: {err}")
                return QuickVerdict(
                    top_class="error", top_confidence=0.0, decision="pass",
                    n_detections=0,
                )

        # Preprocess: letterbox to 640x640, normalize to [0,1], NCHW float32.
        # Letterboxing (resize + center on 640x640 black canvas) replaces the
        # old pad-to-multiple-of-32 pipeline. Reason: CoreML's plan-builder
        # fails on input shapes outside its safe envelope (a documented
        # defect, microsoft/onnxruntime#20372) — wide crops (e.g. 512x1728)
        # and tall crops (e.g. 1728x512) raise "dynamically resizing for
        # sequence length" on every shape after the first, and the failure
        # is sticky per session. Letterboxing guarantees a single canonical
        # input shape (1, 3, 640, 640), which CoreML compiles one plan for
        # and never recompiles — no crashes, no plan-builder surprises.
        # The model is fully convolutional and was trained at 640x640, so
        # letterboxed inputs are within its expected distribution.
        img_array = _letterbox_640(img)
        h = w = 640

        # Inference
        try:
            raw_output = self.session.run(
                [self.output_name], {self.input_name: img_array}
            )[0]
        except Exception as primary_err:
            # CoreML plan-builder can fail on certain input shapes with
            # "Failure dynamically resizing for sequence length" — a known
            # CoreML EP defect (microsoft/onnxruntime#20372). With the
            # 640x640 letterbox preprocessor above, this should never fire
            # — but if it does, we log the failure to JSONL so we can see
            # what shape reached the model. We do NOT silently fall back
            # to CPU: that path was 5-10x slower and operator (2026-09-17)
            # asked to lock every CPU use for review. The caller will see
            # the exception and route accordingly.
            err_msg = str(primary_err).split("\n")[0][:120]
            _log_coreml_failure(
                shape_in=getattr(img, "size", None),
                shape_to_model=tuple(img_array.shape),
                err=err_msg,
            )
            log.exception(
                f"quick_classifier: CoreML inference failed on "
                f"shape {tuple(img_array.shape)}: {err_msg}"
            )
            raise
        # Ensure 2D (84, N) for postprocess
        output_2d: np.ndarray = np.asarray(raw_output).reshape(84, -1)

        # Postprocess: NMS — bboxes are in native pixel coords (pre-pad space)
        detections = _postprocess(
            output_2d,
            conf_threshold=self.raw_score_threshold,
            iou_threshold=0.45,
            orig_h=h,
            orig_w=w,
        )

        # Build verdict from detections
        if not detections:
            return QuickVerdict(
                top_class="none", top_confidence=0.0, decision="suppress",
                n_detections=0, reason="no_object_detected",
            )

        # Sort by confidence desc
        detections.sort(key=lambda d: d[1], reverse=True)
        # §11.110 — surveillance-class priority (Phase 6B.110 §11.40).
        # Pick top detection by tier (person > vehicle > animal > other) when
        # the surveillance-class detection clears MOTION_GATE_PRIORITY_FLOOR.
        # When no surveillance class clears the floor, fall back to highest
        # conf (existing behavior — see _select_top_detection docstring).
        selected = _select_top_detection(
            detections, floor=MOTION_GATE_PRIORITY_FLOOR
        )
        if selected is None:
            # No detections at all (defensive — should be unreachable since
            # we returned "none" above for empty detections, but covers the
            # case where every detection somehow filtered to nothing).
            return QuickVerdict(
                top_class="none", top_confidence=0.0, decision="suppress",
                n_detections=0, reason="no_object_detected",
            )
        top_class_id, top_conf, _top_bbox = selected
        top_class = COCO_NAMES[top_class_id]

        # Gate decision
        reason: str | None = None
        if top_conf < self.confidence_threshold:
            decision = "suppress"
            reason = "class_below_threshold"
        elif top_class in self.keep_classes:
            decision = "pass_with_hint"
        else:
            decision = "pass"

        # Phase 6B.116 §11.47 — night suppression override.
        # When enabled, and the timestamp is in the night window, AND the
        # frame's bottom-half is brighter than its top-half (the IR-illuminated
        # night signature), we suppress if EITHER:
        #   (a) top detection conf < NIGHT_CONF_FLOOR (low-confidence noise), OR
        #   (b) top class is in NIGHT_IMPLAUSIBLE_CLASSES (indoor / wrong-domain
        #       objects that can't realistically be on a rural property at night).
        # This dual condition handles both:
        #   - yolov8n: noise at conf 0.25-0.40 → caught by (a)
        #   - yolov8m: noise shifted to conf 0.40-0.50, wrong class → caught by (b)
        if (
            NIGHT_SUPPRESS_ENABLED
            and decision in ("pass_with_hint", "pass")
            and (
                top_conf < NIGHT_CONF_FLOOR
                or top_class in NIGHT_IMPLAUSIBLE_CLASSES
            )
            and _should_apply_night_suppression(img, timestamp, frame_path)
        ):
            log.debug(
                f"night suppression: class={top_class} conf={top_conf:.2f} → suppress"
            )
            decision = "suppress"
            # Phase 6B.116 — reason plumbing. The two suppression triggers have
            # different operator meanings so we surface them separately:
            #   - night_low_confidence — yolov8n noise at night (most common case)
            #   - night_implausible_class — wrong-domain class at night (e.g. tv, laptop)
            # Without this, the operator log would lump both into the generic
            # "no_object_detected" or "class_below_threshold" reason and lose the
            # signal that the night heuristic was the suppressor.
            if top_class in NIGHT_IMPLAUSIBLE_CLASSES:
                reason = "night_implausible_class"
            else:
                reason = "night_low_confidence"

        # V2-069: per-camera + per-class night suppress.
        # When the timestamp is in the night window AND the camera is in the
        # suppress list AND (classes list is empty OR class is in the list),
        # suppress regardless of confidence. This is additive to the
        # existing night suppression block above.
        if (
            camera_id is not None
            and night_suppress_match(camera_id, top_class)
            and timestamp is not None
            and _is_night_at_edt(timestamp)
        ):
            log.info(
                f"quick_classifier: night_suppressed "
                f"camera={camera_id} class={top_class} conf={top_conf:.2f}"
            )
            decision = "suppress"
            reason = "night_suppress_camera_class"

        raw = [
            (COCO_NAMES[cls], conf, bbox) for cls, conf, bbox in detections
        ]
        return QuickVerdict(
            top_class=top_class,
            top_confidence=top_conf,
            decision=decision,
            n_detections=len(detections),
            raw_predictions=raw,
            reason=reason,
        )

    def classify_batch(
        self,
        frame_paths: list[str],
        timestamps: list | None = None,
    ) -> list[QuickVerdict]:
        """Sequential batch classification. Returns one verdict per frame.

        Args:
          frame_paths: list of JPEG paths
          timestamps: optional list of datetime objects (one per frame) for
            night suppression. If shorter than frame_paths, missing entries
            fall back to file mtime.
        """
        if timestamps is None:
            timestamps = [None] * len(frame_paths)
        elif len(timestamps) < len(frame_paths):
            timestamps = list(timestamps) + [None] * (len(frame_paths) - len(timestamps))
        return [
            self.classify_frame(p, ts) for p, ts in zip(frame_paths, timestamps)
        ]


# §11.110 — surveillance-class priority selection (Phase 6B.110 §11.40).
def _class_priority(class_id: int) -> int:
    """Return surveillance-class priority tier for a COCO class_id.

    0 = person, 1 = vehicle, 2 = animal, 3 = other.

    Pure function — testable without a QuickClassifier instance or ONNX model.
    """
    name = COCO_NAMES[class_id]
    if name in PERSON_CLASSES:
        return 0
    if name in VEHICLE_CLASSES:
        return 1
    if name in ANIMAL_CLASSES:
        return 2
    return 3


def _select_top_detection(
    detections: list[tuple[int, float, tuple[int, int, int, int]]],
    floor: float,
) -> tuple[int, float, tuple[int, int, int, int]] | None:
    """Pick the top detection using surveillance-class priority.

    Args:
      detections: list of (class_id, conf, bbox) tuples. Caller is responsible
        for any prior sorting (we don't re-sort).
      floor: priority floor — a surveillance-class detection must clear this
        confidence to activate priority. Below the floor, the detection is
        treated as noise even if it IS a surveillance class.

    Returns:
      The selected (class_id, conf, bbox), or None if `detections` is empty.

    Selection logic:
      1. Among detections whose class is in PERSON/VEHICLE/ANIMAL AND whose
         conf >= floor, pick the lowest priority tier (person wins over
         vehicle wins over animal). Within the same tier, highest conf wins.
      2. If no detection clears the priority condition, return the
         highest-conf detection overall (existing "highest conf wins"
         behavior, preserved for backward compatibility).

    Pure function — testable without a QuickClassifier instance or ONNX model.
    """
    if not detections:
        return None

    # Tier 1 — surveillance classes above floor.
    eligible = [
        d for d in detections
        if d[1] >= floor and _class_priority(d[0]) < 3
    ]
    if eligible:
        # Lowest priority number = highest tier; tie-break by conf desc.
        eligible.sort(key=lambda d: (_class_priority(d[0]), -d[1]))
        return eligible[0]

    # Tier 2 — fall back to highest confidence overall.
    return max(detections, key=lambda d: d[1])


# ---------------------------------------------------------------------------
# Pure-numpy NMS (no external dependencies)
# ---------------------------------------------------------------------------

def _nms(boxes: np.ndarray, scores: np.ndarray, iou_threshold: float) -> np.ndarray:
    """Non-maximum suppression — pure numpy implementation.

    Args:
        boxes: (N, 4) or (N, 5) array of bounding boxes.
            If (N, 4): columns are (x1, y1, x2, y2).
            If (N, 5): columns are (x1, y1, x2, y2, extra) — extra column
            is ignored.
        scores: (N,) array of confidence scores.
        iou_threshold: IoU threshold for suppression.

    Returns:
        Array of indices to keep, sorted by score descending.
    """
    if boxes.size == 0:
        return np.array([], dtype=np.int64)

    # Strip to (N, 4) if (N, 5) — first 4 cols are xyxy
    if boxes.shape[1] == 5:
        boxes = boxes[:, :4]

    # Compute areas
    areas = (boxes[:, 2] - boxes[:, 0]) * (boxes[:, 3] - boxes[:, 1])

    # Sort by score descending
    order = np.argsort(scores)[::-1]

    keep = []
    while order.size > 0:
        # Keep the highest-score box
        i = order[0]
        keep.append(i)

        # Compute IoU of remaining boxes with the current best box
        xx1 = np.maximum(boxes[order[1:], 0], boxes[i, 0])
        yy1 = np.maximum(boxes[order[1:], 1], boxes[i, 1])
        xx2 = np.minimum(boxes[order[1:], 2], boxes[i, 2])
        yy2 = np.minimum(boxes[order[1:], 3], boxes[i, 3])

        w = np.maximum(0.0, xx2 - xx1)
        h = np.maximum(0.0, yy2 - yy1)
        inter = w * h

        iou = inter / (areas[order[0]] + areas[order[1:]] - inter + 1e-7)

        # Keep boxes with IoU below threshold
        inds = np.where(iou <= iou_threshold)[0]
        order = order[inds + 1]

    return np.array(keep, dtype=np.int64)


# ---------------------------------------------------------------------------
# Image preprocessing
# ---------------------------------------------------------------------------

# CoreML's plan-builder has a documented defect (microsoft/onnxruntime#20372):
# it fails on input shapes outside a narrow envelope (≤640 in both dims,
# aspect ratio ≤ ~2), and once a session has been bound to a shape, subsequent
# calls with different shapes trigger plan recompilation that fails with
# "Failure dynamically resizing for sequence length" — a sticky per-session
# failure. Letterboxing every crop to a fixed 640x640 is the simplest way to
# guarantee one canonical input shape that CoreML handles reliably.
LETTERBOX_SIZE = 640

# Operator directive (2026-09-17): any path that ends up running inference on
# CPU must be recorded for review — not silently substituted. We log to JSONL
# so the operator can grep it later and decide what to do. Path is resolved
# relative to the repo root (above infra/) so the logger works no matter where
# the daemon is started from.
REPO_ROOT = Path(__file__).resolve().parent.parent
COREML_FAILURE_LOG = REPO_ROOT / "logs" / "coreml_failures.jsonl"


def _letterbox_640(img: Image.Image) -> np.ndarray:
    """Letterbox a PIL.Image to a (1, 3, 640, 640) NCHW float32 tensor in [0,1].

    The image is resized so its longer side becomes 640 (preserving aspect
    ratio), then centered on a 640x640 black canvas. Output is the canonical
    input shape for YOLOv8n trained at 640x640.

    Returns a numpy array with shape (1, 3, 640, 640), dtype float32, range
    [0, 1].
    """
    if img.mode != "RGB":
        img = img.convert("RGB")
    w, h = img.size
    if (h, w) == (LETTERBOX_SIZE, LETTERBOX_SIZE):
        arr = np.asarray(img, dtype=np.float32) / 255.0
        return arr.transpose(2, 0, 1)[None]

    # Compute scale to fit the longer side to 640, preserving aspect ratio.
    scale = LETTERBOX_SIZE / max(h, w)
    new_h = round(h * scale)
    new_w = round(w * scale)
    # Round to nearest multiple of 32 (YOLO stride) so the model gets a clean
    # spatial shape.
    new_h = max(32, (new_h + 16) // 32 * 32)
    new_w = max(32, (new_w + 16) // 32 * 32)

    resized = img.resize((new_w, new_h), Image.Resampling.BILINEAR)

    # Center on 640x640 black canvas.
    canvas = np.zeros((LETTERBOX_SIZE, LETTERBOX_SIZE, 3), dtype=np.uint8)
    pad_top = (LETTERBOX_SIZE - new_h) // 2
    pad_left = (LETTERBOX_SIZE - new_w) // 2
    canvas[pad_top:pad_top + new_h, pad_left:pad_left + new_w] = np.array(resized)

    arr = canvas.astype(np.float32) / 255.0
    return arr.transpose(2, 0, 1)[None]  # HWC -> CHW -> NCHW


def _log_coreml_failure(
    shape_in: tuple[int, int] | None,
    shape_to_model: tuple[int, int, int, int],
    err: str,
) -> None:
    """Append a JSONL record describing a CoreML inference failure.

    With the 640x640 letterbox preprocessor this should never fire — but if
    it does, the operator (2026-09-17) wants the failure recorded for review
    rather than silently swallowed. The file is appended-to, never truncated.
    """
    try:
        COREML_FAILURE_LOG.parent.mkdir(parents=True, exist_ok=True)
        with COREML_FAILURE_LOG.open("a", encoding="utf-8") as f:
            f.write(
                json.dumps(
                    {
                        "ts": datetime.now(UTC).isoformat(),
                        "shape_in": list(shape_in) if shape_in else None,
                        "shape_to_model": list(shape_to_model),
                        "err": err,
                    }
                )
                + "\n"
            )
    except OSError as log_err:  # don't let logging crash the caller
        log.warning(f"quick_classifier: failed to write CoreML failure log: {log_err}")


# ---------------------------------------------------------------------------
# Output postprocessing (YOLOv8 ONNX format)
# ---------------------------------------------------------------------------

def _postprocess(
    output: np.ndarray,
    conf_threshold: float,
    iou_threshold: float,
    orig_h: int,
    orig_w: int,
) -> list[tuple[int, float, tuple[int, int, int, int]]]:
    """Convert YOLOv8 ONNX output to detection list.

    Args:
        output: shape (84, N) — 4 bbox values (cx, cy, w, h) + 80 class scores
            per anchor. N varies with input resolution.
        conf_threshold: minimum class score to keep
        iou_threshold: NMS IoU threshold
        orig_h: original (pre-pad) image height in pixels
        orig_w: original (pre-pad) image width in pixels

    Returns:
        List of (class_id, confidence, (x1, y1, x2, y2)) in original-image coords.
        Bboxes are clipped to the original (pre-pad) image bounds.
    """
    # output shape: (84, N) -> transpose to (N, 84)
    output = output.transpose()
    boxes = output[:, :4]      # cx, cy, w, h
    class_scores = output[:, 4:]  # 80 class probabilities

    # Best class per anchor
    class_ids = np.argmax(class_scores, axis=1)
    confidences = class_scores[np.arange(class_scores.shape[0]), class_ids]

    # Filter by confidence
    mask = confidences > conf_threshold
    boxes = boxes[mask]
    class_ids = class_ids[mask]
    confidences = confidences[mask]

    if boxes.shape[0] == 0:
        return []

    # Convert cxcywh to xyxy
    x1 = boxes[:, 0] - boxes[:, 2] / 2
    y1 = boxes[:, 1] - boxes[:, 3] / 2
    x2 = boxes[:, 0] + boxes[:, 2] / 2
    y2 = boxes[:, 1] + boxes[:, 3] / 2
    xyxy = np.stack([x1, y1, x2, y2], axis=1)

    # Bboxes are in native pixel coords (same space as original crop).
    # Clip to original (pre-pad) image bounds.
    xyxy[:, [0, 2]] = np.clip(xyxy[:, [0, 2]], 0, orig_w)
    xyxy[:, [1, 3]] = np.clip(xyxy[:, [1, 3]], 0, orig_h)

    # NMS — pure numpy, no external dependencies
    indices = _nms(xyxy, confidences, iou_threshold)

    return [
        (int(class_ids[i]), float(confidences[i]),
         (int(xyxy[i, 0]), int(xyxy[i, 1]), int(xyxy[i, 2]), int(xyxy[i, 3])))
        for i in indices
    ]


# ---------------------------------------------------------------------------
# Night suppression helpers (Phase 6B.116 §11.47)
# ---------------------------------------------------------------------------


def _brightness_ratio(img: Image.Image) -> float:
    """Compute bottom-half / top-half mean brightness on a PIL image.

    Returns a ratio > 1 when the bottom half is brighter than the top.
    For IR-illuminated night surveillance frames this is typically 1.5-3.0
    because the IR LEDs light up the foreground (ground, vehicles) more than
    the sky. Day frames usually sit at 0.8-1.2.

    Cheap: ~5ms on a 1296x2304 frame. Done on the unaltered RGB image
    (before pad-to-32) so the result is interpretable.
    """
    gray = np.asarray(img.convert("L"))
    h = gray.shape[0]
    top_half = gray[: h // 2, :]
    bottom_half = gray[h // 2 :, :]
    return float(bottom_half.mean()) / max(float(top_half.mean()), 1.0)


def _resolve_timestamp(
    timestamp: datetime | None,
    frame_path: Path | None,
) -> datetime | None:
    """Resolve the timestamp for night-suppression check.

    Priority:
      1. explicit `timestamp` arg (caller knows)
      2. file mtime (when frame_path given)
      3. None (PIL.Image, no mtime available) → suppression skipped
    """
    if timestamp is not None:
        return timestamp
    if frame_path is not None and frame_path.is_file():
        return datetime.fromtimestamp(frame_path.stat().st_mtime, tz=UTC)
    return None


def _should_apply_night_suppression(
    img: Image.Image,
    timestamp: datetime | None,
    frame_path: Path | None,
) -> bool:
    """Return True if the night-suppression override should kick in for this frame.

    Conditions (all three must be true):
      1. Resolved timestamp falls in the night window (is_night_at_edt)
      2. Frame's bottom-half is brighter than top-half (brightness_ratio > threshold)
      3. Top-class confidence < NIGHT_CONF_FLOOR (already checked by caller)

    Function #3 is the caller's responsibility — this helper only deals with
    "is this frame at night and does it look IR-illuminated".
    """
    ts = _resolve_timestamp(timestamp, frame_path)
    if ts is None:
        return False
    try:
        from infra.time_of_day import is_night_at_edt

        if not is_night_at_edt(ts):
            return False
    except Exception:  # noqa: BLE001 — import/type failures should safe-return False
        return False
    try:
        ratio = _brightness_ratio(img)
    except Exception:  # noqa: BLE001 — any unexpected failure should safe-return False
        return False
    return ratio > NIGHT_BRIGHTNESS_RATIO


# ---------------------------------------------------------------------------
# V2-069: per-camera + per-class night suppress
# ---------------------------------------------------------------------------


def _is_night_at_edt(ts: datetime) -> bool:
    """Return True if *ts* falls in the night window for the farm.

    Lazy-imports ``infra.time_of_day.is_night_at_edt`` so the import
    is only needed when the night check is actually exercised.
    """
    try:
        from infra.time_of_day import is_night_at_edt

        return is_night_at_edt(ts)
    except Exception:  # noqa: BLE001 — import/type failures should safe-return False
        return False


# Reverse map: class_name → bucket name. Used to expand bucket names in
# FARMSURV_NIGHT_SUPPRESS_CLASSES so the operator can write "vehicle" and
# have it match any COCO class that belongs to the vehicle bucket.
_CLASS_TO_BUCKET: frozenset[str] = frozenset(
    list(PERSON_CLASSES)
    + list(VEHICLE_CLASSES)
    + list(ANIMAL_CLASSES)
)

# Bucket-name → set of COCO class names. If the operator writes "vehicle"
# in FARMSURV_NIGHT_SUPPRESS_CLASSES this map expands it to the concrete
# COCO names so the literal comparison works.
_BUCKET_EXPANSION: dict[str, frozenset[str]] = {
    "vehicle": VEHICLE_CLASSES,
    "person": PERSON_CLASSES,
    "animal": ANIMAL_CLASSES,
}


def _expand_suppress_classes(raw: list[str]) -> frozenset[str]:
    """Expand bucket names in *raw* to concrete COCO class names.

    If *raw* contains a bucket name (e.g. ``"vehicle"``), it is replaced by
    the set of COCO class names that belong to that bucket.  Literal class
    names that are already in a bucket are kept as-is.  Unknown tokens are
    preserved literally (they simply won't match any detection).

    Returns a frozenset of concrete class names ready for ``in`` checks.
    """
    expanded: set[str] = set()
    for token in raw:
        if token in _BUCKET_EXPANSION:
            expanded.update(_BUCKET_EXPANSION[token])
        else:
            expanded.add(token)
    return frozenset(expanded)


# Cached effective suppress classes; rebuild on env reload.
_EFFECTIVE_SUPPRESS_CLASSES: frozenset[str] | None = None


def _get_effective_classes() -> frozenset[str] | None:
    """Return the cached expanded class set, rebuilding from env if stale."""
    global _EFFECTIVE_SUPPRESS_CLASSES
    if _EFFECTIVE_SUPPRESS_CLASSES is None:
        raw = list(_get_suppress_classes())
        _EFFECTIVE_SUPPRESS_CLASSES = _expand_suppress_classes(raw)
    return _EFFECTIVE_SUPPRESS_CLASSES


def night_suppress_match(camera_id: str, class_name: str) -> bool:
    """Return True if this camera+class pair is suppressed at night.

    Returns True when BOTH conditions hold:
      1. *camera_id* is in FARMSURV_NIGHT_SUPPRESS_CAMERAS
      2. FARMSURV_NIGHT_SUPPRESS_CLASSES is empty (match all) OR
         *class_name* matches an entry in FARMSURV_NIGHT_SUPPRESS_CLASSES

    Bucket-name expansion: if an entry in
    FARMSURV_NIGHT_SUPPRESS_CLASSES is a bucket name (``"vehicle"``,
    ``"person"``, ``"animal"``), it matches any concrete COCO class in
    that bucket.  For example ``"vehicle"`` matches ``"car"``, ``"truck"``,
    ``"bicycle"``, etc.

    Literal class names also work (``"car"`` matches only ``"car"``).

    This is a pure function -- no side effects, testable without a classifier.
    The caller (classify_frame or gate layer) checks is_night_at_edt separately.

    Args:
        camera_id: camera slug (e.g. ``"OUTSIDE_BACK_SOLAR"``).
        class_name: concrete COCO detection name (e.g. ``"car"``,
            ``"person"``).  Bucket names like ``"vehicle"`` are valid
            inputs for the env var, but the *class_name* arg is always a
            concrete COCO name — the expansion happens on the env var
            value, not on this argument.

    Returns:
        True if this camera+class should be suppressed at night.
    """
    cameras = _get_suppress_cameras()
    if not cameras:
        return False
    if camera_id not in cameras:
        return False
    classes = _get_suppress_classes()
    if not classes:
        return True
    effective = _get_effective_classes()
    if effective is None:
        return False
    return class_name in effective
