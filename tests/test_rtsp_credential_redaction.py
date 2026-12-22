"""R-062 regression: RTSP credentials must never appear in tool responses.

The 2026-11-02 live leak: MCP ``list_cameras`` returned ``rtsp_url`` with the
embedded ``admin:password`` fully visible — only the LAN IP was masked. The
camera password is URL-encoded, i.e. byte-for-byte the real credential, and it
was readable by every MCP/API token holder (harness, workers, any board
consumer). Same exposure class as the 2026-10-20 creds incident.

This test pins the fix at three layers:

  1. ``infra.farm_api.cameras._redact_url`` — the primary fix. Strips URL
     userinfo (user:pass) to ``***`` AND redacts 192.168.x.x LAN IPs.
  2. ``infra.mcp_server._sanitize_response`` — the adapter backstop. Strips
     userinfo from every string in any tool response, recursively, so no tool
     (get_camera_health, any future tool) can ever emit a credential.
  3. The real response path — ``list_cameras()`` / ``get_camera_health()``
     return no credential: no real ``://user:pass@`` userinfo, no ``admin:``
     pattern, no sentinel password, no LAN IP.

Sentinel credentials are distinctive (never real camera creds) so any leak is
trivially detectable. The full-path E2E test follows the established
test_farm_api_cameras_e2e pattern (temp creds file + env + module re-import).
"""

from __future__ import annotations

import os
import re
import sys
import textwrap
from pathlib import Path

import pytest

from infra.farm_api import cameras
from infra.farm_api.cameras import _redact_url
from infra.mcp_server import _redact_url_userinfo, _sanitize_response


# --------------------------------------------------------------------------- #
# Sentinel credentials + leak signature
# --------------------------------------------------------------------------- #

# Distinctive so any leak is obvious. One carries a literal @ in the password
# to exercise the "last @" redaction edge; the other is plain.
_SENTINEL_USER = "admin"
_SENTINEL_PASS = "s3cretP@ssw0rd"   # literal @ — worst case
_SENTINEL_PASS_PLAIN = "s3cretPlain"

# A '://' URL whose userinfo is a REAL credential (at least one alphanumeric
# char) — i.e. a leak. Deliberately does NOT match the ``***@`` redaction
# marker, so an already-redacted URL is not flagged.
_CRED_PATTERN = re.compile(r"://[^\s/@]*[A-Za-z0-9][^\s/@]*@")


def _assert_no_credential(blob: str) -> None:
    """Assert a serialized tool response carries no credential."""
    assert _SENTINEL_PASS not in blob, f"sentinel password leaked: {blob!r}"
    assert _SENTINEL_PASS_PLAIN not in blob, f"sentinel password leaked: {blob!r}"
    assert f"{_SENTINEL_USER}:" not in blob, f"'admin:' pattern leaked: {blob!r}"
    assert "admin:" not in blob, f"'admin:' pattern leaked: {blob!r}"
    assert _CRED_PATTERN.search(blob) is None, f"real userinfo leaked: {blob!r}"


# --------------------------------------------------------------------------- #
# 1. _redact_url — primary fix (resource layer)
# --------------------------------------------------------------------------- #

def test_redact_url_strips_userinfo_and_lan_ip():
    url = f"rtsp://{_SENTINEL_USER}:{_SENTINEL_PASS}@192.168.1.5:554/stream1"
    out = _redact_url(url)
    assert out == "rtsp://***@[REDACTED-LAN-IP]:554/stream1"
    _assert_no_credential(out)
    assert "192.168." not in out


def test_redact_url_literal_at_in_password():
    """A password containing a literal @ is still fully covered (last @)."""
    out = _redact_url("rtsp://user:pa@ss@10.0.0.1:554/")
    assert out == "rtsp://***@10.0.0.1:554/"
    assert "pa@ss" not in out
    assert "user" not in out


def test_redact_url_no_userinfo_only_ip():
    out = _redact_url("rtsp://192.168.1.5:554/stream1")
    assert out == "rtsp://[REDACTED-LAN-IP]:554/stream1"


def test_redact_url_encoded_scheme():
    """Some env writers URL-encode the scheme; decode-then-redact is safe."""
    out = _redact_url("rtsp%3A%2F%2Fadmin:pass%40192.168.1.5:554")
    assert out.startswith("rtsp://***@")
    assert "admin" not in out
    assert "pass" not in out
    assert "192.168." not in out


def test_redact_url_non_url_passthrough():
    assert _redact_url("not-a-url") == "not-a-url"
    assert _redact_url("") == ""
    assert _redact_url("frame_0001.jpg") == "frame_0001.jpg"


def test_redact_url_public_ip_not_ip_redacted_but_userinfo_stripped():
    """Public (non-192.168) host: IP is left, but userinfo is still stripped."""
    out = _redact_url(f"rtsp://{_SENTINEL_USER}:{_SENTINEL_PASS_PLAIN}@203.0.113.9:554/")
    assert out == "rtsp://***@203.0.113.9:554/"
    _assert_no_credential(out)


# --------------------------------------------------------------------------- #
# 2. _sanitize_response / _redact_url_userinfo — MCP adapter backstop
# --------------------------------------------------------------------------- #

def test_sanitize_string_strips_userinfo():
    out = _redact_url_userinfo(
        f"rtsp://{_SENTINEL_USER}:{_SENTINEL_PASS}@192.168.1.5:554/stream1"
    )
    assert out == "rtsp://***@192.168.1.5:554/stream1"
    _assert_no_credential(out)


def test_sanitize_idempotent_on_redacted():
    redacted = "rtsp://***@[REDACTED-LAN-IP]:554/stream1"
    assert _redact_url_userinfo(redacted) == redacted


def test_sanitize_leaves_non_url_and_no_userinfo_alone():
    assert _redact_url_userinfo("see https://example.com for docs") == \
        "see https://example.com for docs"
    assert _redact_url_userinfo("rtsp://host:554/stream") == "rtsp://host:554/stream"
    assert _redact_url_userinfo("no-scheme-here") == "no-scheme-here"
    assert _redact_url_userinfo("") == ""


def test_sanitize_response_recursive_nested():
    obj = {
        "ok": True,
        "data": [
            {"rtsp_url_redacted": f"rtsp://{_SENTINEL_USER}:{_SENTINEL_PASS}@192.168.1.5:554/s"},
            {"rtsp_url_redacted": "rtsp://***@[REDACTED-LAN-IP]:554/s"},
        ],
        "count": 2,
        "path": None,
    }
    out = _sanitize_response(obj)
    blob = str(out)
    _assert_no_credential(blob)
    # Non-string / non-URL values pass through unchanged.
    assert out["count"] == 2
    assert out["path"] is None
    assert out["data"][1]["rtsp_url_redacted"] == "rtsp://***@[REDACTED-LAN-IP]:554/s"
    # The already-redacted entry is untouched (idempotent).
    assert out["data"][0]["rtsp_url_redacted"] == "rtsp://***@192.168.1.5:554/s"


# --------------------------------------------------------------------------- #
# 3. Real response path — list_cameras() / get_camera_health()
# --------------------------------------------------------------------------- #

def _fake_creds_with_sentinels() -> dict:
    return {
        "front": {
            "name": "front",
            "prefix": "FRONT",
            "ip": "192.168.1.5",
            "rtsp_url": f"rtsp://{_SENTINEL_USER}:{_SENTINEL_PASS}@192.168.1.5:554/stream1",
            "username": _SENTINEL_USER,
            "password": _SENTINEL_PASS,
        },
        "back": {
            "name": "back",
            "prefix": "BACK",
            "ip": "192.168.1.6",
            "rtsp_url": f"rtsp://{_SENTINEL_USER}:{_SENTINEL_PASS_PLAIN}@192.168.1.6:554/stream1",
            "username": _SENTINEL_USER,
            "password": _SENTINEL_PASS_PLAIN,
        },
    }


def test_list_cameras_returns_no_credential(monkeypatch):
    monkeypatch.setattr(cameras, "get_all_cameras", _fake_creds_with_sentinels)
    result = cameras.list_cameras()
    assert len(result) == 2
    blob = str(result)
    _assert_no_credential(blob)
    assert "192.168." not in blob
    assert "[REDACTED-LAN-IP]" in blob
    # The redaction marker is present (proof redaction ran).
    assert "rtsp://***@" in blob


def test_get_camera_health_returns_no_credential(monkeypatch):
    monkeypatch.setattr(cameras, "get_camera", lambda cid: _fake_creds_with_sentinels()[
        "front" if cid.upper() == "FRONT" else "back"
    ])
    result = cameras.get_camera_health("FRONT")
    assert result is not None
    blob = str(result)
    _assert_no_credential(blob)


def test_mcp_wrap_backstop_strips_creds_from_any_tool():
    """Even if a resource returns a cred-bearing URL, the adapter strips it."""
    from infra.mcp_server import _ToolRegistry

    reg = _ToolRegistry("test-box")

    def _leaky_tool() -> dict:
        return {
            "ok": True,
            "data": [
                {"rtsp_url_redacted": f"rtsp://{_SENTINEL_USER}:{_SENTINEL_PASS}@192.168.1.5:554/s"},
            ],
        }

    out = reg._wrap(_leaky_tool)
    assert out is not None
    blob = str(out)
    _assert_no_credential(blob)
    assert out["box_id"] == "test-box"


# --------------------------------------------------------------------------- #
# 4. Full-path E2E — real camera-creds.env parse -> list_cameras()
# --------------------------------------------------------------------------- #

# Distinctive sentinel password in the creds file (never a real camera cred).
_E2E_PASS = "s3cretE2e@Passw0rd"

_E2E_CREDS = textwrap.dedent(f"""\
# R-062 regression creds (RFC 5737 reserved IPs — safe for any network)
FRONT_IP=192.0.2.10
FRONT_RTSP_URL=rtsp://{_SENTINEL_USER}:{_E2E_PASS}@192.0.2.10:554/stream
BACK_IP=192.0.2.11
BACK_RTSP_URL=rtsp://{_SENTINEL_USER}:{_E2E_PASS}@192.0.2.11:554/stream
""")


@pytest.fixture()
def _r062_e2e_env(tmp_path: Path):
    """Temp camera-creds.env with sentinel creds; re-import infra modules."""
    creds_file = tmp_path / "camera-creds.env"
    creds_file.write_text(_E2E_CREDS)

    frames_dir = tmp_path / "data" / "frames" / "FRONT" / "test-alert"
    frames_dir.mkdir(parents=True)
    (frames_dir / "frame_001.png").write_bytes(b"fake png")

    old_creds = os.environ.get("FARM_CAMERA_CREDS_FILE")
    old_data = os.environ.get("FARMSURV_DATA_DIR")
    os.environ["FARM_CAMERA_CREDS_FILE"] = str(creds_file)
    os.environ["FARMSURV_DATA_DIR"] = str(tmp_path / "data")

    for mod_name in list(sys.modules.keys()):
        if mod_name == "infra" or mod_name.startswith("infra."):
            del sys.modules[mod_name]

    yield tmp_path

    if old_creds is not None:
        os.environ["FARM_CAMERA_CREDS_FILE"] = old_creds
    else:
        os.environ.pop("FARM_CAMERA_CREDS_FILE", None)
    if old_data is not None:
        os.environ["FARMSURV_DATA_DIR"] = old_data
    else:
        os.environ.pop("FARMSURV_DATA_DIR", None)
    for mod_name in list(sys.modules.keys()):
        if mod_name == "infra" or mod_name.startswith("infra."):
            del sys.modules[mod_name]


def test_e2e_list_cameras_full_path_no_credential(_r062_e2e_env):
    """The real parse->redact path: no sentinel password / admin: / LAN IP leaks."""
    from infra.farm_api.cameras import list_cameras

    cams = list_cameras()
    assert len(cams) == 2
    for cam in cams:
        assert _E2E_PASS not in cam.rtsp_url_redacted
        assert f"{_SENTINEL_USER}:" not in cam.rtsp_url_redacted
        assert "admin:" not in cam.rtsp_url_redacted
        assert _CRED_PATTERN.search(cam.rtsp_url_redacted) is None
        # 192.0.2.x is NOT a 192.168.x.x LAN IP, so it is intentionally left
        # (only userinfo is the R-062 target); assert the marker is present.
        assert cam.rtsp_url_redacted.startswith("rtsp://***@")


def test_e2e_get_camera_health_full_path_no_credential(_r062_e2e_env):
    from infra.farm_api.cameras import get_camera_health

    result = get_camera_health("FRONT")
    assert result is not None
    blob = str(result)
    assert _E2E_PASS not in blob
    assert "admin:" not in blob
    assert _CRED_PATTERN.search(blob) is None
