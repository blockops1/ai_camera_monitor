#!/usr/bin/env python3
"""calibrate_animal_threshold.py — Calibrate ANIMAL_MATCH_THRESHOLD on real data.

STATUS: new (R-104)
THREAD SAFETY: single-threaded CLI — no concurrency concerns.

INPUTS:
    - data/known/animals/embeddings.npz — per-image and avg MegaDescriptor
      vectors (768-dim float32). Per-image keys follow the scheme
      {animal_id}__{stem}_{sha8}; avg keys are {animal_id}__avg.
    - data/known/animals/samples/{animal_id}/ — the sample images the npz
      vectors were built from (used only for the --reembed path).
    - --reembed (optional) — re-embed the sample images with the live
      MegaDescriptor embedder instead of trusting the stored npz vectors.
      Requires ANIMAL_EMBEDDER_LIVE=1 and the model weights.

OUTPUTS:
    - Prints the same-animal vs cross-animal cosine distributions
      (min/median/max + a small histogram).
    - Prints the recommended threshold:
        * >= 2 animals: midpoint of the overlap band,
          (max(cross-animal) + min(same-animal)) / 2.
        * 1 animal: min(same-animal) - margin (cross-animal bound unmeasured;
          a caveat is printed and written into the .env.example comment).
    - Emits the value as an ANIMAL_MATCH_THRESHOLD line in .env.example with
      a comment. Does NOT touch the live .env — the operator applies it.

PUBLIC API:
    main() — entry point; parses CLI, loads vectors, computes distributions,
    recommends a threshold, updates .env.example.

DOES NOT DO:
    - Modify the live .env (only .env.example).
    - Enroll or re-enroll animals.
    - Telegram messaging.

CALLS INTO:
    - animal_matcher.storage: cosine_sim.
    - animal_matcher.config: get_tier2_threshold (current value, for context).
    - infra.paths: data-dir resolution (respects FARMSURV_DATA_DIR).
    - numpy, json, pathlib, argparse.

RELATED:
    - scripts/enroll_animal.py (writes the npz vectors this script reads).
    - animal_matcher/match.py (consumes ANIMAL_MATCH_THRESHOLD at match time).
    - scripts/tune_animal_threshold.py (Finnegan-replay tuning, different tool).
"""
from __future__ import annotations

import argparse
import os
import re
import sys
from pathlib import Path

import numpy as np

# ---------------------------------------------------------------------------
# Project paths
# ---------------------------------------------------------------------------

_SCRIPT_DIR = Path(__file__).resolve().parent
_PROJECT_ROOT = _SCRIPT_DIR.parent

# Ensure the project root is importable (animal_matcher, infra, etc.) when the
# script is invoked as `python scripts/calibrate_animal_threshold.py` from any
# working directory.
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))


def _resolve_data_dir() -> Path:
    """Return the data/ directory (respects FARMSURV_DATA_DIR)."""
    env = os.environ.get("FARMSURV_DATA_DIR")
    if env:
        return Path(env)
    return _PROJECT_ROOT / "data"


def _animals_dir() -> Path:
    return _resolve_data_dir() / "known" / "animals"


# ---------------------------------------------------------------------------
# Vector loading
# ---------------------------------------------------------------------------


def _cosine(a: np.ndarray, b: np.ndarray) -> float:
    """Cosine similarity between two vectors (0.0 if either is zero-norm)."""
    na = float(np.linalg.norm(a))
    nb = float(np.linalg.norm(b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return float(np.dot(a, b) / (na * nb))


def _parse_key(key: str) -> tuple[str, str | None]:
    """Split an npz key into (animal_id, per-image-suffix or None for avg).

    Key schemes:
        {animal_id}__avg              -> (animal_id, None)
        {animal_id}__{stem}_{sha8}    -> (animal_id, "{stem}_{sha8}")
    """
    if key.endswith("__avg"):
        return key[: -len("__avg")], None
    if "__" in key:
        animal_id, suffix = key.split("__", 1)
        return animal_id, suffix
    return key, None


def load_vectors(
    npz_path: Path,
) -> tuple[dict[str, dict[str, np.ndarray]], dict[str, np.ndarray]]:
    """Load per-image and avg vectors from the npz.

    Returns:
        (per_image, avg) where:
            per_image: {animal_id: {suffix: vector}}
            avg:       {animal_id: vector}
    """
    if not npz_path.is_file():
        raise FileNotFoundError(f"embeddings.npz not found: {npz_path}")
    data = np.load(str(npz_path), allow_pickle=True)
    per_image: dict[str, dict[str, np.ndarray]] = {}
    avg: dict[str, np.ndarray] = {}
    for key in data.files:
        animal_id, suffix = _parse_key(str(key))
        vec = data[key].astype(np.float32)
        if suffix is None:
            avg[animal_id] = vec
        else:
            per_image.setdefault(animal_id, {})[suffix] = vec
    return per_image, avg


def reembed_samples(
    samples_dir: Path,
    per_image: dict[str, dict[str, np.ndarray]],
) -> dict[str, dict[str, np.ndarray]]:
    """Re-embed the sample images with the live embedder.

    Maps each per-image npz key ({animal_id}__{stem}_{sha8}) back to its
    sample file and re-embeds it. Returns a new per_image dict with the
    re-embedded vectors (same keys). Raises if the embedder is unavailable.
    """
    from PIL import Image

    from infra.animal_embedder import embed_image

    out: dict[str, dict[str, np.ndarray]] = {}
    for animal_id, suffixes in per_image.items():
        out[animal_id] = {}
        for suffix, _vec in suffixes.items():
            # suffix is "{stem}_{sha8}". The sample file may be named either
            #   {stem}_{sha8}.<ext>   (enroll_animal.py's copy, new scheme)
            # or  {stem}.<ext>        (a manually re-registered sample).
            # Try the full-suffix name first, then fall back to the stem.
            stem = suffix.rsplit("_", 1)[0] if "_" in suffix else suffix
            candidates = list((samples_dir / animal_id).glob(f"{suffix}.*"))
            if not candidates:
                candidates = list((samples_dir / animal_id).glob(f"{stem}.*"))
            if not candidates:
                # Fall back to the stored vector if the sample is missing.
                out[animal_id][suffix] = _vec
                continue
            try:
                img = Image.open(str(candidates[0])).convert("RGB")
                vec = embed_image(img)
                if vec.shape != (768,):
                    out[animal_id][suffix] = _vec
                else:
                    out[animal_id][suffix] = vec.astype(np.float32)
            except Exception:  # noqa: BLE001 — best-effort re-embed: fall back to the stored vector on any decode/embed failure
                out[animal_id][suffix] = _vec
    return out


# ---------------------------------------------------------------------------
# Distribution computation
# ---------------------------------------------------------------------------


def compute_distributions(
    per_image: dict[str, dict[str, np.ndarray]],
    avg: dict[str, np.ndarray],
) -> tuple[list[float], list[float]]:
    """Compute same-animal and cross-animal cosine distributions.

    same_animal: cosine between a per-image vector of animal A and A's avg.
    cross_animal: cosine between a per-image vector of animal A and animal
    B's avg (B != A).

    Returns:
        (same_animal_scores, cross_animal_scores)
    """
    same: list[float] = []
    cross: list[float] = []
    animal_ids = list(per_image.keys())
    for animal_id in animal_ids:
        if animal_id not in avg:
            continue
        a_avg = avg[animal_id]
        for vec in per_image[animal_id].values():
            same.append(_cosine(vec, a_avg))
            for other_id in animal_ids:
                if other_id == animal_id or other_id not in avg:
                    continue
                cross.append(_cosine(vec, avg[other_id]))
    return same, cross


def _stats(values: list[float]) -> dict[str, float]:
    """Compute min/median/max of a list of values."""
    if not values:
        return {"min": float("nan"), "median": float("nan"), "max": float("nan")}
    arr = np.asarray(values, dtype=np.float64)
    return {
        "min": float(np.min(arr)),
        "median": float(np.median(arr)),
        "max": float(np.max(arr)),
    }


# Margin subtracted from min(same) in the single-animal fallback, so the
# hardest same-animal view (e.g. a cross-camera crop) is still caught.
_SINGLE_ANIMAL_MARGIN = 0.02


def recommend_threshold(
    same: list[float], cross: list[float]
) -> float | None:
    """Recommend a threshold from the two distributions.

    - Both non-empty: midpoint of the overlap band,
      ``(max(cross) + min(same)) / 2``. This is the well-bounded case — the
      threshold sits between the easiest cross-animal (should-reject) match
      and the hardest same-animal (should-accept) match.
    - ``cross`` empty (single enrolled animal): the cross-animal bound is
      unmeasured, so the band has no lower edge. Fall back to
      ``min(same) - _SINGLE_ANIMAL_MARGIN`` so the hardest same-animal view
      (e.g. a cross-camera crop) is still caught. The caller MUST warn that
      the cross-animal side is unbounded (false-positive risk).
    - ``same`` empty: ``None`` (nothing to calibrate).
    """
    if not same:
        return None
    if cross:
        band_low = max(cross)
        band_high = min(same)
        return round((band_low + band_high) / 2.0, 4)
    # Single-animal fallback: no cross-animal bound measured.
    return round(min(same) - _SINGLE_ANIMAL_MARGIN, 4)


# ---------------------------------------------------------------------------
# .env.example emission
# ---------------------------------------------------------------------------


def _emit_env_example(
    env_example: Path, threshold: float, caveat: str | None = None
) -> None:
    """Emit ANIMAL_MATCH_THRESHOLD into .env.example with a comment.

    Replaces an existing ANIMAL_MATCH_THRESHOLD line if present; otherwise
    appends after the ANIMAL_EMBEDDER_LIVE line (or at the end of the file).
    Does NOT touch the live .env.

    ``caveat`` (optional) is an extra comment line appended to the block —
    used to flag an unmeasured cross-animal bound (single-animal calibration).
    """
    line = f"ANIMAL_MATCH_THRESHOLD={threshold:.4f}"
    comment_lines = [
        "# ANIMAL_MATCH_THRESHOLD — Tier-2 cosine acceptance threshold for the",
        "# animal matcher (animal_matcher/match.py). Calibrated by",
        "# scripts/calibrate_animal_threshold.py on the enrolled animal vectors.",
        "# Apply to your live .env after reviewing the printed distributions.",
    ]
    if caveat:
        comment_lines.append(f"# {caveat}")
    comment = "\n".join(comment_lines) + "\n"
    if not env_example.is_file():
        env_example.write_text(comment + line + "\n")
        return
    text = env_example.read_text()
    lines = text.splitlines()
    new_lines: list[str] = []
    replaced = False
    for ln in lines:
        if re.match(r"^\s*ANIMAL_MATCH_THRESHOLD\s*=", ln):
            new_lines.append(line)
            replaced = True
        else:
            new_lines.append(ln)
    if not replaced:
        # Insert after the ANIMAL_EMBEDDER_LIVE line if present, else append.
        inserted = False
        for i, ln in enumerate(new_lines):
            if re.match(r"^\s*ANIMAL_EMBEDDER_LIVE\s*=", ln):
                new_lines.insert(i + 1, comment.rstrip("\n"))
                new_lines.insert(i + 2, line)
                inserted = True
                break
        if not inserted:
            new_lines.append("")
            new_lines.append(comment.rstrip("\n"))
            new_lines.append(line)
    env_example.write_text("\n".join(new_lines) + "\n")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Calibrate ANIMAL_MATCH_THRESHOLD on enrolled animal vectors."
    )
    parser.add_argument(
        "--npz",
        type=Path,
        default=None,
        help="Path to embeddings.npz (default: data/known/animals/embeddings.npz).",
    )
    parser.add_argument(
        "--samples-dir",
        type=Path,
        default=None,
        help="Path to the samples/ dir (default: data/known/animals/samples).",
    )
    parser.add_argument(
        "--env-example",
        type=Path,
        default=None,
        help="Path to .env.example (default: <project-root>/.env.example).",
    )
    parser.add_argument(
        "--reembed",
        action="store_true",
        help="Re-embed sample images with the live embedder (requires "
        "ANIMAL_EMBEDDER_LIVE=1 + model weights).",
    )
    parser.add_argument(
        "--no-write",
        action="store_true",
        help="Print the recommendation but do NOT update .env.example.",
    )
    args = parser.parse_args()

    animals_dir = _animals_dir()
    npz_path = args.npz or (animals_dir / "embeddings.npz")
    samples_dir = args.samples_dir or (animals_dir / "samples")
    env_example = args.env_example or (_PROJECT_ROOT / ".env.example")

    print(f"npz:          {npz_path}")
    print(f"animals dir:  {animals_dir}")
    print(f"env.example:  {env_example}")

    try:
        per_image, avg = load_vectors(npz_path)
    except FileNotFoundError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1

    if args.reembed:
        try:
            per_image = reembed_samples(samples_dir, per_image)
            print("re-embedded sample images with the live embedder")
        except Exception as e:  # noqa: BLE001 — best-effort: any re-embed failure falls back to the stored npz vectors
            print(f"WARNING: re-embed failed ({e}); using stored npz vectors",
                  file=sys.stderr)

    n_per_image = sum(len(v) for v in per_image.values())
    n_avg = len(avg)
    print(f"loaded {n_per_image} per-image vectors, {n_avg} avg vectors")
    print(f"animals: {', '.join(sorted(per_image.keys())) or '(none)'}")

    same, cross = compute_distributions(per_image, avg)
    same_stats = _stats(same)
    cross_stats = _stats(cross)

    print()
    print("=== Cosine distributions ===")
    print(
        f"same-animal   (n={len(same):4d}): "
        f"min={same_stats['min']:.4f}  median={same_stats['median']:.4f}  "
        f"max={same_stats['max']:.4f}"
    )
    print(
        f"cross-animal  (n={len(cross):4d}): "
        f"min={cross_stats['min']:.4f}  median={cross_stats['median']:.4f}  "
        f"max={cross_stats['max']:.4f}"
    )

    # Current live threshold (for context).
    from animal_matcher.config import get_tier2_threshold

    current = get_tier2_threshold()
    print(f"\ncurrent ANIMAL_MATCH_THRESHOLD (env/default): {current:.4f}")

    recommended = recommend_threshold(same, cross)
    if recommended is None:
        print(
            "\nWARNING: cannot calibrate — no same-animal vectors loaded (empty "
            "registry or no per-image vectors in the npz). Enroll an animal and "
            "re-run. No .env.example change made."
        )
        return 0

    cross_measured = bool(cross)
    print(f"\nrecommended ANIMAL_MATCH_THRESHOLD: {recommended:.4f}")
    if cross_measured:
        print(
            f"(midpoint of overlap band: max(cross)={max(cross):.4f}, "
            f"min(same)={min(same):.4f})"
        )
    else:
        print(
            f"(single-animal fallback: min(same)={min(same):.4f} - "
            f"margin={_SINGLE_ANIMAL_MARGIN:.2f}; cross-animal bound UNMEASURED)"
        )
        print(
            "\nNOTE: only one animal is enrolled, so the cross-animal "
            "(should-reject) bound is UNMEASURED. The value above is set just "
            "below the hardest same-animal view so cross-camera sightings are "
            "caught, but it is NOT bounded against unrelated animals — verify "
            "against a holdout of unrelated-dog crops before applying, and "
            "re-run once a second animal is enrolled to get a proper "
            "cross-animal bound."
        )

    caveat = None
    if not cross_measured:
        caveat = (
            f"Calibrated with {len(per_image)} animal only — cross-animal bound "
            "UNMEASURED; value = min(same) - margin. Verify against unrelated-"
            "dog crops and re-run once a 2nd animal is enrolled."
        )

    if args.no_write:
        print("\n--no-write set; not updating .env.example")
        return 0

    _emit_env_example(env_example, recommended, caveat)
    print(f"\nwrote ANIMAL_MATCH_THRESHOLD={recommended:.4f} to {env_example}")
    print("Apply this value to your live .env after reviewing the distributions.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
