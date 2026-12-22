"""Tests for runtime-hygiene fixes in infra/quick_classifier.py (US-123).

Pinned tests:
  - test_gitignore_covers_runtime_data_files
  - test_ort_session_options_intra_op_threads
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

import infra.quick_classifier as qc

_REPO_ROOT = Path(__file__).resolve().parents[1]

_RUNTIME_DATA_IGNORES = [
    "data/crash_metrics.json",
    "data/known/people/samples/",
    "data/live_snapshots/",
    "data/mem_metrics.csv",
]


class TestGitignoreRuntimeData:
    """Runtime listener data files must be ignored by git."""

    def test_gitignore_covers_runtime_data_files(self):
        """git check-ignore must match all four runtime data paths."""
        text = (_REPO_ROOT / ".gitignore").read_text(encoding="utf-8")
        for entry in _RUNTIME_DATA_IGNORES:
            assert entry in text, f".gitignore missing literal entry {entry!r}"

        probe_paths = [
            "data/crash_metrics.json",
            "data/known/people/samples/sample.jpg",
            "data/live_snapshots/live.jpg",
            "data/mem_metrics.csv",
        ]
        for path in probe_paths:
            res = subprocess.run(
                ["git", "-C", str(_REPO_ROOT), "check-ignore", "-q", path],
                capture_output=True,
                text=True,
                check=False,
            )
            assert res.returncode == 0, f"git check-ignore did not match {path!r}"


class TestOrtSessionOptions:
    """ORT session must cap intra-op threads from FARMSURV_ORT_INTRA_OP_THREADS."""

    def _build(self, monkeypatch, tmp_path, env_value: str | None):
        """Construct QuickClassifier with a fake InferenceSession capture."""
        import onnxruntime as ort

        model = tmp_path / "dummy.onnx"
        model.write_bytes(b"\x00")
        captured: dict = {}

        class _FakeSession:
            def __init__(self, path, sess_options=None, providers=None):
                captured["sess_options"] = sess_options
                captured["providers"] = providers

            def get_inputs(self):
                return [type("I", (), {"name": "images"})()]

            def get_outputs(self):
                return [type("O", (), {"name": "output0"})()]

        monkeypatch.setattr(qc.ort, "InferenceSession", _FakeSession)
        if env_value is None:
            monkeypatch.delenv("FARMSURV_ORT_INTRA_OP_THREADS", raising=False)
        else:
            monkeypatch.setenv("FARMSURV_ORT_INTRA_OP_THREADS", env_value)
        qc.QuickClassifier(model_path=str(model))
        assert isinstance(captured["sess_options"], ort.SessionOptions)
        return captured

    def test_ort_session_options_intra_op_threads(self, monkeypatch, tmp_path):
        """Env value drives intra_op_num_threads; default 2, min clamp 1."""
        # explicit env value
        captured = self._build(monkeypatch, tmp_path, "4")
        assert captured["sess_options"].intra_op_num_threads == 4
        # providers unchanged (CoreML preferred when available, CPU fallback)
        assert "CoreMLExecutionProvider" in captured["providers"] or captured[
            "providers"
        ] == ["CPUExecutionProvider"]

        # default when env unset
        captured = self._build(monkeypatch, tmp_path, None)
        assert captured["sess_options"].intra_op_num_threads == 2

        # minimum clamp: 0 and negative values become 1
        captured = self._build(monkeypatch, tmp_path, "0")
        assert captured["sess_options"].intra_op_num_threads == 1
        captured = self._build(monkeypatch, tmp_path, "-5")
        assert captured["sess_options"].intra_op_num_threads == 1

        # invalid value falls back to default 2
        captured = self._build(monkeypatch, tmp_path, "not-a-number")
        assert captured["sess_options"].intra_op_num_threads == 2


@pytest.mark.parametrize("value,expected", [("8", 8), ("1", 1), ("2", 2)])
def test_ort_intra_op_helper_reads_env(monkeypatch, value, expected):
    """_ort_intra_op_threads reads the env var fresh at call time."""
    monkeypatch.setenv("FARMSURV_ORT_INTRA_OP_THREADS", value)
    assert qc._ort_intra_op_threads() == expected
