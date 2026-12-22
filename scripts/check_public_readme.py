#!/usr/bin/env python3
"""check_public_readme.py -- Quality gate for the public README.

Wired into the release cut via scripts/release/config.yaml
scanners.individual. Exits 0 when the README passes all three checks;
exits 1 and prints one line per finding otherwise.

Checks:
  1. Relative link resolution: every markdown link/image whose target is a
     relative path resolves in the scanned tree. External URLs
     (http/https/mailto/tel) and in-page anchors (#...) are ignored, as are
     links inside fenced code blocks (those are code samples, not links).
  2. Stripped-path references: the public README must not mention paths the
     cut strips -- PHASE-V2-* docs, AGENTS.md, .mailmap, scripts/release/.
     scripts/release/ is flagged only when the directory is absent from the
     scanned tree (the cut tree). The source tree legitimately names the
     release config in its privacy-guard section; that mention is what the
     cut-time run flags once the tooling is stripped.
  3. Internal dev-status block: no "Status:" blockquote/line or deployment-
     status claim (daemon live, delivering real alerts, Current PRD) that
     describes the operator's internal deployment state.

Usage:
    python scripts/check_public_readme.py
    python scripts/check_public_readme.py --root /path/to/tree
    python scripts/check_public_readme.py --root /path/to/tree --readme README.md
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent

# Markdown inline link/image: [text](target) or ![alt](target).
# Target is the first whitespace-delimited token (optional title follows).
_LINK_RE = re.compile(r"!?\[[^\]]*\]\(\s*([^)]+?)\s*\)")

# Paths the public cut strips. A README mention of any of these dangles in
# the cut tree.
_STRIPPED_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"PHASE-V2-"), "PHASE-V2-* PRD reference"),
    (re.compile(r"\bAGENTS\.md\b"), "AGENTS.md reference"),
    (re.compile(r"\.mailmap\b"), ".mailmap reference"),
]

# scripts/release/ is conditional: the source tree has the tooling, the cut
# tree does not. Flag the mention only where the directory is gone.
_RELEASE_DIR_MENTION = "scripts/release/"

# Internal deployment-status artifacts from the old README lead block.
_DEV_STATUS_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"(?im)^\s*>\s*(?:\*\*)?Status\s*:"), "internal dev-status blockquote"),
    (re.compile(r"(?im)^\s*(?:\*\*)?Status\s*:"), "internal dev-status line"),
    (re.compile(r"(?i)\b(?:daemon live on port|delivering real alerts)\b"),
     "internal deployment status claim"),
    (re.compile(r"(?i)\bCurrent PRD\b"), "internal PRD status claim"),
]


def _mask_fenced_code(text: str) -> str:
    """Blank out fenced code-block lines while keeping line numbers aligned."""
    out: list[str] = []
    in_fence = False
    for line in text.splitlines():
        stripped = line.lstrip()
        if stripped.startswith(("```", "~~~")):
            in_fence = not in_fence
            out.append("")
            continue
        out.append("" if in_fence else line)
    return "\n".join(out)


def check_relative_links(text: str, repo_root: Path) -> list[str]:
    """Return findings for relative markdown links that do not resolve."""
    findings: list[str] = []
    for lineno, line in enumerate(_mask_fenced_code(text).splitlines(), 1):
        for match in _LINK_RE.finditer(line):
            raw = match.group(1).strip()
            target = raw.split()[0] if raw else ""
            if not target:
                continue
            if target.startswith(("http://", "https://", "mailto:", "tel:", "#")):
                continue
            path_part = target.split("#", 1)[0].split("?", 1)[0]
            if not path_part:
                continue
            if not (repo_root / path_part).exists():
                findings.append(f"README link does not resolve: {target} (line {lineno})")
    return findings


def check_stripped_references(text: str, repo_root: Path) -> list[str]:
    """Return findings for README references to paths stripped from the cut."""
    findings: list[str] = []
    release_dir_present = (repo_root / "scripts" / "release").is_dir()
    for lineno, line in enumerate(text.splitlines(), 1):
        for pattern, label in _STRIPPED_PATTERNS:
            if pattern.search(line):
                findings.append(f"README references stripped path ({label}, line {lineno})")
        if _RELEASE_DIR_MENTION in line and not release_dir_present:
            findings.append(
                f"README references stripped path (scripts/release/, line {lineno})"
            )
    return findings


def check_dev_status_block(text: str) -> list[str]:
    """Return findings for an internal deployment-status block in the README."""
    findings: list[str] = []
    for lineno, line in enumerate(text.splitlines(), 1):
        for pattern, label in _DEV_STATUS_PATTERNS:
            if pattern.search(line):
                findings.append(f"README has internal dev-status content ({label}, line {lineno})")
    return findings


def scan_readme(readme_path: Path, repo_root: Path) -> list[str]:
    """Run all three README checks and return the combined findings."""
    text = readme_path.read_text(encoding="utf-8")
    findings: list[str] = []
    findings.extend(check_relative_links(text, repo_root))
    findings.extend(check_stripped_references(text, repo_root))
    findings.extend(check_dev_status_block(text))
    return findings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Public README quality gate.")
    parser.add_argument("--root", type=Path, default=_REPO_ROOT,
                        help="tree root the README links are checked against")
    parser.add_argument("--readme", type=Path, default=None,
                        help="README path (default: <root>/README.md)")
    args = parser.parse_args(argv)

    root = args.root.resolve()
    readme = (args.readme if args.readme is not None else root / "README.md").resolve()
    if not readme.is_file():
        print(f"ERROR: README not found: {readme}", file=sys.stderr)
        return 2

    findings = scan_readme(readme, root)
    if findings:
        print(f"Public README quality findings ({len(findings)}):\n")
        for finding in findings:
            print(f"  {finding}")
        return 1
    print("OK: public README passed all checks (links, stripped paths, dev-status).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
