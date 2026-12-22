# Failure modes — `scripts/derive_osd_masks.py` + `scripts/check_osd_coverage.py`

Per the V2-080 E2E-first rule, unit tests are only written for a system in
isolation when every way it can fail is enumerated first. The OSD layout
detector and the coverage gate are both pure functions over pixel arrays /
JSON, so they are testable in isolation (no camera, no network). This document
enumerates the failure modes the unit tests in `test_osd_layout.py` must cover.

## Detector (`derive_osd_masks.detect_layout`)

The detector scans the top and bottom strips for glyph-like pixels
(bright AND sharp) and groups them into text regions. Failure modes:

1. **Dark background + text (the normal case).** A dark frame with monospace
   text in the top strip (timestamp) and bottom-right (name label) must yield
   one group per text region, with the correct `which` (top/bottom) and a
   normalized rect that covers the text. *This is AC1.*

2. **Sunlit / uniform bright ground (false positive).** A bright, spatially
   uniform region (e.g. sunlit grass) is bright but has NO sharp edges, so the
   glyph mask (bright AND gradient>SHARP) is empty. The detector must reject
   it (no group). *Part of AC2.*

3. **Cloud-like region (false positive).** A bright region with soft, low-
   contrast edges (a cloud) has a low gradient magnitude. The detector must
   reject it (no group). *Part of AC2.*

4. **Wide candidate in a tall band (false positive).** A bright+sharp region
   that spans >60% of the frame width AND sits in a band taller than 10% of
   the frame height must be rejected (it is scene content, not OSD). *AC2.*

5. **Wide candidate in a narrow strip (true positive).** A wide banner (e.g. a
   full-width timestamp) that is confined to a strip ≤10% of frame height must
   be ACCEPTED (the narrow-strip exception). This is the case where the wide
   gate must NOT over-reject.

6. **Empty frame (no text).** A frame with no bright+sharp pixels in either
   strip must yield zero groups (no false detection).

7. **Text in both strips.** A frame with text in BOTH the top and bottom
   strips must yield two groups (one per strip), each with the correct
   `which`.

8. **Text straddling the strip boundary.** Text whose row band extends slightly
   beyond the strip's nominal bounds (e.g. a tall glyph near the strip edge)
   must still be detected (the row-band search window extends the strip).

9. **Sub-threshold text (faint).** Text whose brightness is below
   BRIGHT_THRESHOLD must NOT be detected (it is not OSD-bright). This guards
   against the threshold being too loose.

10. **Gradient just below threshold.** A region that is bright but whose
    gradient magnitude is just below SHARP_THRESHOLD must be rejected (the
    sharpness gate is the cloud/ground discriminator).

## Coverage gate (`check_osd_coverage.check_coverage` + `main`)

1. **All registered cameras have masks.** → pass (exit 0). *AC3.*

2. **One registered camera lacks a mask (and is not allowlisted).** → fail
   (exit 1), naming the missing camera. *AC3.*

3. **A camera lacks a mask but is in the allowlist.** → pass (exit 0) for that
   camera (the allowlist exempts it).

4. **No registered cameras (empty/missing creds, no template).** → fail
   (exit 2) — the gate must NOT pass vacuously when it cannot determine the
   registry.

5. **Real creds file absent, template present.** → the gate falls back to the
   template (camera names only) and proceeds (exit 0/1 as appropriate). This
   is the CI path.

6. **Allowlist `_comment`/`_usage` keys.** → these documentation keys must
   never be mistaken for a registered camera (they are not `<NAME>` prefixes).

## Notes on the synthetic fixtures

The fixtures are small (e.g. 320×180) synthetic frames generated with PIL:
a dark background, white monospace text drawn at known positions, and
controlled bright/soft regions for the false-positive cases. They are
deterministic (no camera, no network) and exercise the detector's pure
pixel-array logic. The real-frame E2E path (POWER) is covered by the overlay
sign-off (AC4) and the live config, not by these unit fixtures.
