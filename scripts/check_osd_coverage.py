#!/usr/bin/env python3
"""Full-camera OSD mask coverage gate (R-105).

R-102 shipped masks for 1/6 cameras and QA passed it — no coverage gate
existed. This script closes that gap: it fails (exit 1) if any camera
registered in the credential file lacks a mask entry in
``config/osd_masks.json`` and is not in the explicit allowlist.

The allowlist (``config/osd_allowlist.json``) is for cameras whose OSD layout
is genuinely unresolved (e.g. a camera whose firmware renders the OSD in a
position we can't yet derive). Every allowlisted camera must carry a reason.

The gate is intended to run in CI / pre-push so a missing mask can never ship
silently again. It is also importable (``check_coverage``) for the unit test.

Usage:
    .venv/bin/python scripts/check_osd_coverage.py
        [--masks config/osd_masks.json]
        [--allowlist config/osd_allowlist.json]
        [--creds camera-creds.env]
        [--verbose]

Exit codes:
    0 — every registered camera has a mask or is allowlisted.
    1 — at least one registered camera has no mask and is not allowlisted.
        A missing/invalid masks or allowlist file also yields 1, because every
        registered camera then counts as uncovered (the gate fails closed).
    2 — configuration error: the camera registry cannot be determined (neither
        the credential file nor the .example template exists) or the registry
        is empty.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

# Default paths relative to the repo root.
DEFAULT_MASKS = "config/osd_masks.json"
DEFAULT_ALLOWLIST = "config/osd_allowlist.json"
DEFAULT_CREDS = "camera-creds.env"
# Fallback registry source for CI / pre-push, where the real credential file
# (gitignored) is absent. The .example template is version-controlled and
# carries the same camera names (as <NAME>_IP keys) with placeholder values.
CREDS_TEMPLATE = "camera-creds.env.example"


def _registered_cameras(creds_path: Path) -> list[str]:
    """Return the registered camera names from the credential file.

    The credential file (``camera-creds.env``) declares one
    ``<CAMERA>_IP=...`` line per registered camera. The camera name is the
    prefix before ``_IP``. We do NOT read the IP values (secrets); only the
    keys.
    """
    if not creds_path.is_file():
        return []
    names: list[str] = []
    for line in creds_path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key = line.split("=", 1)[0].strip()
        if key.endswith("_IP") and len(key) > 3:
            names.append(key[: -len("_IP")])
    return names


def _load_json(path: Path, default):
    """Load a JSON file, returning ``default`` if it is missing/invalid."""
    if not path.is_file():
        return default
    try:
        return json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as e:
        print(f"warning: could not read {path}: {e}", file=sys.stderr)
        return default


def check_coverage(
    masks: dict[str, list],
    allowlist: dict[str, str],
    registered: list[str],
) -> list[str]:
    """Return the list of registered cameras that fail the coverage gate.

    A camera fails if it is registered, has no mask entry, and is not in the
    allowlist. Returns an empty list if every registered camera is covered.
    """
    missing: list[str] = []
    for cam in registered:
        if cam in masks:
            continue
        if cam in allowlist:
            continue
        missing.append(cam)
    return missing


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--masks", default=DEFAULT_MASKS)
    ap.add_argument("--allowlist", default=DEFAULT_ALLOWLIST)
    ap.add_argument("--creds", default=DEFAULT_CREDS)
    ap.add_argument("--verbose", action="store_true")
    args = ap.parse_args()

    masks = _load_json(Path(args.masks), {})
    allowlist = _load_json(Path(args.allowlist), {})

    # Resolve the registry source: prefer the real credential file; fall back
    # to the version-controlled template when the real file is absent (CI).
    creds_path = Path(args.creds)
    if not creds_path.is_file():
        template = Path(CREDS_TEMPLATE)
        if template.is_file():
            print(
                f"note: {args.creds} not found; using registry template "
                f"{template} (camera names only, values ignored).",
                file=sys.stderr,
            )
            creds_path = template
        else:
            print(
                f"ERROR: neither {args.creds} nor {CREDS_TEMPLATE} found; "
                "cannot determine the registered cameras.",
                file=sys.stderr,
            )
            return 2

    registered = _registered_cameras(creds_path)

    if not registered:
        print(
            f"ERROR: no registered cameras found in {creds_path}; "
            "refusing to pass the gate (a missing/empty credential file "
            "would let the gate pass vacuously).",
            file=sys.stderr,
        )
        return 2

    if args.verbose:
        print(f"registered cameras: {registered}")
        print(f"masks present for: {sorted(masks.keys())}")
        print(f"allowlisted: {sorted(allowlist.keys())}")

    missing = check_coverage(masks, allowlist, registered)

    if missing:
        print(
            f"COVERAGE GATE FAILED: {len(missing)} registered camera(s) have "
            f"no OSD mask and are not allowlisted: {', '.join(missing)}",
            file=sys.stderr,
        )
        print(
            "Add a mask via scripts/derive_osd_masks.py, or add the camera to "
            f"{args.allowlist} with a reason if its layout is unresolved.",
            file=sys.stderr,
        )
        return 1

    print(
        f"COVERAGE GATE PASSED: all {len(registered)} registered cameras "
        f"have an OSD mask or are allowlisted."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
