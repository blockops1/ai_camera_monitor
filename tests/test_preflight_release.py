"""Tests for scripts/release/preflight_release.py default-branch resolution and
the push-manifest retention fix (release review 2026-12-20, findings R8 + R9).

Pinned tests:
  - test_default_branch_resolution_keeps_v_prefix: derive_refspecs() resolves
    branch_template with the LITERAL version (leading 'v' kept), matching
    cut_public_release.stage_branch. A direct invocation without --branch must
    target the same branch the cut created (v2-public-squash-v0.7.3), not the
    stripped v2-public-squash-0.7.3.
  - test_manifest_not_ignored: scripts/release/manifests/.gitignore no longer
    ignores push-manifest-<version>.json (verify-remote can run after the cut);
    throwaway selftest manifests (test-* versions) stay ignored.

Both tests skip cleanly in a stripped public tree where the maintainer release
tooling (scripts/release/) is absent.
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
RELEASE_DIR = REPO_ROOT / "scripts" / "release"
PREFLIGHT = RELEASE_DIR / "preflight_release.py"
CONFIG = RELEASE_DIR / "config.yaml"
MANIFESTS_DIR = RELEASE_DIR / "manifests"

FIXTURE_CONFIG = {
    "branch_template": "v2-public-squash-{version}",
    "push_remotes": [
        {
            "name": "github",
            "push_modes": [
                {"description": "tag only", "command": "git push -f github {branch}:{version}"},
                {"description": "main", "command": "git push -f github {branch}:main"},
            ],
        }
    ],
}


def _release_tooling_available() -> bool:
    return PREFLIGHT.is_file() and CONFIG.is_file()


def _load_preflight_module():
    spec = importlib.util.spec_from_file_location("preflight_release_under_test", PREFLIGHT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    prev = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.dont_write_bytecode = prev
    return mod


def test_default_branch_resolution_keeps_v_prefix():
    if not _release_tooling_available():
        pytest.skip("maintainer release tooling stripped from this tree")
    mod = _load_preflight_module()

    # Fixture mirrors the shipped branch_template shape.
    assert mod.resolve_default_branch(FIXTURE_CONFIG, "v0.7.3") == "v2-public-squash-v0.7.3"
    refspecs = mod.derive_refspecs(FIXTURE_CONFIG, "v0.7.3", "github", None)
    assert "refs/heads/v2-public-squash-v0.7.3:refs/tags/v0.7.3" in refspecs
    assert "refs/heads/v2-public-squash-v0.7.3:refs/heads/main" in refspecs
    # The stripped branch name must not be targeted (that ref never exists).
    assert not any("v2-public-squash-0.7.3:" in r for r in refspecs), refspecs

    # --branch override still wins over branch_template.
    overridden = mod.derive_refspecs(FIXTURE_CONFIG, "v0.7.3", "github", "main")
    assert "refs/heads/main:refs/tags/v0.7.3" in overridden
    assert "refs/heads/main:refs/heads/main" in overridden

    # Shipped config.yaml resolves the same branch the cut stage_branch creates.
    real_cfg = yaml.safe_load(CONFIG.read_text(encoding="utf-8"))
    expected_branch = real_cfg["branch_template"].format(version="v0.7.3")
    assert expected_branch == "v2-public-squash-v0.7.3"
    real_refspecs = mod.derive_refspecs(real_cfg, "v0.7.3", "github", None)
    assert f"refs/heads/{expected_branch}:refs/tags/v0.7.3" in real_refspecs
    assert f"refs/heads/{expected_branch}:refs/heads/main" in real_refspecs


def test_manifest_not_ignored(tmp_path):
    if not _release_tooling_available():
        pytest.skip("maintainer release tooling stripped from this tree")
    gitignore = MANIFESTS_DIR / ".gitignore"
    assert gitignore.is_file(), "manifests/.gitignore missing"

    root = tmp_path / "ignore-fixture"
    dest = root / "scripts" / "release" / "manifests"
    dest.mkdir(parents=True)
    (dest / ".gitignore").write_text(gitignore.read_text(encoding="utf-8"), encoding="utf-8")
    (dest / ".gitkeep").write_text("", encoding="utf-8")
    subprocess.run(["git", "init", "-q", "-b", "main", str(root)], check=True)

    def _ignored(relpath: str) -> bool:
        proc = subprocess.run(
            ["git", "-C", str(root), "check-ignore", "-q", relpath],
            capture_output=True, text=True, check=False,
        )
        return proc.returncode == 0

    # Release push manifests must stay visible to git for verify-remote.
    assert not _ignored("scripts/release/manifests/push-manifest-v0.7.3.json"), \
        "push-manifest-v0.7.3.json is still ignored"
    # Throwaway selftest manifests remain ignored.
    assert _ignored("scripts/release/manifests/push-manifest-test-abc12345.json"), \
        "selftest manifest should stay ignored"
