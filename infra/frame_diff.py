"""frame_diff — pairwise frame differencing for motion-gate bbox extraction.

STATUS: provisional (Phase 6B.107 §11.37, 2026-08-23; 6B.171 subject bbox 2026-09-01,
        STRICT commit — no size floor, no diff-bbox fallback; 6B.173 two-mask
        intersection anchor 2026-09-01; V2-071 pixel-wise AND + dilate + CC 2026-09-22;
        R-102 (2026-10-31): compute_cross_diff_bboxes accepts in-memory ndarrays
        so the gate can pass OSD-masked frames)
INPUTS: file paths to two image files (JPEG/PNG, any resolution); OR in-memory
        uint8 ndarrays (already loaded)
OUTPUTS: tuple of (motion_mask: np.ndarray uint8 HxW, bbox: (x, y, w, h) | None,
        changed_pixel_count: int)
PUBLIC API:
  - load_frame(path: str) -> np.ndarray | None    # grayscale, native resolution
  - pairwise_diff(frame_a, frame_b, threshold=25) -> np.ndarray uint8
  - bbox_from_mask(mask, min_area_px=64) -> tuple[int, int, int, int] | None
        # Diff bbox from the largest connected component. Padded by
        # DEFAULT_BBOX_PAD_PCT (10% per side) and rounded UP to multiples of 32
        # so YOLO's internal pad-to-multiple-of-32 becomes a no-op.
  - diff_pair_with_bbox(frame_a_path, frame_b_path, threshold=25, min_area_px=64)
      -> tuple[bbox, changed_pixel_count, mask] | (None, 0, empty_mask)
  - compute_diff_bbox(frame_a_path, frame_b_path, threshold=25, min_area=64)
      -> (x, y, w, h) — convenience wrapper, never returns None
  - crop_frame_to_bbox(frame_path, bbox) -> str | None
  - bbox_from_mask_with_intersection(mask_prior, mask_curr, ..., cam_id=None)
      -> tuple[int,int,int,int] | None  # cross-diff intersection anchor
  - compute_cross_diff_bboxes(f1, f2, f3, f4, ..., cam_id=None)
      -> (bbox_a, bbox_b) | (None, None)  # f1..f4: str path OR uint8 ndarray
                                            # (R-102); cam_id for per-cam MIN_AREA_PCT
DOES NOT DO:
  - Does NOT classify what's in the bbox (that's quick_classifier's job)
  - Does NOT persist anything to disk (caller saves crops)
  - Does NOT call Qwen, Telegram, or any pipeline code
  - Does NOT resize to motion_detector's 160×120 (we keep native resolution so
    crops have detail for YOLO + human review)
  - Does NOT maintain per-camera background models (no MOG2 / ViBe — Phase 6B.171
    chose the simplest approach that solved the observed problem)
  - Does NOT fall back to bbox_from_mask when subject detection fails
    (Phase 6B.171 strict — caller suppresses the alert instead)
CALLED BY: listener/motion_gate_pipeline.py (Phase 6B.107 + 6B.171)
CALLS INTO: nothing in this repo (pure numpy + PIL)
RELATED: infra/motion_detector.py does its OWN pairwise diff at 160×120 for
  its 6-frame trajectory tracking — that module is unchanged. frame_diff is a
  focused helper for the gate's 2-frame diff (Option C1 in §11.37).

Implementation notes:
  - Native-resolution grayscale (not resized). Reason: the bbox we return is
    used to crop from the ORIGINAL frames at their original size, then we
    letterbox for YOLO at 640×640 inside quick_classifier. Keeping native
    resolution in frame_diff means the bbox coordinates map directly to the
    frame's pixels — no scale math.
  - np.abs diff is fast (~10ms on 1920×1080 grayscale on Apple Silicon CPU).
  - Threshold 25 is empirically reasonable for daytime (headlight flare at
    night may need lower; future tuning per-camera).
  - Connected components via pure-numpy union-find (8-connectivity) — gets
    labels + areas; bboxes derived from label mask.
  - min_area_px=64 filters out noise (single-pixel sensor glitches, JPEG
    artifacts on flat surfaces). Tunable per-camera in a future phase.

Phase 6B.171 NOTES (subject bbox — why this exists, why STRICT):
  - Problem: diff_pair_with_bbox returns the bbox of the largest connected
    region in the diff mask. For a moving subject this region spans BOTH the
    subject's old position AND the trail of background it uncovered — the
    trail extends past where the subject IS in the new frame. When we crop
    frame_b at that bbox, the subject is often at the edge or out of crop.
    Observed on 2026-09-01 morning: 5 of 7 alerts had one empty crop out
    of two (the "only 1 of 2 has a vehicle" symptom Operator reported).
  - Standard practice in motion-detection literature (MOG2, ViBe,
    background subtraction papers): erode the diff mask before connected
    components. Erosion kills thin trail wisps while preserving the dense
    connected region of the subject. Largest CC of the eroded mask is
    approximately the subject bbox.
  - Why not MOG2/ViBe: per-camera background models are a much larger
    change. The smallest change that solved the observed problem was to
    keep `bbox_from_mask` (the diff bbox) and use it for BOTH the green
    box on the composite AND the saved crop — one bbox per crop slot,
    no AND, no fallback. Future phase can layer a learned background
    if needed.
"""

from __future__ import annotations

import os
from pathlib import Path

import numpy as np
from PIL import Image

# Default diff threshold (grayscale 0-255). Pixel must change by at least
# this much between frames to count as "changed".
DEFAULT_DIFF_THRESHOLD = 25

# Default minimum bbox area in pixels. Smaller regions are noise.
DEFAULT_MIN_AREA_PX = 64

# Default bbox padding — 10% per side (20% overall per dimension), then
# rounded UP to the nearest multiple of 32.  This gives YOLO consistent
# context regardless of subject size and makes YOLO's pad-to-multiple-of-32
# a no-op (dimensions are already multiples of 32).
DEFAULT_BBOX_PAD_PCT = 0.10

# Default dilation percentage for pixel-wise intersection of two consecutive
# diff masks.  Applied BEFORE connected-components on the AND result.
# 1% = 0.01 of the smaller frame dimension (e.g. ~13 px on 1296-height
# frames).  Tunable via env var BBOX_INTERSECTION_DILATE_PCT.
DEFAULT_INTERSECTION_DILATE_PCT = 0.01

# Minimum connected-component area as a fraction of total frame area.
# Components smaller than this are dropped BEFORE dilation.
# Floor at 50 px regardless of frame size.
# US-096c: at 4K, the old 22px dilation (1% of min_dim) bridges 153 small
# noise components into one blob covering 96.9% of frame, triggering the
# 60% global_change threshold. This filter prevents that.
MIN_AREA_PCT = 0.0005  # 0.05% of frame area

# Hardcoded dilation in pixels — applied AFTER component filtering.
# NOT a percentage, NOT scaled by frame dimension.
# US-096c: 12px bridges real motion without merging noise blobs.
DILATE_PX = 12

# Minimum connected-component area as a percent of total frame pixels.
# Components smaller than this are filtered out BEFORE dilation.
# Default 0.0005 = 0.05% of frame (filters single-pixel noise, JPEG
# artifacts, sensor glitches). Tunable via env var MIN_AREA_PCT.
# US-096c (2026-10-01): introduced to prevent noise-bridging where
# 22px dilation bridges 153 small components into one giant blob.
DEFAULT_MIN_AREA_PCT = 0.0005

# Hardcoded dilation in pixels applied AFTER noise-component filtering.
# NOT percent-based, NOT scaled — a fixed 12px structuring element.
# US-096c operator directive: fixed 12px, never revert to percent-based.
FILTER_DILATE_PX = 12

# Minimum area in pixels for the MIN_AREA_PCT floor (prevents 0-area
# components on tiny frames).
MIN_AREA_PX_FLOOR = 50


def _get_osd_masking_enabled() -> bool:
    """Read FARMSURV_OSD_MASKING at call time.

    1 = ON (apply OSD masks before AND in compute_cross_diff_bboxes).
    0 = OFF (passthrough, no masking — preserves pre-change behavior).

    Reading at call time (not import time) means operator changes to the
    env var take effect on the next test run / next listener start without
    needing a Python ``importlib.reload()``.

    Returns:
        True if OSD masking is enabled, False otherwise.
    """
    raw = os.environ.get("FARMSURV_OSD_MASKING", "1")
    return raw.strip().lower() not in ("0", "off", "false", "")


def _load_osd_masks_for_cam(cam_id: str | None) -> list[dict] | None:
    """Load osd_masks for a camera from motion_gate_thresholds.json.

    Looks up the camera prefix in config/motion_gate_thresholds.json and
    returns the 'osd_masks' list if present, else None.

    Args:
        cam_id: Camera ID prefix (e.g. "OUTSIDE_FRONT_GARAGE").

    Returns:
        List of rect dicts {x, y, w, h} in 2560x1440 reference space, or None.
    """
    if not cam_id:
        return None
    import json as _json
    from pathlib import Path as _Path

    thresholds_path = _Path(__file__).resolve().parent.parent / "config" / "motion_gate_thresholds.json"
    try:
        with open(thresholds_path, "r") as f:
            thresholds = _json.load(f)
    except (OSError, _json.JSONDecodeError):
        return None

    camera_data = thresholds.get(cam_id)
    if not isinstance(camera_data, dict):
        return None

    masks = camera_data.get("osd_masks")
    if not isinstance(masks, list):
        return None

    return masks


def _apply_osd_mask_to_rect(mask: np.ndarray, rect: dict, scale_x: float, scale_y: float) -> None:
    """Zero out a single OSD rect region in-place.

    Scales the rect from 2560x1440 reference space to the mask's actual
    dimensions using proportional scaling.

    Args:
        mask: uint8 mask (modified in-place).
        rect: dict with keys x, y, w, h (2560x1440 reference).
        scale_x: mask_width / 2560.
        scale_y: mask_height / 1440.
    """
    rx = int(rect["x"] * scale_x)
    ry = int(rect["y"] * scale_y)
    rw = int(rect["w"] * scale_x)
    rh = int(rect["h"] * scale_y)
    h, w = mask.shape
    # Clamp to mask bounds
    rx = max(0, min(rx, w - 1))
    ry = max(0, min(ry, h - 1))
    rw = min(rw, w - rx)
    rh = min(rh, h - ry)
    if rw <= 0 or rh <= 0:
        return
    mask[ry : ry + rh, rx : rx + rw] = 0


def apply_osd_masks(mask: np.ndarray, rects: list[dict], w: int, h: int) -> np.ndarray:
    """Zero out OSD regions in a mask, scaled to the given dimensions.

    OSD rects are specified in 2560x1440 reference space. They are scaled
    proportionally to the target (w, h) dimensions.

    Args:
        mask: Input uint8 mask (modified in-place).
        rects: List of rect dicts with x, y, w, h in 2560x1440 reference space.
        w: Target width.
        h: Target height.

    Returns:
        The same mask array (modified in-place) for convenience.
    """
    if not rects:
        return mask
    scale_x = w / 2560.0
    scale_y = h / 1440.0
    for rect in rects:
        _apply_osd_mask_to_rect(mask, rect, scale_x, scale_y)
    return mask


# ============================================================================
# ROI exclusion zones (US-112a, 2026-10-18)
# ============================================================================


def _get_roi_masking_enabled() -> bool:
    """Read FARMSURV_ROI_MASKING at call time.

    1 = ON (apply ROI exclusion zones before AND in compute_cross_diff_bboxes).
    0 = OFF (passthrough, no masking — preserves pre-change behavior).

    Reading at call time (not import time) means operator changes to the
    env var take effect on the next test run / next listener start without
    needing a Python ``importlib.reload()``.

    Returns:
        True if ROI masking is enabled, False otherwise.
    """
    raw = os.environ.get("FARMSURV_ROI_MASKING", "1")
    return raw.strip().lower() not in ("0", "off", "false", "")


def _load_roi_zones_for_cam(cam_id: str | None) -> list[dict] | None:
    """Load roi_exclusion_zones for a camera from motion_gate_thresholds.json.

    Looks up the camera prefix in config/motion_gate_thresholds.json and
    returns the 'roi_exclusion_zones' list if present, else None.

    Args:
        cam_id: Camera ID prefix (e.g. "OUTSIDE_FRONT_POWER").

    Returns:
        List of rect dicts {x, y, w, h} in 2560x1440 reference space, or None.
    """
    if not cam_id:
        return None
    import json as _json
    from pathlib import Path as _Path

    thresholds_path = _Path(__file__).resolve().parent.parent / "config" / "motion_gate_thresholds.json"
    try:
        with open(thresholds_path, "r") as f:
            thresholds = _json.load(f)
    except (OSError, _json.JSONDecodeError):
        return None

    camera_data = thresholds.get(cam_id)
    if not isinstance(camera_data, dict):
        return None

    zones = camera_data.get("roi_exclusion_zones")
    if not isinstance(zones, list):
        return None

    return zones


def apply_roi_exclusions(mask: np.ndarray, rects: list[dict], w: int, h: int) -> np.ndarray:
    """Zero out ROI exclusion regions in a mask, scaled to the given dimensions.

    ROI rects are specified in 2560x1440 reference space. They are scaled
    proportionally to the target (w, h) dimensions.

    Args:
        mask: Input uint8 mask (modified in-place).
        rects: List of rect dicts with x, y, w, h in 2560x1440 reference space.
        w: Target width.
        h: Target height.

    Returns:
        The same mask array (modified in-place) for convenience.
    """
    if not rects:
        return mask
    scale_x = w / 2560.0
    scale_y = h / 1440.0
    for rect in rects:
        _apply_osd_mask_to_rect(mask, rect, scale_x, scale_y)
    return mask


def _get_intersection_dilate_pct() -> float:
    """Read BBOX_INTERSECTION_DILATE_PCT at call time.

    Reading at call time (not import time) means operator changes to the
    env var take effect on the next test run / next listener start without
    needing a Python ``importlib.reload()``. Cached module-level constants
    on env vars also leak state across pytest runs when a test mutates
    the env var and reloads the module.
    """
    return float(
        os.environ.get("BBOX_INTERSECTION_DILATE_PCT", DEFAULT_INTERSECTION_DILATE_PCT)
    )


def _get_min_area_pct(cam_id: str | None = None) -> float:
    """Read MIN_AREA_PCT at call time, with optional per-cam override.

    Minimum connected-component area as a percent of total frame pixels.
    Components smaller than MIN_AREA_PCT * (frame_w * frame_h) are
    filtered out before dilation. Tunable via env var.

    Lookup order:
      1. Per-cam env var ``FARMSV_{CAM_ID}_MIN_AREA_PCT`` (uppercase cam_id,
         e.g. ``FARMSV_OUTSIDE_FRONT_SOLAR_MIN_AREA_PCT``)
      2. Global ``MIN_AREA_PCT`` env var
      3. Default ``DEFAULT_MIN_AREA_PCT`` (0.0005)

    Reading at call time means operator changes to the env var take
    effect on the next test run / next listener start.

    Args:
        cam_id: Optional camera ID for per-cam override.  When None or empty,
                only the global MIN_AREA_PCT and default are consulted.
    """
    # Per-cam override: FARMSV_{CAM_ID}_MIN_AREA_PCT
    if cam_id:
        per_cam_key = f"FARMSV_{cam_id}_MIN_AREA_PCT"
        raw = os.environ.get(per_cam_key)
        if raw is not None:
            try:
                return float(raw.strip())
            except ValueError:
                pass

    raw = os.environ.get("MIN_AREA_PCT")
    if raw is not None:
        try:
            return float(raw.strip())
        except ValueError:
            pass
    return DEFAULT_MIN_AREA_PCT


def _get_dilate_px() -> int:
    """Read FARMSV_FILTER_DILATE_PX at call time.

    Fixed-pixel dilation applied AFTER noise-component filtering in the
    filter pipeline.  Default 12 px (tuned for 1080p; may need higher for 4K).
    Tunable via env var.

    Reading at call time means operator changes to the env var take
    effect on the next test run / next listener start.

    Returns:
        int pixel-dilation amount.
    """
    raw = os.environ.get("FARMSV_FILTER_DILATE_PX")
    if raw is not None:
        try:
            return int(raw.strip())
        except ValueError:
            pass
    return FILTER_DILATE_PX


def _get_diff_threshold(cam_id: str | None = None) -> int:
    """Read DIFF_THRESHOLD at call time, with optional per-cam override.

    Grayscale pixel diff must exceed this to count as 'changed' between
    two consecutive frames. Default 25 works well for 1080p H.264 streams;
    on 4K H.265 streams the I-frame block artifacts create per-pixel noise
    up to ~80/255 which floods the diff mask (every pixel 'changed' across
    the entire frame). Raise to 80+ to filter codec noise on 4K.

    Lookup order:
      1. Per-cam env var ``FARMSV_{CAM_ID}_DIFF_THRESHOLD`` (uppercase
         cam_id, e.g. ``FARMSV_OUTSIDE_FRONT_GARAGE_DIFF_THRESHOLD``)
      2. Global ``DIFF_THRESHOLD`` env var
      3. Default ``DEFAULT_DIFF_THRESHOLD`` (25)

    Reading at call time means operator changes to the env var take
    effect on the next test run / next listener start.

    Args:
        cam_id: Optional camera ID for per-cam override.  When None or
                empty, only the global DIFF_THRESHOLD and default are
                consulted.

    Returns:
      int pixel-diff threshold (clamped to [1, 254]).
    """
    # Per-cam override: FARMSV_{CAM_ID}_DIFF_THRESHOLD
    if cam_id:
        per_cam_key = f"FARMSV_{cam_id}_DIFF_THRESHOLD"
        raw = os.environ.get(per_cam_key)
        if raw is not None:
            try:
                val = int(raw.strip())
                return max(1, min(254, val))
            except ValueError:
                pass

    raw = os.environ.get("DIFF_THRESHOLD")
    if raw is not None:
        try:
            val = int(raw.strip())
            return max(1, min(254, val))
        except ValueError:
            pass
    return DEFAULT_DIFF_THRESHOLD


def _connected_components(
    mask: np.ndarray,
) -> tuple[int, np.ndarray]:
    """Label connected components in a binary mask (8-connectivity).

    Uses a union-find (disjoint-set) based approach.  Returns
    ``(num_labels, labels_array)`` where label 0 is background.
    """
    h, w = mask.shape
    labels = np.zeros((h, w), dtype=np.int32)
    # Union-find with path compression + union-by-rank
    # We need indices 0..max_uid where max_uid <= h*w.
    max_uid = h * w + 1
    parent = np.arange(max_uid, dtype=np.int32)
    rank = np.zeros(max_uid, dtype=np.int8)

    def _find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def _union(a: int, b: int) -> None:
        ra, rb = _find(a), _find(b)
        if ra == rb:
            return
        if rank[ra] < rank[rb]:
            ra, rb = rb, ra
        parent[rb] = ra
        if rank[ra] == rank[rb]:
            rank[ra] += 1

    uid = 0
    for y in range(h):
        for x in range(w):
            if mask[y, x] == 0:
                continue
            uid += 1
            labels[y, x] = uid
            # Look at already-labeled neighbors (left, top, top-left, top-right)
            neighbors: list[int] = []
            if x > 0 and labels[y, x - 1] > 0:
                neighbors.append(int(labels[y, x - 1]))
            if y > 0 and labels[y - 1, x] > 0:
                neighbors.append(int(labels[y - 1, x]))
            if y > 0 and x > 0 and labels[y - 1, x - 1] > 0:
                neighbors.append(int(labels[y - 1, x - 1]))
            if y > 0 and x < w - 1 and labels[y - 1, x + 1] > 0:
                neighbors.append(int(labels[y - 1, x + 1]))
            for nb in neighbors:
                _union(uid, nb)

    # Second pass: relabel to consecutive integers
    root_map: dict[int, int] = {}
    next_label = 1
    for y in range(h):
        for x in range(w):
            if labels[y, x] > 0:
                r = _find(int(labels[y, x]))
                if r not in root_map:
                    root_map[r] = next_label
                    next_label += 1
                labels[y, x] = root_map[r]

    num_labels = next_label - 1
    return num_labels, labels


def _filter_components_and_dilate(
    mask: np.ndarray,
    dilate_px: int | None = None,
    cam_id: str | None = None,
) -> np.ndarray:
    """Filter small connected components from a binary mask, then dilate.

    Steps:
    1. Run connected-components on the RAW (un-dilated) mask.
    2. Drop components with area < MIN_AREA_PCT * (frame_w * frame_h),
       with a floor of MIN_AREA_PX_FLOOR (50 px).
    3. Build a filtered mask from surviving components.
    4. Dilate the filtered mask by a configurable amount (default 12px
       from FARMSV_FILTER_DILATE_PX env var, or caller-provided).

    MIN_AREA_PCT supports per-cam override via FARMSV_{CAM_ID}_MIN_AREA_PCT.

    This prevents noise-bridging where a large dilation (e.g. 22px = 1% of
    min frame dim) bridges many small noise components into one giant blob
    that covers most of the frame.

    Args:
        mask: Binary uint8 mask.
        dilate_px: Optional fixed pixel dilation override.  When None, reads
                   FARMSV_FILTER_DILATE_PX env var (default 12).
        cam_id: Optional camera ID for per-cam MIN_AREA_PCT override.

    Returns:
        A uint8 ndarray (0 or 255).
    """
    if mask is None or mask.size == 0:
        return np.zeros_like(mask)

    h, w = mask.shape

    # Read at call time so tests can mutate env vars.
    min_area_pct = _get_min_area_pct(cam_id)
    min_area_px = max(int(min_area_pct * h * w), MIN_AREA_PX_FLOOR)

    if dilate_px is None:
        dilate_px = _get_dilate_px()

    # Step 1: connected components on the RAW mask (no pre-dilation).
    num_labels, labels = _connected_components(mask)

    if num_labels < 1:
        # No components at all — return empty mask.
        return np.zeros_like(mask)

    # Step 2: keep only components >= min_area_px.
    filtered = np.zeros((h, w), dtype=np.uint8)
    for i in range(1, num_labels + 1):
        area = int(np.sum(labels == i))
        if area >= min_area_px:
            filtered[labels == i] = 255

    # Step 3: dilate the filtered mask.
    if dilate_px > 0:
        filtered = _dilate_mask(filtered, dilate_px)

    return filtered


def _expand_bbox_pct(
    bbox: tuple[int, int, int, int],
    pad_pct: float,
    frame_w: int,
    frame_h: int,
) -> tuple[int, int, int, int]:
    """Expand a bbox by *pad_pct* on each side, round UP to mult of 32, clamp.

    Math:
      1. raw_w = round(w * (1 + 2*pad_pct)), raw_h = round(h * (1 + 2*pad_pct))
      2. new_w = min(((raw_w + 31) // 32) * 32, frame_w)
      3. new_h = min(((raw_h + 31) // 32) * 32, frame_h)
      4. Re-center on original bbox center: new_x = round(cx - new_w/2),
         new_y = round(cy - new_h/2)
      5. Clamp: new_x = max(0, min(new_x, frame_w - new_w)),
         new_y = max(0, min(new_y, frame_h - new_h))

    Returns (x, y, new_w, new_h) clamped to the image frame.
    """
    x, y, w, h = bbox
    cx = x + w / 2.0
    cy = y + h / 2.0

    # US-108d: vertical person-crop extension (FARMSURV_CROP_EXT env-gated).
    # When the bbox is taller than wide (h > w) and FARMSURV_CROP_EXT != 0,
    # extend vertically by FARMSURV_CROP_EXT percent of the ORIGINAL height
    # on BOTH sides: y' = y - h*k, h' = h*(1+2k) where k = FARMSURV_CROP_EXT/100.
    # The center (cx, cy) stays the same — extending equally on both sides
    # does not shift the centre.  Landscape bboxes (h <= w) are untouched.
    _crop_ext = int(os.environ.get("FARMSURV_CROP_EXT", "0"))
    if _crop_ext > 0 and h > w:
        h = round(h * (1 + 2 * _crop_ext / 100.0))

    raw_w = round(w * (1 + 2 * pad_pct))
    raw_h = round(h * (1 + 2 * pad_pct))

    new_w = min(((raw_w + 31) // 32) * 32, frame_w)
    new_h = min(((raw_h + 31) // 32) * 32, frame_h)

    new_x = round(cx - new_w / 2.0)
    new_y = round(cy - new_h / 2.0)

    new_x = max(0, min(new_x, frame_w - new_w))
    new_y = max(0, min(new_y, frame_h - new_h))

    return (int(new_x), int(new_y), int(new_w), int(new_h))


def _dilate_mask(
    mask: np.ndarray,
    px: int,
) -> np.ndarray:
    """Dilate a binary uint8 mask by *px* pixels in all directions.

    Uses a rolling-sum approach: for each pixel in the structuring element
    (square of size ``2*px+1``), roll the mask and take the element-wise
    maximum.  This is equivalent to a morphological dilation with a
    square structuring element.

    Returns a uint8 ndarray (0 or 255).
    """
    if px <= 0:
        return mask.copy()
    dilated = np.zeros_like(mask)
    for ky in range(-px, px + 1):
        for kx in range(-px, px + 1):
            shifted = np.roll(mask, (ky, kx), axis=(0, 1))
            dilated = np.maximum(dilated, shifted)
    return dilated


def load_frame(path: str) -> np.ndarray | None:
    """Load an image file as grayscale at native resolution.

    Returns None if the file can't be read.

    Native resolution (not resized) because the bbox we extract from this
    frame needs to map directly to the frame's pixel coordinates for cropping.
    """
    try:
        pil_img = Image.open(path).convert("L")
    except OSError:
        return None
    return np.array(pil_img, dtype=np.uint8)


def pairwise_diff(
    frame_a: np.ndarray,
    frame_b: np.ndarray,
    threshold: int = DEFAULT_DIFF_THRESHOLD,
) -> np.ndarray:
    """Compute |frame_a - frame_b|, threshold to binary uint8 mask.

    Both frames must be the same shape (grayscale, uint8). Mismatched shapes
    raise ValueError.

    Returns a uint8 ndarray (0 or 255) the same shape as the inputs.
    """
    if frame_a.shape != frame_b.shape:
        raise ValueError(
            f"frame shapes must match: {frame_a.shape} vs {frame_b.shape}"
        )
    if frame_a.dtype != np.uint8 or frame_b.dtype != np.uint8:
        raise ValueError(
            f"frames must be uint8 grayscale, got {frame_a.dtype} and {frame_b.dtype}"
        )
    diff = np.abs(frame_a.astype(np.int16) - frame_b.astype(np.int16))
    mask = (diff >= threshold).astype(np.uint8) * 255
    return mask


def bbox_from_mask(
    mask: np.ndarray,
    min_area_px: int = DEFAULT_MIN_AREA_PX,
    pad_pct: float = DEFAULT_BBOX_PAD_PCT,
) -> tuple[int, int, int, int] | None:
    """Find the largest connected region in the mask and return its bbox.

    Returns (x, y, w, h) of the largest connected component that meets
    min_area_px. Expands the bbox by pad_pct on each side (10% per side
    = 20% overall), rounds UP to the nearest multiple of 32, and clamps
    to image bounds. Returns None if no component meets the area threshold.

    Why "largest component" instead of "union of all components":
      - Option C1 (§11.37) wants one bbox per diff pair. The motion object
        is the largest connected changed region. Smaller blobs are noise
        (sensor glitches, JPEG artifacts).
      - If the diff has multiple motion objects, the LARGEST one is most
        likely the Reolink-detected motion. Smaller blobs can be ignored.
    """
    if mask is None or mask.size == 0:
        return None
    # Pure-numpy connected-components (8-connectivity).
    # Returns (num_labels, label_array) where label 0 = background.
    num_labels, labels = _connected_components(mask)
    if num_labels < 1:
        # No components at all. No motion.
        return None

    # Find the largest component (excluding background at index 0)
    largest_idx = 1
    largest_area = 0
    for i in range(1, num_labels + 1):
        area = int(np.sum(labels == i))
        if area > largest_area:
            largest_area = area
            largest_idx = i

    if largest_area < min_area_px:
        return None

    # Compute bbox from the label mask
    rows = np.where(labels == largest_idx)[0]
    cols = np.where(labels == largest_idx)[1]
    y, x = int(rows.min()), int(cols.min())
    h, w = int(rows.max() - rows.min() + 1), int(cols.max() - cols.min() + 1)

    # Expand by percentage, round UP to mult of 32, clamp to image bounds.
    h_img, w_img = mask.shape
    return _expand_bbox_pct((x, y, w, h), pad_pct, w_img, h_img)


def _compute_iou(
    a: tuple[int, int, int, int],
    b: tuple[int, int, int, int],
) -> float:
    """Standard intersection-over-union for two (x, y, w, h) bboxes.

    Returns 0.0 for non-overlapping bboxes.
    """
    x1, y1, w1, h1 = a
    x2, y2, w2, h2 = b

    # Intersection box
    ix1 = max(x1, x2)
    iy1 = max(y1, y2)
    ix2 = min(x1 + w1, x2 + w2)
    iy2 = min(y1 + h1, y2 + h2)

    inter_w = max(0, ix2 - ix1)
    inter_h = max(0, iy2 - iy1)
    intersection = inter_w * inter_h

    area1 = w1 * h1
    area2 = w2 * h2
    union = area1 + area2 - intersection

    if union == 0:
        return 0.0
    return intersection / union


def _labels_to_bboxes(
    num_labels: int,
    labels: np.ndarray,
    min_area_px: int,
) -> list[tuple[int, int, int, int]]:
    """Extract bboxes for all connected components meeting min_area_px.

    Returns list of (x, y, w, h) bboxes in label order (excluding background).
    """
    bboxes = []
    for i in range(1, num_labels + 1):
        area = int(np.sum(labels == i))
        if area < min_area_px:
            continue
        rows = np.where(labels == i)[0]
        cols = np.where(labels == i)[1]
        x = int(cols.min())
        y = int(rows.min())
        w = int(cols.max() - cols.min() + 1)
        h = int(rows.max() - rows.min() + 1)
        bboxes.append((x, y, w, h))
    return bboxes


def bbox_from_mask_with_intersection(
    mask_prior: np.ndarray | None,
    mask_curr: np.ndarray | None,
    min_area_px: int = DEFAULT_MIN_AREA_PX,
    pad_pct: float = DEFAULT_BBOX_PAD_PCT,
    dilate_pct: float | None = None,
    cam_id: str | None = None,
) -> tuple[int, int, int, int] | None:
    """Find the bbox anchored to the current frame by pixel-wise AND + filter + dilate.

    Computes the pixel-wise AND of two consecutive diff masks, filters out
    small connected components (area < MIN_AREA_PCT * frame_area, floored at
    50 px), dilates the remaining mask by a configurable amount (default 12 px
    from FARMSV_FILTER_DILATE_PX env var), then takes the largest connected
    component and bboxes it.

    The caller is expected to pass ``diff(1,2)`` as ``mask_prior`` and
    ``diff(2,3)`` as ``mask_curr``.  The AND result captures regions that
    changed in BOTH consecutive time windows -- i.e. the subject's persistent
    motion footprint.

    US-096c: replaced percent-based dilation with a two-stage process:
      1. Filter small CCs from the RAW AND mask (no dilation first).
      2. Dilate the surviving mask by 12 px fixed.
    This prevents noise-bridging where percent-dilation merges scattered
    noise into a giant blob that exceeds the global_change threshold.

    Uses ``_expand_bbox_pct`` for padding and round-mult-32.

    Returns (x, y, w, h) of the largest connected component's expanded bbox,
    or ``None`` if no component meets the area threshold.
    """
    if mask_prior is None or mask_prior.size == 0 or mask_curr is None or mask_curr.size == 0:
        return None

    # Step 1: pixel-wise AND
    and_mask = ((mask_prior > 0) & (mask_curr > 0)).astype(np.uint8) * 255

    # Step 2: connected components on RAW AND mask (no pre-dilation).
    num_labels, labels = _connected_components(and_mask)
    if num_labels < 1:
        return None

    # Step 3: drop components below MIN_AREA_PCT floor, build filtered mask.
    frame_area = and_mask.shape[0] * and_mask.shape[1]
    min_area = max(50, int(MIN_AREA_PCT * frame_area))

    filtered_mask = np.zeros_like(and_mask)
    for i in range(1, num_labels + 1):
        comp_area = int(np.sum(labels == i))
        if comp_area >= min_area:
            filtered_mask[labels == i] = 255

    # If no component survived, return None.
    if filtered_mask.sum() == 0:
        return None

    # Step 4: dilate filtered mask by configurable px (default 12 from env).
    dilated = _dilate_mask(filtered_mask, _get_dilate_px())

    # Step 5: connected components on dilated+filtered mask, rank by
    # intensity sum of the AND mask (not area) so bright compact vehicles
    # beat diffuse foliage — see US-073a analysis in the old code.
    num_labels2, labels2 = _connected_components(dilated)
    if num_labels2 < 1:
        return None

    best_intensity = 0
    best_idx = 1
    for i in range(1, num_labels2 + 1):
        comp_mask = (labels2 == i)
        intensity = int(np.sum(and_mask[comp_mask]))
        if intensity > best_intensity:
            best_intensity = intensity
            best_idx = i

    best_area = int(np.sum(labels2 == best_idx))
    if best_area < min_area_px:
        return None

    rows = np.where(labels2 == best_idx)[0]
    cols = np.where(labels2 == best_idx)[1]
    y_cc = int(rows.min())
    x_cc = int(cols.min())
    h_cc = int(rows.max() - rows.min() + 1)
    w_cc = int(cols.max() - cols.min() + 1)

    # Step 6: expand and clamp
    h_img, w_img = mask_curr.shape
    return _expand_bbox_pct((x_cc, y_cc, w_cc, h_cc), pad_pct, w_img, h_img)


def diff_pair_with_bbox(
    frame_a_path: str,
    frame_b_path: str,
    threshold: int = DEFAULT_DIFF_THRESHOLD,
    min_area_px: int = DEFAULT_MIN_AREA_PX,
    pad_pct: float = DEFAULT_BBOX_PAD_PCT,
) -> tuple[tuple[int, int, int, int] | None, int, np.ndarray]:
    """One-shot helper: load 2 frames, diff them, return bbox + stats.

    Returns (bbox, changed_pixel_count, mask).
      - bbox: (x, y, w, h) or None if no motion detected
      - changed_pixel_count: total non-zero pixels in mask
      - mask: the binary diff mask (for debugging/visualization)

    If either frame fails to load, returns (None, 0, empty_mask).

    This is the function motion_gate_pipeline.py calls per the §11.37
    locked architecture:
      diff_pair_with_bbox(frame_2_path, frame_3_path) -> bbox_a, ...
      diff_pair_with_bbox(frame_3_path, frame_4_path) -> bbox_b, ...
    """
    empty_mask = np.zeros((1, 1), dtype=np.uint8)

    a = load_frame(frame_a_path)
    b = load_frame(frame_b_path)
    if a is None or b is None:
        return None, 0, empty_mask

    # If shapes differ (shouldn't happen but be safe), bail out.
    if a.shape != b.shape:
        return None, 0, empty_mask

    mask = pairwise_diff(a, b, threshold=threshold)
    changed_count = int(np.count_nonzero(mask))
    bbox = bbox_from_mask(mask, min_area_px=min_area_px, pad_pct=pad_pct)
    return bbox, changed_count, mask


def compute_diff_bbox(
    frame_a_path: str,
    frame_b_path: str,
    threshold: int = DEFAULT_DIFF_THRESHOLD,
    min_area: int = DEFAULT_MIN_AREA_PX,
) -> tuple[int, int, int, int]:
    """Convenience wrapper: load 2 frames, diff, return raw bbox (x, y, w, h).

    Always returns a tuple (never None).  When no motion is detected the
    bbox defaults to ``(0, 0, 0, 0)``.

    Returns the unexpanded bbox of the largest connected component
    (no padding applied).
    """
    a = load_frame(frame_a_path)
    b = load_frame(frame_b_path)
    if a is None or b is None:
        return (0, 0, 0, 0)
    if a.shape != b.shape:
        return (0, 0, 0, 0)
    mask = pairwise_diff(a, b, threshold=threshold)
    changed_count = int(np.count_nonzero(mask))
    if changed_count < min_area:
        return (0, 0, 0, 0)

    num_labels, labels = _connected_components(mask)
    if num_labels < 1:
        return (0, 0, 0, 0)

    largest_idx = 1
    largest_area = 0
    for i in range(1, num_labels + 1):
        area = int(np.sum(labels == i))
        if area > largest_area:
            largest_area = area
            largest_idx = i

    if largest_area < min_area:
        return (0, 0, 0, 0)

    rows = np.where(labels == largest_idx)[0]
    cols = np.where(labels == largest_idx)[1]
    return (int(cols.min()), int(rows.min()), int(cols.max() - cols.min() + 1), int(rows.max() - rows.min() + 1))


def crop_frame_to_bbox(frame_path: str, bbox: tuple[int, int, int, int]) -> str | None:
    """Crop a frame file to the given bbox. Saves to a sibling _crop suffix.

    Returns the new file path, or None if loading/cropping fails.

    Naming: `<stem>_crop<x>_<y>_<w>x<h>.png` next to the source frame.
    Saves to disk because YOLO loads from file paths.
    """
    src = Path(frame_path)
    if not src.is_file():
        return None
    try:
        pil_img = Image.open(str(src)).convert("RGB")
    except OSError:
        return None
    x, y, w, h = bbox
    # Clamp to image bounds
    w_img, h_img = pil_img.size
    x = max(0, min(x, w_img - 1))
    y = max(0, min(y, h_img - 1))
    w = max(1, min(w, w_img - x))
    h = max(1, min(h, h_img - y))
    crop = pil_img.crop((x, y, x + w, y + h))
    if crop.size == 0:
        return None
    out_path = src.with_name(f"{src.stem}_crop{x}_{y}_{w}x{h}.png")
    # §11.88 (2026-09-01) — PNG lossless, NOT JPEG q90.
    try:
        crop.save(str(out_path), format="PNG", optimize=False)
    except OSError:
        return None
    return str(out_path)


def compute_cross_diff_bboxes(
    frame_1: str | np.ndarray,
    frame_2: str | np.ndarray,
    frame_3: str | np.ndarray,
    frame_4: str | np.ndarray,
    threshold: int = DEFAULT_DIFF_THRESHOLD,
    min_area_px: int = DEFAULT_MIN_AREA_PX,
    pad_pct: float = DEFAULT_BBOX_PAD_PCT,
    cam_id: str | None = None,
) -> tuple[tuple[int, int, int, int] | None, tuple[int, int, int, int] | None]:
    """Compute cross-diff bboxes for the motion gate pipeline.

    Accepts either file paths (str) or pre-loaded grayscale uint8 arrays
    (np.ndarray, HxW) for each frame. Paths are loaded via load_frame;
    arrays are used as-is (R-102: the gate passes pre-masked arrays so the
    OSD regions are zeroed before the diff).
      - bbox_a = filtered+ dilated bbox from AND(mask_12, mask_23)
        (anchored to frame_2 — the subject WAS here)
      - bbox_b = filtered+ dilated bbox from AND(mask_23, mask_34)
        (anchored to frame_3 — the subject IS here)

    Filter pipeline (US-096c): AND mask -> connected-components on RAW
    -> drop small components -> dilate configurable px (default 12px from
       FARMSV_FILTER_DILATE_PX env var) -> largest-component bbox.
    MIN_AREA_PCT supports per-cam override via FARMSV_{CAM_ID}_MIN_AREA_PCT.
    This prevents noise-bridging where large dilation merges many small
    components into one giant blob covering most of the frame.

    US-108a (2026-10-17): when FARMSURV_OSD_MASKING=1, OSD rect regions are
    zeroed out BEFORE the AND (per mask_12, mask_23, mask_34) so burned-in
    timestamp/label OSD digits cannot survive the pairwise AND as persistent
    motion.  Rects are loaded from config/motion_gate_thresholds.json per
    cam_id, scaled from 2560x1440 reference space to live frame geometry.

    Either may be None if no component meets the area threshold.

    Args:
        cam_id: Optional camera ID for per-cam MIN_AREA_PCT override and
                osd_masks lookup.

    Returns (bbox_a, bbox_b).
    """
    f1 = frame_1 if isinstance(frame_1, np.ndarray) else load_frame(frame_1)
    f2 = frame_2 if isinstance(frame_2, np.ndarray) else load_frame(frame_2)
    f3 = frame_3 if isinstance(frame_3, np.ndarray) else load_frame(frame_3)
    f4 = frame_4 if isinstance(frame_4, np.ndarray) else load_frame(frame_4)

    # If any frame fails to load, return (None, None).
    if f1 is None or f2 is None or f3 is None or f4 is None:
        return None, None

    threshold = _get_diff_threshold(cam_id)
    mask_12 = pairwise_diff(f1, f2, threshold=threshold)
    mask_23 = pairwise_diff(f2, f3, threshold=threshold)
    mask_34 = pairwise_diff(f3, f4, threshold=threshold)

    # US-108a: zero out OSD rect regions from each pairwise diff BEFORE AND.
    # OSD digits change every frame -> appear in every pairwise diff ->
    # survive mask-AND with high intensity -> win largest-component pick.
    if _get_osd_masking_enabled():
        osd_masks = _load_osd_masks_for_cam(cam_id)
        if osd_masks is not None:
            apply_osd_masks(mask_12, osd_masks, mask_12.shape[1], mask_12.shape[0])
            apply_osd_masks(mask_23, osd_masks, mask_23.shape[1], mask_23.shape[0])
            apply_osd_masks(mask_34, osd_masks, mask_34.shape[1], mask_34.shape[0])

    # US-112a: zero out ROI exclusion zones from each pairwise diff BEFORE AND.
    # Prevents motion entirely inside an exclusion zone (e.g. road glare on
    # OFP right edge) from producing bboxes. Same pattern as OSD masking.
    if _get_roi_masking_enabled():
        roi_zones = _load_roi_zones_for_cam(cam_id)
        if roi_zones is not None:
            apply_roi_exclusions(mask_12, roi_zones, mask_12.shape[1], mask_12.shape[0])
            apply_roi_exclusions(mask_23, roi_zones, mask_23.shape[1], mask_23.shape[0])
            apply_roi_exclusions(mask_34, roi_zones, mask_34.shape[1], mask_34.shape[0])

    # US-096c: filter + dilate pipeline for each intersection pair.
    and_a = ((mask_12 > 0) & (mask_23 > 0)).astype(np.uint8) * 255
    and_b = ((mask_23 > 0) & (mask_34 > 0)).astype(np.uint8) * 255

    filtered_a = _filter_components_and_dilate(and_a, cam_id=cam_id)
    filtered_b = _filter_components_and_dilate(and_b, cam_id=cam_id)

    bbox_a = bbox_from_mask(filtered_a, min_area_px=min_area_px, pad_pct=pad_pct)
    bbox_b = bbox_from_mask(filtered_b, min_area_px=min_area_px, pad_pct=pad_pct)

    return bbox_a, bbox_b
