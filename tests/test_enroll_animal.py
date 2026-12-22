"""tests/test_enroll_animal.py — R-104 animal matcher key-collision fix.

Covers the acceptance criteria for scripts/enroll_animal.py:
  AC5.1  key uniqueness across repeat enrollment with identical filenames
  AC5.2  migration idempotency (old-scheme -> new scheme, byte-identical vectors)
  AC5.3  avg excludes stale same-id keys
  AC3    cleanup must never purge data/known/ (registry inputs) — regression guard
  AC6    one enroll call with two same-named crops grows the npz key count by 2

All tests run in SYNTHETIC embedder mode (ANIMAL_EMBEDDER_LIVE=0, no model
weights needed) and write to a temp data dir via the _animals_dir._test_override
hook, so they never touch the live data/known/ registry.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _synthetic_embedder():
    """Force the animal embedder into synthetic (no-model) mode for every test.

    The conftest already sets ANIMAL_EMBEDDER_LIVE=0, but we also flip the
    module-level _live_mode flag directly so the mode is deterministic
    regardless of import order (a test that re-imports the embedder with a
    live flag must not poison these tests).
    """
    from infra import animal_embedder

    old_env = os.environ.get("ANIMAL_EMBEDDER_LIVE")
    old_mode = animal_embedder._live_mode
    os.environ["ANIMAL_EMBEDDER_LIVE"] = "0"
    animal_embedder._live_mode = False
    yield
    animal_embedder._live_mode = old_mode
    if old_env is None:
        os.environ.pop("ANIMAL_EMBEDDER_LIVE", None)
    else:
        os.environ["ANIMAL_EMBEDDER_LIVE"] = old_env


@pytest.fixture()
def tmp_animals_dir(tmp_path: Path) -> Path:
    """Redirect enroll_animal's _animals_dir() to a temp dir; restore on teardown.

    Sets the _test_override hook on the module's _animals_dir function so all
    storage helpers (_known_json_path, _embeddings_npz_path, _samples_dir)
    resolve under tmp_path/data/known/animals/.
    """
    import scripts.enroll_animal as mod

    animals_dir = tmp_path / "data" / "known" / "animals"
    animals_dir.mkdir(parents=True)
    had_override = hasattr(mod._animals_dir, "_test_override")
    old_override = getattr(mod._animals_dir, "_test_override", None)
    mod._animals_dir._test_override = animals_dir
    yield animals_dir
    # restore prior state
    if had_override:
        mod._animals_dir._test_override = old_override
    else:
        del mod._animals_dir._test_override


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_image(path: Path, color: tuple[int, int, int]) -> Path:
    """Create a minimal 16x16 solid-color RGB JPEG (distinct bytes per color)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (16, 16), color=color).save(path)
    return path


def _load_npz_keys(npz_path: Path) -> dict[str, np.ndarray]:
    """Load an npz file into a dict of key -> float32 array ({} if missing)."""
    if not npz_path.exists():
        return {}
    loaded = np.load(str(npz_path), allow_pickle=True)
    return {str(k): loaded[k].astype(np.float32) for k in loaded.files}


def _per_image_keys(keys: list[str], animal_id: str) -> list[str]:
    """Filter keys to the per-image keys for an animal (exclude the avg key)."""
    return [
        k for k in keys
        if k.startswith(f"{animal_id}__") and k != f"{animal_id}__avg"
    ]


# ---------------------------------------------------------------------------
# AC5.1 / AC6 — key uniqueness across repeat enrollment with identical filenames
# ---------------------------------------------------------------------------

class TestKeyUniqueness:
    """Two same-named crops with different bytes must produce distinct keys."""

    def test_two_crop_a_different_bytes_distinct_keys(self, tmp_animals_dir: Path) -> None:
        import scripts.enroll_animal as mod

        # Two crop_a.jpg files with the SAME name but DIFFERENT bytes, in
        # different dirs (mimics two alerts both producing crop_a.jpg).
        img1 = _make_image(tmp_animals_dir / "alert_a" / "crop_a.jpg", (100, 100, 100))
        img2 = _make_image(tmp_animals_dir / "alert_b" / "crop_a.jpg", (200, 200, 200))

        _vec1, key1 = mod._embed_image_path(str(img1), "finnegan")
        _vec2, key2 = mod._embed_image_path(str(img2), "finnegan")

        assert key1 != key2, f"same-named crops must get distinct keys: {key1} == {key2}"
        # Both keys use the new scheme: {id}__{stem}_{sha8}.
        assert key1.startswith("finnegan__crop_a_")
        assert key2.startswith("finnegan__crop_a_")
        # The sha8 suffixes differ (different bytes).
        assert key1.rsplit("_", 1)[1] != key2.rsplit("_", 1)[1]

    def test_identical_bytes_same_key(self, tmp_animals_dir: Path) -> None:
        """Content-addressed: two byte-identical crops produce the same key."""
        import scripts.enroll_animal as mod

        img1 = _make_image(tmp_animals_dir / "alert_a" / "crop_a.jpg", (100, 100, 100))
        img2 = _make_image(tmp_animals_dir / "alert_b" / "crop_a.jpg", (100, 100, 100))
        # Force byte-identical (same color, but JPEG re-encode could differ).
        img2.write_bytes(img1.read_bytes())

        _vec1, key1 = mod._embed_image_path(str(img1), "finnegan")
        _vec2, key2 = mod._embed_image_path(str(img2), "finnegan")

        assert key1 == key2, "identical bytes must produce the same key (content-addressed)"

    def test_enroll_two_crop_a_grows_key_count_by_2(self, tmp_animals_dir: Path) -> None:
        """AC6: one enroll call with two same-named crops -> 2 distinct per-image keys."""
        import scripts.enroll_animal as mod

        img1 = _make_image(tmp_animals_dir / "alert_a" / "crop_a.jpg", (100, 100, 100))
        img2 = _make_image(tmp_animals_dir / "alert_b" / "crop_a.jpg", (200, 200, 200))

        entry = mod.enroll(
            name="Finnegan",
            animal_id="finnegan",
            species="dog",
            image_paths=[str(img1), str(img2)],
        )
        assert entry["id"] == "finnegan"

        npz = _load_npz_keys(tmp_animals_dir / "embeddings.npz")
        per_image = _per_image_keys(list(npz.keys()), "finnegan")
        assert len(per_image) == 2, f"expected 2 per-image keys, got {per_image}"
        assert all(k.startswith("finnegan__crop_a_") for k in per_image)
        assert len(set(per_image)) == 2, "the two keys must be distinct"
        # The avg key is present and distinct from the per-image keys.
        assert "finnegan__avg" in npz
        # Samples copied into the registry (AC3).
        samples = list((tmp_animals_dir / "samples" / "finnegan").iterdir())
        assert len(samples) == 2, f"expected 2 sample copies, got {samples}"


# ---------------------------------------------------------------------------
# AC5.2 — migration idempotency (old-scheme -> new scheme, byte-identical)
# ---------------------------------------------------------------------------

class TestMigrationIdempotency:
    """migrate_embeddings() renames old-scheme keys; a second run is a no-op."""

    def _seed_old_scheme(self, tmp_animals_dir: Path, sample_file: Path | None) -> None:
        """Seed known_animals.json + embeddings.npz with an old-scheme key."""
        registry: list[dict] = []
        if sample_file is not None:
            registry = [{
                "id": "finnegan",
                "label": "Finnegan",
                "sample_image_paths": [str(sample_file)],
            }]
        (tmp_animals_dir / "known_animals.json").write_text(json.dumps(registry, indent=2))
        vec = np.ones(768, dtype=np.float32) * 0.5
        np.savez(str(tmp_animals_dir / "embeddings.npz"),
                 **{"finnegan__crop_a.jpg": vec})

    def test_migrate_renames_old_keys(self, tmp_animals_dir: Path) -> None:
        import scripts.enroll_animal as mod

        sample = _make_image(tmp_animals_dir / "src" / "crop_a.jpg", (150, 150, 150))
        self._seed_old_scheme(tmp_animals_dir, sample)
        expected_key = f"finnegan__crop_a_{mod._sha8_of_file(sample)}"

        renamed = mod.migrate_embeddings()
        assert renamed == 1, f"expected 1 key renamed, got {renamed}"

        npz = _load_npz_keys(tmp_animals_dir / "embeddings.npz")
        assert expected_key in npz, f"expected {expected_key}, got {list(npz.keys())}"
        assert "finnegan__crop_a.jpg" not in npz, "old-scheme key should be gone"
        # Vector preserved byte-identical.
        assert np.array_equal(npz[expected_key], np.ones(768, dtype=np.float32) * 0.5)

    def test_migrate_idempotent(self, tmp_animals_dir: Path) -> None:
        import scripts.enroll_animal as mod

        sample = _make_image(tmp_animals_dir / "src" / "crop_a.jpg", (150, 150, 150))
        self._seed_old_scheme(tmp_animals_dir, sample)

        first = mod.migrate_embeddings()
        keys_after_first = sorted(_load_npz_keys(tmp_animals_dir / "embeddings.npz").keys())
        second = mod.migrate_embeddings()
        keys_after_second = sorted(_load_npz_keys(tmp_animals_dir / "embeddings.npz").keys())

        assert first == 1, "first run renames 1"
        assert second == 0, f"second run must be a no-op, got {second} renames"
        assert keys_after_first == keys_after_second, "keys must be stable across runs"

    def test_migrate_vector_byte_fallback(self, tmp_animals_dir: Path) -> None:
        """When the original file is purged, the sha8 falls back to the vector bytes."""
        import scripts.enroll_animal as mod

        # No sample file, empty registry (the Finnegan scenario: source purged).
        self._seed_old_scheme(tmp_animals_dir, sample_file=None)
        vec = np.ones(768, dtype=np.float32) * 0.5
        expected_key = f"finnegan__crop_a_{mod._sha8_of_vector(vec)}"

        renamed = mod.migrate_embeddings()
        assert renamed == 1, f"expected 1 rename, got {renamed}"
        npz = _load_npz_keys(tmp_animals_dir / "embeddings.npz")
        assert expected_key in npz, f"expected {expected_key}, got {list(npz.keys())}"
        assert np.array_equal(npz[expected_key], vec)

    def test_migrate_preserves_avg_and_other_keys(self, tmp_animals_dir: Path) -> None:
        import scripts.enroll_animal as mod

        np.savez(
            str(tmp_animals_dir / "embeddings.npz"),
            **{
                "finnegan__crop_a.jpg": np.ones(768, dtype=np.float32) * 1,
                "finnegan__avg": np.ones(768, dtype=np.float32) * 2,
                "rex__crop_b.jpg": np.ones(768, dtype=np.float32) * 3,
            },
        )
        (tmp_animals_dir / "known_animals.json").write_text("[]")

        renamed = mod.migrate_embeddings()
        assert renamed == 2, f"expected 2 old-scheme keys renamed, got {renamed}"

        npz = _load_npz_keys(tmp_animals_dir / "embeddings.npz")
        # The avg key is untouched.
        assert "finnegan__avg" in npz
        # Both old-scheme keys renamed to the new scheme.
        assert "finnegan__crop_a.jpg" not in npz
        assert "rex__crop_b.jpg" not in npz
        assert any(k.startswith("finnegan__crop_a_") for k in npz)
        assert any(k.startswith("rex__crop_b_") for k in npz)


# ---------------------------------------------------------------------------
# AC5.3 — avg excludes stale same-id keys
# ---------------------------------------------------------------------------

class TestAvgExcludesStaleKeys:
    """_prune_stale_and_recompute_avg drops stale same-id keys; avg from current only."""

    def test_avg_excludes_stale_keys(self) -> None:
        import scripts.enroll_animal as mod

        emb = {
            "finnegan__old_crop_11111111": np.ones(768, dtype=np.float32),        # stale
            "finnegan__old_x_22222222": np.ones(768, dtype=np.float32) * 2,       # stale
            "other__crop_a_33333333": np.ones(768, dtype=np.float32) * 3,          # other animal
            "finnegan__avg": np.ones(768, dtype=np.float32) * 99,                  # old avg
        }
        current = {
            "finnegan__crop_a_44444444": np.ones(768, dtype=np.float32) * 5,
            "finnegan__crop_b_55555555": np.ones(768, dtype=np.float32) * 7,
        }
        mod._prune_stale_and_recompute_avg(emb, "finnegan", current)

        # Stale same-id keys pruned.
        assert "finnegan__old_crop_11111111" not in emb
        assert "finnegan__old_x_22222222" not in emb
        # Other animal's key untouched.
        assert "other__crop_a_33333333" in emb
        # Current keys present.
        assert "finnegan__crop_a_44444444" in emb
        assert "finnegan__crop_b_55555555" in emb
        # avg = mean of current vectors = (5 + 7) / 2 = 6.
        expected = (np.ones(768, dtype=np.float32) * 5 + np.ones(768, dtype=np.float32) * 7) / 2
        assert np.allclose(emb["finnegan__avg"], expected)


# ---------------------------------------------------------------------------
# AC3 — cleanup must never purge data/known/ (registry inputs) — regression guard
# ---------------------------------------------------------------------------

class TestCleanupExclusion:
    """The enrollment registry inputs live under data/known/.

    Both purgers (infra.cleanup -> data/frames/, data/alerts/, data/audit/;
    infra.tg_upload_cleanup -> data/tg_uploads/) target sibling subdirs of
    DATA_DIR, never data/known/. If a future change redirects a purger at
    data/known/, this test fails.
    """

    def test_purgers_do_not_target_known_dir(self) -> None:
        from infra import paths

        known = Path(paths.DATA_DIR) / "known"
        samples = known / "animals" / "samples"
        purger_targets = [
            paths.FRAMES_DIR,       # infra.cleanup.run()
            paths.ALERTS_DIR,       # infra.cleanup (alert JSONL retention)
            paths.AUDIT_LOG_DIR,    # infra.cleanup (audit log retention)
            paths.TG_UPLOADS_DIR,   # infra.tg_upload_cleanup.sweep()
        ]
        for target in purger_targets:
            tp = Path(target)
            assert tp != known, f"purger target {target} must not be data/known/"
            assert known not in tp.parents, f"purger target {target} must not be under data/known/"
            assert tp not in known.parents, f"purger target {target} must not be a parent of data/known/"
            assert samples not in tp.parents and tp not in samples.parents, \
                f"purger target {target} must not overlap the samples registry"


# ---------------------------------------------------------------------------
# add_samples — append new samples to an existing enrollment (2026-11-15)
# ---------------------------------------------------------------------------


class TestAddSamples:
    """add_samples() grows an existing enrollment and recomputes the avg."""

    def test_add_grows_store_and_recomputes_avg(self, tmp_animals_dir: Path) -> None:
        import scripts.enroll_animal as mod

        img1 = _make_image(tmp_animals_dir / "a" / "crop_a.jpg", (10, 20, 30))
        img2 = _make_image(tmp_animals_dir / "b" / "crop_a.jpg", (200, 180, 160))
        img3 = _make_image(tmp_animals_dir / "c" / "crop_b.jpg", (5, 250, 90))

        mod.enroll(
            name="Finn", animal_id="finn", species="dog",
            image_paths=[str(img1), str(img2)],
        )
        entry = mod.add_samples("finn", [str(img3)])

        npz = _load_npz_keys(tmp_animals_dir / "embeddings.npz")
        per_image = _per_image_keys(list(npz), "finn")
        assert len(per_image) == 3, "add_samples must grow per-image vectors by 1"
        assert "finn__avg" in npz
        expected_avg = np.stack([npz[k] for k in per_image]).mean(axis=0)
        assert np.allclose(npz["finn__avg"], expected_avg, atol=1e-5), \
            "avg must be recomputed over existing + new samples"

        registry = json.loads(
            (tmp_animals_dir / "known_animals.json").read_text())
        stored = next(e for e in registry if e["id"] == "finn")
        assert stored["sample_count"] == 3
        assert len(stored["sample_image_paths"]) == 3
        assert stored.get("updated_at")

    def test_add_duplicate_content_is_rejected(self, tmp_animals_dir: Path) -> None:
        import scripts.enroll_animal as mod

        img1 = _make_image(tmp_animals_dir / "a" / "crop_a.jpg", (10, 20, 30))
        mod.enroll(name="Finn", animal_id="finn", species="dog",
                   image_paths=[str(img1)])

        # Re-submitting the SAME file must be skipped (content+stem key match)
        # and the call rejected when nothing new remains.
        with pytest.raises(ValueError, match="nothing to add"):
            mod.add_samples("finn", [str(img1)])

        npz = _load_npz_keys(tmp_animals_dir / "embeddings.npz")
        assert len(_per_image_keys(list(npz), "finn")) == 1, \
            "duplicate content must not grow the store"

    def test_add_unknown_id_raises(self, tmp_animals_dir: Path) -> None:
        import scripts.enroll_animal as mod

        img = _make_image(tmp_animals_dir / "a" / "crop_a.jpg", (1, 2, 3))
        with pytest.raises(ValueError, match="not enrolled"):
            mod.add_samples("ghost-dog", [str(img)])
