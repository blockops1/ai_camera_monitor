"""Unit tests for R-105: layout-aware OSD mask derivation + coverage gate.

Failure-modes doc: tests/test_osd_layout.FAILURE_MODES.md (V2-080 E2E-first).

Covers:
  AC1 — derive_camera emits top-layout masks for a synthetic POWER fixture
        (dark bg, monospace text top-center + bottom-right).
  AC2 — the detector rejects cloud-like and sunlit-ground-like candidates.
  AC3 — the coverage gate exits nonzero when a registered camera lacks masks,
        zero with the 6-camera config, and honors the allowlist.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest
from PIL import Image, ImageDraw, ImageFilter

# Make the project root importable (matches the existing test convention).
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.check_osd_coverage import check_coverage
from scripts.derive_osd_masks import derive_camera

# ---------------------------------------------------------------------------
# Synthetic fixtures
#
# The real POWER frames are 2304x1296. We use the same size so the detector's
# column-density threshold (MIN_COL_BRIGHT=6) is satisfied by the monospace
# text strokes. A smaller frame makes the strokes too thin and the detector
# returns None (a false negative that would make the tests meaningless).
# ---------------------------------------------------------------------------

W, H = 2304, 1296

# Monospace font. SFNSMono is present on macOS; DejaVuSansMono on most Linux.
_FONT_CANDIDATES = [
    "/System/Library/Fonts/SFNSMono.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf",
    "/usr/share/fonts/dejavu/DejaVuSansMono.ttf",
]


def _font(size: int):
    from PIL import ImageFont

    for path in _FONT_CANDIDATES:
        if os.path.exists(path):
            return ImageFont.truetype(path, size)
    return None


FONT = _font(90)
pytestmark = pytest.mark.skipif(
    FONT is None, reason="no monospace font available for synthetic fixtures"
)


def _dark(v: int = 20) -> np.ndarray:
    return np.full((H, W), v, dtype=np.uint8)


def _text_frame() -> np.ndarray:
    """Dark bg with monospace text top-center + bottom-right (POWER layout)."""
    img = Image.fromarray(_dark(), "L")
    d = ImageDraw.Draw(img)
    d.text((W // 2 - 400, 40), "11/03 05:25", fill=255, font=FONT)
    d.text((W - 640, H - 140), "POWER", fill=255, font=FONT)
    return np.asarray(img)


def _sunlit_ground() -> np.ndarray:
    """Dark scene with a bright, uniform sunlit ground in the bottom strip."""
    a = _dark()
    a[int(H * 0.88):, :] = 250
    return a


def _cloud() -> np.ndarray:
    """Dark scene with a soft bright cloud blob in the top strip."""
    img = Image.fromarray(_dark(), "L")
    d = ImageDraw.Draw(img)
    cx, cy = W // 2, int(H * 0.06)
    d.ellipse([cx - 360, cy - 80, cx + 360, cy + 80], fill=250)
    img = img.filter(ImageFilter.GaussianBlur(56))
    return np.asarray(img)


def _wide_tall() -> np.ndarray:
    """Wide bright band in the bottom strip, taller than a text line.

    Simulates a sunlit-gravel region filling the strip: wide (>60% width) AND
    tall (>10% height). Must be rejected.
    """
    a = _dark()
    y0, y1 = int(H * 0.88), H
    x0, x1 = int(W * 0.1), int(W * 0.9)
    for i in range(8):
        y = y0 + (y1 - y0) * i // 8
        a[y : y + 8, x0:x1] = 255
    return a


def _wide_narrow() -> np.ndarray:
    """Wide bright text in the top strip, confined to a <=10% strip.

    A wide timestamp line is a legitimate OSD element (the wide-group gate
    allows wide groups when confined to a narrow strip). Must be accepted.
    """
    img = Image.fromarray(_dark(), "L")
    d = ImageDraw.Draw(img)
    # 32 chars at 90px monospace spans ~66% of the 2304px frame width, so the
    # wide-group gate is actually exercised (>60% width) and must accept it
    # because the band is confined to a narrow top strip.
    d.text((W // 2 - 900, 24), "A" * 32, fill=255, font=FONT)
    return np.asarray(img)


def _samples(a: np.ndarray, n: int = 12) -> list[np.ndarray]:
    return [a.copy() for _ in range(n)]


# ---------------------------------------------------------------------------
# AC1 — layout detection (both OSD layouts)
# ---------------------------------------------------------------------------


def test_top_layout_detected():
    """A POWER-style fixture (text top-center + bottom-right) yields two masks,
    one in the top strip and one in the bottom strip."""
    rects = derive_camera(_samples(_text_frame()))
    assert rects is not None, "detector should find the POWER-style OSD text"
    assert len(rects) == 2, f"expected 2 rects (top + bottom), got {len(rects)}"
    # Each rect is [x, y, w, h] normalized.
    for x, y, w, h in rects:
        assert 0.0 <= x < 1.0
        assert 0.0 <= y < 1.0
        assert w > 0 and h > 0
    # One rect must be in the top strip (y < 0.12) and one in the bottom
    # strip (y + h > 0.88).
    top = [r for r in rects if r[1] < 0.12]
    bottom = [r for r in rects if r[1] + r[3] > 0.88]
    assert top, "expected a mask in the top strip"
    assert bottom, "expected a mask in the bottom strip"


def test_bottom_layout_detected():
    """A FRONT-style fixture (text bottom-center only) yields one mask in the
    bottom strip and none in the top."""
    img = Image.fromarray(_dark(), "L")
    d = ImageDraw.Draw(img)
    d.text((W // 2 - 300, H - 140), "FRONT", fill=255, font=FONT)
    rects = derive_camera(_samples(np.asarray(img)))
    assert rects is not None
    assert len(rects) == 1
    _x, y, _w, h = rects[0]
    assert y + h > 0.88, "expected the mask in the bottom strip"
    assert y > 0.12, "expected no mask in the top strip"


def test_empty_frame_yields_none():
    """A completely dark frame (no OSD text) yields None."""
    assert derive_camera(_samples(_dark())) is None


# ---------------------------------------------------------------------------
# AC2 — false-positive rejection
# ---------------------------------------------------------------------------


def test_sunlit_ground_rejected():
    """A bright, uniform sunlit ground in the bottom strip is rejected (no
    sharp edges -> the glyph mask excludes it)."""
    assert derive_camera(_samples(_sunlit_ground())) is None


def test_cloud_rejected():
    """A soft bright cloud blob in the top strip is rejected (no sharp edges)."""
    assert derive_camera(_samples(_cloud())) is None


def test_wide_tall_rejected():
    """A wide AND tall bright region (sunlit gravel filling the strip) is
    rejected by the wide-group gate."""
    assert derive_camera(_samples(_wide_tall())) is None


def test_wide_narrow_accepted():
    """A wide text line confined to a narrow top strip is accepted (the
    wide-group gate allows wide groups when the band is short AND near the
    strip's edge)."""
    rects = derive_camera(_samples(_wide_narrow()))
    assert rects is not None
    assert len(rects) == 1
    _x, y, w, _h = rects[0]
    assert w > 0.6, "the wide timestamp should span >60% of the frame width"
    assert y < 0.12, "the wide timestamp should be in the top strip"


def test_top_timestamp_does_not_leak_to_midframe_fence():
    """Bright fence bars mid-frame (inside the timestamp's columns) must not
    extend the derived top mask below the text band.

    Regression for the R-105 review finding: the top-group row-extent search
    was unbounded (it ran to the frame bottom), so a bright object below a
    top-strip timestamp -- fence bars, tree limbs, an animal -- leaked into
    the derived mask and covered live foreground. That is the exact failure
    class R-105 exists to eliminate (mask over walkable ground = blind
    spot). The fix bounds the search to a window around the row band.
    """
    img = Image.fromarray(_dark(), "L")
    d = ImageDraw.Draw(img)
    tx, ty = W // 2 - 400, 40
    text = "11/03 05:25"
    d.text((tx, ty), text, fill=255, font=FONT)
    (bx0, _by0, bx1, _by1) = d.textbbox((tx, ty), text, font=FONT)
    bx0, bx1 = int(bx0), int(bx1)
    # Bright fence bars mid-frame, confined to the timestamp's column span.
    fy = H // 2
    for x in range(bx0, bx1, 24):
        d.rectangle([x, fy - 40, x + 6, fy + 40], fill=255)
    a = np.asarray(img)

    rects = derive_camera(_samples(a, 2))
    assert rects is not None, "detector should find the timestamp"
    top = [r for r in rects if r[1] < 0.12]
    assert len(top) == 1, f"expected one top mask, got {rects}"
    _x, y, _w, h = top[0]
    bottom_y = y + h
    assert bottom_y < 0.15, (
        f"top mask leaked to bottom={bottom_y:.3f}; the mid-frame fence "
        f"(at {fy / H:.2f} of height) must not extend the top-strip mask"
    )


# ---------------------------------------------------------------------------
# AC3 — coverage gate
# ---------------------------------------------------------------------------


def _write(path: Path, obj) -> None:
    path.write_text(json.dumps(obj, indent=2) + "\n")


def _registry() -> list[str]:
    return ["FRONT", "BACK", "OUTSIDE_FRONT_POWER"]


def test_coverage_all_present(tmp_path):
    masks = {
        "FRONT": [[0.1, 0.9, 0.05, 0.05]],
        "BACK": [[0.1, 0.9, 0.05, 0.05]],
        "OUTSIDE_FRONT_POWER": [[0.1, 0.05, 0.5, 0.05]],
    }
    missing = check_coverage(masks, {}, _registry())
    assert missing == []


def test_coverage_missing_camera(tmp_path):
    masks = {
        "FRONT": [[0.1, 0.9, 0.05, 0.05]],
        "BACK": [[0.1, 0.9, 0.05, 0.05]],
        # OUTSIDE_FRONT_POWER is missing -> should be reported.
    }
    missing = check_coverage(masks, {}, _registry())
    assert missing == ["OUTSIDE_FRONT_POWER"]


def test_coverage_allowlisted_camera(tmp_path):
    masks = {
        "FRONT": [[0.1, 0.9, 0.05, 0.05]],
        "BACK": [[0.1, 0.9, 0.05, 0.05]],
    }
    allowlist = {"OUTSIDE_FRONT_POWER": "layout unresolved, pending re-derive"}
    missing = check_coverage(masks, allowlist, _registry())
    assert missing == []


# ---------------------------------------------------------------------------
# AC3 (CLI) — the coverage script's exit codes
# ---------------------------------------------------------------------------


def _run_coverage(tmp_path: Path, masks: dict, registry: list[str], allowlist: dict):
    """Write a minimal config tree into tmp_path and run the CLI against it."""
    cfg = tmp_path / "config"
    cfg.mkdir()
    _write(cfg / "osd_masks.json", masks)
    _write(cfg / "osd_allowlist.json", allowlist)
    # The real creds file is gitignored; the CLI falls back to the template.
    # We write a template with the registry's camera names as <NAME>_IP keys.
    lines = [f"{name}_IP=192.168.1.1" for name in registry]
    (tmp_path / "camera-creds.env.example").write_text("\n".join(lines) + "\n")
    script = Path(__file__).resolve().parent.parent / "scripts" / "check_osd_coverage.py"
    py = sys.executable
    proc = subprocess.run(
        [
            py,
            str(script),
            "--masks",
            str(cfg / "osd_masks.json"),
            "--allowlist",
            str(cfg / "osd_allowlist.json"),
            "--creds",
            str(tmp_path / "camera-creds.env.example"),
            "--verbose",
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    return proc


def test_cli_exit_zero_when_all_covered(tmp_path):
    masks = {
        "FRONT": [[0.1, 0.9, 0.05, 0.05]],
        "BACK": [[0.1, 0.9, 0.05, 0.05]],
        "OUTSIDE_FRONT_POWER": [[0.1, 0.05, 0.5, 0.05]],
    }
    proc = _run_coverage(tmp_path, masks, _registry(), {})
    assert proc.returncode == 0, proc.stderr


def test_cli_exit_nonzero_when_camera_missing(tmp_path):
    masks = {
        "FRONT": [[0.1, 0.9, 0.05, 0.05]],
        "BACK": [[0.1, 0.9, 0.05, 0.05]],
    }
    proc = _run_coverage(tmp_path, masks, _registry(), {})
    assert proc.returncode != 0, "coverage gate must fail when a camera lacks masks"
    assert "OUTSIDE_FRONT_POWER" in proc.stderr


def test_cli_exit_zero_when_allowlisted(tmp_path):
    masks = {
        "FRONT": [[0.1, 0.9, 0.05, 0.05]],
        "BACK": [[0.1, 0.9, 0.05, 0.05]],
    }
    allowlist = {"OUTSIDE_FRONT_POWER": "layout unresolved"}
    proc = _run_coverage(tmp_path, masks, _registry(), allowlist)
    assert proc.returncode == 0, proc.stderr


def test_cli_exit_two_when_registry_empty(tmp_path):
    """An empty registry (no *_IP keys) is a config error (exit 2), not a
    vacuous pass."""
    cfg = tmp_path / "config"
    cfg.mkdir()
    _write(cfg / "osd_masks.json", {})
    _write(cfg / "osd_allowlist.json", {})
    # Empty template (no *_IP keys).
    (tmp_path / "camera-creds.env.example").write_text("# empty\n")
    script = Path(__file__).resolve().parent.parent / "scripts" / "check_osd_coverage.py"
    proc = subprocess.run(
        [
            sys.executable,
            str(script),
            "--masks",
            str(cfg / "osd_masks.json"),
            "--allowlist",
            str(cfg / "osd_allowlist.json"),
            "--creds",
            str(tmp_path / "camera-creds.env.example"),
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 2, proc.stderr
