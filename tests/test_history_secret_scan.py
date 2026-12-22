"""tests for scripts/check_no_secrets_in_history.py public-default exemption.

A live env value that appears verbatim in a tracked *.env.example blob is a
published default, not a secret. A real secret literal not present in any
*.env.example blob must still block the scan.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCANNER = ROOT / "scripts" / "check_no_secrets_in_history.py"


def _run_scanner(repo: Path, *refs: str) -> subprocess.CompletedProcess[str]:
    cmd = [sys.executable, str(SCANNER)] + list(refs or ["HEAD"])
    return subprocess.run(cmd, capture_output=True, text=True, cwd=str(repo), check=False)


def _init_test_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "README.md").write_text("# test repo\n")
    subprocess.run(["git", "init"], cwd=str(repo), capture_output=True, check=True)
    subprocess.run(
        ["git", "config", "user.email", "test@test.com"],
        cwd=str(repo), capture_output=True, check=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test"],
        cwd=str(repo), capture_output=True, check=True,
    )
    return repo


def _commit(repo: Path, files: dict[str, str], msg: str) -> None:
    for name, content in files.items():
        (repo / name).write_text(content)
    subprocess.run(
        ["git", "add", "--"] + list(files), cwd=str(repo), capture_output=True, check=True,
    )
    subprocess.run(
        ["git", "commit", "-m", msg], cwd=str(repo), capture_output=True, check=True,
    )


def test_public_example_value_not_flagged_as_secret(tmp_path: Path):
    """A live env value present in a tracked *.env.example blob is not a secret."""
    repo = _init_test_repo(tmp_path)
    value = "distant far away horizon"
    # tracked public template carrying the same default value
    _commit(repo, {".env.example": f'FARMSURV_DISTANT_KEYWORDS="{value}"\n'}, "init")
    # live env (untracked working-tree file the scanner loads; never committed)
    (repo / ".env").write_text(f'FARMSURV_DISTANT_KEYWORDS="{value}"\n')

    result = _run_scanner(repo)
    assert result.returncode == 0, (
        f"Expected exit 0 (public default exempt), got {result.returncode}. "
        f"stdout: {result.stdout[:500]}"
    )
    assert "clean" in result.stdout.lower()


def test_real_secret_value_still_flagged(tmp_path: Path):
    """A real secret literal not in any .env.example blob still blocks."""
    repo = _init_test_repo(tmp_path)
    secret = "supersecret_token_value_987654"
    (repo / ".env").write_text(f"FARMSURV_FRONT_TOKEN={secret}\n")
    _commit(repo, {"leak.txt": f"token={secret}\n"}, "init")

    result = _run_scanner(repo)
    assert result.returncode == 1, (
        f"Expected exit 1 (real secret flagged), got {result.returncode}. "
        f"stdout: {result.stdout[:500]}"
    )
    assert "FARMSURV_FRONT_TOKEN" in result.stdout
    assert secret not in result.stdout
