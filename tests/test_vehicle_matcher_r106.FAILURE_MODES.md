# test_vehicle_matcher_r106 — failure modes

R-106 plumbing tests for the vehicle matcher: badge→make normalization,
merged color/type pass, Jaccard key union, loader_type tie-break, plus the
replay of alert 79d6e6cf (2026-11-02) and the white-pickup collision guard.

Written per V2-080 (E2E-first): the scored matcher is a pure scoring
function over JSON dicts, so isolated tests are the appropriate mechanism
here. This file enumerates every way the system under test could fail.

## normalize_vehicle_vm2_output (infra.vehicle_prompt)

1. make=null + badge="YANMAR" → make must become "YANMAR" (the fix).
2. make="Ford" + badge="FORD" → make must stay "Ford" (a readable badge
   never overrides a real make).
3. make="" (empty string) + badge="YANMAR" → treated as null, promoted.
4. make=null + badge=null → make stays null (no phantom make).
5. make=null + badge="" (empty string) → stays null (empty badge is not a
   value).
6. make=null + badge=123 (non-string, malformed model output) → no
   promotion, no crash.
7. vehicle_features missing entirely (model omitted the object) → no
   crash, no promotion.
8. vehicle_features=null (model returned null) → no crash, no promotion.
9. The input dict must not be mutated (event.json keeps the raw model
   output for audit/replay) — the function returns a new dict.
10. A non-vehicle result shape (no make / no vehicle_features keys)
    passes through unchanged (equal content, new object).

## badge→make scoring effect (AC2)

11. A make-less sig (badge=YANMAR, red, tractor) against the 60hp Yanmar
    scores below the 3.0 threshold WITHOUT promotion (color+type + feature
    tie-break only), and at/above threshold WITH promotion (make_in_label
    +2 and color +1 in Pass 2).

## merged Pass 3 (vehicle_matcher.match)

12. color+type match, 0 matching features → 1.0 (below the 3.0
    threshold — correct rejection, not a match).
13. color+type match, 2 matching features → 3.0 (at threshold — the
    tie-break must carry forward; the old code returned a flat 1.0 here).
14. colors_alt reachability preserved: normalized colors differ but the
    raw sig color is in the candidate's colors_alt → 1.0 base, is_exact.
15. body style differs from type (and the kv has no body_style_flex) →
    no credit at all.
16. make/model present and matching → Pass 1/2 paths unchanged (no
    regression from the merge).

## Jaccard fallback (vehicle_matcher.match)

17. query notable_details overlaps a candidate's distinctive_features
    (|I|/|U| >= 0.5) → match (the old code read distinctive_features
    only; VM2 emits notable_details, so the fallback was dead code).
18. query distinctive_features overlap still works (old behavior
    preserved).
19. query with neither key (both empty) → no Jaccard match, no crash.
20. low overlap (1 of 6, Jaccard < 0.5) → no match.

## loader_type tie-break (vehicle_matcher.match + registry + schema)

21. sig loader_type == kv loader_type → +1 in the feature tie-break.
22. sig loader_type != kv loader_type → 0 (no credit, no penalty).
23. sig loader_type null/missing → 0 (intermittent attachments must not
    penalize — operator 2026-08-01: the matcher must not depend on
    attachments being present).
24. registry data contract: v_red_yanmar_tractor loader_type=
    front_loader; v_red_yanmar_backhoe loader_type=both.
25. VM2 schema contract: SCHEMA_JSON vehicle_features has loader_type
    with enum [front_loader, rear_backhoe, both, null].
26. disambiguation ranking: a sig observed with both attachments
    (loader_type="both") scores the 24hp backhoe (both) higher than the
    60hp (front_loader) when make is absent.

## Replay (alert 79d6e6cf, 2026-11-02, OUTSIDE_FRONT_SOLAR)

27. The exact vm2 dict from data/events/79d6e6cf-*/event.json (embedded
    as a fixture — data/events is gitignored) through
    normalize_vehicle_vm2_output + match_vehicle against the real registry
    → matched=True, id in {v_red_yanmar_tractor, v_red_yanmar_backhoe},
    score >= 3.0.
28. The same replay through stage_perform_match (the pipeline wiring) →
    matched=True (proves the normalization is actually called in the
    pipeline, not just available).

## Collision guard (AC5)

29. A white pickup sig with no make/model/features vs the two real white
    pickups (silverado + f350) → best score 1.0 < 3.0 → matched=False
    (no arbitrary white-pickup pick).
30. MATCH_MIN_SCORE is unchanged at 3.0.
