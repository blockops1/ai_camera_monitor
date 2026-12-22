"""test_gate_osd_mask - unit tests for R-102 OSD region masking in the gate.

R-102 (2026-10-31): mask the camera's burned-in OSD regions (timestamp +
camera label) BEFORE the motion-gate diff, so a ticking clock can no longer
trigger a false night alert.

Incident 3be6adc6 (2026-10-31 02:39, FRONT): the diff bbox sat exactly on
the OSD timestamp; the seconds digits ticking between frames were the
highest-contrast change in the whole image, so the gate classified a
"car" from the clock digits + grass and shipped a false alert on zero real
subjects.

Fix: config/osd_masks.json (per-camera NORMALIZED [x,y,w,h] rects) +
infra/gate.py zeros the pixels inside those rects before the diff. No mask
entry for a camera -> no-op (behaves exactly as today).

Acceptance criteria (R-102):
  - AC4: two synthetic frames differing ONLY inside a masked OSD rect ->
    no bbox, gate reason no_server_motion; diff OUTSIDE mask -> still detects.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np

# Ensure infra/ is importable (not from the package __init__ which may pull
# modules that require env vars or GPU).
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from infra.frame_diff import compute_cross_diff_bboxes
from infra.gate import (
    _apply_osd_mask_to_frame,
    _apply_osd_mask_to_frames,
    _load_osd_mask_config,
    _load_osd_mask_rects,
)

# The real FRONT mask derived from data/frames/FRONT/*/frame_001.png by
# scripts/derive_osd_masks.py. Loaded from the tracked config so the test
# exercises the actual integration (not a hardcoded copy).
_CONFIG = Path(__file__).resolve().parents[1] / "config" / "osd_masks.json"


def _front_rects() -> list[tuple[float, float, float, float]]:
    """Load the FRONT mask rects from config/osd_masks.json."""
    with open(_CONFIG) as f:
        raw = json.load(f)
    rects = raw.get("FRONT", [])
    return [tuple(r) for r in rects]


# A small frame for fast tests. The normalized rects scale to any resolution.
H, W = 360, 640


def _make_frame(value: int = 40) -> np.ndarray:
    """Return a uniform dark-gray uint8 frame (H, W)."""
    return np.full((H, W), value, dtype=np.uint8)


def _pixel_rect(rect: tuple[float, float, float, float]) -> tuple[int, int, int, int]:
    """Convert a normalized [x,y,w,h] rect to pixel (x0, y0, x1, y1)."""
    x, y, rw, rh = rect
    x0 = round(x * W)
    y0 = round(y * H)
    x1 = round((x + rw) * W)
    y1 = round((y + rh) * H)
    return x0, y0, x1, y1


# ============================================================================
# _apply_osd_mask_to_frame - core masking logic
# ============================================================================


class TestApplyOsdMaskToFrame:
    """_apply_osd_mask_to_frame zeros the OSD rect regions in a frame."""

    def test_single_rect_zeroes_region(self):
        frame = np.full((100, 100), 200, dtype=np.uint8)
        masked = _apply_osd_mask_to_frame(frame, [(0.5, 0.5, 0.2, 0.2)])
        # Inside the rect (x=50..70, y=50..70): zeroed
        assert masked[50:70, 50:70].sum() == 0
        # Outside the rect: unchanged
        assert masked[0:49, 0:49].min() == 200

    def test_empty_rects_noop(self):
        frame = np.full((100, 100), 200, dtype=np.uint8)
        masked = _apply_osd_mask_to_frame(frame, [])
        assert np.array_equal(masked, frame)

    def test_does_not_mutate_input(self):
        frame = np.full((100, 100), 200, dtype=np.uint8)
        _apply_osd_mask_to_frame(frame, [(0.5, 0.5, 0.2, 0.2)])
        assert frame.min() == 200, "input frame must not be mutated"

    def test_multiple_rects(self):
        frame = np.full((100, 100), 200, dtype=np.uint8)
        masked = _apply_osd_mask_to_frame(
            frame, [(0.0, 0.9, 0.5, 0.1), (0.7, 0.9, 0.3, 0.1)]
        )
        # Bottom-left and bottom-right zeroed
        assert masked[90:100, 0:50].sum() == 0
        assert masked[90:100, 70:100].sum() == 0
        # Center unchanged
        assert masked[40:60, 40:60].min() == 200


class TestApplyOsdMaskToFrames:
    """_apply_osd_mask_to_frames masks a list of frames (no-op if empty)."""

    def test_masks_all_frames(self):
        frames = [np.full((100, 100), 200, dtype=np.uint8) for _ in range(4)]
        masked = _apply_osd_mask_to_frames(frames, [(0.5, 0.5, 0.2, 0.2)])
        for m in masked:
            assert m[50:70, 50:70].sum() == 0

    def test_empty_rects_returns_same_list(self):
        frames = [np.full((100, 100), 200, dtype=np.uint8) for _ in range(4)]
        masked = _apply_osd_mask_to_frames(frames, [])
        assert masked is frames, "no-op should return the input list unchanged"


# ============================================================================
# Full pipeline: masking + compute_cross_diff_bboxes (what the gate calls)
# ============================================================================


class TestGateOsdMaskPipeline:
    """Frames differing only inside the OSD mask -> no motion (no_server_motion).

    This is the exact R-102 fix: the gate zeros the OSD regions before the
    diff, so a ticking clock (the only change) no longer produces a bbox.
    When both bboxes are None, the gate returns reason=no_server_motion.
    """

    def test_diff_only_in_osd_region_no_motion(self):
        """Two frames differing ONLY inside the masked timestamp rect -> no bbox."""
        rects = _front_rects()
        assert rects, "config/osd_masks.json must have a FRONT entry"
        # Use the timestamp rect (bottom-left, where the ticking clock is).
        ts = rects[0]
        x0, y0, x1, y1 = _pixel_rect(ts)
        assert x1 > x0 and y1 > y0, "timestamp rect must be non-empty"

        # Frame A: uniform. Frame B: a bright "digit" change INSIDE the rect.
        a = _make_frame()
        b = a.copy()
        b[y0:y1, x0:x1] = 255  # only the OSD region differs

        # Apply the mask (zero the OSD regions) to both frames, then diff.
        masked_a = _apply_osd_mask_to_frame(a, rects)
        masked_b = _apply_osd_mask_to_frame(b, rects)
        bbox_a, bbox_b = compute_cross_diff_bboxes(
            masked_a, masked_b, masked_a, masked_b
        )
        # The only change was inside the mask -> zeroed -> no motion.
        assert bbox_a is None, f"bbox_a should be None, got {bbox_a}"
        assert bbox_b is None, f"bbox_b should be None, got {bbox_b}"

    def test_diff_outside_osd_region_still_detects(self):
        """Two frames differing OUTSIDE the OSD mask -> motion still detected."""
        rects = _front_rects()
        # A change in the CENTER of the frame (well outside the bottom OSD band).
        a = _make_frame()
        b = a.copy()
        cx, cy = W // 2, H // 3
        b[cy - 10 : cy + 10, cx - 10 : cx + 10] = 255  # a "subject" in the center

        masked_a = _apply_osd_mask_to_frame(a, rects)
        masked_b = _apply_osd_mask_to_frame(b, rects)
        bbox_a, bbox_b = compute_cross_diff_bboxes(
            masked_a, masked_b, masked_a, masked_b
        )
        # The change is outside the mask -> detected in both bboxes.
        assert bbox_a is not None, "a real subject outside the mask must be detected"
        assert bbox_b is not None, "a real subject outside the mask must be detected"


class TestConfigOsdMasks:
    """config/osd_masks.json is valid and covers the incident clock region."""

    def test_front_entry_exists_and_normalized(self):
        rects = _front_rects()
        assert len(rects) >= 1, "FRONT must have at least one rect"
        for x, y, w, h in rects:
            assert 0.0 <= x <= 1.0, f"x={x} out of range"
            assert 0.0 <= y <= 1.0, f"y={y} out of range"
            assert 0.0 < w <= 1.0, f"w={w} out of range"
            assert 0.0 < h <= 1.0, f"h={h} out of range"

    def test_front_mask_covers_incident_clock(self):
        """The FRONT mask must cover the incident 3be6adc6 clock digits region.

        The incident diff bbox was (551, 1168, 96, 128) on a 2304x1296 frame;
        the ticking seconds digits sit at the right end of the timestamp
        (x~551..647, y~1233..1272). The mask must contain that region.
        """
        rects = _front_rects()
        # Normalized clock-digit region (actual 2304x1296 FRONT frame size).
        cx0, cx1 = 551 / 2304, (551 + 96) / 2304
        cy0, cy1 = 1233 / 1296, 1272 / 1296
        covered = any(
            x <= cx0 and y <= cy0 and (x + w) >= cx1 and (y + h) >= cy1
            for x, y, w, h in rects
        )
        assert covered, (
            f"no FRONT rect covers the incident clock region "
            f"x=[{cx0:.4f},{cx1:.4f}] y=[{cy0:.4f},{cy1:.4f}]; rects={rects}"
        )


# ============================================================================
# _load_osd_mask_config / _load_osd_mask_rects - config loading + graceful
# degradation (the gate must never crash on a bad config)
# ============================================================================


class TestLoadOsdMaskConfig:
    """_load_osd_mask_config degrades to {} on any malformed config.

    A hand-edited config/osd_masks.json with a typo must disable masking
    (no-op), not take down the alert path. Each case passes a temp file via
    the ``path`` param so the module cache is not touched.
    """

    def _write(self, tmp_path, content: str) -> Path:
        p = tmp_path / "osd_masks.json"
        p.write_text(content)
        return p

    def test_missing_file_returns_empty(self, tmp_path):
        assert _load_osd_mask_config(tmp_path / "nope.json") == {}

    def test_malformed_json_returns_empty(self, tmp_path):
        p = self._write(tmp_path, "{not valid json")
        assert _load_osd_mask_config(p) == {}

    def test_non_dict_top_level_returns_empty(self, tmp_path):
        p = self._write(tmp_path, "[0.1, 0.2, 0.3, 0.4]")  # a list, not a dict
        assert _load_osd_mask_config(p) == {}

    def test_valid_config_parsed(self, tmp_path):
        p = self._write(tmp_path, '{"FRONT": [[0.0, 0.9, 0.5, 0.1]]}')
        assert _load_osd_mask_config(p) == {"FRONT": [(0.0, 0.9, 0.5, 0.1)]}

    def test_non_numeric_rect_skipped(self, tmp_path):
        # A non-numeric element would crash a naive float() — must be skipped.
        p = self._write(tmp_path, '{"FRONT": [[0.0, 0.9, "abc", 0.1]]}')
        assert _load_osd_mask_config(p) == {}

    def test_wrong_arity_rect_skipped(self, tmp_path):
        p = self._write(tmp_path, '{"FRONT": [[0.0, 0.9, 0.5]]}')  # 3 elements
        assert _load_osd_mask_config(p) == {}

    def test_non_list_camera_value_skipped(self, tmp_path):
        p = self._write(tmp_path, '{"FRONT": {"x": 0.0}}')  # dict, not a list
        assert _load_osd_mask_config(p) == {}

    def test_empty_list_camera_absent(self, tmp_path):
        p = self._write(tmp_path, '{"FRONT": []}')
        assert _load_osd_mask_config(p) == {}

    def test_partial_valid_and_invalid_rects(self, tmp_path):
        # One good rect + one bad rect -> only the good one is kept.
        p = self._write(tmp_path, '{"FRONT": [[0.0, 0.9, 0.5, 0.1], [1, 2]]}')
        assert _load_osd_mask_config(p) == {"FRONT": [(0.0, 0.9, 0.5, 0.1)]}

    def test_load_rects_none_camera(self):
        assert _load_osd_mask_rects(None) == []

    def test_load_rects_unknown_camera(self):
        assert _load_osd_mask_rects("NONEXISTENT_CAM") == []
