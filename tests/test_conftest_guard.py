"""test_conftest_guard.py — regression tests for the infra.* pollution guard
in tests/conftest.py::_restore_infra_modules (R-107f).

Pins the per-test module-identity semantics documented in the guard's
docstring:

1. infra* modules NOT in the per-test snapshot (never imported at
   collection time, e.g. infra.frame_capture) are FRESH per test, and every
   import path (package attribute, dotted import, sys.modules) resolves to
   the same object within a single test.
2. infra* modules PRESENT in the snapshot (e.g. infra.paths) are restored
   verbatim after a test that swaps them, and the parent-package attribute
   is re-synced to the restored object.

NOTE: do NOT import infra.frame_capture (or any other snapshot-absent infra
submodule) at module level in this file — that would put it in every
per-test snapshot and silently switch it to stable semantics. infra.paths IS
imported at module level on purpose: it makes the snapshot-present restore
behavior testable in both isolated and full-suite runs.
"""

from __future__ import annotations

import importlib
import sys

import infra.paths  # noqa: F401  (snapshot-present in every test, both modes)

# Cross-test handoff (pytest runs the tests in a file in definition order).
_seen_frame_capture: list = []
_paths: dict = {}


def test_frame_capture_paths_agree_within_test():
    """All import paths observe ONE module object within a single test.

    Catches the pre-R-107f trap: the package-attribute path
    (`from infra import frame_capture`) returned a previous test's stale
    module while the sys.modules path got a fresh one.
    """
    import infra

    from infra import frame_capture as fc_attr
    import infra.frame_capture as fc_dotted  # isort: skip

    fc_sys = sys.modules["infra.frame_capture"]
    assert fc_attr is fc_dotted
    assert fc_attr is fc_sys
    assert getattr(infra, "frame_capture", None) is fc_sys
    _seen_frame_capture.append(fc_sys)


def test_frame_capture_fresh_per_test():
    """A second test observes a FRESH module object (fresh-per-test semantics).

    infra.frame_capture is absent from every per-test snapshot, so the guard
    removes it from sys.modules (and clears the stale package attribute) on
    each teardown: consecutive tests must see different objects, and within
    this test every import path must agree on the new one.
    """
    import infra

    from infra import frame_capture as fc_attr
    import infra.frame_capture as fc_dotted  # isort: skip

    fc_sys = sys.modules["infra.frame_capture"]
    assert fc_attr is fc_dotted
    assert fc_attr is fc_sys
    assert getattr(infra, "frame_capture", None) is fc_sys
    assert _seen_frame_capture, "an earlier test must have imported frame_capture"
    assert all(fc_sys is not prev for prev in _seen_frame_capture), (
        "infra.frame_capture must be FRESH per test (see guard docstring)"
    )
    _seen_frame_capture.append(fc_sys)


def test_paths_swap_leaves_no_trace():
    """Swap infra.paths via delete + re-import (the env-re-read pattern)."""
    original = sys.modules["infra.paths"]
    assert original is not None
    del sys.modules["infra.paths"]
    swapped = importlib.import_module("infra.paths")
    assert swapped is not original
    _paths["original"] = original
    _paths["swapped"] = swapped


def test_paths_restored_verbatim_and_attribute_resynced():
    """After the swap test, sys.modules, importlib, and the package
    attribute all hold the original snapshot object again."""
    import infra

    original = _paths["original"]
    swapped = _paths["swapped"]
    assert original is not None and swapped is not None
    current = sys.modules.get("infra.paths")
    assert current is original, (
        "guard must restore the snapshot-present module verbatim"
    )
    assert current is not swapped
    assert importlib.import_module("infra.paths") is original
    assert getattr(infra, "paths", None) is original
