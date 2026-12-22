#!/usr/bin/env python3
"""enroll_animal.py — CLI to enroll a known animal with photos and metadata.

STATUS: stable
THREAD SAFETY: single-threaded CLI — no concurrency concerns.

INPUTS:
    - CLI arguments: --name, --id, --species, --breed, --color-patterns,
      --distinctive-features, images (positional), --migrate.
    - data/known/animals/known_animals.json — persistent registry (JSON list).
    - data/known/animals/embeddings.npz — per-image and per-animal embeddings.
    - data/known/animals/samples/{animal_id}/ — cleanup-exempt sample copies.

OUTPUTS:
    - Appends an entry to known_animals.json (sample_image_paths point at the
      cleanup-exempt samples/ copies, not the source frame/tg_uploads files).
    - Writes / updates embeddings.npz under keys:
        {animal_id}__{stem}_{sha8}  — per-image 768-dim vector, where stem is
            the filename without extension and sha8 is the first 8 hex chars
            of the SHA-256 of the file bytes. Content-addressed so repeated
            enrollment of identically-named crops (e.g. crop_a.jpg) never
            collides.
        {animal_id}__avg            — mean embedding across the current
            enrollment's per-image vectors (stale same-id keys pruned on write).
    - Copies each sample image into data/known/animals/samples/{animal_id}/.
    - Prints the enrolled animal's id and label to stdout.

PUBLIC API:
    enroll(...) — embed samples, persist registry + embeddings, return entry.
    migrate_embeddings() — rename old-scheme npz keys to the new scheme.
    main() — entry point; parses CLI, dispatches enroll or migrate.

DOES NOT DO:
    - Matching or recognition (see animal_matcher).
    - Daemon or background operation.
    - Network access.

CALLS INTO:
    - infra.animal_embedder.embed_image() — 768-dim vector per image.
    - infra.paths — DATA_DIR (so enrollment + matcher agree on the data dir).
    - numpy — .npz save/load for embeddings.
    - json — known_animals.json read/write.
    - PIL.Image — image loading.
    - hashlib — SHA-256 for content-addressed keys.
    - shutil — sample copying into the cleanup-exempt samples/ dir.

RELATED:
    - docs/PHASE-V2-045-PRD-animal-body-recognition.json
    - infra/animal_embedder.py
    - animal_matcher/storage.py (same _animals_dir resolution)
    - scripts/release/config.yaml: strip_paths exclude data/known/animals/
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image

# ---------------------------------------------------------------------------
# Paths — resolved via infra.paths so enrollment + matcher always agree.
# Falls back to FARMSURV_DATA_DIR / repo data/known/animals if infra.paths
# is unavailable (e.g. running the script outside the project venv).
# ---------------------------------------------------------------------------

# Image extensions we accept for enrollment.
_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp"}

# New-scheme sha8 suffix: exactly 8 lowercase hex chars.
_SHA8_RE = re.compile(r"^[0-9a-f]{8}$")


def _animals_dir() -> Path:
    """Return the data/known/animals/ directory.

    Mirrors animal_matcher/storage.py::_animals_dir so the enrollment and the
    matcher always agree on the same directory. Respects FARMSURV_DATA_DIR
    (tests / isolated runs). A ``_test_override`` attribute (set by unit
    tests) takes precedence over everything else.
    """
    if hasattr(_animals_dir, "_test_override"):
        return _animals_dir._test_override  # type: ignore[return-value]
    try:
        from infra.paths import DATA_DIR
        return Path(DATA_DIR) / "known" / "animals"  # type: ignore[no-any-return]
    except ImportError:
        return Path(
            os.path.expanduser(
                os.environ.get("FARMSURV_DATA_DIR", "~/farm-surveillance-v2/data")
            )
        ) / "known" / "animals"


def _known_json_path() -> Path:
    return _animals_dir() / "known_animals.json"


def _embeddings_npz_path() -> Path:
    return _animals_dir() / "embeddings.npz"


def _samples_dir(animal_id: str) -> Path:
    return _animals_dir() / "samples" / animal_id


# ---------------------------------------------------------------------------
# Storage helpers
# ---------------------------------------------------------------------------

def _load_registry() -> list[dict[str, Any]]:
    """Load the known animals JSON list; return [] if missing/corrupt."""
    p = _known_json_path()
    if not p.exists():
        return []
    try:
        data = json.loads(p.read_text())
    except (json.JSONDecodeError, OSError):
        print(f"WARNING: {p} is unreadable; starting fresh", file=sys.stderr)
        return []
    return data if isinstance(data, list) else []


def _save_registry(registry: list[dict[str, Any]]) -> None:
    """Persist the registry to known_animals.json."""
    p = _known_json_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "w") as f:
        json.dump(registry, f, indent=2, default=str)
        f.write("\n")


def _load_embeddings() -> dict[str, np.ndarray]:
    """Load existing embeddings.npz; return empty dict if missing/corrupt."""
    p = _embeddings_npz_path()
    if not p.exists():
        return {}
    try:
        loaded = np.load(str(p), allow_pickle=True)
    except (OSError, ValueError) as e:
        print(f"WARNING: {p} unreadable ({e}); starting fresh", file=sys.stderr)
        return {}
    return {str(k): loaded[k].astype(np.float32) for k in loaded.files}


def _save_embeddings(embeddings: dict[str, np.ndarray]) -> None:
    """Persist embeddings dict to .npz. All arrays are saved individually
    because keys may contain underscores/dots (animal_id__stem_sha8)."""
    p = _embeddings_npz_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    if not embeddings:
        # Write empty file so downstream checks see the file.
        np.savez(str(p))
        return
    # pyright: ignore[reportArgumentType] — **kwargs expands dict[str, ndarray];
    # savez accepts arbitrary keyword arguments with array values.
    np.savez(str(p), **embeddings)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Key scheme — content-addressed per-image keys
# ---------------------------------------------------------------------------

def _sha8_of_file(path: Path) -> str:
    """First 8 hex chars of the SHA-256 of the file's bytes.

    Chunked read so large images don't blow memory.
    """
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()[:8]


def _sha8_of_vector(vec: np.ndarray) -> str:
    """Fallback: first 8 hex chars of the SHA-256 of the vector's bytes.

    Used by the migration when the original sample file is no longer on disk
    (cleanup purged the frame/tg_uploads source). Deterministic per vector,
    so the migration stays idempotent.
    """
    return hashlib.sha256(
        np.asarray(vec, dtype=np.float32).tobytes()
    ).hexdigest()[:8]


def _is_new_scheme_suffix(suffix: str) -> bool:
    """True if `suffix` (the part after `{id}__`) is the new scheme:
    `{stem}_{sha8}` where sha8 is an 8-char hex string and stem is non-empty."""
    if "_" not in suffix:
        return False
    stem, _, tail = suffix.rpartition("_")
    return bool(stem) and bool(_SHA8_RE.match(tail))


def _is_old_scheme_suffix(suffix: str) -> bool:
    """True if `suffix` (the part after `{id}__`) is the old scheme: a full
    filename with an image extension (e.g. `crop_a.jpg`)."""
    return Path(suffix).suffix.lower() in _IMAGE_EXTS


def _embed_image_path(image_path: str, animal_id: str) -> tuple[np.ndarray | None, str]:
    """Load an image file, produce a 768-dim embedding, return (vector, key).

    The npz key is `{animal_id}__{stem}_{sha8-of-file-bytes}` so repeated
    enrollment of identically-named crops (e.g. `crop_a.jpg`) never collides:
    the sha8 disambiguates by content. Returns (None, "") if the file is
    missing or the embedding fails.
    """
    resolved = Path(image_path).expanduser().resolve()
    if not resolved.is_file():
        print(f"ERROR: image path not found: {image_path}", file=sys.stderr)
        return None, ""
    try:
        img = Image.open(resolved).convert("RGB")
    except (OSError, Image.UnidentifiedImageError) as e:
        print(f"ERROR: cannot open image {image_path}: {e}", file=sys.stderr)
        return None, ""
    from infra.animal_embedder import embed_image

    vec = embed_image(img)
    if vec is None or vec.shape != (768,):
        shape = vec.shape if vec is not None else "None"
        print(f"ERROR: embed failed for {image_path} (shape={shape})", file=sys.stderr)
        return None, ""
    stem = resolved.stem
    sha8 = _sha8_of_file(resolved)
    key = f"{animal_id}__{stem}_{sha8}"
    return vec, key


# ---------------------------------------------------------------------------
# Sample copying — cleanup-exempt registry inputs
# ---------------------------------------------------------------------------

def _copy_sample_to_samples_dir(image_path: str, animal_id: str) -> Path | None:
    """Copy a sample image into data/known/known/animals/samples/{animal_id}/.

    The copied (content-addressed) path is what gets stored in
    known_animals.json, so the registry input is decoupled from the
    frame/tg_uploads source dirs that cleanup purges. The destination name
    is `{stem}_{sha8}{ext}`; re-copying the same file is a no-op.

    Returns the destination Path, or None if the source is missing.
    """
    resolved = Path(image_path).expanduser().resolve()
    if not resolved.is_file():
        return None
    dest_dir = _samples_dir(animal_id)
    dest_dir.mkdir(parents=True, exist_ok=True)
    sha8 = _sha8_of_file(resolved)
    dest = dest_dir / f"{resolved.stem}_{sha8}{resolved.suffix.lower()}"
    if not dest.exists():
        shutil.copy2(resolved, dest)
    return dest


# ---------------------------------------------------------------------------
# Migration — old-scheme keys -> new scheme (idempotent)
# ---------------------------------------------------------------------------

def _resolve_sha8(
    animal_id: str,
    old_suffix: str,
    vec: np.ndarray,
    sample_paths: list[Path],
) -> str:
    """Compute the sha8 for a migrated key.

    Tries, in order:
      1. A content-addressed copy already in the samples/ dir (the sha8 is
         embedded in the filename `{stem}_{sha8}{ext}`).
      2. Any of the registry's sample_image_paths that match the old filename
         (compute sha8 of the file bytes).
      3. Fallback: a hash of the vector bytes (deterministic; used when the
         original file was purged by cleanup).
    """
    stem = Path(old_suffix).stem
    # 1. Look for a content-addressed copy in the samples dir.
    samples_dir = _samples_dir(animal_id)
    if samples_dir.is_dir():
        for p in samples_dir.iterdir():
            m = re.match(rf"^{re.escape(stem)}_([0-9a-f]{{8}})", p.name)
            if m:
                return m.group(1)
    # 2. Look for the original file in the registry's sample_image_paths.
    for p in sample_paths:
        if p.name == old_suffix and p.is_file():
            return _sha8_of_file(p)
    # 3. Fallback: vector-byte hash (file was purged).
    return _sha8_of_vector(vec)


def migrate_embeddings() -> int:
    """Rename old-scheme npz keys to the new scheme, in place.

    Old scheme:  `{id}__{filename}`        (e.g. `finnegan__crop_a.jpg`)
    New scheme:  `{id}__{stem}_{sha8}`     (e.g. `finnegan__crop_a_1a2b3c4d`)

    Vectors are preserved byte-identical (the npz is rewritten with the same
    array values, only the keys change). Idempotent: keys already in the new
    scheme (or the `{id}__avg` key) are left alone, so running twice is a
    no-op.

    Returns the number of keys renamed (0 if nothing needed migrating).
    """
    embeddings = _load_embeddings()
    if not embeddings:
        return 0

    registry = _load_registry()
    sample_paths: dict[str, list[Path]] = {}
    for entry in registry:
        aid = entry.get("id")
        if aid:
            sample_paths[aid] = [Path(p) for p in entry.get("sample_image_paths", [])]

    renamed = 0
    new_embeddings: dict[str, np.ndarray] = {}
    for key, vec in embeddings.items():
        if "__" not in key:
            # Not an animal key (stray); preserve as-is.
            new_embeddings[key] = vec
            continue
        aid, _, suffix = key.partition("__")
        if key.endswith("__avg") or _is_new_scheme_suffix(suffix):
            # Already in the new scheme (or the avg key); leave alone.
            new_embeddings[key] = vec
            continue
        if _is_old_scheme_suffix(suffix):
            stem = Path(suffix).stem
            sha8 = _resolve_sha8(aid, suffix, vec, sample_paths.get(aid, []))
            new_key = f"{aid}__{stem}_{sha8}"
            if new_key != key:
                renamed += 1
            new_embeddings[new_key] = vec
        else:
            # Unknown scheme; preserve as-is (don't lose data).
            new_embeddings[key] = vec

    if renamed:
        _save_embeddings(new_embeddings)
    return renamed


# ---------------------------------------------------------------------------
# Enroll logic
# ---------------------------------------------------------------------------

def _prune_stale_and_recompute_avg(
    embeddings: dict[str, np.ndarray],
    animal_id: str,
    per_image_vectors: dict[str, np.ndarray],
) -> None:
    """Prune stale same-id per-image keys and recompute the avg in-place.

    Stale same-id per-image keys (keys for ``animal_id`` that are not part of
    the current enrollment's ``per_image_vectors``) are dropped, so a
    re-enrollment never pollutes the avg with vectors from a prior enrollment.
    The ``{animal_id}__avg`` key is recomputed from the current enrollment's
    per-image vectors only. Keys belonging to other animals are untouched.
    """
    current_keys = set(per_image_vectors)
    for k in list(embeddings.keys()):
        if (
            k.startswith(f"{animal_id}__")
            and k != f"{animal_id}__avg"
            and k not in current_keys
        ):
            del embeddings[k]
    embeddings.update(per_image_vectors)
    all_vecs = np.stack(list(per_image_vectors.values()))
    embeddings[f"{animal_id}__avg"] = all_vecs.mean(axis=0).astype(np.float32)


def enroll(
    name: str,
    animal_id: str,
    species: str,
    breed: str = "",
    color_patterns: list[str] | None = None,
    distinctive_features: list[str] | None = None,
    image_paths: list[str] | None = None,
) -> dict[str, Any]:
    """Enroll a known animal.

    Args:
        name: Display name / label for the animal.
        animal_id: Unique identifier string.
        species: e.g. "cow", "horse", "dog".
        breed: Breed string (optional).
        color_patterns: List of color pattern tokens.
        distinctive_features: List of distinctive feature tokens.
        image_paths: List of local image file paths to embed.

    Returns:
        The registry entry dict that was appended.

    Raises:
        ValueError: if the animal_id is already enrolled, or no valid
            embeddings could be produced.
    """
    color_patterns = color_patterns or []
    distinctive_features = distinctive_features or []
    image_paths = image_paths or []

    if not image_paths:
        raise ValueError("At least one sample image is required")

    # 1. Load state
    registry = _load_registry()
    embeddings = _load_embeddings()

    # 2. Check for duplicate id
    existing_ids = {entry["id"] for entry in registry}
    if animal_id in existing_ids:
        raise ValueError(
            f"animal_id '{animal_id}' is already enrolled "
            f"(label={next(e for e in registry if e['id'] == animal_id).get('label')!r})"
        )

    # 3. Embed images + copy samples into the cleanup-exempt samples/ dir.
    per_image_vectors: dict[str, np.ndarray] = {}
    copied_paths: list[str] = []
    for img_path in image_paths:
        vec, key = _embed_image_path(img_path, animal_id)
        if vec is not None:
            per_image_vectors[key] = vec
        dest = _copy_sample_to_samples_dir(img_path, animal_id)
        if dest is not None:
            copied_paths.append(str(dest))

    if not per_image_vectors:
        raise ValueError("No valid embeddings produced — check the sample images")

    # 4. Prune stale same-id keys, then write the current enrollment's keys.
    #    The avg is recomputed from the current enrollment's per-image vectors
    #    only (stale same-id per-image keys are dropped on write).
    _prune_stale_and_recompute_avg(embeddings, animal_id, per_image_vectors)
    _save_embeddings(embeddings)

    # 5. Build registry entry (sample_image_paths point at the samples/ copies).
    entry = {
        "id": animal_id,
        "label": name,
        "species": species,
        "breed": breed,
        "color_patterns": sorted(set(color_patterns)),
        "distinctive_features": sorted(set(distinctive_features)),
        "first_enrolled_iso": datetime.now(UTC).isoformat(),
        "sample_image_paths": copied_paths,
    }
    registry.append(entry)
    _save_registry(registry)

    print(
        f"Enrolled: {name} (id={animal_id}, species={species}, "
        f"{len(per_image_vectors)} images)"
    )
    return entry


def add_samples(
    animal_id: str,
    image_paths: list[str],
) -> dict[str, Any]:
    """Add new sample images to an already-enrolled animal.

    Complements enroll(): for an existing animal_id, embeds only the new
    images (content-addressed keys make identical re-submissions no-ops),
    copies them into the cleanup-exempt samples/ dir, updates the registry
    entry's sample_image_paths/sample_count/updated_at, and recomputes
    {animal_id}__avg across ALL current per-image vectors (existing + new).

    Args:
        animal_id: Must already exist in the registry.
        image_paths: New sample image files.

    Returns:
        The updated registry entry dict.

    Raises:
        ValueError: if the animal_id is not enrolled, no images are given,
            or no new embeddings could be produced.
    """
    if not image_paths:
        raise ValueError("At least one sample image is required")

    registry = _load_registry()
    entry = next((e for e in registry if e["id"] == animal_id), None)
    if entry is None:
        raise ValueError(f"animal_id '{animal_id}' is not enrolled")

    embeddings = _load_embeddings()
    avg_key = f"{animal_id}__avg"
    per_image_vectors: dict[str, np.ndarray] = {
        k: v
        for k, v in embeddings.items()
        if k.startswith(f"{animal_id}__") and k != avg_key
    }

    added = 0
    for img_path in image_paths:
        vec, key = _embed_image_path(img_path, animal_id)
        if vec is None:
            continue
        if key in per_image_vectors:
            print(f"SKIP (already enrolled): {img_path}")
            continue
        per_image_vectors[key] = vec
        dest = _copy_sample_to_samples_dir(img_path, animal_id)
        if dest is not None:
            entry["sample_image_paths"] = list(
                dict.fromkeys(list(entry.get("sample_image_paths", [])) + [str(dest)])
            )
        added += 1

    if added == 0:
        raise ValueError("No new valid embeddings produced — nothing to add")

    # Existing keys are all in per_image_vectors, so pruning is a no-op and
    # the avg is recomputed over the union (old + new samples).
    _prune_stale_and_recompute_avg(embeddings, animal_id, per_image_vectors)
    _save_embeddings(embeddings)

    entry["sample_count"] = len(per_image_vectors)
    entry["updated_at"] = datetime.now(UTC).isoformat()
    _save_registry(registry)

    print(
        f"Added {added} sample(s) to {entry.get('label', animal_id)} "
        f"(id={animal_id}, total now {len(per_image_vectors)})"
    )
    return entry


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> None:
    """CLI entry point."""
    parser = argparse.ArgumentParser(
        description="Enroll a known animal with photos and metadata.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  %(prog)s --name 'Bessie' --id bessie-001 --species cow \\\n"
            "      --breed 'Holstein' --color-patterns 'black white' \\\n"
            "      --distinctive-features 'horned' bessie1.jpg bessie2.jpg\n"
            "  %(prog)s --id bessie-001 --name 'Bessie' --species cow \\\n"
            "      --add-samples new1.jpg new2.jpg\n"
            "  %(prog)s --migrate   # rename old-scheme npz keys to the new scheme\n"
        ),
    )
    parser.add_argument("--name", help="Display name / label for the animal")
    parser.add_argument("--id", help="Unique animal identifier")
    parser.add_argument("--species", help="Species (e.g. cow, horse, dog)")
    parser.add_argument("--breed", default="", help="Breed (optional)")
    parser.add_argument(
        "--color-patterns",
        default="",
        help="Space-separated color patterns (e.g. 'brown tan')",
    )
    parser.add_argument(
        "--distinctive-features",
        default="",
        help="Space-separated distinctive features (e.g. 'black collar curly fur')",
    )
    parser.add_argument(
        "images",
        nargs="*",
        help="Paths to sample images for enrollment",
    )
    parser.add_argument(
        "--add-samples",
        action="store_true",
        help="Add new sample images to an already-enrolled --id instead of "
        "creating a new enrollment.",
    )
    parser.add_argument(
        "--migrate",
        action="store_true",
        help="Rename old-scheme npz keys to the new scheme and exit.",
    )

    args = parser.parse_args(argv)

    if args.migrate:
        n = migrate_embeddings()
        print(f"Migrated {n} key(s) to the new scheme.")
        return

    if args.add_samples:
        if not args.id:
            parser.error("--add-samples requires --id")
        if not args.images:
            parser.error("--add-samples requires at least one image")
    elif not args.name or not args.id or not args.species:
        parser.error("--name, --id and --species are required (unless --migrate)")

    color_patterns = args.color_patterns.split() if args.color_patterns else []
    distinctive_features = args.distinctive_features.split() if args.distinctive_features else []

    try:
        if args.add_samples:
            add_samples(
                animal_id=args.id,
                image_paths=args.images,
            )
        else:
            enroll(
                name=args.name,
                animal_id=args.id,
                species=args.species,
                breed=args.breed,
                color_patterns=color_patterns,
                distinctive_features=distinctive_features,
                image_paths=args.images,
            )
    except ValueError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
