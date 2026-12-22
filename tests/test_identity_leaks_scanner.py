"""Tests for scripts/check_no_identity_leaks.py lockfile numeric-band exemption.

Generated third-party lockfiles (uv.lock, poetry.lock, Cargo.lock,
package-lock.json, pnpm-lock.yaml) carry dependency version strings that
false-fire numeric-band needles (labels matching lat|lng|coord). Those labels
are skipped on lockfile paths only; every other needle and every non-lockfile
path keeps full coverage — the same rule scripts/release/preflight_release.py
applies.
"""
from __future__ import annotations

import importlib.util
import re
from pathlib import Path

SCANNER = Path(__file__).resolve().parent.parent / "scripts" / "check_no_identity_leaks.py"


def _load_scanner():
    spec = importlib.util.spec_from_file_location("check_no_identity_leaks", SCANNER)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_lockfile_numeric_band_skipped():
    """A numeric-band needle hit inside a lockfile path is NOT reported."""
    mod = _load_scanner()
    band = "34.5" + "782"
    needles = [("farm-lat-band", re.compile("34" + r"\.5[0-9]"))]
    line = f'url = "https://example.invalid/pkg/{band}"'
    assert mod.scan_line("uv.lock", line, needles) == []
    # non-numeric-band labels are still enforced inside lockfiles
    other = [("other-label", re.compile(r"uniqueword"))]
    assert mod.scan_line("uv.lock", "name = 'uniqueword'", other) == [
        ("other-label", "uniqueword")
    ]


def test_non_lockfile_numeric_band_flagged():
    """The same numeric-band needle hit on a non-lockfile path IS reported."""
    mod = _load_scanner()
    band = "34.5" + "782"
    needles = [("farm-lat-band", re.compile("34" + r"\.5[0-9]"))]
    hits = mod.scan_line("docs/notes.md", f"site {band}", needles)
    assert [label for label, _ in hits] == ["farm-lat-band"]
