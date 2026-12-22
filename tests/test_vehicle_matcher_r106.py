"""test_vehicle_matcher_r106.py — R-106 vehicle matcher plumbing tests.

Covers:
  - badge->make normalization (infra.vehicle_prompt, AC2)
  - merged color/type pass with feature tie-break carry-forward (AC3)
  - Jaccard fallback on notable_details (AC4)
  - loader_type tie-break + registry/schema contracts (fix D)
  - replay of alert 79d6e6cf (AC1)
  - white-pickup collision guard (AC5)

Failure modes: tests/test_vehicle_matcher_r106.FAILURE_MODES.md
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from infra.vehicle_prompt import SCHEMA_JSON, normalize_vehicle_vm2_output
from listener.pipeline import stage_perform_match
from vehicle_matcher.match import _MATCH_MIN_SCORE, _score_candidate, match_vehicle


def _score(sig: dict, kv: dict) -> tuple[float, bool]:
    """_score_candidate with the kv's vehicle_features pre-resolved."""
    return _score_candidate(sig, kv, kv.get("vehicle_features") or {})


def _load_real_candidates() -> list[dict]:
    """Load actual known vehicle entries from the project data file."""
    project_root = os.environ.get(
        'FARMSURV_PROJECT_ROOT',
        str(Path(__file__).parent.parent),
    )
    vehicles_path = Path(project_root) / 'data' / 'vehicles' / 'known_vehicles.json'
    if not vehicles_path.exists():
        return []
    data = json.loads(vehicles_path.read_text())
    if isinstance(data, dict) and 'entries' in data:
        return data['entries']
    if isinstance(data, list):
        return data
    return []


# ---------------------------------------------------------------------------
# Replay fixture: exact vm2 dict from
# data/events/79d6e6cf-e268-42c7-8466-de16a19c8c3a/event.json
# (2026-11-02 13:06 EST, OUTSIDE_FRONT_SOLAR). data/events is gitignored,
# so the signature is embedded here per the R-106 card.
# ---------------------------------------------------------------------------

EVENT_VM2 = {
    "color": "red",
    "body_style_hint": "tractor",
    "make": None,
    "model": None,
    "vehicle_features": {
        "wheel_style": "heavy tread agricultural tires",
        "wheel_arch": "fendered",
        "wheel_color": "tan",
        "roofline_style": "canopy",
        "front_grille_style": None,
        "headlight_signature": None,
        "rear_lights_signature": "orange triangle reflector",
        "tailgate_type": None,
        "badge_text_readable": "YANMAR",
        "window_tint": "none",
        "cab_marker_lights": False,
        "bed_cover": None,
    },
    "description": (
        "A red Yanmar compact utility tractor equipped with a front loader "
        "and a rear attachment, driving on a gravel surface."
    ),
    "confidence": 0.95,
    "notable_details": [
        "YANMAR branding visible on the front loader arm",
        "Front loader bucket is lowered to the ground",
        "Orange safety triangle on the rear",
    ],
    "better_crop": "crop_b",
}


# ---------------------------------------------------------------------------
# AC2 — badge->make normalization
# ---------------------------------------------------------------------------


def test_badge_promoted_to_make():
    out = normalize_vehicle_vm2_output(
        {"make": None, "vehicle_features": {"badge_text_readable": "YANMAR"}})
    assert out["make"] == "YANMAR"


def test_make_not_overridden_by_badge():
    out = normalize_vehicle_vm2_output(
        {"make": "Ford", "vehicle_features": {"badge_text_readable": "FORD"}})
    assert out["make"] == "Ford"


def test_empty_make_treated_as_null_and_promoted():
    out = normalize_vehicle_vm2_output(
        {"make": "", "vehicle_features": {"badge_text_readable": "YANMAR"}})
    assert out["make"] == "YANMAR"


def test_null_badge_no_promotion():
    out = normalize_vehicle_vm2_output(
        {"make": None, "vehicle_features": {"badge_text_readable": None}})
    assert out["make"] is None


def test_empty_string_badge_no_promotion():
    out = normalize_vehicle_vm2_output(
        {"make": None, "vehicle_features": {"badge_text_readable": "  "}})
    assert out["make"] is None


def test_non_string_badge_no_crash():
    out = normalize_vehicle_vm2_output(
        {"make": None, "vehicle_features": {"badge_text_readable": 123}})
    assert out["make"] is None


def test_missing_features_no_crash():
    out = normalize_vehicle_vm2_output({"make": None, "color": "red"})
    assert out["make"] is None
    assert out["color"] == "red"


def test_null_features_no_crash():
    out = normalize_vehicle_vm2_output(
        {"make": None, "vehicle_features": None})
    assert out["make"] is None


def test_input_not_mutated():
    raw = {"make": None, "vehicle_features": {"badge_text_readable": "YANMAR"}}
    out = normalize_vehicle_vm2_output(raw)
    assert raw["make"] is None
    assert out["make"] == "YANMAR"
    assert out is not raw


def test_non_vehicle_shape_passthrough():
    raw = {"class": "person", "confidence": 0.9}
    out = normalize_vehicle_vm2_output(raw)
    assert out == raw
    assert out is not raw


def test_badge_promotion_scores_make_credit():
    """AC2: a make-less sig with a readable badge scores make credit."""
    kv = {
        "id": "v_red_yanmar_tractor",
        "label": "Red 60hp Yanmar tractor (enclosed cab)",
        "color": "red",
        "type": "tractor",
        "make": "Yanmar",
        "model": None,
        "vehicle_features": {"window_tint": "dark"},
    }
    raw = {
        "make": None,
        "model": None,
        "color": "red",
        "body_style_hint": "tractor",
        "vehicle_features": {
            "badge_text_readable": "YANMAR",
            "window_tint": "dark",
        },
    }
    plain_score, _ = _score(dict(raw), kv)
    assert plain_score < _MATCH_MIN_SCORE
    promoted = normalize_vehicle_vm2_output(raw)
    assert promoted["make"] == "YANMAR"
    score, _ = _score(promoted, kv)
    assert score >= _MATCH_MIN_SCORE


# ---------------------------------------------------------------------------
# AC3 — merged Pass 3: color+type base carries the feature tie-break forward
# ---------------------------------------------------------------------------


def _kv(color: str, type_: str, features: dict, **extra) -> dict:
    kv = {
        "id": "v_test",
        "label": "Test vehicle",
        "color": color,
        "type": type_,
        "make": None,
        "model": None,
        "vehicle_features": features,
    }
    kv.update(extra)
    return kv


def _sig(color: str, body: str, features: dict) -> dict:
    return {
        "make": None,
        "model": None,
        "color": color,
        "body_style_hint": body,
        "vehicle_features": features,
    }


def test_color_type_two_features_reaches_threshold():
    sig = _sig("red", "tractor",
                {"wheel_style": "farm_tire", "wheel_color": "cream"})
    kv = _kv("red", "tractor",
             {"wheel_style": "farm_tire", "wheel_color": "cream"})
    score, _ = _score(sig, kv)
    assert score == 3.0  # 1.0 base + 2 tie-break features


def test_color_type_zero_features_stays_one():
    sig = _sig("red", "tractor", {"wheel_style": "stock"})
    kv = _kv("red", "tractor", {"wheel_style": "farm_tire"})
    score, _ = _score(sig, kv)
    assert score == 1.0  # base only, below threshold


def test_colors_alt_reachability_preserved():
    sig = _sig("dark red", "pickup", {})
    kv = _kv("red", "pickup", {}, colors_alt=["dark red", "maroon"])
    score, is_exact = _score(sig, kv)
    assert score >= 1.0
    assert is_exact is True


def test_body_style_mismatch_no_credit():
    sig = _sig("red", "sedan", {})
    kv = _kv("red", "pickup", {})
    score, _ = _score(sig, kv)
    assert score == 0.0


def test_make_model_path_unchanged_by_merge():
    sig = {
        "make": "Chevrolet",
        "model": "Silverado 1500",
        "color": "white",
        "body_style_hint": "pickup",
        "vehicle_features": {"wheel_style": "stock"},
    }
    kv = _kv("white", "pickup", {"wheel_style": "stock"},
             make="Chevrolet", model="Silverado 1500")
    score, _ = _score(sig, kv)
    assert score >= _MATCH_MIN_SCORE


# ---------------------------------------------------------------------------
# AC4 — Jaccard fallback on distinctive_features ∪ notable_details
# ---------------------------------------------------------------------------


def test_jaccard_uses_notable_details():
    sig = {
        "make": None,
        "model": None,
        "color": "blue",
        "body_style_hint": "sedan",
        "notable_details": ["tall boxy body", "roof rack"],
    }
    kv = _kv("blue", "sedan", {},
             distinctive_features=["tall boxy body", "roof rack",
                                  "chrome bumper"])
    result = match_vehicle(sig, [kv])
    assert result["matched"] is True


def test_jaccard_distinctive_features_still_works():
    sig = {
        "make": None,
        "model": None,
        "color": "blue",
        "body_style_hint": "sedan",
        "distinctive_features": ["tall boxy body", "roof rack"],
    }
    kv = _kv("blue", "sedan", {},
             distinctive_features=["tall boxy body", "roof rack",
                                  "chrome bumper"])
    result = match_vehicle(sig, [kv])
    assert result["matched"] is True


def test_jaccard_no_feature_keys_no_match():
    sig = {
        "make": None,
        "model": None,
        "color": "purple",
        "body_style_hint": "hatchback",
        "notable_details": [],
    }
    kv = _kv("purple", "hatchback", {},
             distinctive_features=["tall boxy body"])
    result = match_vehicle(sig, [kv])
    assert result["matched"] is False


def test_jaccard_low_overlap_no_match():
    sig = {
        "make": None,
        "model": None,
        "color": "purple",
        "body_style_hint": "hatchback",
        "notable_details": ["one detail"],
    }
    kv = _kv("purple", "hatchback", {},
             distinctive_features=["a", "b", "c", "d", "e", "f"])
    result = match_vehicle(sig, [kv])
    assert result["matched"] is False


# ---------------------------------------------------------------------------
# Fix D — loader_type tie-break + registry/schema contracts
# ---------------------------------------------------------------------------


def test_loader_type_match_adds_tiebreak():
    sig = _sig("red", "tractor", {"loader_type": "front_loader"})
    kv = _kv("red", "tractor", {"loader_type": "front_loader"})
    score, _ = _score(sig, kv)
    assert score == 2.0  # 1.0 base + 1 loader_type


def test_loader_type_mismatch_no_credit():
    sig = _sig("red", "tractor", {"loader_type": "front_loader"})
    kv = _kv("red", "tractor", {"loader_type": "both"})
    score, _ = _score(sig, kv)
    assert score == 1.0


def test_loader_type_null_no_credit():
    sig = _sig("red", "tractor", {"loader_type": None})
    kv = _kv("red", "tractor", {"loader_type": "front_loader"})
    score, _ = _score(sig, kv)
    assert score == 1.0


def test_yanmar_pair_disambiguation_ranking():
    """A sig with both attachments ranks the 24hp (both) above the 60hp
    (front_loader) when make is absent."""
    candidates = [
        e for e in _load_real_candidates()
        if e["id"] in {"v_red_yanmar_tractor", "v_red_yanmar_backhoe"}
    ]
    assert len(candidates) == 2
    sig = _sig("red", "tractor", {"loader_type": "both"})
    scores = {c["id"]: _score(sig, c)[0] for c in candidates}
    assert scores["v_red_yanmar_backhoe"] > scores["v_red_yanmar_tractor"]


def test_registry_yanmar_loader_types():
    by_id = {e["id"]: e for e in _load_real_candidates()}
    assert (by_id["v_red_yanmar_tractor"]["vehicle_features"]
            ["loader_type"] == "front_loader")
    assert (by_id["v_red_yanmar_backhoe"]["vehicle_features"]
            ["loader_type"] == "both")


def test_schema_has_loader_type():
    props = SCHEMA_JSON["properties"]["vehicle_features"]["properties"]
    assert "loader_type" in props
    assert props["loader_type"]["enum"] == [
        "front_loader", "rear_backhoe", "both", None]


# ---------------------------------------------------------------------------
# AC1 — replay of alert 79d6e6cf
# ---------------------------------------------------------------------------


def test_replay_79d6e6cf_matches_via_match_vehicle():
    candidates = _load_real_candidates()
    assert candidates, "known_vehicles.json not found"
    result = match_vehicle(normalize_vehicle_vm2_output(EVENT_VM2),
                           candidates)
    assert result["matched"] is True
    assert result["id"] in {"v_red_yanmar_tractor", "v_red_yanmar_backhoe"}
    assert result["score"] >= _MATCH_MIN_SCORE


def test_replay_79d6e6cf_matches_via_stage_perform_match():
    """The pipeline wiring must call the normalizer (proves fix A is wired)."""
    result = stage_perform_match("vehicle", EVENT_VM2)
    assert result["matched"] is True
    assert result["id"] in {"v_red_yanmar_tractor", "v_red_yanmar_backhoe"}


# ---------------------------------------------------------------------------
# AC5 — white-pickup collision guard
# ---------------------------------------------------------------------------


def test_white_pickup_collision_guard():
    """A white pickup sig with no make/model/features must not arbitrarily
    pick one of the two enrolled white pickups."""
    candidates = [
        e for e in _load_real_candidates()
        if e["id"] in {"v_white_silverado_helper_a",
                       "v_white_f350_superduty"}
    ]
    assert len(candidates) == 2
    sig = {
        "make": None,
        "model": None,
        "color": "white",
        "body_style_hint": "pickup",
        "vehicle_features": {},
    }
    result = match_vehicle(sig, candidates)
    assert result["matched"] is False


def test_match_min_score_unchanged():
    assert _MATCH_MIN_SCORE == 3.0
