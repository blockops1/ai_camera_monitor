#!/usr/bin/env python3
"""Derive per-camera OSD (on-screen display) mask rectangles from real frames.

R-102 (2026-10-31): Incident 3be6adc6 fired a night alert on the FRONT camera
with zero real subjects. The motion-gate diff bbox sat exactly on the camera's
OSD timestamp — the seconds digits ticking between diff frames were the
highest-contrast change in the whole image. The gate then classified a "car"
from the clock digits + grass and shipped a false alert.

R-105 (2026-11-03): R-102's derivation assumed the OSD text sits in the BOTTOM
strip. OUTSIDE_FRONT_POWER renders its timestamp across the TOP; the bottom-strip
derivation covered live foreground (a blind spot over walkable ground) and
missed the actual top OSD. This rewrite scans BOTH the top and bottom strips and
adds robust false-positive rejection so the derived masks cover ONLY the OSD
text, never live foreground.

Method (deterministic, numpy-only):
  1. Sample ``frame_001.png`` across recent captures of the camera.
  2. For EACH of the top and bottom strips (12% of frame height), compute a
     GLYPH mask: pixels that are bright (>240) AND sharp (gradient magnitude
     >50). OSD text is bright with sharp edges; sunlit ground and clouds are
     bright but diffuse (low gradient), so the sharp gate rejects them.
  3. Within each strip, find the text ROW band via a row profile of bright
     pixels, then the text COLUMN groups via per-column glyph density (75th
     percentile >= 6). Text columns are dense and persistent; diffuse
     ground/cloud columns are sparse, so a high-percentile threshold separates
     the two.
  4. Reject a column group wider than 60% of the frame width unless its row
     band is confined to a <=10%-high strip (catches any wide+tall region —
     sunlit gravel filling the strip — that slips past the sharp gate).
  5. For each surviving group, find the precise top/bottom via a row profile of
     the glyph mask restricted to the group's columns, classify it temporally
     (clock = varies frame-to-frame; label = steady) for logging, apply a ~1%
     margin on each side, and emit the normalized rect.

Usage:
    .venv/bin/python scripts/derive_osd_masks.py --camera OUTSIDE_FRONT_POWER \
        [--data-frames /path/to/data/frames] [--out config/osd_masks.json] \
        [--frames 12] [--overlay] [--verbose]

``--overlay`` renders ``data/osd_check/<CAMERA>.png`` (the most recent frame
with the derived boxes drawn in red) for human sign-off BEFORE the masks are
applied live. The skill's mandatory visual-verification step is to vision-check
that PNG and confirm the boxes cover ONLY the OSD text.

The script is idempotent: re-running it regenerates the same config (the OSD
layout is fixed by the camera firmware). It only touches the output file.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw

# --- Detection thresholds (tuned on real POWER frames, R-105) -------------

# Strip height as a fraction of frame height. We scan the top and bottom
# strips for OSD text (12% each). The top strip catches cameras that render
# the timestamp across the top (e.g. OUTSIDE_FRONT_POWER); the bottom strip
# catches the standard bottom-strip layout.
STRIP_FRAC = 0.12

# Bright-pixel threshold for OSD text. The OSD text is rendered near-white
# (240-255) by the Reolink firmware.
BRIGHT_THRESHOLD = 240

# Gradient-magnitude threshold for "sharp" pixels. OSD text has sharp edges
# (high gradient); sunlit ground and clouds are bright but diffuse (low
# gradient). The glyph mask = bright AND sharp is the primary false-positive
# rejector (R-105: the bottom-strip derivation used brightness alone and
# covered live foreground).
SHARP_THRESHOLD = 50

# Minimum glyph pixels per column (75th percentile) to accept a column as
# text. Text columns have consistently many sharp-bright pixels; diffuse
# ground/cloud columns have few.
MIN_COL_BRIGHT = 6

# Minimum group width (fraction of frame width) to accept a column group as
# OSD text. Rejects narrow specks.
MIN_GROUP_WIDTH_FRAC = 0.02

# Width gate: reject a column group wider than this fraction of the frame
# width UNLESS its row band is confined to a <=MAX_STRIP_HEIGHT_FRAC strip.
# Catches wide+tall regions (sunlit ground filling the strip) that slip past
# the sharp gate.
MAX_WIDE_FRAC = 0.60

# Strip-height gate: a wide group is kept only if its row band is this tall
# (or shorter) and near a top/bottom edge. A text line is a few % tall; a
# sunlit-gravel region filling the strip is ~12% tall and gets rejected.
MAX_STRIP_HEIGHT_FRAC = 0.10

# Minimum gap (in columns) between two text groups before we split them.
GROUP_GAP_COLS = 60

# Margin applied to each derived text bbox, as a fraction of the frame
# dimensions. ~1% each side, per the R-102 card.
MARGIN_FRAC = 0.01

# Row-band expansion: expand around the peak row while the row stays above
# this fraction of the peak.
PEAK_FRAC = 0.25

# Group row-extent threshold: a row counts as "text" if >= this fraction of
# the group's columns have glyph pixels. The glyph mask is sparse (edges only),
# so this is lower than the R-102 bright-mask threshold (0.15).
GROUP_ROW_FRAC = 0.05

# Temporal-variation threshold: a group whose glyph-presence fraction varies
# by more than this across frames is a "clock" (ticking digits); otherwise a
# "label" (steady). For logging only.
TEMPORAL_VARIATION = 0.05


# --- Core detection (importable by the tests) ------------------------------


def _gradient_magnitude(a: np.ndarray) -> np.ndarray:
    """Return the gradient magnitude of a grayscale frame.

    ``a`` is a 2D uint8 array. Returns a float array of the same shape with
    the hypot of the row and column gradients.
    """
    af = a.astype(np.float32)
    gy, gx = np.gradient(af)
    return np.hypot(gy, gx)


def _glyph_mask(a: np.ndarray) -> np.ndarray:
    """Return the glyph mask: bright AND sharp pixels.

    OSD text is bright (>BRIGHT_THRESHOLD) with sharp edges (gradient
    >SHARP_THRESHOLD). Sunlit ground and clouds are bright but diffuse (low
    gradient), so they are excluded. This is the primary false-positive
    rejector (R-105).
    """
    return (a > BRIGHT_THRESHOLD) & (_gradient_magnitude(a) > SHARP_THRESHOLD)


def _strip_bounds(h: int, which: str) -> tuple[int, int]:
    """Return ``(y0, y1)`` for the top or bottom strip of an ``h``-row frame."""
    strip_h = int(h * STRIP_FRAC)
    if which == "top":
        return 0, strip_h
    return h - strip_h, h


def _find_text_row_band(
    samples: list[np.ndarray], y0: int, y1: int
) -> tuple[int, int] | None:
    """Find the text row band within the strip ``[y0, y1)`` via a row profile.

    Uses the BRIGHT mask (denser than the glyph mask) so the band tracks the
    text's vertical extent. In the bottom strip the sunlit ground is also
    bright, so the band can span the whole strip — that is fine, because the
    column grouping (glyph mask) and the group row-extent (glyph mask) both
    exclude the diffuse ground.

    Returns ``(top, bottom)`` absolute row indices, or None if no band found.
    """
    strip_h = y1 - y0
    row_prof_sum = np.zeros(strip_h)
    for a in samples:
        row_prof_sum += (a[y0:y1, :] > BRIGHT_THRESHOLD).sum(axis=1)
    row_frac = row_prof_sum / len(samples)
    if row_frac.max() == 0:
        return None
    peak = int(np.argmax(row_frac))
    lo = peak
    while lo > 0 and row_frac[lo - 1] > PEAK_FRAC * row_frac[peak]:
        lo -= 1
    hi = peak
    while hi < strip_h - 1 and row_frac[hi + 1] > PEAK_FRAC * row_frac[peak]:
        hi += 1
    return y0 + lo, y0 + hi


def _find_text_column_groups(
    samples: list[np.ndarray], row_top: int, row_bot: int, w: int
) -> list[tuple[int, int]]:
    """Find the text column groups within the row band via the glyph mask.

    The glyph mask (bright AND sharp) excludes the diffuse ground/cloud, so
    only the text columns survive. Returns a list of ``(x0, x1)`` column
    ranges, left to right.
    """
    stack = np.zeros((len(samples), w))
    for i, a in enumerate(samples):
        band = _glyph_mask(a)[row_top : row_bot + 1, :]
        stack[i] = band.sum(axis=0)
    colp75 = np.percentile(stack, 75, axis=0)
    cols = np.where(colp75 >= MIN_COL_BRIGHT)[0]
    if len(cols) == 0:
        return []
    groups: list[tuple[int, int]] = []
    cur = [int(cols[0])]
    for c in cols[1:]:
        c = int(c)
        if c - cur[-1] <= GROUP_GAP_COLS:
            cur.append(c)
        else:
            groups.append((cur[0], cur[-1]))
            cur = [c]
    groups.append((cur[0], cur[-1]))
    min_w = max(1, int(w * MIN_GROUP_WIDTH_FRAC))
    return [(x0, x1) for (x0, x1) in groups if (x1 - x0) >= min_w]


def _in_narrow_strip(row_top: int, row_bot: int, h: int, which: str) -> bool:
    """Return True if the row band is confined to a <=MAX_STRIP_HEIGHT_FRAC strip.

    A text line is a few % tall; a sunlit-gravel region filling the strip is
    ~12% tall. The band must be short AND near the strip's edge (top or bottom
    of the frame). This is the height half of the wide-group gate.
    """
    band_h = row_bot - row_top
    if band_h > h * MAX_STRIP_HEIGHT_FRAC:
        return False
    if which == "top":
        return row_bot <= h * MAX_STRIP_HEIGHT_FRAC * 1.5
    return row_top >= h - h * MAX_STRIP_HEIGHT_FRAC * 1.5


def _find_group_row_extent(
    samples: list[np.ndarray],
    x0: int,
    x1: int,
    search_top: int,
    search_bot: int,
    h: int,
) -> tuple[int, int]:
    """Find the precise top/bottom of a text group via a row profile.

    Uses the GLYPH mask (bright AND sharp) restricted to the group's columns,
    so the diffuse ground in the same columns doesn't leak in. The search is
    bounded to ``[search_top, search_bot]``: for a top-strip group
    ``search_bot`` is a window below the row band, so a bright object
    mid-frame (fence bars, tree limbs, an animal) cannot extend the mask
    into the live foreground -- the exact failure class R-105 eliminates;
    for a bottom-strip group ``search_bot`` is the frame bottom (the ground
    is diffuse and won't trigger the glyph mask). Returns ``(top, bottom)``
    absolute row indices.
    """
    rows = np.zeros(search_bot - search_top + 1)
    for a in samples:
        rows += _glyph_mask(a)[search_top : search_bot + 1, x0 : x1 + 1].sum(axis=1)
    rows /= len(samples)
    width = x1 - x0
    thr = GROUP_ROW_FRAC * width
    ridx = np.where(rows >= thr)[0]
    if len(ridx) == 0:
        return search_top, search_bot
    return search_top + int(ridx.min()), search_top + int(ridx.max())


def _classify_temporal(
    samples: list[np.ndarray], x0: int, x1: int, row_top: int, row_bot: int
) -> str:
    """Classify a text group as ``'clock'`` or ``'label'`` via temporal variation.

    A clock's seconds digit ticks every second, so its glyph-presence fraction
    varies across frames. A name label is steady. For logging only (the mask
    covers the whole group regardless of kind).
    """
    presence: list[float] = []
    for a in samples:
        band = _glyph_mask(a)[row_top : row_bot + 1, x0 : x1 + 1]
        area = band.size
        presence.append(band.sum() / area if area else 0.0)
    if len(presence) < 2:
        return "label"
    var = max(presence) - min(presence)
    return "clock" if var > TEMPORAL_VARIATION else "label"


def _derive_strip(
    samples: list[np.ndarray], which: str, verbose: bool = False
) -> list[dict]:
    """Derive the OSD text rects for one strip (top or bottom).

    Returns a list of dicts with keys ``x0, x1, y0, y1`` (pixel coords),
    ``kind`` (``'clock'``/``'label'``), ``which`` (``'top'``/``'bottom'``).
    """
    h, w = samples[0].shape
    y0, y1 = _strip_bounds(h, which)
    band = _find_text_row_band(samples, y0, y1)
    if band is None:
        if verbose:
            print(f"    {which} strip: no text row band", file=sys.stderr)
        return []
    row_top, row_bot = band
    if verbose:
        print(f"    {which} strip: row band y=[{row_top},{row_bot}]", file=sys.stderr)

    groups = _find_text_column_groups(samples, row_top, row_bot, w)
    results: list[dict] = []
    for x0, x1 in groups:
        width = x1 - x0
        # Wide-group gate: reject wide groups unless confined to a narrow strip.
        if width > w * MAX_WIDE_FRAC and not _in_narrow_strip(
            row_top, row_bot, h, which
        ):
            if verbose:
                print(
                    f"    {which} strip: rejecting wide group x=[{x0},{x1}] "
                    f"({width / w:.1%} of width, band too tall)",
                    file=sys.stderr,
                )
            continue
        kind = _classify_temporal(samples, x0, x1, row_top, row_bot)
        # Find the precise top/bottom via the glyph mask (excludes the diffuse
        # ground in the same columns), searching a window around the row band.
        # Top groups are bounded below the band so a bright object mid-frame
        # cannot extend the mask into the live foreground; bottom groups search
        # to the frame bottom (the ground is diffuse and won't trigger it).
        search_top = max(0, row_top - int(h * 0.05))
        if which == "top":
            search_bot = min(h - 1, row_bot + int(h * 0.05))
        else:
            search_bot = h - 1
        gy0, gy1 = _find_group_row_extent(samples, x0, x1, search_top, search_bot, h)
        results.append(
            {
                "x0": x0,
                "x1": x1,
                "y0": gy0,
                "y1": gy1,
                "kind": kind,
                "which": which,
            }
        )
        if verbose:
            print(
                f"    {which} strip: group x=[{x0},{x1}] y=[{gy0},{gy1}] "
                f"kind={kind}",
                file=sys.stderr,
            )
    return results


def _derive_groups(samples: list[np.ndarray], verbose: bool = False) -> list[dict]:
    """Derive the OSD text rects for BOTH strips of a camera.

    Scans the top and bottom strips and concatenates the results. This is what
    makes the derivation layout-aware (R-105): a camera whose timestamp is at
    the top (OUTSIDE_FRONT_POWER) and a camera whose timestamp is at the bottom
    (FRONT) are both handled.
    """
    results: list[dict] = []
    for which in ("top", "bottom"):
        results.extend(_derive_strip(samples, which, verbose=verbose))
    return results


def _groups_to_rects(groups: list[dict], h: int, w: int) -> list[list[float]]:
    """Convert pixel-coord groups to normalized ``[x, y, w, h]`` rects.

    Applies the ~1% margin on each side and normalizes to 0..1.
    """
    mx = max(1, int(w * MARGIN_FRAC))
    my = max(1, int(h * MARGIN_FRAC))
    rects: list[list[float]] = []
    for g in groups:
        rx0 = max(0, g["x0"] - mx)
        rx1 = min(w, g["x1"] + mx)
        ry0 = max(0, g["y0"] - my)
        ry1 = min(h, g["y1"] + my)
        rects.append(
            [
                round(rx0 / w, 5),
                round(ry0 / h, 5),
                round((rx1 - rx0) / w, 5),
                round((ry1 - ry0) / h, 5),
            ]
        )
    return rects


def derive_camera(
    samples: list[np.ndarray], verbose: bool = False
) -> list[list[float]] | None:
    """Derive the normalized OSD mask rects from a list of grayscale frames.

    This is the importable core (used by the tests). ``samples`` is a list of
    2D uint8 grayscale arrays of identical shape. Returns a list of
    ``[x, y, w, h]`` normalized rects, or None if no detectable OSD text.
    """
    if not samples:
        return None
    h, w = samples[0].shape
    groups = _derive_groups(samples, verbose=verbose)
    if not groups:
        return None
    return _groups_to_rects(groups, h, w)


# --- Disk I/O + CLI --------------------------------------------------------


def _sample_frames(
    data_frames_dir: Path, camera: str, max_frames: int = 40
) -> list[Path]:
    """Sample ``frame_001.png`` across recent captures of the camera.

    Returns up to ``max_frames`` paths, evenly spaced across the capture
    history, so the derivation is robust to a single bad frame.
    """
    cam_dir = data_frames_dir / camera
    if not cam_dir.is_dir():
        return []
    frames = sorted(cam_dir.glob("*/frame_001.png"))
    if not frames:
        return []
    if len(frames) <= max_frames:
        return frames
    step = len(frames) / max_frames
    return [frames[int(i * step)] for i in range(max_frames)]


def _load_samples(
    data_frames_dir: Path, camera: str, max_frames: int = 40
) -> list[np.ndarray]:
    """Load the sampled frames for a camera as grayscale uint8 arrays."""
    frames = _sample_frames(data_frames_dir, camera, max_frames)
    if not frames:
        print(f"  {camera}: no frames found, skipping", file=sys.stderr)
        return []
    samples: list[np.ndarray] = []
    for p in frames:
        try:
            a = np.asarray(Image.open(p).convert("L"), dtype=np.uint8)
        except OSError as e:
            print(f"  {camera}: failed to load {p}: {e}", file=sys.stderr)
            continue
        samples.append(a)
    return samples


def _derive_camera(
    data_frames_dir: Path,
    camera: str,
    max_frames: int = 40,
    verbose: bool = False,
) -> list[list[float]] | None:
    """Derive the normalized OSD mask rects for one camera (from disk).

    Returns a list of ``[x, y, w, h]`` normalized rects, or None if the camera
    has no frames / no detectable OSD text.
    """
    samples = _load_samples(data_frames_dir, camera, max_frames)
    if not samples:
        print(f"  {camera}: no loadable frames, skipping", file=sys.stderr)
        return None
    h, w = samples[0].shape
    print(f"  {camera}: {len(samples)} frames, {w}x{h}")
    return derive_camera(samples, verbose=verbose)


def _render_overlay(
    frame_path: Path, rects: list[list[float]], out_path: Path
) -> None:
    """Render the derived boxes on a frame and save as a PNG for sign-off.

    The skill's mandatory visual-verification step is to vision-check this PNG
    and confirm the boxes cover ONLY the OSD text (not live foreground).
    """
    img = Image.open(frame_path).convert("RGB")
    w, h = img.size
    draw = ImageDraw.Draw(img)
    for x, y, rw, rh in rects:
        x0 = int(x * w)
        y0 = int(y * h)
        x1 = int((x + rw) * w)
        y1 = int((y + rh) * h)
        draw.rectangle([x0, y0, x1, y1], outline="red", width=3)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(out_path)
    print(f"  overlay: {out_path}")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument(
        "--camera",
        default="FRONT",
        help="Camera name to derive (default: FRONT).",
    )
    ap.add_argument(
        "--data-frames",
        default="data/frames",
        help="Path to the data/frames directory (default: data/frames).",
    )
    ap.add_argument(
        "--out",
        default="config/osd_masks.json",
        help="Output config path (default: config/osd_masks.json).",
    )
    ap.add_argument(
        "--frames",
        type=int,
        default=40,
        help="Max frames to sample (default: 40).",
    )
    ap.add_argument(
        "--overlay",
        action="store_true",
        help="Render data/osd_check/<CAMERA>.png for human sign-off.",
    )
    ap.add_argument(
        "--overlay-dir",
        default="data/osd_check",
        help="Overlay output directory (default: data/osd_check).",
    )
    ap.add_argument(
        "--verbose",
        action="store_true",
        help="Verbose logging of the detection steps.",
    )
    args = ap.parse_args()

    data_frames_dir = Path(args.data_frames)
    out_path = Path(args.out)

    print(f"Deriving OSD masks for {args.camera} from {data_frames_dir} ...")
    rects = _derive_camera(
        data_frames_dir, args.camera, max_frames=args.frames, verbose=args.verbose
    )

    # Load the existing config (if any) so we preserve other cameras.
    existing: dict[str, list[list[float]]] = {}
    if out_path.is_file():
        try:
            existing = json.loads(out_path.read_text())
        except (OSError, json.JSONDecodeError) as e:
            print(f"warning: could not read existing {out_path}: {e}", file=sys.stderr)

    if rects is not None:
        existing[args.camera] = rects
        if args.overlay:
            frames = _sample_frames(data_frames_dir, args.camera, args.frames)
            if frames:
                _render_overlay(
                    frames[-1], rects, Path(args.overlay_dir) / f"{args.camera}.png"
                )
    else:
        if args.camera in existing:
            print(
                f"  {args.camera}: no new rects derived; keeping existing entry",
                file=sys.stderr,
            )
        else:
            print(
                f"  {args.camera}: no OSD text derived; no entry written",
                file=sys.stderr,
            )

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(existing, indent=2) + "\n")
    print(f"Wrote {out_path} ({len(existing)} camera(s))")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
