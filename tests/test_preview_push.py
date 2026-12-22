"""Tests for scripts/release/preview_push.py (manifest-pinned pre-push gate).

Covers the three subcommands:
  - make:          clone + scan the exact artifact, write a manifest
  - verify:        check branch_sha + tree_hash against a manifest
  - verify-remote: confirm pushed remote refs match a manifest

The verify tests use a synthetic manifest (no repo needed) and are fast —
they cover manifest roundtrip, stale-sha rejection, and tamper rejection.
The make tests run against the real repo (a local `--single-branch` clone is
~2s) and clean up the generated manifest. The verify-remote tests use a
throwaway local bare remote in tmp_path, so they never touch the real repo's
remotes or push anywhere.
"""

from __future__ import annotations

import json
import subprocess
import sys
import uuid
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
PREVIEW_PUSH = REPO_ROOT / "scripts" / "release" / "preview_push.py"
MANIFEST_DIR = REPO_ROOT / "scripts" / "release" / "manifests"

# 40-char hex strings (git sha1 / tree-hash length)
SHA_A = "a" * 40
SHA_B = "b" * 40
SHA_C = "c" * 40
SHA_D = "d" * 40
SHA_F = "f" * 40


def _run(*args: str, cwd: Path | None = None) -> subprocess.CompletedProcess:
    """Run preview_push.py with the venv python (has PyYAML)."""
    return subprocess.run(
        [sys.executable, str(PREVIEW_PUSH), *args],
        capture_output=True,
        text=True,
        cwd=str(cwd) if cwd else None,
    )


def _git(*args: str, cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
    )


def _write_manifest(
    path: Path,
    branch_sha: str,
    tree_hash: str,
    version: str = "v9.9.9",
    refs: list[str] | None = None,
) -> Path:
    data = {
        "version": version,
        "branch": f"v2-public-squash-{version.lstrip('v')}",
        "branch_sha": branch_sha,
        "tree_hash": tree_hash,
        "refs": refs if refs is not None else ["refs/heads/main", f"refs/tags/{version}"],
        "scanners_passed": True,
        "created_utc": "2026-10-31T00:00:00Z",
    }
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# verify — synthetic manifest (fast, no repo needed)
# ---------------------------------------------------------------------------

def test_verify_honest_values_pass(tmp_path):
    manifest = _write_manifest(tmp_path / "m.json", SHA_A, SHA_B)
    proc = _run("verify", "--manifest", str(manifest),
                "--branch-sha", SHA_A, "--tree-hash", SHA_B)
    assert proc.returncode == 0, proc.stderr


def test_verify_stale_sha_rejected(tmp_path):
    manifest = _write_manifest(tmp_path / "m.json", SHA_A, SHA_B)
    proc = _run("verify", "--manifest", str(manifest),
                "--branch-sha", SHA_C, "--tree-hash", SHA_B)
    assert proc.returncode != 0
    assert "branch_sha" in proc.stderr


def test_verify_tampered_tree_rejected(tmp_path):
    manifest = _write_manifest(tmp_path / "m.json", SHA_A, SHA_B)
    proc = _run("verify", "--manifest", str(manifest),
                "--branch-sha", SHA_A, "--tree-hash", SHA_D)
    assert proc.returncode != 0
    assert "tree_hash" in proc.stderr


def test_verify_both_tampered_rejected_with_diffs(tmp_path):
    manifest = _write_manifest(tmp_path / "m.json", SHA_A, SHA_B)
    proc = _run("verify", "--manifest", str(manifest),
                "--branch-sha", SHA_C, "--tree-hash", SHA_D)
    assert proc.returncode != 0
    assert "DIFF" in proc.stderr
    assert "branch_sha" in proc.stderr and "tree_hash" in proc.stderr


def test_verify_missing_manifest_errors(tmp_path):
    proc = _run("verify", "--manifest", str(tmp_path / "nope.json"),
                "--branch-sha", SHA_A, "--tree-hash", SHA_B)
    assert proc.returncode != 0


# ---------------------------------------------------------------------------
# make — real repo (local clone ~2s; cleans up the generated manifest)
# ---------------------------------------------------------------------------

def _real_squash_branch() -> str:
    """Return a known-clean squash branch, or raise LookupError if none.

    Prefers v0.7.3 (verified clean); falls back to the most recent.
    """
    proc = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "branch", "--list", "v2-public-squash-*"],
        capture_output=True, text=True,
    )
    branches = [b.strip().lstrip("* ") for b in proc.stdout.splitlines() if b.strip()]
    if "v2-public-squash-v0.7.3" in branches:
        return "v2-public-squash-v0.7.3"
    if branches:
        return branches[-1]
    raise LookupError("no v2-public-squash-* branch in the repo")


def _skip_if_no_branch() -> str:
    """Like _real_squash_branch but pytest.skip() instead of raising."""
    import pytest
    try:
        return _real_squash_branch()
    except LookupError as exc:
        pytest.skip(str(exc))
        raise AssertionError("unreachable: pytest.skip() does not return")


def _unique_version() -> str:
    return f"test-{uuid.uuid4().hex[:8]}"


def test_make_produces_valid_manifest():
    branch = _skip_if_no_branch()
    version = _unique_version()
    proc = _run("make", "--branch", branch, "--version", version)
    assert proc.returncode == 0, proc.stderr
    manifest_path = MANIFEST_DIR / f"push-manifest-{version}.json"
    try:
        data = json.loads(manifest_path.read_text())
        for key in ("version", "branch", "branch_sha", "tree_hash",
                    "refs", "scanners_passed", "created_utc"):
            assert key in data, f"manifest missing key: {key}"
        assert data["scanners_passed"] is True
        assert data["version"] == version
        assert data["branch"] == branch
        assert len(data["branch_sha"]) == 40
        assert len(data["tree_hash"]) == 40
        assert len(data["refs"]) >= 1
    finally:
        manifest_path.unlink(missing_ok=True)


def test_make_verify_roundtrip():
    branch = _skip_if_no_branch()
    version = _unique_version()
    make = _run("make", "--branch", branch, "--version", version)
    assert make.returncode == 0, make.stderr
    manifest_path = MANIFEST_DIR / f"push-manifest-{version}.json"
    try:
        data = json.loads(manifest_path.read_text())
        verify = _run("verify", "--manifest", str(manifest_path),
                      "--branch-sha", data["branch_sha"],
                      "--tree-hash", data["tree_hash"])
        assert verify.returncode == 0, verify.stderr
    finally:
        manifest_path.unlink(missing_ok=True)


def test_absent_scanner_skipped_not_failed(tmp_path):
    """US-132: a scanner added after a frozen branch was cut is skipped, not failed."""
    repo = tmp_path / "repo"
    (repo / "scripts" / "release").mkdir(parents=True)
    (repo / "scripts" / "release" / "preview_push.py").write_text(
        PREVIEW_PUSH.read_text(encoding="utf-8"), encoding="utf-8"
    )
    (repo / "scripts" / "release" / "identity-needles.txt").write_text("needle\n", encoding="utf-8")
    (repo / "scripts" / "release" / "config.yaml").write_text(
        "scanners:\n"
        "  individual:\n"
        "    - scripts/present_scanner.py\n"
        "    - scripts/added_later_scanner.py\n"
        "push_remotes: []\n",
        encoding="utf-8",
    )
    (repo / "scripts" / "present_scanner.py").write_text("raise SystemExit(0)\n", encoding="utf-8")
    assert _git("init", "-b", "main", cwd=repo).returncode == 0
    _git("config", "user.email", "test@example.com", cwd=repo)
    _git("config", "user.name", "Test", cwd=repo)
    assert _git("add", "-A", cwd=repo).returncode == 0
    assert _git("commit", "-m", "cut", cwd=repo).returncode == 0
    branch = "v2-public-squash-test"
    assert _git("branch", branch, cwd=repo).returncode == 0

    # scanner added AFTER the frozen branch was cut: present only on main checkout
    (repo / "scripts" / "added_later_scanner.py").write_text("raise SystemExit(0)\n", encoding="utf-8")
    assert _git("add", "-A", cwd=repo).returncode == 0
    assert _git("commit", "-m", "add scanner", cwd=repo).returncode == 0

    version = "test-skip"
    proc = subprocess.run(
        [sys.executable, str(repo / "scripts" / "release" / "preview_push.py"),
         "make", "--branch", branch, "--version", version],
        capture_output=True, text=True, check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    manifest = json.loads(
        (repo / "scripts" / "release" / "manifests" / f"push-manifest-{version}.json").read_text()
    )
    assert manifest["scanners_passed"] is True
    assert manifest["scanners_skipped"] == ["scripts/added_later_scanner.py"]
    assert "SKIP" in proc.stdout

    # fail-closed unchanged: a scanner missing from BOTH clone and current checkout fails
    (repo / "scripts" / "added_later_scanner.py").unlink()
    (repo / "scripts" / "release" / "config.yaml").write_text(
        "scanners:\n"
        "  individual:\n"
        "    - scripts/ghost_scanner.py\n"
        "push_remotes: []\n",
        encoding="utf-8",
    )
    version2 = "test-ghost"
    proc2 = subprocess.run(
        [sys.executable, str(repo / "scripts" / "release" / "preview_push.py"),
         "make", "--branch", branch, "--version", version2],
        capture_output=True, text=True, check=False,
    )
    assert proc2.returncode != 0
    manifest2 = json.loads(
        (repo / "scripts" / "release" / "manifests" / f"push-manifest-{version2}.json").read_text()
    )
    assert manifest2["scanners_passed"] is False
    assert manifest2["scanners_skipped"] == []


# ---------------------------------------------------------------------------
# verify-remote — throwaway local bare remote in tmp_path
# ---------------------------------------------------------------------------

def _make_bare_remote(tmp_path: Path) -> tuple[Path, str, str]:
    """Create a working repo + bare remote; push main + an annotated tag.

    Returns (working_repo, commit_sha, tag_name).
    """
    working = tmp_path / "working"
    bare = tmp_path / "remote.git"
    working.mkdir()
    # create the bare remote FIRST so pushes have a target
    assert _git("init", "--bare", str(bare), cwd=tmp_path).returncode == 0
    assert _git("init", "-b", "main", cwd=working).returncode == 0
    _git("config", "user.email", "test@example.com", cwd=working)
    _git("config", "user.name", "Test", cwd=working)
    (working / "hello.txt").write_text("hello\n")
    assert _git("add", "hello.txt", cwd=working).returncode == 0
    assert _git("commit", "-m", "init", cwd=working).returncode == 0
    _git("remote", "add", "origin", str(bare), cwd=working)
    assert _git("push", "-u", "origin", "main", cwd=working).returncode == 0
    tag = "v9.9.9"
    assert _git("tag", "-a", tag, "-m", "release", cwd=working).returncode == 0
    assert _git("push", "origin", tag, cwd=working).returncode == 0
    commit_sha = _git("rev-parse", "HEAD", cwd=working).stdout.strip()
    return working, commit_sha, tag


def test_verify_remote_matches(tmp_path):
    working, commit_sha, tag = _make_bare_remote(tmp_path)
    manifest = _write_manifest(
        tmp_path / "m.json", commit_sha, "t" * 40,
        version=tag, refs=["refs/heads/main", f"refs/tags/{tag}"],
    )
    proc = _run("verify-remote", "--manifest", str(manifest),
                "--remote", "origin", cwd=working)
    assert proc.returncode == 0, proc.stderr


def test_verify_remote_mismatch(tmp_path):
    working, _commit_sha, tag = _make_bare_remote(tmp_path)
    # manifest claims a different commit than what is actually on the remote
    manifest = _write_manifest(
        tmp_path / "m.json", SHA_F, "t" * 40,
        version=tag, refs=["refs/heads/main", f"refs/tags/{tag}"],
    )
    proc = _run("verify-remote", "--manifest", str(manifest),
                "--remote", "origin", cwd=working)
    assert proc.returncode != 0
    assert "DIFF" in proc.stderr
