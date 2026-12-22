#!/usr/bin/env python3
"""check_no_identity_leaks — scan the public tree for personal identity leaks.

Complements check_no_private_data.py (secrets/IPs/UUIDs) with the category
that scanner was blind to: PEOPLE and PLACES. Added 2026-10-30 after the
v0.7.3 privacy review found names, site coordinates, and scanner-bypass
disclosures riding in the public tree.

Two needle sources:
  1. Generic detectors below (always active): high-precision lat/lon pairs,
     tailscale host IPs, os-user path shapes.
  2. Operator needles: scripts/release/identity-needles.txt, one
     "label|regex" per line ('#'-comments allowed). That file lives under
     scripts/release/ which the public cut strips, so operator-specific
     values never ship in the scanner itself. Missing file = generic-only
     by default; in cut mode (--require-needles or
     FARMSURV_IDENTITY_NEEDLES_REQUIRED=1) missing/empty needles FAIL CLOSED
     (exit 2) instead of silently scanning generic-only.
     The cut strips scripts/release/ before the identity gates run, so the
     gates pass the needles path explicitly via --needles or
     FARMSURV_IDENTITY_NEEDLES.

Lockfile exemption: generated third-party lockfiles (uv.lock, poetry.lock,
Cargo.lock, package-lock.json, pnpm-lock.yaml) are machine-generated vendor
content whose version strings false-fire numeric-band labels (labels matching
lat|lng|coord). Those labels are skipped on lockfile paths only — the same
rule scripts/release/preflight_release.py applies (LOCKFILE_RE +
NUMERIC_BAND_LABEL_RE). Every other needle and every non-lockfile path keeps
full coverage.

NOT wired into .pre-push-configured: the internal repo legitimately holds
operator identity in AGENTS.md/.mailmap/PRDs (stripped from public cuts);
those paths are excluded below so this can also run locally on main.
Run from repo root. Exit 0 = clean, exit 1 = leaks found.
"""
from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

DEFAULT_NEEDLES_FILE = ROOT / "scripts/release/identity-needles.txt"
# Cut-mode wiring: the public cut strips scripts/release/ (including the
# operator needles file), so the gates pass an explicit path and require the
# scanner to fail closed when the file is missing or empty.
NEEDLES_PATH_ENV = "FARMSURV_IDENTITY_NEEDLES"
NEEDLES_REQUIRED_ENV = "FARMSURV_IDENTITY_NEEDLES_REQUIRED"

# Internal-only paths (stripped by scripts/release/config.yaml strip_paths).
EXCLUDED_PATHS = {
    "AGENTS.md",
    ".mailmap",
    "docs/PLAN.md",
    "docs/PUBLIC_RELEASE_NOTES/README-public-safe-patch.md",
}
EXCLUDED_PREFIXES = (
    "docs/PHASE-V2-",
    "docs/RELEASE-PROCESS-REVIEW-",
    "scripts/release/",
)

# Generated third-party lockfiles: numeric-band labels (lat|lng|coord) are
# skipped on these paths only (see module docstring).
LOCKFILE_RE = r"(^|/)(uv\.lock|poetry\.lock|Cargo\.lock|package-lock\.json|pnpm-lock\.yaml)$"
NUMERIC_BAND_LABEL_RE = r"(lat|lng|coord)"

# Generic detectors — no operator-specific values here.
GENERIC_NEEDLES: list[tuple[str, re.Pattern]] = [
    # 4+ decimal precision lat/lon pair — almost always a real location
    ("geo-pair", re.compile(r"(?<![\d.])\d{1,2}\.\d{3,}[^\d\n]{1,15}-\d{1,3}\.\d{3,}(?!\d)")),
    # CGNAT/Tailscale host address (not the /10 range notation)
    ("tailscale-host-ip", re.compile(r"100\.(6[4-9]|7\d)\.\d{1,3}\.\d{1,3}")),
    # OS-specific home paths with a username
    ("os-user-path", re.compile(r"/(Users|home)/[a-z0-9_-]{2,}/")),
    # scanner-bypass how-to phrasing
    ("scanner-bypass-howto", re.compile(r"octet\s*(<|is less than)\s*100", re.I)),
]

# Documented sample addresses allowed despite matching tailscale-host-ip.
IP_ALLOWLIST = {"100.64.0.2", "100.64.0.5"}
# Generic/placeholder usernames allowed for os-user-path.
PLACEHOLDER_USERS = {"alice", "bob", "carol", "runner", "test", "user", "travis",
                    "circleci", "admin", "username", "name", "you", "john", "jane",
                    "john_doe", "jdoe", "developer"}


def resolve_needles_path(arg_path: str | None = None) -> Path:
    """Resolve the operator needles file: explicit arg > env var > default."""
    if arg_path:
        return Path(arg_path)
    env_path = os.environ.get(NEEDLES_PATH_ENV, "").strip()
    if env_path:
        return Path(env_path)
    return DEFAULT_NEEDLES_FILE


def load_operator_needles(needles_path: Path | None = None) -> list[tuple[str, re.Pattern]]:
    f = needles_path if needles_path is not None else resolve_needles_path()
    needles = []
    if f.is_file():
        for line in f.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            label, _, pat = line.partition("|")
            if pat:
                needles.append((label.strip(), re.compile(pat)))
    return needles


def is_lockfile(rel: str) -> bool:
    """True when rel is a generated third-party lockfile path."""
    return bool(re.search(LOCKFILE_RE, rel))


def scan_line(rel: str, line: str, needles: list[tuple[str, re.Pattern]]) -> list[tuple[str, str]]:
    """Return [(label, matched_text)] for every needle hitting one line.

    Applies all exemptions: numeric-band labels on lockfile paths, the
    tailscale IP allowlist, and placeholder usernames.
    """
    hits: list[tuple[str, str]] = []
    lockfile = is_lockfile(rel)
    for label, pat in needles:
        if lockfile and re.search(NUMERIC_BAND_LABEL_RE, label):
            continue
        m = pat.search(line)
        if not m:
            continue
        if label == "tailscale-host-ip":
            # Range notation and documented samples are not host leaks
            scrub = line.replace("100.64.0.0/10", "").replace("100.64.0.0", "")
            rest = pat.sub(lambda mm: "" if mm.group(0) in IP_ALLOWLIST else mm.group(0), scrub)
            if not pat.search(rest):
                continue
        if label == "os-user-path":
            user = m.group(0).split("/")[2]
            if user in PLACEHOLDER_USERS:
                continue
        hits.append((label, m.group(0)))
    return hits


def tracked_text_files() -> list[Path]:
    out = subprocess.run(
        ["git", "ls-files"], cwd=ROOT, capture_output=True, text=True, check=True
    ).stdout.splitlines()
    files: list[Path] = []
    for rel in out:
        if rel in EXCLUDED_PATHS or rel.startswith(EXCLUDED_PREFIXES):
            continue
        p = ROOT / rel
        if not p.is_file():
            continue
        try:
            p.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        files.append(p)
    return files


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="check_no_identity_leaks.py",
        description="Scan the public tree for personal identity leaks.",
    )
    parser.add_argument(
        "--needles",
        default=None,
        help="operator identity needles file (default: scripts/release/identity-needles.txt; "
             f"env override: ${NEEDLES_PATH_ENV})",
    )
    parser.add_argument(
        "--require-needles",
        action="store_true",
        help="fail closed (exit 2) when the operator needles file is missing or empty "
             f"(cut mode; also enabled by {NEEDLES_REQUIRED_ENV}=1)",
    )
    args = parser.parse_args(argv)

    needles_path = resolve_needles_path(args.needles)
    require_needles = args.require_needles or (
        os.environ.get(NEEDLES_REQUIRED_ENV, "").strip() == "1"
    )
    operator_needles = load_operator_needles(needles_path)
    if require_needles and not operator_needles:
        print(
            f"check_no_identity_leaks: FAIL — operator needles missing or empty at "
            f"{needles_path} (fail closed in cut mode; refusing generic-only scan)",
            file=sys.stderr,
        )
        return 2
    print(
        f"check_no_identity_leaks: needles generic={len(GENERIC_NEEDLES)} "
        f"operator={len(operator_needles)} (path={needles_path})"
    )
    needles = GENERIC_NEEDLES + operator_needles
    findings = 0
    for f in tracked_text_files():
        rel = str(f.relative_to(ROOT))
        for lineno, line in enumerate(f.read_text(encoding="utf-8").splitlines(), 1):
            for label, _matched in scan_line(rel, line, needles):
                findings += 1
                print(f"IDENTITY LEAK [{label}] {rel}:{lineno}: {line.strip()[:120]}")
    if findings:
        print(f"\n{findings} identity leak(s) found — scrub before publishing.")
        return 1
    print("check_no_identity_leaks: PASS (no identity leaks in tree)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
