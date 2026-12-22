# test_gate_osd_mask.py — FAILURE MODES

R-102 (2026-10-31): OSD region masking before the motion-gate diff. This
document enumerates every way the isolated system under test — the OSD mask
config loader + frame applier + the diff pipeline — could fail, per the
AGENTS.md E2E-first convention (V2-080). The test file then covers each.

The system under test is a **config-driven, isolated subsystem**: it reads a
JSON config, extracts per-camera rects, zeros pixels in frames, and feeds the
masked frames to `compute_cross_diff_bboxes`. It has no I/O beyond the config
file and no network. Every failure mode below is a real way the gate could
behave wrong on a bad config or an unusual frame.

## 1. Config loader (`_load_osd_mask_config`)

| # | Failure mode | Expected behavior | Test |
|---|--------------|-------------------|------|
| 1 | Config file missing | return `{}` (no-op, no crash) | `test_missing_file_returns_empty` |
| 2 | File unreadable (permissions / OSError) | return `{}` | (covered by the same `except OSError` branch as #1) |
| 3 | Malformed JSON | return `{}` | `test_malformed_json_returns_empty` |
| 4 | Top-level is a list, not a dict | return `{}` | `test_non_dict_top_level_returns_empty` |
| 5 | Valid config | parsed to `{cam: [(x,y,w,h), ...]}` | `test_valid_config_parsed` |
| 6 | A camera's value is not a list (e.g. a dict) | that camera skipped | `test_non_list_camera_value_skipped` |
| 7 | A camera's value is an empty list | camera absent from result | `test_empty_list_camera_absent` |
| 8 | Cache is warm (default path) | return the cached dict | (implicit: `_load_osd_mask_rects` tests) |
| 9 | Custom `path` passed (tests) | bypass the cache, read that file | all `TestLoadOsdMaskConfig` cases |

## 2. Rect parsing (`_parse_osd_rect`)

| # | Failure mode | Expected behavior | Test |
|---|--------------|-------------------|------|
| 10 | Rect not a list/tuple (e.g. a number, a string) | return None (skip) | `test_non_list_camera_value_skipped` (indirect) |
| 11 | Rect has wrong arity (3 or 5 elements) | return None (skip) | `test_wrong_arity_rect_skipped` |
| 12 | A rect element is non-numeric (`"abc"`, None, a dict) | return None (skip) — must NOT raise | `test_non_numeric_rect_skipped` |
| 13 | Rect element is a numeric string (`"0.5"`) | parsed (float() accepts it) | (accepted; not a failure) |
| 14 | Mixed valid + invalid rects in one camera | only the valid ones kept | `test_partial_valid_and_invalid_rects` |

## 3. Rect extraction (`_load_osd_mask_rects`)

| # | Failure mode | Expected behavior | Test |
|---|--------------|-------------------|------|
| 15 | `camera_name` is None / empty | return `[]` (no-op) | `test_load_rects_none_camera` |
| 16 | Camera not present in config | return `[]` (no-op) | `test_load_rects_unknown_camera` |
| 17 | Camera present with valid rects | return them | (covered by `_front_rects()` in the pipeline tests) |

## 4. Frame masking (`_apply_osd_mask_to_frame`)

| # | Failure mode | Expected behavior | Test |
|---|--------------|-------------------|------|
| 18 | `rects` is empty | return the frame unchanged (same object) | `test_empty_rects_noop` |
| 19 | Single rect | zero the rect region, leave the rest | `test_single_rect_zeroes_region` |
| 20 | Multiple rects | zero every rect region | `test_multiple_rects` |
| 21 | Input frame must not be mutated | return a copy; input untouched | `test_does_not_mutate_input` |
| 22 | Rect extends past the frame edge | clamped to frame bounds (max/min) | (applier clamps; not a failure) |
| 23 | Rect is entirely outside the frame | no-op (x1<=x0 or y1<=y0) | (applier guards; not a failure) |
| 24 | Rect has zero area (w=0 or h=0) | no-op | (applier guards; not a failure) |
| 25 | Rect coords are floats | rounded to pixel grid correctly | (applier rounds; not a failure) |

## 5. Batch masking (`_apply_osd_mask_to_frames`)

| # | Failure mode | Expected behavior | Test |
|---|--------------|-------------------|------|
| 26 | `rects` is empty | return the input list unchanged (same object) | `test_empty_rects_returns_same_list` |
| 27 | Non-empty rects | mask every frame in the list | `test_masks_all_frames` |

## 6. Pipeline (masked frames → `compute_cross_diff_bboxes`)

This is the actual R-102 fix. The gate zeros the OSD regions before the diff,
so a ticking clock (the only change between frames) no longer produces a bbox.

| # | Failure mode | Expected behavior | Test |
|---|--------------|-------------------|------|
| 28 | Two frames differ ONLY inside a masked OSD rect | both bboxes None → gate reason `no_server_motion` (alert suppressed) | `test_diff_only_in_osd_region_no_motion` |
| 29 | Two frames differ OUTSIDE the mask | both bboxes present → motion still detected | `test_diff_outside_osd_region_still_detects` |
| 30 | Mask present + real subject motion | real subject still detected (mask only kills the OSD zone) | `test_diff_outside_osd_region_still_detects` |

## 7. Config validity (the tracked `config/osd_masks.json`)

| # | Failure mode | Expected behavior | Test |
|---|--------------|-------------------|------|
| 31 | FRONT entry missing | test fails (the incident camera must have a mask) | `test_front_entry_exists_and_normalized` |
| 32 | A rect not normalized (x/y/w/h outside 0..1) | test fails | `test_front_entry_exists_and_normalized` |
| 33 | No rect covers the incident 3be6adc6 clock digits | test fails (the fix would not suppress the incident) | `test_front_mask_covers_incident_clock` |

## Design notes

- **Two independent mechanisms.** R-102 (this) masks at the **frame** level
  in `infra/gate.py` (zero pixels before the diff). US-108a masks at the
  **diff** level in `infra/frame_diff.py` (zero diff pixels after the diff,
  gated by `FARMSURV_OSD_MASKING`). They are complementary, not redundant:
  R-102 is config-driven and always-on; US-108a is env-gated. Both read
  `config/osd_masks.json`.
- **No-op contract.** A camera with no mask entry (or no config file) behaves
  exactly as today. Masking only changes behavior for cameras that have a
  mask, and only inside the masked rects.
- **Never crash on config.** The gate is on the hot alert path. A bad config
  must degrade to no-op, never raise. Every loader failure mode above
  resolves to `{}` / `[]` / skipped rect.
