"""Tests for scripts/check_public_readme.py (release review 2026-12-20, R7).

Pinned tests:
  - test_readme_link_resolution: relative markdown links/images resolve in the
    tree; external URLs, anchors and fenced code samples are ignored; a missing
    relative target is flagged and the CLI exits 1.
  - test_readme_stripped_path_reference_flagged: mentions of stripped paths
    (PHASE-V2-*, AGENTS.md, .mailmap, scripts/release/ in a cut-like tree) are
    flagged; clean README exits 0; the source tree's scripts/release/ mention
    is not flagged while the directory exists.

Also covers the third check (internal dev-status block).
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCANNER = REPO_ROOT / "scripts" / "check_public_readme.py"


def _load_scanner():
    spec = importlib.util.spec_from_file_location("check_public_readme_under_test", SCANNER)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _write_tree(root: Path, files: dict[str, str]) -> None:
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")


def test_readme_link_resolution(tmp_path: Path):
    mod = _load_scanner()
    _write_tree(tmp_path, {
        "docs/architecture/system-architecture.html": "<html></html>",
        "docs/images/example-alert.png": "png",
        "README.md": (
            "# Demo\n\n"
            "[arch](docs/architecture/system-architecture.html)\n"
            "![img](docs/images/example-alert.png)\n"
            "[dir](docs/architecture/)\n"
            "[external](https://example.com/readme)\n"
            "[anchor](#what-it-does)\n"
            "```\n"
            "[sample](docs/not-a-link.md)\n"
            "```\n"
        ),
    })
    readme = tmp_path / "README.md"
    assert mod.check_relative_links(readme.read_text(encoding="utf-8"), tmp_path) == []
    assert mod.main(["--root", str(tmp_path)]) == 0

    # One broken relative link is flagged; the good links stay clean.
    readme.write_text(
        "# Demo\n\n[arch](docs/architecture/system-architecture.html)\n"
        "[gone](docs/missing.html)\n",
        encoding="utf-8",
    )
    findings = mod.check_relative_links(readme.read_text(encoding="utf-8"), tmp_path)
    assert len(findings) == 1
    assert "docs/missing.html" in findings[0]
    assert mod.main(["--root", str(tmp_path)]) == 1


def test_readme_stripped_path_reference_flagged(tmp_path: Path):
    mod = _load_scanner()
    # Cut-like tree: stripped paths are absent (no scripts/release/, no
    # PHASE-V2 docs, no AGENTS.md, no .mailmap).
    _write_tree(tmp_path, {
        "README.md": (
            "# Demo\n\n"
            "See [phase](docs/PHASE-V2-099-PRD-x.json).\n"
            "Identity lives in AGENTS.md.\n"
            "Emails map via .mailmap.\n"
            "Plus `scripts/release/config.yaml` strip_paths.\n"
        ),
    })
    readme = tmp_path / "README.md"
    text = readme.read_text(encoding="utf-8")
    findings = mod.check_stripped_references(text, tmp_path)
    assert any("PHASE-V2-" in f for f in findings)
    assert any("AGENTS.md" in f for f in findings)
    assert any(".mailmap" in f for f in findings)
    assert any("scripts/release/" in f for f in findings)
    assert mod.main(["--root", str(tmp_path)]) == 1

    # Clean README referencing shipped paths only.
    readme.write_text("# Demo\n\nRun `scripts/check_no_jpeg.py`.\n", encoding="utf-8")
    assert mod.check_stripped_references(readme.read_text(encoding="utf-8"), tmp_path) == []
    assert mod.main(["--root", str(tmp_path)]) == 0

    # Source tree: scripts/release/ exists, so naming its config resolves.
    _write_tree(tmp_path, {
        "scripts/release/config.yaml": "version: 1\n",
        "README.md": "Plus `scripts/release/config.yaml` `strip_paths`.\n",
    })
    assert mod.check_stripped_references(readme.read_text(encoding="utf-8"), tmp_path) == []


def test_readme_dev_status_block_flagged(tmp_path: Path):
    mod = _load_scanner()
    _write_tree(tmp_path, {
        "README.md": (
            "# Demo\n\n"
            "> **Status:** v2 daemon live on port 8090; delivering real alerts.\n"
            "> Current PRD complete as of 2026-09-08.\n"
        ),
    })
    readme = tmp_path / "README.md"
    findings = mod.check_dev_status_block(readme.read_text(encoding="utf-8"))
    assert len(findings) >= 2
    assert mod.main(["--root", str(tmp_path)]) == 1

    readme.write_text("# Demo\n\nOperational notes only.\n", encoding="utf-8")
    assert mod.check_dev_status_block(readme.read_text(encoding="utf-8")) == []
    assert mod.main(["--root", str(tmp_path)]) == 0
