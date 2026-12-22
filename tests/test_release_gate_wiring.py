"""Tests for release-cut gate wiring after strip (R3 + R4).

The public cut strips scripts/release/ before stage_verify_scanners,
stage_preview and stage_refspec_preflight run. These tests pin:

  - test_preview_gate_runs_after_strip: the cut stages the gate tooling out of
    the stripped tree, restores it untracked after the squash commit, and both
    post-commit gates (preview_push.py make/verify and preflight_release.py)
    run and pass on a fixture repo.
  - test_needles_missing_fails_closed_in_cut: check_no_identity_leaks.py fails
    closed (exit 2) when operator needles are missing/empty in cut mode
    (--require-needles or FARMSURV_IDENTITY_NEEDLES_REQUIRED=1); the default
    non-cut mode keeps the generic-only behavior.

The tests build a throwaway fixture repo (synthetic needles, no operator
data). In the stripped public cut tree (scripts/release/ absent) they skip.
"""

from __future__ import annotations

import importlib.util
import json
import logging
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
RELEASE_DIR = REPO_ROOT / "scripts" / "release"

SYNTHETIC_NEEDLE_VALUE = "zzneedlezz"
SYNTHETIC_NEEDLES = (
    "# synthetic test needles (no operator data)\n"
    f"test-identity|{SYNTHETIC_NEEDLE_VALUE}\n"
)

FIXTURE_CONFIG = """\
version: 1
branch_template: "v2-public-squash-{version}"
tag_template: "{version}"
strip_paths:
  - "scripts/release/"
tests_to_strip: []
required_files:
  - README.md
license:
  type: MIT
  author: "The ai-camera-monitor authors"
  year: 2026
scanners:
  individual:
    - scripts/check_no_identity_leaks.py
  final_gate: []
push_remotes:
  - name: github
    url: "git@github.com:blockops1/ai_camera_monitor.git"
    push_modes:
      - description: "tag only"
        command: "git push -f github {branch}:{version}"
      - description: "main"
        command: "git push -f github {branch}:main"
"""


def _release_tooling_available() -> bool:
    return all(
        (RELEASE_DIR / name).is_file()
        for name in ("cut_public_release.py", "preview_push.py", "preflight_release.py")
    )


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True,
                          check=False)


def _make_fixture_repo(tmp_path: Path) -> Path:
    root = tmp_path / "fixture-repo"
    rel = root / "scripts" / "release"
    rel.mkdir(parents=True)
    for name in ("cut_public_release.py", "preview_push.py", "preflight_release.py"):
        (rel / name).write_text(
            (RELEASE_DIR / name).read_text(encoding="utf-8"), encoding="utf-8"
        )
    (root / "scripts" / "check_no_identity_leaks.py").write_text(
        (REPO_ROOT / "scripts" / "check_no_identity_leaks.py").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    (rel / "identity-needles.txt").write_text(SYNTHETIC_NEEDLES, encoding="utf-8")
    (rel / "history-baseline.txt").write_text("# no grandfathered blobs\n", encoding="utf-8")
    (rel / "config.yaml").write_text(FIXTURE_CONFIG, encoding="utf-8")
    (rel / "manifests").mkdir()
    (rel / "manifests" / ".gitkeep").write_text("", encoding="utf-8")
    (root / "README.md").write_text("# fixture repo\n", encoding="utf-8")
    (root / "pyproject.toml").write_text(
        '[project]\nname = "fixture"\nversion = "0.0.0"\n', encoding="utf-8"
    )
    assert _git(root, "init", "-b", "main").returncode == 0
    assert _git(root, "config", "user.email", "fixture@example.invalid").returncode == 0
    assert _git(root, "config", "user.name", "Fixture Test").returncode == 0
    assert _git(root, "add", "-A").returncode == 0
    assert _git(root, "commit", "-m", "fixture init").returncode == 0
    return root


def _load_cut_module(fixture_root: Path):
    path = fixture_root / "scripts" / "release" / "cut_public_release.py"
    spec = importlib.util.spec_from_file_location("cut_public_release_fixture", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    prev = sys.dont_write_bytecode
    sys.dont_write_bytecode = True  # keep fixture working tree clean
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.dont_write_bytecode = prev
    return mod


def test_preview_gate_runs_after_strip(tmp_path):
    if not _release_tooling_available():
        pytest.skip("maintainer release tooling stripped from this tree")
    root = _make_fixture_repo(tmp_path)
    mod = _load_cut_module(root)
    mod.LOG_DIR = tmp_path / "logs"
    logger = logging.getLogger("test_release_gate_wiring")

    cfg = yaml.safe_load((root / "scripts" / "release" / "config.yaml").read_text())
    version = "v0.0.0-e2e"
    branch = cfg["branch_template"].format(version=version)

    # Mirror the cut pipeline through both post-strip gates.
    mod.stage_preflight(cfg, logger)
    mod.stage_branch(cfg, version, None, logger)
    stage_dir = mod._stage_release_tools(logger)
    mod.stage_strip(cfg, logger)
    assert not (root / "scripts" / "release").exists()

    # Scanners still receive the operator needles explicitly after strip.
    mod.stage_verify_scanners(cfg, logger, needles_path=stage_dir / "identity-needles.txt")

    commit_sha = mod.stage_commit(version, "main", logger)
    mod.stage_tag(version, commit_sha, logger)

    # Gate tooling restored untracked under PROJECT_ROOT for the post-commit gates.
    mod._restore_release_tools(stage_dir, logger)
    assert (root / "scripts" / "release" / "preview_push.py").exists()

    mod.stage_preview(branch, version, cfg, logger)
    manifest = root / "scripts" / "release" / "manifests" / f"push-manifest-{version}.json"
    assert manifest.exists(), "preview gate did not write its manifest"
    data = json.loads(manifest.read_text(encoding="utf-8"))
    assert data["scanners_passed"] is True
    assert data["branch"] == branch

    mod.stage_refspec_preflight(branch, version, cfg, "github", logger)

    mod._cleanup_release_tools(stage_dir, logger, True)
    assert not (root / "scripts" / "release").exists()
    assert not stage_dir.exists()
    status = _git(root, "status", "--porcelain")
    assert status.stdout.strip() == "", status.stdout


def test_preview_gate_enforces_operator_needles_in_clone(tmp_path):
    """A needle hit in the cut tree fails preview_push make in the fresh clone."""
    if not _release_tooling_available():
        pytest.skip("maintainer release tooling stripped from this tree")
    root = _make_fixture_repo(tmp_path)
    (root / "README.md").write_text(
        f"# fixture repo\nleak marker: {SYNTHETIC_NEEDLE_VALUE}\n", encoding="utf-8"
    )
    assert _git(root, "add", "-A").returncode == 0
    assert _git(root, "commit", "-m", "plant synthetic leak").returncode == 0

    mod = _load_cut_module(root)
    mod.LOG_DIR = tmp_path / "logs"
    logger = logging.getLogger("test_release_gate_wiring")
    cfg = yaml.safe_load((root / "scripts" / "release" / "config.yaml").read_text())
    version = "v0.0.0-e2e"
    branch = cfg["branch_template"].format(version=version)

    mod.stage_preflight(cfg, logger)
    mod.stage_branch(cfg, version, None, logger)
    stage_dir = mod._stage_release_tools(logger)
    mod.stage_strip(cfg, logger)
    commit_sha = mod.stage_commit(version, "main", logger)
    mod.stage_tag(version, commit_sha, logger)
    mod._restore_release_tools(stage_dir, logger)
    try:
        with pytest.raises(SystemExit) as excinfo:
            mod.stage_preview(branch, version, cfg, logger)
        assert excinfo.value.code == 3
    finally:
        mod._cleanup_release_tools(stage_dir, logger, True)


def test_needles_missing_fails_closed_in_cut(tmp_path):
    if not _release_tooling_available():
        pytest.skip("maintainer release tooling stripped from this tree")
    root = _make_fixture_repo(tmp_path)
    scanner = root / "scripts" / "check_no_identity_leaks.py"
    missing = tmp_path / "no-such-needles.txt"

    # Cut mode via env (the way cut_public_release + preview_push invoke it).
    env = os.environ.copy()
    env["FARMSURV_IDENTITY_NEEDLES"] = str(missing)
    env["FARMSURV_IDENTITY_NEEDLES_REQUIRED"] = "1"
    proc = subprocess.run(
        [sys.executable, str(scanner)], cwd=str(root),
        capture_output=True, text=True, env=env, check=False,
    )
    assert proc.returncode == 2, (proc.stdout, proc.stderr)
    assert "fail closed" in (proc.stdout + proc.stderr).lower()

    # Cut mode via CLI flags.
    proc_cli = subprocess.run(
        [sys.executable, str(scanner), "--needles", str(missing), "--require-needles"],
        cwd=str(root), capture_output=True, text=True, check=False,
    )
    assert proc_cli.returncode == 2, (proc_cli.stdout, proc_cli.stderr)

    # Empty needles file fails closed too.
    empty = tmp_path / "empty-needles.txt"
    empty.write_text("# comments only\n", encoding="utf-8")
    proc_empty = subprocess.run(
        [sys.executable, str(scanner), "--needles", str(empty), "--require-needles"],
        cwd=str(root), capture_output=True, text=True, check=False,
    )
    assert proc_empty.returncode == 2, (proc_empty.stdout, proc_empty.stderr)

    # Positive control: explicit needles + cut mode passes.
    needles = root / "scripts" / "release" / "identity-needles.txt"
    env_ok = os.environ.copy()
    env_ok["FARMSURV_IDENTITY_NEEDLES"] = str(needles)
    env_ok["FARMSURV_IDENTITY_NEEDLES_REQUIRED"] = "1"
    proc_ok = subprocess.run(
        [sys.executable, str(scanner)], cwd=str(root),
        capture_output=True, text=True, env=env_ok, check=False,
    )
    assert proc_ok.returncode == 0, (proc_ok.stdout, proc_ok.stderr)

    # Default (non-cut) mode keeps generic-only behavior when needles are absent.
    env_default = os.environ.copy()
    env_default["FARMSURV_IDENTITY_NEEDLES"] = str(missing)
    env_default.pop("FARMSURV_IDENTITY_NEEDLES_REQUIRED", None)
    proc_default = subprocess.run(
        [sys.executable, str(scanner)], cwd=str(root),
        capture_output=True, text=True, env=env_default, check=False,
    )
    assert proc_default.returncode == 0, (proc_default.stdout, proc_default.stderr)
