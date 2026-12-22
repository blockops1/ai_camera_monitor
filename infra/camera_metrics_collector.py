"""Camera metrics collector (R-050a).

Launched every 5 minutes by the launchd job ``com.farm.camera-metrics``
(see ``deploy/com.farm.camera-metrics.plist`` +
``scripts/render_camera_metrics_plist.sh``).

For each camera in the env-gated camera set (the same
``infra.camera_creds.get_all_cameras()`` source as
``infra/daily_status_report.py``), it calls ``reolink-cli`` through the
local gateway (``127.0.0.1:9000``) and stores:

  5-min samples (every run):
    cpu          cpuUsedPercent      (config get performance)
    mem          memUsedPercent      (config get performance)
    clock_drift  camera clock - local clock, seconds
                 (config get system-general)
    res          main-stream resolution "WxH"  (encode get, in extra)
    fps          main-stream fps       (encode get)
    codec        main-stream codec     (encode get, in extra)
    latency_*    client-side round-trip ms for each call

  Hourly pass (minute < 5):
    firmware     firmware version    (info, in extra)
    fw_cfg       config version      (info, in extra)
    storage_*    per-slot state/capacity (storage status)

  Daily pass (hour == 3):
    alarms_24h   camera-side alarm count (log list)
    then prune rows older than METRICS_RETENTION_DAYS (default 14).

CPU zero-retry: RLC-510A firmware intermittently reports
``cpuUsedPercent=0`` while active (firmware quirk; proven by the
2026-11-02 live probes: OFG read 0, then 69 forty seconds later). If the
first read is 0 (or the key is missing), retry up to 3 times and keep
the max; if it is still 0, the row is stored with ``valid=0``.

Data-only surface: writes ``data/camera_metrics.db`` and never sends
Telegram or any alert. Kill switch: ``METRICS_COLLECT_ENABLED`` unset or
``0`` exits 0 without writing anything.

Security: the camera password is passed only via the REOLINK_PASSWORD
environment variable (from camera-creds.env); it never appears on argv
and is never logged. Camera IPs are never printed to stdout.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import time
from datetime import datetime, timedelta
from pathlib import Path

from dotenv import dotenv_values


def _load_env() -> None:
    """Load camera-creds.env then <repo>/.env into os.environ.

    Mirrors the loader in ``infra/daily_status_report.py::_load_env``:
    per-app creds file first (setdefault), then the project ``.env`` for
    operational knobs (only keys not already present). This is how the
    collector sees ``METRICS_COLLECT_ENABLED`` under launchd, where the
    plist carries no env vars (AGENTS.md step 4: zero env vars in the
    plist; all knobs in ``.env``).

    Root resolution: the module-level PROJECT_ROOT (monkeypatchable, set
    after infra import) when available; the literal repo root at the
    early import-time call, before PROJECT_ROOT exists.
    """
    root = globals().get("PROJECT_ROOT") or Path(__file__).resolve().parents[1]

    creds_file = root / "camera-creds.env"
    if creds_file.exists():
        for k, v in (dotenv_values(str(creds_file)) or {}).items():
            if v:
                os.environ.setdefault(k, v)

    repo_env = root / ".env"
    if repo_env.exists():
        for k, v in (dotenv_values(str(repo_env)) or {}).items():
            if v and k not in os.environ:
                os.environ[k] = v

    home_env = Path.home() / ".env"
    if home_env.exists():
        for k, v in (dotenv_values(str(home_env)) or {}).items():
            if v and k not in os.environ:
                os.environ[k] = v


# Import-order env capture (documented hard-rule hazard): importing ANY
# infra module runs infra/__init__, which pulls listener modules that
# REQUIRE env vars at import time (quick_classifier MOTION_GATE_*). The
# plist carries zero env vars by design, so the env must be loaded here,
# before the infra imports below.
_load_env()

from infra import paths as infra_paths  # noqa: E402
from infra.camera_creds import get_all_cameras  # noqa: E402

# infra.paths constants are str (env-derived at import time); wrap for
# Path arithmetic. PROJECT_ROOT stays a module global so tests can
# monkeypatch it (see tests/test_camera_metrics.py).
PROJECT_ROOT = Path(infra_paths.PROJECT_ROOT)
DB_PATH = Path(infra_paths.DATA_DIR) / "camera_metrics.db"

log = logging.getLogger(__name__)

GATEWAY_ADDR = "127.0.0.1:9000"
CAMERA_API_PORT = 9000
CLI_TIMEOUT_SECONDS = 15
CPU_MAX_RETRIES = 3
DEFAULT_RETENTION_DAYS = 14

_SCHEMA = """
CREATE TABLE IF NOT EXISTS metrics (
    ts TEXT NOT NULL,
    alias TEXT NOT NULL,
    metric TEXT NOT NULL,
    value REAL,
    extra TEXT,
    valid INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (ts, alias, metric)
);
"""


def _camera_set() -> dict:
    """Env-gated camera set, same source as the daily status report.

    Keys are camera names; values carry prefix/ip/http_user/http_pass.
    Cameras whose env vars are absent are excluded upstream, so this
    returns exactly the set the operator has registered.
    """
    return get_all_cameras()


def _find_reolink_cli() -> str | None:
    found = shutil.which("reolink-cli")
    if found:
        return found
    fallback = Path.home() / ".local" / "bin" / "reolink-cli"
    if fallback.exists():
        return str(fallback)
    return None


# --------------------------------------------------------------------------
# R-109 (AC3): credential scrubbing for the CLI stderr line we log on a
# nonzero rc. The password is passed via REOLINK_PASSWORD (env-only) and the
# current CLI version never echoes it, but a future version could. We scrub
# known credential values + generic secret patterns, and drop the line
# entirely if anything secret-looking still looks live after scrubbing.
# --------------------------------------------------------------------------

# Env-var names whose values are credentials (camera-creds.env keys +
# REOLINK_PASSWORD). Values under these names must never reach the log.
_SECRET_ENV_NAME_RE = re.compile(
    r"(?i)(password|passwd|_pass|_token|token|_secret|secret"
    r"|api[_-]?key|_key|_credential|credential|_auth)"
)

# key=value / key: value where the key looks like a secret. Group(1) is the
# key+separator, group(2) is the value (so the survivor check can tell a
# redacted value from a live one).
_SECRET_VALUE_RE = re.compile(
    r"((?:[\w.-]*?(?:password|passwd|pass|token|secret"
    r"|api[_-]?key|apikey|credential))\s*[=:]\s*)(\S+)",
    re.IGNORECASE,
)

# "Bearer <token>" (Authorization header shape).
_BEARER_RE = re.compile(r"(\bBearer\s+)([A-Za-z0-9._\-]+)", re.IGNORECASE)

# "Authorization: <value>" -- redact the whole header value (any scheme).
_AUTH_HEADER_RE = re.compile(
    r"(\b[Aa]uthorization\s*[:=]\s*)(\S+(?:\s+\S+)*)"
)

# Values shorter than this are too common to replace verbatim without
# mangling the line (a 2-char "ab" would hit everywhere); the pattern scrub
# still covers short secrets in key=value form.
_MIN_SECRET_LEN = 4


def _known_secret_values() -> frozenset[str]:
    """Env values whose names look like credentials.

    After ``_load_env`` the full camera-creds.env (every camera's
    ``*_pass`` / ``*_http_pass``) plus ``REOLINK_PASSWORD`` live in
    ``os.environ``. Collecting them lets the scrubber redact any of them in
    CLI stderr, not just the current camera's password. Values shorter than
    ``_MIN_SECRET_LEN`` are skipped (see above); the pattern scrub still
    covers short secrets in key=value form.
    """
    vals = set()
    for k, v in os.environ.items():
        if v and len(v) >= _MIN_SECRET_LEN and _SECRET_ENV_NAME_RE.search(k):
            vals.add(v)
    return frozenset(vals)


def _scrub_secrets(text: str, secrets: frozenset[str]) -> str:
    """Replace known secret values and generic secret patterns with [REDACTED].

    Order matters: Bearer and Authorization runs before the generic
    key=value pattern so a ``Authorization: Bearer <tok>`` header has its
    token redacted (the generic pattern would otherwise only redact the
    first token, leaving the real one live).
    """
    for v in sorted(secrets, key=len, reverse=True):
        text = text.replace(v, "[REDACTED]")
    text = _BEARER_RE.sub(r"\1[REDACTED]", text)
    text = _AUTH_HEADER_RE.sub(r"\1[REDACTED]", text)
    text = _SECRET_VALUE_RE.sub(r"\1[REDACTED]", text)
    return text


def _live_secret_survives(text: str, secrets: frozenset[str]) -> bool:
    """True if ``text`` still looks like it contains a live credential.

    Defense in depth: after ``_scrub_secrets`` nothing secret should remain,
    but if a value or pattern value survived (a scrub-ordering bug, a new
    secret shape we didn't anticipate), we treat the line as unsafe and the
    caller drops it rather than log a raw credential.
    """
    if any(v in text for v in secrets):
        return True
    for m in _SECRET_VALUE_RE.finditer(text):
        if m.group(2) != "[REDACTED]":
            return True
    for m in _BEARER_RE.finditer(text):
        if m.group(2) != "[REDACTED]":
            return True
    for m in _AUTH_HEADER_RE.finditer(text):
        if m.group(2) != "[REDACTED]":
            return True
    return False


def _first_stderr_line(stderr: str | None, password: str) -> str:
    """First non-empty line of CLI stderr, credential-scrubbed.

    R-109 (AC3): the collector previously logged only rc + subcommand and
    discarded the CLI's stderr, so the real error text was lost. We now log
    the first non-empty stderr line so failures are diagnosable, but first
    scrub every credential that could be in it:

      1. every known credential value -- all camera-creds.env values (every
         camera's ``*_pass`` / ``*_http_pass``) plus ``REOLINK_PASSWORD``,
         gathered from the process env -- and the current camera's password
         passed in;
      2. generic secret patterns -- ``password=...`` / ``token=...`` /
         ``Bearer <tok>`` / ``Authorization: ...``.

    If anything secret-looking still looks live after scrubbing, we return a
    placeholder instead of the line, so a raw credential never reaches the
    log. Bounded to 500 chars to keep log lines manageable (the real CLI
    emits a single-line JSON error).
    """
    if not stderr:
        return ""
    lines = [ln for ln in stderr.splitlines() if ln.strip()]
    first = lines[0] if lines else ""
    if not first:
        return ""
    secrets = set(_known_secret_values())
    if password:
        secrets.add(password)
    secrets = frozenset(secrets)
    scrubbed = _scrub_secrets(first, secrets)
    if _live_secret_survives(scrubbed, secrets):
        return "[stderr omitted: possible credentials]"
    return scrubbed[:500]


def _call_cli(
    cli: str,
    ip: str,
    user: str,
    password: str,
    *args: str,
    timeout: float = CLI_TIMEOUT_SECONDS,
) -> tuple[bool, dict | None, float]:
    """Run one reolink-cli call through the gateway.

    Host is the bare camera IP with the HTTP API port appended
    (``<ip>:9000``) -- the same registered host the gateway holds the
    session for. The password goes via REOLINK_PASSWORD in the child
    env only; it is never on argv and never logged.

    Returns ``(ok, data, latency_ms)``.
    """
    argv = [
        cli,
        "--gateway-addr", GATEWAY_ADDR,
        "--host", f"{ip}:{CAMERA_API_PORT}",
        "--user", user,
        "--output", "json",
        *args,
    ]
    env = {**os.environ, "REOLINK_PASSWORD": password}
    t0 = time.monotonic()
    try:
        proc = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError) as e:
        log.warning(
            "reolink-cli call failed (%s): %s",
            type(e).__name__,
            " ".join(args),
        )
        return False, None, (time.monotonic() - t0) * 1000.0
    latency_ms = (time.monotonic() - t0) * 1000.0
    if proc.returncode != 0:
        log.warning(
            "reolink-cli rc=%d: %s stderr=%s",
            proc.returncode,
            " ".join(args),
            _first_stderr_line(proc.stderr, password),
        )
        return False, None, latency_ms
    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError:
        log.warning("reolink-cli non-JSON output for: %s", " ".join(args))
        return False, None, latency_ms
    if not payload.get("ok"):
        return False, payload.get("data"), latency_ms
    return True, payload.get("data"), latency_ms


def _parse_performance(data: dict | None) -> tuple[float | None, float | None]:
    """(cpu, mem) from ``config get performance``.

    Live shape (both RLC-833A and RLC-510A): the metrics sit under
    ``data.value`` -- ``{"codeRate": ..., "cpuUsedPercent": ...,
    "netDataRate": ...}``. ``memUsedPercent`` is not exposed by either
    model's firmware as of 2026-11-02; the read stays so the row starts
    flowing if a firmware update ever adds it.
    """
    v = (data or {}).get("value") or {}
    cpu = v.get("cpuUsedPercent")
    mem = v.get("memUsedPercent")
    return (
        float(cpu) if isinstance(cpu, (int, float)) else None,
        float(mem) if isinstance(mem, (int, float)) else None,
    )


def _parse_clock_drift(data: dict | None, now: datetime) -> float | None:
    """Camera clock minus local clock, seconds.

    Live shape: the camera clock is split string fields under
    ``data.value`` -- ``{"year": "2026", "month": "11", "day": "2",
    "hour": "23", "minute": "40", "second": "54"}``. Both clocks are
    local time (camera timeZone matches the Mac), so the difference of
    the two naive datetimes is the drift.
    """
    v = (data or {}).get("value") or {}
    try:
        cam_dt = datetime(  # noqa: DTZ001 - naive local frame, compared against naive local_now
            int(v["year"]), int(v["month"]), int(v["day"]),
            int(v["hour"]), int(v["minute"]), int(v["second"]),
        )
    except (KeyError, TypeError, ValueError):
        return None
    return (cam_dt - now).total_seconds()


def _parse_encode(data: dict | None) -> tuple[str | None, float | None, str | None]:
    """(resolution, fps, codec) from ``encode get``.

    Live shape: streams sit under ``data.main`` / ``data.sub`` with
    ``width``/``height``/``fps``/``codec`` keys.
    """
    m = (data or {}).get("main") or {}
    w, h = m.get("width"), m.get("height")
    res = f"{w}x{h}" if w and h else None
    fps = float(m["fps"]) if isinstance(m.get("fps"), (int, float)) else None
    codec = m.get("codec")
    return res, fps, (codec if isinstance(codec, str) else None)


def _parse_firmware(data: dict | None) -> tuple[str | None, str | None]:
    """(firmware, cfg_version) from ``info``."""
    d = data or {}
    fw = d.get("firmware")
    cfg = d.get("cfg_version")
    return (
        fw if isinstance(fw, str) else None,
        cfg if isinstance(cfg, str) else None,
    )


def _parse_storage(data: dict | None) -> list[tuple[str, str | None, str | None]]:
    """Per-slot (slot, state, capacity) from ``storage status``.

    Live shape: ``data.items`` is a list (empty when no SD card is
    present). Unknown item shapes degrade to the raw JSON in the
    capacity slot rather than dropping the row.
    """
    items = (data or {}).get("items")
    if not isinstance(items, list):
        return []
    out = []
    for i, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        slot = str(item.get("slot", i))
        state = item.get("state")
        state = state if isinstance(state, (str, int)) else None
        capacity = item.get("capacity")
        capacity = capacity if isinstance(capacity, (str, int)) else None
        if state is None and capacity is None:
            state = None
            capacity = json.dumps(item)
        out.append((slot, state, capacity))
    return out


def _parse_alarm_count(data: dict | None) -> int | None:
    """Alarm count from ``log list``.

    The command is not supported by the current fleet (both RLC-833A
    v3.1.0.4972 and RLC-510A v3.2.0.5180 return device error 405 on
    command 633 as of 2026-11-02), so this returns None for now and the
    row is skipped. The parse stays lenient so the count starts flowing
    if a supported cam/firmware ever appears: a list yields its length;
    a dict yields its first ``count``/``total``/``num``-like key.
    """
    if data is None:
        return None
    if isinstance(data, list):
        return len(data)
    if isinstance(data, dict):
        for key in ("count", "total", "num", "totalNum"):
            v = data.get(key)
            if isinstance(v, int):
                return v
    return None


def _connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.execute(_SCHEMA)
    return conn


def _store(
    conn: sqlite3.Connection,
    ts: str,
    alias: str,
    metric: str,
    value: float | None,
    extra: str | None = None,
    valid: int = 1,
) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO metrics "
        "(ts, alias, metric, value, extra, valid) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (ts, alias, metric, value, extra, valid),
    )


def _collect_camera(
    conn: sqlite3.Connection,
    alias: str,
    ip: str,
    user: str,
    password: str,
    now: datetime,
    cli: str,
) -> None:
    """One 5-min sample pass for one camera."""
    ts = now.isoformat()

    # CPU with zero-retry (firmware quirk): up to 1 + 3 calls, keep max.
    # A missing cpu key is treated like 0 (indistinguishable from the
    # firmware quirk; a retry is cheap). A failed call is NOT retried.
    cpu_seen = False
    best_cpu = 0.0
    mem: float | None = None
    perf_latency: float | None = None
    for _ in range(CPU_MAX_RETRIES + 1):
        ok, data, latency = _call_cli(cli, ip, user, password,
                                       "config", "get", "performance")
        perf_latency = latency
        if not ok:
            break
        cpu, mem = _parse_performance(data)
        if cpu is None:
            # Key absent = API shape change, not the firmware quirk; the
            # shape is static per firmware so a retry cannot help.
            break
        cpu_seen = True
        best_cpu = max(best_cpu, cpu)
        if cpu != 0:
            break
    if perf_latency is not None:
        _store(conn, ts, alias, "latency_performance", perf_latency)
    if cpu_seen:
        _store(conn, ts, alias, "cpu", best_cpu,
               valid=1 if best_cpu != 0 else 0)
    if mem is not None:
        _store(conn, ts, alias, "mem", mem)

    ok, data, latency = _call_cli(cli, ip, user, password,
                                   "config", "get", "system-general")
    _store(conn, ts, alias, "latency_system_general", latency)
    if ok:
        drift = _parse_clock_drift(data, now)
        if drift is not None:
            _store(conn, ts, alias, "clock_drift", drift)

    ok, data, latency = _call_cli(cli, ip, user, password,
                                   "encode", "get")
    _store(conn, ts, alias, "latency_encode", latency)
    if ok:
        res, fps, codec = _parse_encode(data)
        if res is not None:
            _store(conn, ts, alias, "res", None, extra=res)
        if fps is not None:
            _store(conn, ts, alias, "fps", fps)
        if codec is not None:
            _store(conn, ts, alias, "codec", None, extra=codec)


def _hourly_pass(
    conn: sqlite3.Connection,
    cams: dict,
    now: datetime,
    cli: str,
) -> None:
    """Firmware + storage, once per hour (minute < 5)."""
    ts = now.isoformat()
    for name, cam in cams.items():
        alias = cam.get("prefix") or name
        ip = cam.get("ip", "")
        user = cam.get("http_user") or cam.get("user", "")
        password = cam.get("http_pass") or cam.get("pass", "")
        if not ip or not user:
            continue

        ok, data, latency = _call_cli(cli, ip, user, password, "info")
        _store(conn, ts, alias, "latency_info", latency)
        if ok:
            fw, cfg = _parse_firmware(data)
            if fw is not None:
                _store(conn, ts, alias, "firmware", None, extra=fw)
            if cfg is not None:
                _store(conn, ts, alias, "fw_cfg", None, extra=cfg)

        ok, data, latency = _call_cli(cli, ip, user, password,
                                       "storage", "status")
        _store(conn, ts, alias, "latency_storage", latency)
        if ok:
            for slot, state, capacity in _parse_storage(data):
                extra = json.dumps({"state": state, "capacity": capacity})
                _store(conn, ts, alias, f"storage_{slot}", None, extra=extra)


def _daily_pass(
    conn: sqlite3.Connection,
    cams: dict,
    now: datetime,
    cli: str,
    retention_days: int,
) -> None:
    """Camera-side 24h alarm count, then retention prune."""
    ts = now.isoformat()
    for name, cam in cams.items():
        alias = cam.get("prefix") or name
        ip = cam.get("ip", "")
        user = cam.get("http_user") or cam.get("user", "")
        password = cam.get("http_pass") or cam.get("pass", "")
        if not ip or not user:
            continue

        # log list takes calendar bounds, not free-form timestamps.
        ok, data, latency = _call_cli(
            cli, ip, user, password,
            "log", "list",
            "--year", str(now.year),
            "--month", str(now.month),
            "--start-day", "1",
            "--end-day", str(now.day),
        )
        _store(conn, ts, alias, "latency_log", latency)
        if ok:
            count = _parse_alarm_count(data)
            if count is not None:
                _store(conn, ts, alias, "alarms_24h", float(count))

    _prune(conn, now, retention_days)


def _prune(conn: sqlite3.Connection, now: datetime, retention_days: int) -> None:
    """Delete rows older than the retention window.

    ``ts`` is stored as naive local ISO (``now.isoformat()``), so the
    cutoff is computed from the same naive local clock -- comparing an
    aware UTC now against naive stored rows would raise TypeError.
    """
    cutoff = (now - timedelta(days=retention_days)).isoformat()
    cur = conn.execute("DELETE FROM metrics WHERE ts < ?", (cutoff,))
    if cur.rowcount:
        log.info("pruned %d metric rows older than %s", cur.rowcount, cutoff)


def _int_env(name: str, default: int) -> int:
    raw = os.environ.get(name, "")
    try:
        return int(str(raw).strip())
    except (TypeError, ValueError):
        return default


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
    )
    _load_env()

    if os.environ.get("METRICS_COLLECT_ENABLED", "0") != "1":
        log.info("METRICS_COLLECT_ENABLED != 1; exiting without collecting")
        return 0

    cli = _find_reolink_cli()
    if cli is None:
        log.warning("reolink-cli not found; nothing to collect")
        return 1

    cams = _camera_set()
    if not cams:
        log.warning("no cameras in camera set; nothing to collect")
        return 0

    retention_days = _int_env("METRICS_RETENTION_DAYS", DEFAULT_RETENTION_DAYS)
    now = datetime.now()  # noqa: DTZ005 - local sample timestamp; prune cutoff derives from same now
    conn = _connect(DB_PATH)
    try:
        for name, cam in cams.items():
            alias = cam.get("prefix") or name
            ip = cam.get("ip", "")
            user = cam.get("http_user") or cam.get("user", "")
            password = cam.get("http_pass") or cam.get("pass", "")
            if not ip or not user:
                log.warning("camera %s missing ip/user; skipping", alias)
                continue
            try:
                _collect_camera(conn, alias, ip, user, password, now, cli)
            except Exception:
                log.exception("collect failed for %s", alias)
            conn.commit()

        if now.minute < 5:
            try:
                _hourly_pass(conn, cams, now, cli)
            except Exception:
                log.exception("hourly pass failed")
            conn.commit()

        if now.hour == 3:
            try:
                _daily_pass(conn, cams, now, cli, retention_days)
            except Exception:
                log.exception("daily pass failed")
            conn.commit()

        log.info(
            "collected %d cameras at %s",
            len(cams),
            now.isoformat(),
        )
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
