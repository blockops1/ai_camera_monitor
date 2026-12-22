"""match.py — Tier-2 CLIP-ViT-B/32 cosine + Tier-1 Jaccard person matcher.

STATUS: implemented (US-059d)
THREAD SAFETY: thread-safe (pure function, no shared state)

INPUTS:
    - crop_path: str (required) — path to the alert crop image file

OUTPUTS:
    - return dict:
        {
            'matched': bool,
            'top_candidates': list[dict],    # all cosine-acceptable candidates
            'threshold': float,               # Tier-2 cosine threshold (0.85)
            'candidate': {id, label} | None,  # winning entry (on match)
            'cosine_score': float | None,     # cosine of match (on match)
            'tier1_score': float | None,      # Jaccard of match (on match)
            'runner_ups': list[dict],         # non-matching top candidates
        }

PUBLIC API:
    match_person_vm2(vm2_result: dict, candidates: list[dict], crop_path: str = "") -> dict
        Tier-2 CLIP cosine matching + Tier-1 Jaccard ranking.
        When crop_path is empty, falls back to tag+Jaccard only (legacy path).
        When crop_path is set, runs full cosine matching.

DOES NOT DO:
    - Model loading or inference (delegated to infra.person_embedder).
    - File I/O beyond known_people.json / embeddings.npz.
    - Telegram messaging.

CALLED BY:
    - listener/pipeline.py stage 12 (person branch).

CALLS INTO:
    - person_matcher.storage: load_known_people, load_person_embeddings, cosine_sim.
    - infra.person_embedder: embed_person_crop.

RELATED:
    - infra/person_embedder.py: embed_person_crop() for CLIP-ViT-B/32.
    - person_matcher/storage.py: cosine_sim, load_known_people, load_person_embeddings.
"""
from __future__ import annotations

import logging
import os

import numpy as np
from PIL import Image

from person_matcher.storage import cosine_sim, load_known_people, load_person_embeddings

log = logging.getLogger(__name__)

TIER2_THRESHOLD = 0.85


def _embed_crop(crop_path: str) -> np.ndarray | None:
    """Embed an alert crop using the person embedder.

    Args:
        crop_path: Path to the crop image file.

    Returns:
        512-dim embedding vector, or None if the crop is missing or
        the embedder is not live.
    """
    if not os.path.isfile(crop_path):
        log.warning("person_match: crop file not found: %s", crop_path)
        return None

    try:
        Image.open(crop_path).convert("RGB")
    except (OSError, Image.UnidentifiedImageError):
        log.warning("person_match: failed to open crop: %s", crop_path)
        return None

    # Lazy import to avoid requiring torch/torchvision in test env.
    try:
        from infra.person_embedder import embed_person_crop
    except ImportError:
        log.warning("person_match: infra.person_embedder not available")
        return None

    vec = embed_person_crop(crop_path)
    if vec.shape != (512,):
        log.warning("person_match: unexpected embedding shape: %s", vec.shape)
        return None
    return vec


def _jaccard_score(a: list[str], b: list[str]) -> float:
    """Compute Jaccard similarity between two lists of strings.

    Args:
        a: First list (e.g. identity_markers from known person).
        b: Second list (e.g. identity_markers from VM2 result).

    Returns:
        Float in [0, 1].
    """
    set_a = {s.strip().lower() for s in a if isinstance(s, str) and s.strip()}
    set_b = {s.strip().lower() for s in b if isinstance(s, str) and s.strip()}
    if not set_a and not set_b:
        return 1.0
    if not set_a or not set_b:
        return 0.0
    intersection = len(set_a & set_b)
    union = len(set_a | set_b)
    return intersection / union if union > 0 else 0.0


def _match_by_tag(sig: dict, candidates: list[dict]) -> dict | None:
    """Try tag match first (fast path, no embedding cost).

    The first identity_marker from the signature is used as the query tag.
    It must exactly match a candidate's 'tag' (case-insensitive,
    whitespace-stripped).
    """
    # Headwear never corroborates identity (ruling B extension, 2026-12-05):
    # legacy live events misnamed one person as another because a headwear
    # tag exactly matched the other record's headwear marker.
    usable = sorted(_expand_markers(sig.get("identity_markers")))
    if not usable:
        return None
    query_tag = usable[0].strip().lower().replace(" ", "")
    for candidate in candidates:
        cand_tag = candidate.get("tag")
        if cand_tag:
            norm_cand = cand_tag.strip().lower().replace(" ", "")
            if query_tag == norm_cand:
                result = dict(candidate)
                result["matched"] = True
                return result
    return None


def _match_by_jaccard(sig: dict, candidates: list[dict]) -> dict | None:
    """Fallback to identity_markers Jaccard >= 0.5.

    Ruling B extension (2026-12-05): operates on _expand_markers output, so
    headwear is excluded on BOTH sides. A sighting whose only tag is a cap
    and a record whose only tag is a cap must never match (live failure:
    headwear-tag identity theft of one person by another, 2026-12-05).
    """
    query_markers = _expand_markers(sig.get("identity_markers"))
    if not query_markers:
        return None
    for candidate in candidates:
        cand_markers = _expand_markers(candidate.get("identity_markers"))
        if cand_markers:
            intersection = query_markers & cand_markers
            union = query_markers | cand_markers
            jaccard = len(intersection) / len(union) if union else 0.0
            if jaccard >= 0.5:
                result = dict(candidate)
                result["matched"] = True
                return result
    return None


def match_person(vm2_result: dict, candidates: list[dict], crop_path: str = "") -> dict:
    """Match a VM2 result against known-person candidates.

    Matching order:
      1. **Tag match** — first identity_marker must exactly match a
         candidate's 'tag' (case-insensitive, whitespace-stripped).
         This is a fast path that avoids the embedding cost.
      2. **Cosine match** (Tier-2) — when crop_path is set and embedder
         is live, embed the crop and run CLIP-ViT-B/32 cosine against
         enrolled person embeddings.
      3. **Jaccard fallback** on identity_markers (threshold >= 0.5).

    Returns the matched candidate dict with 'matched': True appended, or
    {'matched': False} if no candidate satisfies any criterion.
    Returns {'matched': False} immediately if identity_markers is absent.

    When crop_path is set and embedder is live, also returns:
        top_candidates, threshold, candidate, cosine_score, tier1_score, runner_ups

    Args:
        vm2_result: VM2 detail dict with 'identity_markers'.
        candidates: List of known-person dicts (from known_people.json).
        crop_path: Path to the alert crop image (optional, enables cosine).

    Returns:
        Dict with 'matched' key; extra keys on match.
    """
    # Absence of identity_markers -> no match, no raise
    if not vm2_result.get("identity_markers"):
        return {"matched": False}

    # --- Fast path: tag match (no embedding cost) ---
    tag_result = _match_by_tag(vm2_result, candidates)
    if tag_result:
        return tag_result

    # --- Tier-2: CLIP cosine matching (only when crop_path is provided) ---
    if crop_path:
        cosine_result = _match_cosine(vm2_result, candidates, crop_path)
        if cosine_result.get("matched"):
            return cosine_result

        # Cosine ran but no match — return with top_candidates for visibility
        if cosine_result.get("top_candidates"):
            return cosine_result

    # --- Fallback: Jaccard ---
    jaccard_result = _match_by_jaccard(vm2_result, candidates)
    if jaccard_result:
        return jaccard_result

    return {"matched": False}


_HEADWEAR_WORDS = ("cap", "hat", "beanie", "ballcap")


def _is_headwear(word: str) -> bool:
    return word.endswith(("cap", "hat")) or word.endswith("beanie") or word in _HEADWEAR_WORDS


def _expand_markers(markers) -> set:
    """Normalise markers for tag-support comparison, EXCLUDING headwear.

    Headwear is excluded from corroborating evidence: verified live
    2026-12-04, the 8B detail model reads a navy beanie as 'navy-ballcap'
    on 256px crops, so a cap-vs-beanie distinction cannot be trusted and
    would let a ballcap record steal a beanie wearer. Headwear tags are
    still recorded on profiles for display; they just never satisfy the
    tag-support requirement.
    """
    out = set()
    for m in markers or []:
        if not isinstance(m, str):
            continue
        m = m.strip().lower()
        if not m:
            continue
        words = m.replace("-", " ").replace("_", " ").split()
        if any(_is_headwear(w) for w in words):
            continue
        out.add(m)
    return out


def _match_cosine(vm2_result: dict, candidates: list[dict], crop_path: str) -> dict:
    """Run Tier-2 CLIP cosine matching.

    When embedder is not live, returns early with skipped marker.
    Otherwise runs Tier-2 cosine matching + Tier-1 Jaccard ranking.

    Args:
        vm2_result: VM2 detail dict (unused here, kept for API consistency).
        candidates: List of known-person dicts.
        crop_path: Path to the crop image to embed.

    Returns:
        Dict with matching result (matched, top_candidates, etc.).
    """
    # Check if live embedder is enabled.
    if os.environ.get("PERSON_EMBEDDER_LIVE", "0") != "1":
        log.info("person_match: embedder off (PERSON_EMBEDDER_LIVE != 1)")
        return {
            "matched": False,
            "top_candidates": [],
            "threshold": TIER2_THRESHOLD,
            "skipped": "embedder_off",
        }

    # Embed the crop.
    person_vec = _embed_crop(crop_path)
    if person_vec is None:
        log.warning("person_match: could not embed alert crop: %s", crop_path)
        return {
            "matched": False,
            "top_candidates": [],
            "threshold": TIER2_THRESHOLD,
        }

    # Load known people and embeddings.
    registry = load_known_people()
    embeddings = load_person_embeddings()

    if not registry:
        log.info("person_match: no enrolled people")
        return {
            "matched": False,
            "top_candidates": [],
            "threshold": TIER2_THRESHOLD,
        }

    # Tier-2: compute cosine similarity against each enrolled person's
    # average embedding. Keep only candidates with cosine >= 0.85.
    #
    # Tag-support rule (operator ruling B, 2026-12-04): a cosine match must
    # be corroborated by at least one shared identity marker. Without this,
    # a marker-less record can steal every nearby body — two similarly
    # dressed adults collide at CLIP cosine > 0.9.
    # Disable with FARMSURV_PERSON_REQUIRE_TAG_SUPPORT=0 (default: required).
    query_markers_norm = _expand_markers(vm2_result.get("identity_markers"))
    require_support = os.environ.get(
        "FARMSURV_PERSON_REQUIRE_TAG_SUPPORT", "1"
    ) == "1"

    candidates_with_scores: list[tuple[dict, float, float, int]] = []
    for entry in registry:
        person_id = entry["id"]
        emb_key = f"{person_id}__avg"
        if emb_key not in embeddings:
            continue
        avg_vec = embeddings[emb_key]
        cscore = cosine_sim(person_vec, avg_vec)

        if cscore >= TIER2_THRESHOLD:
            # Tier-1: Jaccard over identity_markers + raw shared-marker count.
            identity_markers = entry.get("identity_markers", [])
            stored_norm = _expand_markers(identity_markers)
            support = len(stored_norm & query_markers_norm)
            tscore = float(_jaccard_score(identity_markers, sorted(query_markers_norm)))
            candidates_with_scores.append((entry, cscore, tscore, support))

    # Sort by cosine score descending.
    candidates_with_scores.sort(key=lambda x: x[1], reverse=True)

    top_candidates = [
        {
            "id": entry["id"],
            "label": entry["label"],
            "cosine_score": round(cscore, 4),
            "tier1_score": round(tscore, 4),
            "tag_support": support > 0,
        }
        for entry, cscore, tscore, support in candidates_with_scores
    ]

    if require_support:
        eligible = [c for c in top_candidates if c["tag_support"]]
    else:
        eligible = top_candidates

    if eligible:
        # Match is the highest cosine-score eligible candidate.
        best = eligible[0]
        log.info(
            "person_match: MATCH %s (cosine=%.4f, tier1=%.4f, threshold=%.2f)",
            best["label"], best["cosine_score"], best["tier1_score"], TIER2_THRESHOLD,
        )
        result = {
            "matched": True,
            "candidate": {
                "id": best["id"],
                "label": best["label"],
            },
            "cosine_score": best["cosine_score"],
            "tier1_score": best["tier1_score"],
            "top_candidates": top_candidates,
            "threshold": TIER2_THRESHOLD,
        }

        # Add runner_ups (top candidates excluding the best match).
        if len(top_candidates) > 1:
            result["runner_ups"] = top_candidates[1:]
    else:
        if top_candidates and require_support:
            log.info(
                "person_match: cosine above threshold but no shared identity "
                "marker — match suppressed by tag-support rule (best cosine=%.4f)",
                top_candidates[0]["cosine_score"],
            )
        else:
            log.info(
                "person_match: no match above threshold %.2f (best cosine=%.4f)",
                TIER2_THRESHOLD,
                round(top_candidates[0]["cosine_score"], 4) if top_candidates else 0.0,
            )
        result = {
            "matched": False,
            "top_candidates": top_candidates,
            "threshold": TIER2_THRESHOLD,
        }
        if top_candidates and require_support:
            result["no_match_reason"] = "cosine_ok_tag_support_missing"

    return result
