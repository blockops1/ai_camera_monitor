# test_enroll_animal.py — FAILURE MODES

R-104 (2026-10-31): animal matcher npz key-collision fix + threshold
calibration. This document enumerates every way the isolated system under
test — the enrollment key-scheme derivation, the npz key migration, the
average-vector recompute, and the cleanup-exempt registry layout — could
fail, per the AGENTS.md E2E-first convention (V2-080). The test file then
covers each.

The system under test is a **pure, filesystem-scoped subsystem**: it derives
content-addressed npz keys from image bytes, renames legacy keys in an npz,
recomputes a per-animal average vector, and lays registration samples under a
cleanup-exempt directory. It has no network and no model dependency in
synthetic mode (`ANIMAL_EMBEDDER_LIVE=0`). Every failure mode below is a real
way the subsystem could behave wrong on a bad input or a stale registry.

## 1. Key-scheme derivation (`_embed_image_path`, `_sha8_of_file`, `_sha8_of_vector`)

| # | Failure mode | Expected behavior | Test |
|---|--------------|-------------------|------|
| 1 | Two same-named crops (`crop_a.jpg`) with different bytes | two distinct keys (`{id}__crop_a_{sha8a}`, `{id}__crop_a_{sha8b}`) | `test_two_crop_a_different_bytes_distinct_keys` |
| 2 | Two byte-identical crops (same name, same bytes) | one key (content-addressed dedup) | `test_identical_bytes_same_key` |
| 3 | Non-image file (no known extension) | key = `{id}__{stem}_{sha8}` (no extension in stem) | (covered by the stem logic in #1) |
| 4 | Image file with an extension (`.jpg`) | stem strips the extension; key = `{id}__{stem}_{sha8}` | `test_two_crop_a_different_bytes_distinct_keys` |

## 2. Migration (`migrate_embeddings`, `_resolve_sha8`, `_is_new_scheme_suffix`, `_is_old_scheme_suffix`)

| # | Failure mode | Expected behavior | Test |
|---|--------------|-------------------|------|
| 1 | Old-scheme key (`finnegan__crop_a.jpg`) + sample file present | renamed to `finnegan__crop_a_{sha8-of-file}`; vector byte-identical | `test_migrate_renames_old_keys` |
| 2 | Old-scheme key + original file purged (Finnegan scenario) | sha8 falls back to the vector bytes; key renamed; vector preserved | `test_migrate_vector_byte_fallback` |
| 3 | Migration run twice | second run renames 0 keys; npz keys stable (idempotent no-op) | `test_migrate_idempotent` |
| 4 | `__avg` key present | untouched (not a per-image key) | `test_migrate_preserves_avg_and_other_keys` |
| 5 | Another animal's old-scheme key (`rex__crop_b.jpg`) | renamed to its own new scheme; Finnegan's keys untouched | `test_migrate_preserves_avg_and_other_keys` |
| 6 | Key with no `__` separator (foreign / legacy) | preserved as-is (not an animal key) | (covered by the partition branch in `migrate_embeddings`) |
| 7 | New-scheme key already present (`finnegan__crop_a_abc12345`) | recognized as new scheme; not re-renamed (idempotent) | `test_migrate_idempotent` |

## 3. Average recompute (`_prune_stale_and_recompute_avg`)

| # | Failure mode | Expected behavior | Test |
|---|--------------|-------------------|------|
| 1 | Stale same-id per-image keys (not in the current batch) | pruned from the dict | `test_avg_excludes_stale_keys` |
| 2 | Another animal's keys present | untouched (only same-id keys pruned) | `test_avg_excludes_stale_keys` |
| 3 | Current batch has 2 vectors | `avg` = mean of the 2 current vectors only | `test_avg_excludes_stale_keys` |
| 4 | Current batch empty (all samples failed) | `avg` = zero vector (no crash) | (covered by the `if not current:` branch) |

## 4. Registry layout + cleanup exclusion (AC3)

| # | Failure mode | Expected behavior | Test |
|---|--------------|-------------------|------|
| 1 | A purger (`infra.cleanup` / `infra.tg_upload_cleanup`) targets `data/known/` | registry inputs purged — REGRESSION | `test_purgers_do_not_target_known_dir` |
| 2 | `enroll()` copies samples into `data/known/animals/samples/{id}/` | 2 sample copies land in the registry dir | `test_enroll_two_crop_a_grows_key_count_by_2` |
