"""test_reolink — Unit tests for infra.reolink.ReolinkClient.

Covers the R-111 fix (get_live_snapshot capture pipeline):
    - Binary resolution via FARM_REOLINK_CLI_BIN (absolute path, PATH-immune;
      the launchd daemon has no PATH key, so a bare "reolink-cli" is ENOENT).
    - Gateway resolution via FARM_REOLINK_GATEWAY_ADDR (the local
      reolink-gateway; proxies to cameras on different subnets).
    - Timeout resolution via FARM_REOLINK_TIMEOUT_SEC.
    - Camera alias normalization to lowercase in _build_args (the gateway
      registers lowercase aliases; an uppercase "FRONT" 404s with
      "camera not found").

The module is standalone (stdlib-only imports), so it is safe to import at
top level. Env vars are set/cleared per-test via monkeypatch (auto-restored),
because conftest.load_dotenv() puts the operator .env into os.environ.
"""

from __future__ import annotations

from infra.reolink import ReolinkClient


class TestBinaryResolution:
    """ReolinkClient.__init__ binary resolution."""

    def test_default_when_no_env(self, monkeypatch):
        monkeypatch.delenv("FARM_REOLINK_CLI_BIN", raising=False)
        client = ReolinkClient()
        assert client._binary == "reolink-cli"

    def test_from_env(self, monkeypatch):
        monkeypatch.setenv("FARM_REOLINK_CLI_BIN", "/custom/path/reolink-cli")
        client = ReolinkClient()
        assert client._binary == "/custom/path/reolink-cli"

    def test_explicit_wins_over_env(self, monkeypatch):
        monkeypatch.setenv("FARM_REOLINK_CLI_BIN", "/env/path/reolink-cli")
        client = ReolinkClient(binary_path="/explicit/path/reolink-cli")
        assert client._binary == "/explicit/path/reolink-cli"


class TestGatewayResolution:
    """ReolinkClient.__init__ gateway resolution."""

    def test_empty_when_no_env(self, monkeypatch):
        monkeypatch.delenv("FARM_REOLINK_GATEWAY_ADDR", raising=False)
        client = ReolinkClient()
        assert client._gateway == ""

    def test_from_env(self, monkeypatch):
        monkeypatch.setenv("FARM_REOLINK_GATEWAY_ADDR", "127.0.0.1:9000")
        client = ReolinkClient()
        assert client._gateway == "127.0.0.1:9000"

    def test_explicit_wins_over_env(self, monkeypatch):
        monkeypatch.setenv("FARM_REOLINK_GATEWAY_ADDR", "127.0.0.1:9000")
        client = ReolinkClient(gateway_addr="10.0.0.5:9001")
        assert client._gateway == "10.0.0.5:9001"


class TestTimeoutResolution:
    """ReolinkClient.__init__ timeout resolution."""

    def test_default_when_no_env(self, monkeypatch):
        monkeypatch.delenv("FARM_REOLINK_TIMEOUT_SEC", raising=False)
        client = ReolinkClient()
        assert client._timeout == 30.0

    def test_from_env(self, monkeypatch):
        monkeypatch.setenv("FARM_REOLINK_TIMEOUT_SEC", "45")
        client = ReolinkClient()
        assert client._timeout == 45.0

    def test_explicit_wins_over_env(self, monkeypatch):
        monkeypatch.setenv("FARM_REOLINK_TIMEOUT_SEC", "45")
        client = ReolinkClient(timeout_sec=10.0)
        assert client._timeout == 10.0


class TestBuildArgsLowercase:
    """ReolinkClient._build_args camera alias normalization (R-111 fix)."""

    def _client(self, gateway: str = "127.0.0.1:9000") -> ReolinkClient:
        # Explicit binary so the test is deterministic regardless of the
        # operator .env (conftest.load_dotenv() may set FARM_REOLINK_CLI_BIN).
        return ReolinkClient(binary_path="reolink-cli", gateway_addr=gateway)

    def test_uppercase_camera_lowercased(self):
        args = self._client()._build_args("snapshot", camera="FRONT")
        assert "--camera" in args
        idx = args.index("--camera")
        assert args[idx + 1] == "front"

    def test_lowercase_camera_unchanged(self):
        args = self._client()._build_args("snapshot", camera="front")
        idx = args.index("--camera")
        assert args[idx + 1] == "front"

    def test_mixed_case_camera_lowercased(self):
        args = self._client()._build_args("snapshot", camera="MiXeD")
        idx = args.index("--camera")
        assert args[idx + 1] == "mixed"

    def test_no_camera_no_camera_arg(self):
        args = self._client()._build_args("snapshot")
        assert "--camera" not in args

    def test_gateway_addr_in_args_when_set(self):
        args = self._client()._build_args("snapshot", camera="front")
        assert "--gateway-addr" in args
        idx = args.index("--gateway-addr")
        assert args[idx + 1] == "127.0.0.1:9000"

    def test_no_gateway_addr_when_empty(self, monkeypatch):
        monkeypatch.delenv("FARM_REOLINK_GATEWAY_ADDR", raising=False)
        client = ReolinkClient(binary_path="reolink-cli")
        args = client._build_args("snapshot", camera="front")
        assert "--gateway-addr" not in args
