"""test_bind_retry_e2e -- E2E tests for the API/MCP cold-boot bind retry.

Bug class covered (2026-12-08 incident, root cause verified 2026-12-14):
on a cold boot the listener starts ~17s after power-on, before tailscaled
has assigned the host's 100.x address. The API (:8092) and MCP (:8091)
server threads raised OSError [Errno 49] Can't assign requested address
at bind and DIED -- no retry. Both ports stayed unbound for 6 days while
the LAN alert pipeline (:8090) stayed healthy, so the outage was invisible
to every operator surface.

Fix under test: _start_server() in infra/api_server.py and
infra/mcp_server.py retries the bind with a capped backoff schedule
(FARMSURV_BIND_RETRY_SCHEDULE_S, default 5/10/30/60s, last value caps),
re-resolving the bind address on every attempt after the first (net_bind
TAILNET_BIND is captured at import time and would otherwise stay stale at
the fallback address forever), and logs {event: 'api_bind_retry' /
'mcp_bind_retry'} per attempt. The server thread never dies.

Tests (each produces a verifiable artifact):
    1. Bind raises OSError N times then succeeds -> retry-then-bound,
       thread alive, retry logs emitted, bind address re-resolved.
    2. Immediate-success path -> one attempt, zero retry logs.
    3. Daemon-level E2E: real listener.daemon subprocess with the API port
       squatted by a dummy listener, released after the first retry log
       line appears -> binds once free, daemon alive, healthz 200,
       retry lines in logs/daemon.log scoped to the test port.
    4. Daemon-level normal boot: first-attempt bind, zero retry logs.

RUNS: pytest tests/test_bind_retry_e2e.py
      (slow daemon-spawn tests: pytest tests/test_bind_retry_e2e.py -m slow)
"""

from __future__ import annotations

import json
import logging
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

_WORKSPACE = str(Path(__file__).resolve().parents[1])
_LOG_FILE = os.path.join(_WORKSPACE, "logs", "daemon.log")

_TEST_TOKEN = "***" * 40  # 40 chars, over the 32-char minimum
# Addresses used to simulate the cold-boot tailnet race. Both are
# documented SAMPLE_CGNAT_HOSTS placeholders from scripts/check_no_private_data.py
# (exempt from the tailnet-host-IP scanner): 100.64.0.2 is net_bind's
# documented fallback when tailscaled has not assigned an address yet;
# 100.64.0.5 stands in for the host tailnet address that "appears" later.
# Do not replace these with concrete CGNAT octets -- the privacy scanner
# flags any non-placeholder 100.64.0.0/10 host IP as a real-tailnet leak.
_FALLBACK_IP = "100.64.0.2"
_TAILNET_IP = "100.64.0.5"


def _free_port() -> int:
    """Return an unused ephemeral port (binds then releases)."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def _healthz(port: int) -> dict:
    """GET /healthz on 127.0.0.1:<port> and return parsed JSON."""
    url = f"http://127.0.0.1:{port}/healthz"
    with urllib.request.urlopen(url, timeout=5) as resp:
        assert resp.status == 200
        return json.loads(resp.read().decode())


def _wait_for_port(port: int, timeout_s: float) -> bool:
    """Poll until a TCP connect to 127.0.0.1:<port> succeeds."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(1)
        try:
            if sock.connect_ex(("127.0.0.1", port)) == 0:
                return True
        except OSError:
            pass
        finally:
            sock.close()
        time.sleep(0.25)
    return False


def _log_lines_containing(needle: str) -> list[str]:
    """Return daemon.log lines containing needle (empty file-safe)."""
    if not os.path.exists(_LOG_FILE):
        return []
    with open(_LOG_FILE, "r", errors="replace") as f:
        return [line for line in f if needle in line]


# ---------------------------------------------------------------------------
# In-process: the real _start_server() retry loop, fake OS boundary
# ---------------------------------------------------------------------------


class _FakeServer:
    """Stand-in for _ThreadingHTTPServer.

    Raises OSError(errno=49) for the first `fail_times` constructions
    (simulating the tailnet address not yet assigned), then succeeds.
    Records every (address, port) it was asked to bind.
    """

    def __init__(self, fail_times: int = 0):
        self.fail_times = fail_times
        self.attempts: list[tuple[str, int]] = []
        self._n = 0

    def __call__(self, addr_port, handler):
        self._n += 1
        self.attempts.append((addr_port[0], addr_port[1]))
        if self._n <= self.fail_times:
            raise OSError(49, "Can't assign requested address")
        return object()  # sentinel "server" instance


@pytest.fixture
def api_env(monkeypatch):
    """Point infra.api_server at test config via its module constants.

    The module reads FARMSURV_API_* at import time; tests monkeypatch the
    constants directly so no module reload is needed. Token validation
    reads the env var lazily, so it is set through monkeypatch.setenv.
    """
    import infra.api_server as api

    monkeypatch.setattr(api, "_API_ENABLED", True)
    monkeypatch.setattr(api, "_API_BIND_MODE", "tailnet-only")
    monkeypatch.setattr(api, "_API_PORT", _free_port())
    monkeypatch.setenv("FARMSURV_API_TOKEN", _TEST_TOKEN)
    monkeypatch.setenv("FARMSURV_BIND_RETRY_SCHEDULE_S", "0.01,0.01,0.01")
    return api


@pytest.fixture
def mcp_env(monkeypatch):
    """Point infra.mcp_server at test config via its module constants."""
    import infra.mcp_server as mcp

    monkeypatch.setattr(mcp, "_MCP_ENABLED", True)
    monkeypatch.setattr(mcp, "_MCP_BIND_MODE", "tailnet-only")
    monkeypatch.setattr(mcp, "_MCP_PORT", _free_port())
    monkeypatch.setenv("FARMSURV_MCP_TOKEN", _TEST_TOKEN)
    monkeypatch.setenv("FARMSURV_BIND_RETRY_SCHEDULE_S", "0.01,0.01,0.01")
    return mcp


class TestApiBindRetryInProcess:
    """_start_server() retry loop, real function, fake bind boundary."""

    def test_retry_then_bound_when_address_appears(self, api_env, monkeypatch, caplog):
        """OSError x2 then success: binds on attempt 3 with the re-resolved
        address, thread completes, retry logs emitted, attempts re-resolved.

        Simulates the cold boot: the import-time TAILNET_BIND is the stale
        fallback (100.64.0.2); _resolve_tailnet_ip keeps returning the
        fallback until the tailnet address appears, then returns
        100.64.0.5. The fake server refuses the first two binds (the
        address is not assigned yet) and accepts the third.
        """
        from infra import net_bind

        # Fresh-resolution sequence: tailscale still down after attempt 1,
        # address appeared after attempt 2. (The first attempt binds the
        # import-time TAILNET_BIND constant, which the fixture pins to the
        # fallback; the two fresh calls below are what the retry loop makes.)
        resolved = iter([_FALLBACK_IP, _TAILNET_IP])
        monkeypatch.setattr(net_bind, "TAILNET_BIND", _FALLBACK_IP)
        monkeypatch.setattr(
            net_bind, "_resolve_tailnet_ip", lambda: next(resolved)
        )
        fake = _FakeServer(fail_times=2)
        monkeypatch.setattr(api_env, "_ThreadingHTTPServer", fake)

        result: dict = {}

        def _run():
            result["server"] = api_env._start_server()

        caplog.set_level(logging.WARNING, logger="infra.api_server")
        thread = threading.Thread(target=_run, name="api-bind-test")
        thread.start()
        thread.join(timeout=15)

        assert not thread.is_alive(), "_start_server() did not complete"
        assert result.get("server") is not None, "no server returned"
        # Three attempts: fallback, fallback, then the address that appeared.
        assert [addr for addr, _ in fake.attempts] == [
            _FALLBACK_IP,
            _FALLBACK_IP,
            _TAILNET_IP,
        ], f"bind address was not re-resolved per attempt: {fake.attempts}"
        retry_lines = [
            r for r in caplog.messages if "api_bind_retry" in str(r)
        ]
        assert len(retry_lines) == 2, (
            f"expected 2 api_bind_retry log lines, got {caplog.messages}"
        )
        assert "attempt=1" in str(retry_lines[0])
        assert "attempt=2" in str(retry_lines[1])

    def test_normal_boot_single_attempt_zero_retries(self, api_env, monkeypatch, caplog):
        """Immediate-success path: one bind attempt, zero retry logs."""
        from infra import net_bind

        monkeypatch.setattr(net_bind, "TAILNET_BIND", _TAILNET_IP)
        fake = _FakeServer(fail_times=0)
        monkeypatch.setattr(api_env, "_ThreadingHTTPServer", fake)

        result: dict = {}

        def _run():
            result["server"] = api_env._start_server()

        caplog.set_level(logging.WARNING, logger="infra.api_server")
        thread = threading.Thread(target=_run, name="api-bind-test")
        thread.start()
        thread.join(timeout=15)

        assert not thread.is_alive()
        assert result.get("server") is not None
        assert len(fake.attempts) == 1, f"expected 1 attempt, got {fake.attempts}"
        assert fake.attempts[0][0] == _TAILNET_IP
        retry_lines = [
            r for r in caplog.messages if "api_bind_retry" in str(r)
        ]
        assert retry_lines == [], f"unexpected retry logs: {retry_lines}"

    def test_bind_retry_schedule_env_parsed(self, api_env, monkeypatch):
        """FARMSURV_BIND_RETRY_SCHEDULE_S drives the backoff schedule;
        malformed values fall back to the 5/10/30/60 default."""
        monkeypatch.setenv("FARMSURV_BIND_RETRY_SCHEDULE_S", "1,2,3")
        assert api_env._bind_retry_schedule() == (1.0, 2.0, 3.0)
        monkeypatch.setenv("FARMSURV_BIND_RETRY_SCHEDULE_S", "not,numbers")
        assert api_env._bind_retry_schedule() == (5.0, 10.0, 30.0, 60.0)
        monkeypatch.setenv("FARMSURV_BIND_RETRY_SCHEDULE_S", "")
        assert api_env._bind_retry_schedule() == (5.0, 10.0, 30.0, 60.0)


class TestMcpBindRetryInProcess:
    """Mirror of the API in-process tests for infra.mcp_server."""

    def test_retry_then_bound_when_address_appears(self, mcp_env, monkeypatch, caplog):
        """OSError x2 then success via mcp_bind_retry logs."""
        from infra import net_bind

        # Same fresh-resolution sequence as the API test: fallback while
        # tailscale is down, then the address that appears.
        resolved = iter([_FALLBACK_IP, _TAILNET_IP])
        monkeypatch.setattr(net_bind, "TAILNET_BIND", _FALLBACK_IP)
        monkeypatch.setattr(
            net_bind, "_resolve_tailnet_ip", lambda: next(resolved)
        )
        fake = _FakeServer(fail_times=2)
        monkeypatch.setattr(mcp_env, "_ThreadingHTTPServer", fake)

        result: dict = {}

        def _run():
            result["server"] = mcp_env._start_server()

        caplog.set_level(logging.WARNING, logger="infra.mcp_server")
        thread = threading.Thread(target=_run, name="mcp-bind-test")
        thread.start()
        thread.join(timeout=15)

        assert not thread.is_alive(), "_start_server() did not complete"
        assert result.get("server") is not None, "no server returned"
        assert [addr for addr, _ in fake.attempts] == [
            _FALLBACK_IP,
            _FALLBACK_IP,
            _TAILNET_IP,
        ], f"bind address was not re-resolved per attempt: {fake.attempts}"
        retry_lines = [
            r for r in caplog.messages if "mcp_bind_retry" in str(r)
        ]
        assert len(retry_lines) == 2, (
            f"expected 2 mcp_bind_retry log lines, got {caplog.messages}"
        )

    def test_normal_boot_single_attempt_zero_retries(self, mcp_env, monkeypatch, caplog):
        """Immediate-success path: one bind attempt, zero retry logs."""
        from infra import net_bind

        monkeypatch.setattr(net_bind, "TAILNET_BIND", _TAILNET_IP)
        fake = _FakeServer(fail_times=0)
        monkeypatch.setattr(mcp_env, "_ThreadingHTTPServer", fake)

        result: dict = {}

        def _run():
            result["server"] = mcp_env._start_server()

        caplog.set_level(logging.WARNING, logger="infra.mcp_server")
        thread = threading.Thread(target=_run, name="mcp-bind-test")
        thread.start()
        thread.join(timeout=15)

        assert not thread.is_alive()
        assert result.get("server") is not None
        assert len(fake.attempts) == 1, f"expected 1 attempt, got {fake.attempts}"
        retry_lines = [
            r for r in caplog.messages if "mcp_bind_retry" in str(r)
        ]
        assert retry_lines == [], f"unexpected retry logs: {retry_lines}"


# ---------------------------------------------------------------------------
# Daemon-level E2E: real listener.daemon subprocess, real bind path
# ---------------------------------------------------------------------------


def _build_daemon_env(api_port: int, mcp_enabled: str = "0") -> dict:
    """Env for spawning listener.daemon with API enabled on a test port.

    MCP is disabled by default so the test daemon does not race the
    production listener for :8091. The schedule is 1s so retries are
    observable within the test window.
    """
    env = os.environ.copy()
    env["FARMSURV_API_ENABLED"] = "1"
    env["FARMSURV_API_TOKEN"] = _TEST_TOKEN
    env["FARMSURV_API_BIND"] = "127.0.0.1"
    env["FARMSURV_API_PORT"] = str(api_port)
    env["FARMSURV_MCP_ENABLED"] = mcp_enabled
    env["FARMSURV_BIND_RETRY_SCHEDULE_S"] = "1"
    env["FARMSURV_BOX_ID"] = "test-box-bind-retry"
    env["LISTEN_HOST"] = "127.0.0.1"
    env["LISTEN_PORT"] = "0"
    env.pop("TELEGRAM_BOT_TOKEN", None)
    env.pop("TELEGRAM_HOME_CHAT_ID", None)
    env.pop("VISION_LLM_URL", None)
    return env


@pytest.mark.slow
class TestDaemonBindRetryE2E:
    """Real daemon subprocess: bind fails while the port is squatted,
    retries are logged, the bind succeeds once the port is free, and the
    daemon stays alive throughout."""

    def test_retry_then_bound_through_real_daemon(self):
        api_port = _free_port()

        # Squat the API port so the daemon's first bind attempt fails with
        # EADDRINUSE (an OSError, same retry path as the tailnet Errno 49).
        squatter = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        squatter.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        squatter.bind(("127.0.0.1", api_port))
        squatter.listen(1)

        proc = subprocess.Popen(
            [sys.executable, "-m", "listener.daemon"],
            cwd=_WORKSPACE,
            env=_build_daemon_env(api_port),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        try:
            # Wait for the first retry log line scoped to the test port.
            needle = "'api_bind_retry'"
            retry_seen = False
            deadline = time.monotonic() + 60
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    output = proc.stdout.read().decode() if proc.stdout else ""
                    pytest.fail(
                        f"daemon died before retrying bind. Output:\n{output[:2000]}"
                    )
                lines = _log_lines_containing(needle)
                port_lines = [l for l in lines if f"port={api_port}" in l]
                if port_lines:
                    retry_seen = True
                    break
                time.sleep(0.5)

            assert retry_seen, (
                "no api_bind_retry log line for the test port within 60s"
            )

            # Release the port; the next retry attempt must bind.
            squatter.close()

            assert _wait_for_port(api_port, timeout_s=30), (
                f"API server did not bind on port {api_port} after the "
                "squatter released it"
            )
            assert proc.poll() is None, "daemon died after binding"

            data = _healthz(api_port)
            assert data["ok"] is True
            assert data["box_id"] == "test-box-bind-retry"
            assert data["api_enabled"] is True
        finally:
            try:
                squatter.close()
            except OSError:
                pass
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)

    def test_normal_boot_first_attempt_zero_retries(self):
        """Normal boot: the API server binds on the first attempt with no
        retry log lines for the test port."""
        api_port = _free_port()

        proc = subprocess.Popen(
            [sys.executable, "-m", "listener.daemon"],
            cwd=_WORKSPACE,
            env=_build_daemon_env(api_port),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        try:
            assert _wait_for_port(api_port, timeout_s=60), (
                f"API server never bound on port {api_port}"
            )
            assert proc.poll() is None, "daemon died after binding"

            data = _healthz(api_port)
            assert data["ok"] is True

            time.sleep(2)  # let any (unexpected) retry line land
            retry_lines = [
                l for l in _log_lines_containing("'api_bind_retry'")
                if f"port={api_port}" in l
            ]
            assert retry_lines == [], (
                f"unexpected bind retries on a clean boot: {retry_lines}"
            )
            boot_lines = [
                l for l in _log_lines_containing("API server starting")
                if f":{api_port} " in l or f"port={api_port}" in l
            ]
            # bind_attempts=1 proves the first-attempt bind path.
            attempts_lines = [
                l for l in boot_lines if "bind_attempts=1" in l
            ]
            assert attempts_lines, (
                f"no 'bind_attempts=1' boot line for port {api_port}; "
                f"boot lines: {boot_lines}"
            )
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)