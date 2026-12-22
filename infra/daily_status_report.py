"""daily_status_report — generate daily HTML status report for the operator's Telegram channel.

STATUS: stable
THREAD SAFETY: single-threaded; called once per day from launchd plist.

INPUTS:
    env TELEGRAM_BOT_TOKEN — Telegram bot token (required for send)
    env TELEGRAM_HOME_CHAT_ID — target chat ID (required for send)
    file data/crash_metrics.json — persistent /alert pipeline crash counter
    (card t_42dbd5be; {date: count}, written by listener/daemon.py via
    infra/crash_metrics.py; rendered as a FAIL-only line when total > 0)

OUTPUTS:
    - HTML file at logs/daily-status/farm-surveillance-status-YYYY-MM-DD.html
    - Telegram document message to home chat with that file attached
    - FAIL-only "alert_pipeline_crashes: N (FAIL)" line (text + HTML +
      caption) when the crash counter is non-zero in the report window;
      zero renders nothing (silent-when-OK convention)

PUBLIC API:
    build_report() -> dict         # pure: gather all metrics into a dict
    render_html(report: dict) -> str   # pure: dict -> HTML
    save_report(html: str, save_dir: str) -> pathlib.Path  # pure: write to disk
    send_document(file_path: Path, caption: str) -> bool   # I/O: Telegram API
    main() -> int                  # orchestrator: build -> render -> save -> send

DOES NOT DO:
    - Retry on Telegram send failure (alert-bucket-cooldown is the operator's pattern;
      daily report is fire-and-forget, one shot per day, so retry would just be noise)
    - Touch any other system state (read-only by design)
    - Read from NAS mounts (avoids the launchd-vs-shell SMBFS bug noted in
      daily-report-cron skill)

CALLS INTO:
    - subprocess (reolink-cli, lsof, ps, tail, df, uptime)
    - httpx (Telegram sendDocument)
    - infra.crash_metrics: read_crash_counts() — persistent /alert pipeline
      crash counter (card t_42dbd5be; FAIL-only line source)
    - logging (for error reporting)

DESIGN NOTES:
    - Pure-function shape per daily-report-cron skill: build / render / save / send
      are independently testable.
    - Module-level constants overridable via monkeypatch in tests.
    - No src/ dir exists in this project; lives in infra/ alongside telegram_alerts.py.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import math
import os
import re
import shutil
import sqlite3
import statistics
import subprocess
import sys
from html import escape
from pathlib import Path
from typing import Any

import httpx

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Module-level constants — overridable via monkeypatch in tests.
# ---------------------------------------------------------------------------
PROJECT_ROOT = Path(__file__).resolve().parent.parent
LISTENER_PLIST = "com.farm.surveillance.v2"
LISTENER_PID_FILE = Path.home() / "Library" / "LaunchAgents" / f"{LISTENER_PLIST}.plist"
DAEMON_LOG = PROJECT_ROOT / "logs" / "daemon.log"
SAVE_DIR = PROJECT_ROOT / "logs" / "daily-status"
FILE_PREFIX = "farm-surveillance-status"

# Camera metrics collector DB (R-050a) — per-cam 5-min samples written by
# infra.camera_metrics_collector. Read-only consumer for the daily report's
# camera-health section (R-108b).
METRICS_DB = PROJECT_ROOT / "data" / "camera_metrics.db"
# Health flag thresholds (R-108b). A camera is flagged when EITHER trips.
CAM_HEALTH_LATENCY_FLAG_S = 3.0   # median latency_system_general (s)
CAM_HEALTH_CPU_FLAG_PCT = 85.0    # mean cpu (valid=1 only), percent

# 6 cams — alias, env-file prefix, label, model. Order is operator's mental
# model: interior first (FRONT/BACK), then exterior clockwise.
#
# IPs are NOT hardcoded here. They are resolved at runtime from
# camera-creds.env via infra.camera_creds.get_all_cameras() so this file
# can be tracked in the public repo without leaking LAN addresses.
# Use get_cam_ip(alias) below to look up an IP at runtime.
_CAM_ALIASES: list[dict[str, str]] = [
    {"alias": "FRONT", "prefix": "front",                 "label": "Front Door Outside",  "model": "RLC-833A"},
    {"alias": "BACK",  "prefix": "back",                  "label": "Back Door Inside",    "model": "RLC-833A"},
    {"alias": "OFG",   "prefix": "outside_front_garage",  "label": "Outside Front Garage","model": "RLC-510A"},
    {"alias": "OFP",   "prefix": "outside_front_power",   "label": "Outside Front Power", "model": "RLC-510A"},
    {"alias": "OFS",   "prefix": "outside_front_solar",   "label": "Outside Front Solar", "model": "RLC-510A"},
    {"alias": "OBS",   "prefix": "outside_back_solar",    "label": "Outside Back Solar",  "model": "RLC-510A"},
]


def get_cam_ip(alias: str) -> str:
    """Resolve a cam's IP from camera-creds.env at runtime.

    Returns the placeholder [REDACTED-LAN-IP] if the cam is not in the
    env file (e.g. fresh clone, missing creds). Callers should treat
    that as "IP unknown" rather than crashing.
    """
    try:
        from infra.camera_creds import get_all_cameras
        all_cams = get_all_cameras()
        # get_all_cameras() keys by HUMAN NAME ("Front Door Outside") and
        # carries the env prefix uppercase inside the entry ("FRONT").
        # _CAM_ALIASES stores lowercase prefixes. Match on the entry's
        # prefix field case-insensitively. A miss silently returned the
        # placeholder, which made every webhook classify as "other" and the
        # per-cam webhook totals read 0 (fixed 2026-10-23).
        prefix = next((c["prefix"] for c in _CAM_ALIASES if c["alias"] == alias), None)
        if prefix:
            for entry in all_cams.values():
                if isinstance(entry, dict) and entry.get("prefix", "").upper() == prefix.upper():
                    return entry.get("ip", "[REDACTED-LAN-IP]")
    except Exception:
        pass
    return "[REDACTED-LAN-IP]"


def CAMS() -> list[dict[str, str]]:
    """Return the cam list with IPs resolved at runtime.

    This is a function (not a constant) because IPs come from the env
    file and must be read fresh each call. Callers that need a stable
    snapshot should assign the result to a local variable.
    """
    return [
        {**entry, "ip": get_cam_ip(entry["alias"])}
        for entry in _CAM_ALIASES
    ]

# Listener listen ports
LISTEN_PORTS = (8090, 8091, 8092)

# Threshold for "warning" status on per-cam CPU.
CPU_WARN_PCT = 70
CPU_CRIT_PCT = 90

# Absolute path to reolink-cli — not on the default launchd PATH.
REOLINK_CLI: Path = Path.home() / ".local" / "bin" / "reolink-cli"


# ---------------------------------------------------------------------------
# Pure data-gathering functions.
# ---------------------------------------------------------------------------
def _run(cmd: list[str], timeout: int = 10) -> tuple[int, str, str]:
    """Run a subprocess; return (rc, stdout, stderr). Never raises."""
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return r.returncode, r.stdout, r.stderr
    except (subprocess.TimeoutExpired, OSError) as e:
        return 1, "", str(e)


def get_listener_status() -> dict[str, Any]:
    """Return PID, uptime, and listen-port status for the surveillance v2 listener."""
    # Use launchctl print to find the PID — survives restarts.
    rc, out, _ = _run(["launchctl", "list"], timeout=5)
    pid: int | None = None
    if rc == 0:
        for line in out.splitlines():
            if LISTENER_PLIST in line:
                # columns: PID Status Label
                parts = line.split()
                if parts and parts[0].isdigit():
                    pid = int(parts[0])
                    break

    # Find uptime via ps if PID known
    uptime_s: int | None = None
    if pid is not None:
        rc, out, _ = _run(["ps", "-p", str(pid), "-o", "etime="], timeout=5)
        if rc == 0 and out.strip():
            uptime_s = _parse_etime(out.strip())

    # Check each listen port — match on listener PID (lsof shows process command,
    # not the plist label, so LISTENER_PLIST in out always fails).
    port_status: dict[int, bool] = {}
    pid_str = str(pid) if pid is not None else None
    for port in LISTEN_PORTS:
        rc, out, _ = _run(["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN"], timeout=5)
        port_status[port] = rc == 0 and pid_str is not None and pid_str in out

    return {
        "pid": pid,
        "uptime_s": uptime_s,
        "ports": port_status,
        "all_ports_up": all(port_status.values()),
    }


def _parse_etime(s: str) -> int | None:
    """Parse ps etime output (e.g. '01:23:45', '5-01:23:45') into seconds."""
    s = s.strip()
    try:
        if "-" in s:
            days, rest = s.split("-", 1)
            h, m, sec = rest.split(":")
            return int(days) * 86400 + int(h) * 3600 + int(m) * 60 + int(sec)
        h, m, sec = s.split(":")
        return int(h) * 3600 + int(m) * 60 + int(sec)
    except (ValueError, AttributeError):
        return None


def _read_log_tail(path: Path, max_lines: int = 50000) -> list[str]:
    """Return the last max_lines of a log file. Empty list if missing."""
    if not path.exists():
        return []
    try:
        rc, out, _ = _run(["tail", f"-{max_lines}", str(path)], timeout=10)
        return out.splitlines() if rc == 0 else []
    except Exception:
        return []


def _read_log_window(
    path: Path, hours: float = 24.0, max_lines_per_file: int = 400_000
) -> list[str]:
    """Return log lines covering the last `hours`, walking rotated files
    (daemon.log.1, .2, ...) backwards until the window is covered.

    Rotation can shrink daemon.log to a few hours of history (52MB cap);
    a tail of the current file then silently undercounts anything the
    24h parsers look for (webhooks, errors, vision calls) while the
    event-JSON-based counts still see the full window — making funnel
    stages read LARGER than the stage that feeds them. Stopping condition:
    the oldest timestamp in the accumulated set reaches the cutoff, or
    rotations run out.
    """
    cutoff = dt.datetime.now() - dt.timedelta(hours=hours)
    ts_re = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})")
    out: list[str] = []
    for i in range(0, 6):
        fp = path if i == 0 else path.with_name(f"{path.name}.{i}")
        if not fp.exists():
            break
        lines = _read_log_tail(fp, max_lines_per_file)
        out = lines + out
        oldest = None
        for line in lines:
            m = ts_re.match(line)
            if m:
                try:
                    oldest = dt.datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")
                except ValueError:
                    oldest = None
                break
        if oldest is not None and oldest <= cutoff:
            break
    return out


# ---------------------------------------------------------------------------
# 24-hour history parsing functions.
# ---------------------------------------------------------------------------

# Mapping from short alias to camera_health ID.
_ALIAS_TO_HEALTH_ID: dict[str, str] = {
    "FRONT": "FRONT",
    "BACK": "BACK",
    "OFG": "OUTSIDE_FRONT_GARAGE",
    "OFP": "OUTSIDE_FRONT_POWER",
    "OFS": "OUTSIDE_FRONT_SOLAR",
    "OBS": "OUTSIDE_BACK_SOLAR",
}


# Heartbeat marker prefixes whose lines may appear WITHOUT a timestamp.
# These are written as single-line log.info blocks by the health reporter.
_HEARTBEAT_MARKERS: tuple[str, ...] = (
    "camera_health:",
    "listener_health:",
    "telegram_health:",
    "vision_health:",
    "api_health:",
    "mcp_health:",
    "cleanup_health:",
    "alerts_last_10m:",
)

# 2026-11-12: traceback continuation lines (untimestamped) are the ONLY
# log witness for some failures — e.g. the raise-site exception line
#   infra.vision_analyzer.VisionAnalyzerError: llama-server connection failed: timed out
# The old parser dropped all untimestamped non-heartbeat lines, so the
# 31 vision timeouts on 2026-11-12 reported as "Timeouts 0". These match
# lines that begin a Python traceback block or a chained exception line:
#   Traceback (most recent call last):
#     File "x.py", line N, in f
#   SomeError: msg    / SomeException: msg    /  TimeoutError: msg
_TB_CONT_PAT = re.compile(
    r"^(Traceback \(most recent call last\):"
    r"|\s+File \"[^\"]+\", line \d+"
    r"|[A-Za-z_][\w.]*(?:Error|Exception|Timeout)\w*:)"
)


def _cut_lines(
    lines: list[str], hours: int = 24, *, now: dt.datetime | None = None
) -> list[str]:
    """Return lines whose timestamp is within the last *hours* hours.

    Untimestamped lines that match a known heartbeat marker prefix are kept
    (the health reporter writes them as single-line log.info blocks).  All
    other untimestamped lines (traceback continuations etc.) are dropped.

    Args:
        lines: Full log file lines (from tail).
        hours: Window size in hours (default 24).
        now: Override the current time for deterministic testing.
    """
    cutoff = (now or dt.datetime.now()) - dt.timedelta(hours=hours)
    out: list[str] = []
    last_ts: dt.datetime | None = None
    for line in lines:
        m = re.match(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})", line)
        if m:
            try:
                last_ts = dt.datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")
            except ValueError:
                continue
            if last_ts >= cutoff:
                out.append(line)
        else:
            # Heartbeat continuation lines carry no timestamp of their own —
            # they follow a timestamped header line. Inherit the most recent
            # seen timestamp so windowing is honest. (Previously they were
            # kept unconditionally, so "24h" parsers actually scanned the
            # entire log tail; fixed 2026-10-23.)
            # 2026-11-12: traceback exception lines ("SomeError: msg",
            # "  File ...", "Traceback ...") are continuations too. The old
            # code dropped them, so every failure whose only log witness was
            # an untimestamped exception line read as 0 (31 vision
            # "connection failed: timed out" drops on 2026-11-12). Inherit
            # last_ts the same way heartbeats do — windowing stays honest.
            if _TB_CONT_PAT.match(line):
                if last_ts is None or last_ts >= cutoff:
                    out.append(line)
                continue
            for mark in _HEARTBEAT_MARKERS:
                if line.startswith(mark):
                    if last_ts is None or last_ts >= cutoff:
                        out.append(line)
                    break
    return out


def get_per_cam_24h(
    path: Path = DAEMON_LOG, hours: int = 24, now: dt.datetime | None = None
) -> dict[str, dict[str, Any]]:
    """Parse camera_health lines for the last *hours* hours.

    Returns:
        {alias: {uptime_pct: float, reconnects: int, frames_processed: int}}
        uptime_pct is 0.0-100.0 based on healthy=True fraction.
    """
    lines = _cut_lines(_read_log_window(path, hours), hours, now=now)
    # Per-health-id tracking.
    healthy: dict[str, int] = {}
    total: dict[str, int] = {}
    # frames counter is CUMULATIVE since daemon start. Track first and last
    # value seen in the window so the report shows per-day frames (delta),
    # not the lifetime snapshot (which mislabeled ~2 days of decoding as
    # one day's traffic; fixed 2026-10-23). On counter reset (restart),
    # accumulate the completed segment and continue from the new baseline.
    first_frames: dict[str, int] = {}
    prev_frames: dict[str, int] = {}
    delta_frames: dict[str, int] = {}
    reconnects_sum: dict[str, int] = {}

    for line in lines:
        m = re.search(
            r"camera_health:\s+id=(\S+)\s+"
            r"healthy=(\S+)\s+"
            r"secs_since_last_frame=\S+\s+"
            r"frames=(\d+)\s+"
            r"reconnects=(\d+)",
            line,
        )
        if not m:
            continue
        hid = m.group(1)
        h_val = m.group(2) == "True"
        fr = int(m.group(3))
        rc = int(m.group(4))

        total[hid] = total.get(hid, 0) + 1
        healthy[hid] = healthy.get(hid, 0) + (1 if h_val else 0)
        if hid not in first_frames:
            first_frames[hid] = fr
            prev_frames[hid] = fr
            delta_frames[hid] = 0
        if fr >= prev_frames[hid]:
            delta_frames[hid] += fr - prev_frames[hid]
        else:
            # counter reset (daemon restart mid-window): segment is done,
            # restart accumulation from the new (smaller) baseline.
            prev_frames[hid] = fr
        prev_frames[hid] = fr
        # reconnects is cumulative; delta from last known.
        prev = reconnects_sum.get(hid, 0)
        reconnects_sum[hid] = prev + max(0, rc - prev) if prev != 0 else rc

    result: dict[str, dict[str, Any]] = {}
    for short_alias, health_id in _ALIAS_TO_HEALTH_ID.items():
        t = total.get(health_id, 0)
        h = healthy.get(health_id, 0)
        result[short_alias] = {
            "uptime_pct": round(h / t * 100, 1) if t else 0.0,
            "reconnects": reconnects_sum.get(health_id, 0),
            "frames_processed": delta_frames.get(health_id, 0),
        }
    return result


def get_vision_24h(
    path: Path = DAEMON_LOG, now: dt.datetime | None = None
) -> dict[str, int]:
    """Count successful and failed vision_analyzer calls in the last 24h.

    Returns:
        {"ok": int, "timeout": int}
    """
    lines = _cut_lines(_read_log_window(path), now=now)
    ok = 0
    timeout = 0
    # Real success lines are httpx-tagged, e.g.
    #   httpx: HTTP Request: POST http://127.0.0.1:8000/v1/chat/completions "HTTP/1.1 200 OK"
    # (vision_analyzer.py does not log the status itself — the old
    # "vision_analyzer + 200 OK" pattern never matched and calls sat at 0;
    # fixed 2026-10-23.)
    ok_pat = re.compile(r"POST \S+/v1/chat/completions \"HTTP/1\.[01] 200 OK")
    # 2026-11-12 false-negative fix: the real failure lines say
    # "timed out" (two words) and "llama-server connection failed";
    # the old substring test for "timeout" never matched them, so the
    # report said "Timeouts 0" while daemon.log carried 31 failures.
    # New primary token: one "vm1 call failed" WARN per give-up
    # (vision_analyzer.py, emitted outside any traceback).
    fail_pat = re.compile(
        r"vm1 call failed"
        r"|llama-server connection failed"
        r"|llama-server returned [45]\d\d",
        re.IGNORECASE,
    )
    for line in lines:
        if ok_pat.search(line):
            ok += 1
        elif fail_pat.search(line) or (
            "vision_analyzer" in line and "timeout" in line.lower()
        ):
            timeout += 1
    # NOTE: the old extra loop counting "httpcore + timeout" traceback frames
    # is removed (2026-11-12): with traceback lines now windowed in, those
    # frames re-count the SAME failure already counted by the single
    # raise-site line matched above. One failure = one counted line.
    return {"ok": ok, "timeout": timeout}


def get_telegram_24h(
    path: Path = DAEMON_LOG, now: dt.datetime | None = None
) -> dict[str, int]:
    """Count telegram send successes and errors in the last 24h.

    Returns:
        {"success": int, "error": int}
    """
    lines = _cut_lines(_read_log_window(path), now=now)
    success = 0
    error = 0
    for line in lines:
        if "api.telegram.org" in line and "200 OK" in line:
            success += 1
        if "telegram" in line.lower() and " ERROR " in line:
            error += 1
    return {"success": success, "error": error}


def get_error_breakdown_24h(
    path: Path = DAEMON_LOG, now: dt.datetime | None = None
) -> dict[str, int]:
    """Categorize tracebacks by exception class in the last 24h.

    Returns:
        {ExceptionClassName: count}
    """
    lines = _cut_lines(_read_log_window(path), now=now)
    counts: dict[str, int] = {}
    for line in lines:
        # Match lines like "ClassName: message" or "raise ClassName"
        m = re.search(r"(\w+Error(?:\.\w+Error)*):", line)
        if not m:
            m = re.search(r"(?:^|\s)(\w+Error(?:\.\w+Error)*)(?:\s+raised|$)", line.strip())
        if not m:
            # Fallback: look for "raise ClassName"
            m = re.search(r"raise\s+(\w+Error|\w+Exception)", line)
        if m:
            exc = m.group(1)
            counts[exc] = counts.get(exc, 0) + 1
    return counts


# ---------------------------------------------------------------------------
# R-108a: error taxonomy, alert coverage, hourly error histogram.
#
# The old breakdown above counts exception names per line, which mixes
# unrelated failure classes into one number and hides coverage gaps (e.g.
# the 2026-11-04 evening: 1472 alerts dropped unaudited by frame-capture
# timeouts, reported as if they were a config typo). These three sections
# classify by exception type AND daemon context, track per-alert delivery,
# and localize bursts to the hour.
# ---------------------------------------------------------------------------

_TS_RE = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})")
_LV_RE = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d+ (\w+) ([\w/._-]+): (.*)$")
_EXC_RE = re.compile(r"^\s*([A-Za-z_][\w.]*(?:Error|Exception|Warning))(?::\s|$)")
_TIMEOUT_EXC = frozenset({"TimeoutError"})
_FRAMES_CTX = ("stage_load_frames", "frame_capture")
_VISION_CTX = ("vision_analyzer", "_post_vision")
_GATE_SUPP_RE = re.compile(
    r"pipeline: dropped alert_id=|suppress_unverified: no |quiet-hours: alert_id="
)
_PROCEED_RE = re.compile(r"pipeline: proceeded alert_id=(\S+)")
_DROPPED_RE = re.compile(r"pipeline: dropped alert_id=(\S+)")
_LOWCONF_RE = re.compile(
    r"\[([\w-]+)\] motion_gate:.*reason=(class_below_threshold|night_low_confidence)\b"
)
_NOFRAMES_RE = re.compile(
    r"suppress_unverified: no (?:frames captured|crops from motion gate) for alert_id=(\S+)"
)
_QUIET_RE = re.compile(r"quiet-hours: alert_id=(\S+)")
_TGFAIL_RE = re.compile(r"tg-send: alert_id=(\S+) TG#\d+ (?:unexpected|error=)")
_TGOOK_RE = re.compile(r"tg-send: alert_id=(\S+) TG#\d+ .*response=HTTP 200")
_PIPELINE_FAIL_RE = re.compile(r"pipeline\.run failed")


def _parse_event(block: list[str]) -> tuple[dt.datetime, str, str, str, list[str]] | None:
    """Parse one log event (header line + continuation lines).

    Returns (ts, level, logger, message, block) or None if the header does
    not match the daemon log format.
    """
    m = _LV_RE.match(block[0])
    ts_m = _TS_RE.match(block[0])
    if not m or not ts_m:
        return None
    try:
        ts = dt.datetime.strptime(ts_m.group(1), "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None
    return ts, m.group(1), m.group(2), m.group(3), block


def _iter_log_events(lines: list[str]):
    """Group raw log lines into events.

    An event is a timestamped header line plus its continuation lines
    (traceback frames carry no timestamp). The legacy ``_cut_lines`` drops
    continuation lines, which is why the old breakdown undercounted
    traceback-bearing errors; this grouping keeps them.
    """
    cur: list[str] | None = None
    for ln in lines:
        if _TS_RE.match(ln):
            if cur is not None:
                ev = _parse_event(cur)
                if ev is not None:
                    yield ev
            cur = [ln]
        elif cur is not None:
            cur.append(ln)
    if cur is not None:
        ev = _parse_event(cur)
        if ev is not None:
            yield ev


def _final_exception(block: str) -> str | None:
    """Name of the last exception line in a traceback block, if any."""
    exc = None
    for ln in block.splitlines():
        m = _EXC_RE.match(ln)
        if m:
            exc = m.group(1)
    return exc


def _classify_error_event(msg: str, block: str | list[str]) -> str:
    """Classify one ERROR event by exception type AND daemon context.

    Context = which code the traceback points at (function/module names),
    not message substring matching. Priority:
    telegram delivery > vision_backend_invalid token (R-110 classified
    drop line) > parse (JSONDecodeError) > database > timeout family
    (by context) > frame-capture RuntimeError > vision backend > other.
    """
    if isinstance(block, list):
        block = "\n".join(block)
    exc = _final_exception(block) or ""
    exc_simple = exc.rsplit(".", 1)[-1]  # concurrent.futures.TimeoutError -> TimeoutError
    if "TG#" in msg or "telegram" in msg.lower():
        return "telegram_api"
    if "vision_backend_invalid" in msg:
        return "vision_backend_invalid"
    if "JSONDecodeError" in block:
        return "parse_error"
    if exc.startswith("sqlite3"):
        return "database"
    if exc_simple in _TIMEOUT_EXC:
        if any(c in block for c in _FRAMES_CTX):
            return "frames_unavailable"
        if any(c in block for c in _VISION_CTX):
            return "vision_backend_timeout"
        return "other"
    if exc_simple in ("RuntimeError", "NoFramesCapturedError") and (
        any(c in block for c in _FRAMES_CTX) or "no frames captured" in block
    ):
        return "frames_unavailable"
    if exc_simple == "VisionAnalyzerError" and any(c in block for c in _VISION_CTX):
        return "vision_backend_timeout"
    return "other"


def get_error_taxonomy_24h(
    path: Path | None = None, now: dt.datetime | None = None
) -> dict[str, int]:
    """Classified breakdown of 24h log events into failure classes.

    Classes: frames_unavailable (timeout/RuntimeError at stage_load_frames),
    vision_backend_timeout, telegram_api, vision_backend_invalid (R-110
    classified drop token), parse_error (JSONDecodeError),
    database (sqlite3.*), gate_suppression (expected drop lines),
    other(<first-occurrence exception name>). Returns {class: count}.
    """
    path = path or DAEMON_LOG
    lines = _read_log_window(path)
    cutoff = (now or dt.datetime.now()) - dt.timedelta(hours=24)
    counts: dict[str, int] = {}
    other_hint: str | None = None
    for ts, level, _logger, msg, block in _iter_log_events(lines):
        if ts < cutoff:
            continue
        if level != "ERROR":
            if _GATE_SUPP_RE.search(msg):
                counts["gate_suppression"] = counts.get("gate_suppression", 0) + 1
            continue
        cls = _classify_error_event(msg, block)
        if cls == "other":
            if other_hint is None:
                block_text = block if isinstance(block, str) else "\n".join(block)
                other_hint = _final_exception(block_text) or msg[:30] or "unknown"
            key = f"other({other_hint})"
        else:
            key = cls
        counts[key] = counts.get(key, 0) + 1
    return counts


def _coverage_from_counts(
    go: int, suppress_expected: int, suppress_lowconf: int, dropped_infra: int
) -> dict[str, Any]:
    """Pure coverage math: pct = go / all four buckets, 1 decimal; warn < 90.0."""
    denom = go + suppress_expected + suppress_lowconf + dropped_infra
    pct = round(100.0 * go / denom, 1) if denom else 0.0
    return {
        "go": go,
        "suppress_expected": suppress_expected,
        "suppress_lowconf": suppress_lowconf,
        "dropped_infra": dropped_infra,
        "coverage_pct": pct,
        "warn": pct < 90.0,
    }


def get_alert_coverage_24h(
    path: Path | None = None, now: dt.datetime | None = None
) -> dict[str, Any]:
    """Alert delivery coverage for the last 24h, tracked per alert_id.

    Buckets:
      go               — proceeded past the gate and never dropped,
                         suppressed, or failed delivery
      suppress_expected — expected drops: ``pipeline: dropped`` (non-lowconf
                         reasons), ``suppress_unverified`` (no frames),
                         ``quiet-hours``
      suppress_lowconf  — gate low-confidence verdicts
                         (class_below_threshold / night_low_confidence)
      dropped_infra    — ``pipeline.run failed`` + ``vision_backend_invalid``
                         (R-110 classified drop) events + TG dispatch failures

    ``dropped_infra`` = ``pipeline.run failed`` / ``vision_backend_invalid``
    events + TG sends that failed
    with no successful delivery for that alert (an alert that got at least
    one ``response=HTTP 200`` is still delivered, so it stays in GO).
    """
    path = path or DAEMON_LOG
    lines = _read_log_window(path)
    cutoff = (now or dt.datetime.now()) - dt.timedelta(hours=24)
    proceed: set[str] = set()
    dropped: set[str] = set()
    lowconf: set[str] = set()
    no_frames: set[str] = set()
    quiet: set[str] = set()
    tg_fail: set[str] = set()
    tg_ok: set[str] = set()
    infra_fail = 0
    for ts, level, _logger, msg, _block in _iter_log_events(lines):
        if ts < cutoff:
            continue
        m = _PROCEED_RE.search(msg)
        if m:
            proceed.add(m.group(1))
            continue
        m = _DROPPED_RE.search(msg)
        if m:
            dropped.add(m.group(1))
            continue
        m = _LOWCONF_RE.search(msg)
        if m:
            lowconf.add(m.group(1))
            continue
        m = _NOFRAMES_RE.search(msg)
        if m:
            no_frames.add(m.group(1))
            continue
        m = _QUIET_RE.search(msg)
        if m:
            quiet.add(m.group(1))
            continue
        m = _TGFAIL_RE.search(msg)
        if m:
            tg_fail.add(m.group(1))
            continue
        m = _TGOOK_RE.search(msg)
        if m:
            tg_ok.add(m.group(1))
            continue
        if level == "ERROR" and (
            "vision_backend_invalid" in msg or _PIPELINE_FAIL_RE.search(msg)
        ):
            infra_fail += 1
    tg_failed_only = tg_fail - tg_ok
    dropped_infra = infra_fail + len(tg_failed_only)
    go = len(proceed - dropped - lowconf - quiet - tg_failed_only)
    suppress_expected = len(dropped - lowconf) + len(no_frames) + len(quiet)
    suppress_lowconf = len(lowconf)
    return _coverage_from_counts(
        go, suppress_expected, suppress_lowconf, dropped_infra
    )


def get_alert_crashes_24h(now: dt.datetime | None = None) -> dict[str, Any]:
    """Persistent /alert pipeline crash counts for the report window.

    Card t_42dbd5be: the generic /alert exception arm answered HTTP 200
    {"status": "error"} with no durable record — a 339-alert silent-loss
    burst (Dec 5-14) stayed invisible until manual log forensics. The daemon
    now persists every crash to data/crash_metrics.json via
    infra.crash_metrics (survives process restarts).

    Card t_8e7d8fb4 (2026-12-19 review F2/F4): the store is hourly +
    per-exception-type {"YYYY-MM-DD": {"HH": {"ExcType": n}}}, so this
    collector sums ONLY hour buckets whose hour-start falls inside the 24h
    window (now - 24h .. now). Day-granular legacy int entries have no hour
    and are excluded from the window (their totals stay readable through
    crash_metrics.read_crash_counts) — the crash line can no longer report
    calendar-day counts that the 24h error breakdown does not see.

    Returns {"total": N, "per_type": {ExcType: n}, "per_day": {"YYYY-MM-DD": n}}
    where per_day counts only the in-window hour buckets. Zero crashes ->
    total 0 and the renderers stay silent (FAIL-only convention).
    """
    from infra import crash_metrics

    # DTZ005 suppressed below (end-of-line noqa): module convention is naive
    # local wall time everywhere in this report — log timestamps are parsed
    # naive by _parse_event and every sibling _24h collector defaults the
    # same way. Callers pass build_report's now.
    now = now or dt.datetime.now()  # noqa: DTZ005
    cutoff = now - dt.timedelta(hours=24)
    per_day: dict[str, int] = {}
    per_type: dict[str, int] = {}
    for day, hours in sorted(crash_metrics.read_crash_buckets().items()):
        try:
            day_dt = dt.date.fromisoformat(day)
        except ValueError:
            continue
        for hour, type_counts in sorted(hours.items()):
            if hour not in crash_metrics.HOUR_KEYS:
                # Legacy day-granular bucket (_legacy): no hour, not windowable.
                continue
            bucket_start = dt.datetime(
                day_dt.year,
                day_dt.month,
                day_dt.day,
                int(hour),
                0,
                0,
                tzinfo=now.tzinfo,
            )
            if not (cutoff <= bucket_start <= now):
                continue
            bucket_total = sum(type_counts.values())
            per_day[day] = per_day.get(day, 0) + bucket_total
            for exc_type, n in type_counts.items():
                per_type[exc_type] = per_type.get(exc_type, 0) + n
    return {
        "total": sum(per_day.values()),
        "per_type": per_type,
        "per_day": per_day,
    }


def _format_crash_type_split(per_type: dict[str, int]) -> str:
    """Render the crash per-exception-type split deterministically.

    Descending count, then exception name — e.g. ``TimeoutError: 3, ValueError: 2``.
    Empty mapping -> empty string (caller renders total only).
    """
    return ", ".join(
        f"{exc_type}: {n}"
        for exc_type, n in sorted(per_type.items(), key=lambda x: (-x[1], x[0]))
    )


def get_error_histogram_24h(
    path: Path | None = None, now: dt.datetime | None = None
) -> list[int]:
    """Hourly counts of ERROR events (all taxonomy classes) over the last 24h.

    Returns 24 ints indexed by hour-of-day (local). Bursts localize to the
    hour, e.g. the 2026-11-04 evening frame-capture burst.
    """
    path = path or DAEMON_LOG
    cutoff = (now or dt.datetime.now()) - dt.timedelta(hours=24)
    buckets = [0] * 24
    for ts, level, _logger, _msg, _block in _iter_log_events(_read_log_window(path)):
        if level == "ERROR" and ts >= cutoff:
            buckets[ts.hour] += 1
    return buckets


def get_listener_restart_count_24h(
    path: Path = DAEMON_LOG, now: dt.datetime | None = None
) -> int:
    """Count listener bootstrap/restart events in the last 24h.

    Returns count of lines matching 'listener: bootstrap' or 'bootstrap'
    markers in daemon.log.
    """
    lines = _cut_lines(_read_log_window(path), now=now)
    count = 0
    for line in lines:
        if "bootstrap" in line.lower():
            count += 1
    return count


def _cam_connections_from_heartbeat() -> dict[str, int]:
    """Return per-cam connection counts from the latest heartbeat lines.

    Reads the most recent camera_health entries (every 10 min) and counts
    how many healthy=True entries each cam has.  A cam with at least one
    healthy=True heartbeat in the last few windows is considered connected.
    Uses heartbeat data (not lsof) so it survives listener mid-restart
    gaps where lsof returns zero ESTABLISHED connections.

    Returns: {alias: connection_count}
    """
    lines = _read_log_tail(DAEMON_LOG, max_lines=200)  # last 200 lines covers ~33 min
    counts: dict[str, int] = {c["alias"]: 0 for c in CAMS()}
    # Walk backwards from latest; stop once we've seen all 6 cams.
    seen: set[str] = set()
    for line in reversed(lines):
        m = re.search(
            r"camera_health:\s+id=(\S+)\s+healthy=(\S+)",
            line,
        )
        if not m:
            continue
        hid = m.group(1)
        healthy = m.group(2) == "True"
        # Map health ID -> short alias
        alias = None
        for sa, hi in _ALIAS_TO_HEALTH_ID.items():
            if hi == hid:
                alias = sa
                break
        if not alias or alias in seen:
            continue
        if healthy:
            counts[alias] += 1
        seen.add(alias)
        if len(seen) >= 6:
            break
    return counts


def get_per_cam_status() -> list[dict[str, Any]]:
    """For each cam, return connection count and (if reachable) CPU% via reolink-cli.

    Uses heartbeat data (not lsof) for connection counts so the report
    survives listener mid-restart gaps where lsof returns zero ESTABLISHED
    connections.  CPU/encode come from reolink-cli.  Skips cams that fail fast.
    """
    cam_results: list[dict[str, Any]] = []
    # Get connection counts from heartbeat data
    rtsp_counts = _cam_connections_from_heartbeat()

    # For CPU, use reolink-cli per cam. Use env-passed password from camera-creds.env
    # so we don't expose the password in argv. Skip if env not set (caller's problem).
    password = _get_shared_cam_password()
    for cam in CAMS():
        info: dict[str, Any] = {
            "alias": cam["alias"],
            "ip": cam["ip"],
            "label": cam["label"],
            "model": cam["model"],
            "rtsp_conns": rtsp_counts.get(cam["alias"], 0),
            "cpu_pct": None,
            "encode_main": None,
            "reachable": False,
        }
        if not password or not REOLINK_CLI.exists():
            cam_results.append(info)
            continue
        env = {**os.environ, "REOLINK_PASSWORD": password}
        # Performance (CPU)
        try:
            r = subprocess.run(
                [
                    str(REOLINK_CLI), "--gateway-addr", "127.0.0.1:9000",
                    "--host", f"{cam['ip']}:9000", "--user", "admin",
                    "config", "get", "performance", "--output", "json",
                ],
                env=env, capture_output=True, text=True, timeout=8,
            )
            if r.returncode == 0:
                d = json.loads(r.stdout)
                v = (d.get("data") or {}).get("value") or {}
                if v:
                    info["reachable"] = True
                    info["cpu_pct"] = v.get("cpuUsedPercent")
        except (subprocess.TimeoutExpired, json.JSONDecodeError, OSError):
            pass
        # Encode main
        try:
            r = subprocess.run(
                [
                    str(REOLINK_CLI), "--gateway-addr", "127.0.0.1:9000",
                    "--host", f"{cam['ip']}:9000", "--user", "admin",
                    "encode", "get", "--output", "json",
                ],
                env=env, capture_output=True, text=True, timeout=8,
            )
            if r.returncode == 0:
                d = json.loads(r.stdout)
                main = (d.get("data") or {}).get("main") or {}
                if main:
                    info["encode_main"] = (
                        f"{main.get('width', '?')}x{main.get('height', '?')}"
                        f"@{main.get('fps', '?')}fps {main.get('codec', '?')}"
                    )
        except (subprocess.TimeoutExpired, json.JSONDecodeError, OSError):
            pass
        cam_results.append(info)
    return cam_results


def _listener_pid_or_placeholder() -> str:
    """Return the listener PID, or '1' (a no-match) if not running."""
    rc, out, _ = _run(["launchctl", "list"], timeout=5)
    if rc != 0:
        return "1"
    for line in out.splitlines():
        if LISTENER_PLIST in line:
            parts = line.split()
            if parts and parts[0].isdigit():
                return parts[0]
    return "1"


def _get_shared_cam_password() -> str:
    """Read the shared Reolink admin password from camera-creds.env. Empty if missing."""
    creds_file = PROJECT_ROOT / "camera-creds.env"
    if not creds_file.exists():
        return ""
    try:
        for line in creds_file.read_text().splitlines():
            if line.startswith("FRONT_HTTP_PASS="):
                return line.split("=", 1)[1].strip()
    except OSError:
        return ""
    return ""


def get_webhook_activity_24h() -> dict[str, int]:
    """Count POST /alert entries in the last 24h of daemon.log, broken down by source IP.

    Returns: {cam_alias: count} plus an 'other' bucket for non-cam sources.
    """
    log_lines = _read_log_window(DAEMON_LOG)
    if not log_lines:
        return {}
    cutoff = dt.datetime.now() - dt.timedelta(hours=24)
    ip_to_alias = {c["ip"]: c["alias"] for c in CAMS()}
    counts: dict[str, int] = {c["alias"]: 0 for c in CAMS()}
    counts["other"] = 0
    pat = re.compile(
        r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}).*?(\d+\.\d+\.\d+\.\d+).*POST /alert"
    )
    for line in log_lines:
        m = pat.match(line)
        if not m:
            continue
        try:
            ts = dt.datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")
        except ValueError:
            continue
        if ts < cutoff:
            continue
        ip = m.group(2)
        alias = ip_to_alias.get(ip, "other")
        counts[alias] += 1
    return counts


def get_error_count_24h() -> int:
    """Count ERROR and Traceback lines in the last 24h of daemon.log."""
    log_lines = _read_log_window(DAEMON_LOG)
    if not log_lines:
        return 0
    cutoff = dt.datetime.now() - dt.timedelta(hours=24)
    n = 0
    for line in log_lines:
        m = re.match(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})", line)
        if not m:
            continue
        try:
            ts = dt.datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")
        except ValueError:
            continue
        if ts < cutoff:
            continue
        if " ERROR " in line or "Traceback" in line:
            n += 1
    return n


def get_disk_usage() -> dict[str, Any]:
    """Return free GiB on the project volume and daemon.log size in MiB.

    Both use binary units (1024**3 / 1024**2); the report labels them GiB/MiB
    to match the math (R-108b). The dict keys keep the historical ``_gb`` /
    ``_mb`` names for backward compatibility with the renderers.
    """
    try:
        usage = shutil.disk_usage(PROJECT_ROOT)
        free_gb = round(usage.free / 1024**3, 1)
    except OSError:
        free_gb = None
    log_mb: float | None = None
    if DAEMON_LOG.exists():
        try:
            log_mb = round(DAEMON_LOG.stat().st_size / 1024**2, 1)
        except OSError:
            pass
    return {"free_gb": free_gb, "daemon_log_mb": log_mb}


# ---------------------------------------------------------------------------
# Camera health from the metrics collector DB (R-108b).
# ---------------------------------------------------------------------------
def _fmt_num(v: float | None, dec: int = 2) -> str:
    """Format a stat for display; None -> 'n/a' (graceful degradation)."""
    return "n/a" if v is None else f"{v:.{dec}f}"


def _percentile(values: list[float], p: float) -> float | None:
    """Linear-interpolation percentile (numpy 'linear' method), no deps."""
    if not values:
        return None
    vs = sorted(values)
    if len(vs) == 1:
        return vs[0]
    k = (len(vs) - 1) * (p / 100.0)
    f = math.floor(k)
    c = math.ceil(k)
    if f == c:
        return vs[int(k)]
    return vs[f] * (c - k) + vs[c] * (k - f)


def get_camera_health_24h(
    db_path: str | os.PathLike | None = None,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """Per-camera health from the metrics collector DB over the last 24h.

    Reads data/camera_metrics.db read-only (uri mode=ro). Per camera (alias):
      - latency_system_general: median + p95 (seconds; the collector stores
        milliseconds, converted here)
      - latency_encode: median (seconds; same ms->s conversion. The card's
        "enc utilization %" has no collector metric, so we surface the real
        encode latency and label it as such)
      - cpu: mean where valid=1 (percent)
      - firmware: latest version string (the collector stores the version in
        ``extra``; it has no uptime metric, so the report surfaces the version)
      - invalid_count: number of valid=0 samples
    A camera is flagged when median latency_system_general >
    CAM_HEALTH_LATENCY_FLAG_S (3.0s) OR mean cpu (valid=1) >
    CAM_HEALTH_CPU_FLAG_PCT (85).

    Degrades gracefully: each stat is None -> "n/a" when the metric has no
    rows in the window (cpu/fps series are currently stale while latency_* is
    fresh). Absent DB or empty window -> {"no_data": True} so the report
    prints "collector: no data" and still exits 0.
    """
    if db_path is None:
        db_path = METRICS_DB
    now = now or dt.datetime.now()
    cutoff = (now - dt.timedelta(hours=24)).isoformat(timespec="seconds")
    if not os.path.exists(db_path):
        return {"no_data": True}
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    except sqlite3.Error:
        return {"no_data": True}
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT alias, metric, value, extra, valid FROM metrics "
            "WHERE ts >= ? ORDER BY ts",
            (cutoff,),
        )
        rows = cur.fetchall()
    except sqlite3.Error:
        rows = []
    finally:
        conn.close()
    if not rows:
        return {"no_data": True}

    by_alias: dict[str, list[tuple]] = {}
    for alias, metric, value, extra, valid in rows:
        by_alias.setdefault(alias, []).append((metric, value, extra, valid))

    out: dict[str, Any] = {}
    for alias, samples in by_alias.items():
        def _vals(metric: str, valid_only: bool = False) -> list[float]:
            return [
                v
                for (m, v, _e, val) in samples
                if m == metric and isinstance(v, (int, float))
                and (not valid_only or val == 1)
            ]

        # The collector (R-050a) stores latency_* in MILLISECONDS; the card's
        # AC wants seconds, so convert at the point of use. The 3.0 s flag
        # threshold below is then compared against seconds.
        lat_sys = [v / 1000.0 for v in _vals("latency_system_general", valid_only=True)]
        lat_enc = [v / 1000.0 for v in _vals("latency_encode", valid_only=True)]
        cpu = _vals("cpu", valid_only=True)
        invalid_count = sum(1 for (_m, _v, _e, val) in samples if val == 0)
        # firmware rows are ts-ordered, so the last extra is the latest version.
        fw_versions = [e for (m, _v, e, _val) in samples if m == "firmware" and e]
        firmware = fw_versions[-1] if fw_versions else None

        med_sys = statistics.median(lat_sys) if lat_sys else None
        p95_sys = _percentile(lat_sys, 95) if lat_sys else None
        med_enc = statistics.median(lat_enc) if lat_enc else None
        cpu_avg = (sum(cpu) / len(cpu)) if cpu else None

        flagged = (
            (med_sys is not None and med_sys > CAM_HEALTH_LATENCY_FLAG_S)
            or (cpu_avg is not None and cpu_avg > CAM_HEALTH_CPU_FLAG_PCT)
        )
        out[alias] = {
            "latency_system_general": {"median": med_sys, "p95": p95_sys},
            "latency_encode": {"median": med_enc},
            "cpu": {"avg": cpu_avg},
            "firmware": firmware,
            "invalid_count": invalid_count,
            "flagged": flagged,
        }
    return out


# ---------------------------------------------------------------------------
# Recipe drift audit (added 2026-12-12 after the drive-in miss incident:
# OFS/OFG/OFP motion sensitivity had silently reverted to ~10-11 vs recipe
# 25. OFP/OBS were running the 2026-11-16 OTA build; Reolink firmware
# updates reset sliders to factory defaults (~10). No audit existed, so the
# drift was caught only by a missed drive-in alert. This section reads the
# camera-side settings into every daily report and FAILs only when a value
# differs from the approved recipe (operator preference: FAIL-only
# surfaces). Catches the same class of failure within 24h.
# ---------------------------------------------------------------------------
RECIPE_AUDIT_ENABLED = os.environ.get("RECIPE_AUDIT_ENABLED", "1") == "1"  # 1=ON, 0=OFF

# Substring a compliant webhook URL must contain (listener endpoint; the
# port is stable across LAN IP changes).
WEBHOOK_URL_MARKER = ":8090/alert"

# Golden camera-side settings as of 2026-12-12 (live-verified via the
# reolink-cli gateway + CGI GetWebHook). Fleet motion recipe: 25
# (tune_510a_motion_sensitivity.py, 2026-08-06 rollout; <=15 does not
# trigger on slow vehicles per Reolink KB). BACK runs 36 and OBS 26 —
# accepted baselines, not drift. FRONT sits at 1 (porch low-noise;
# operator decision on raising it pending as of 2026-12-12). An intentional
# change must update this dict in the same commit that changes a camera.
EXPECTED_RECIPE: dict[str, dict[str, Any]] = {
    "FRONT": {"motion_en": True, "motion_sens": 25},  # raised 1->25, operator ok 2026-12-12
    "BACK":  {"motion_en": True, "motion_sens": 36},
    "OFG":   {"motion_en": True, "motion_sens": 25},
    "OFP":   {"motion_en": True, "motion_sens": 25},
    "OFS":   {"motion_en": True, "motion_sens": 25},
    "OBS":   {"motion_en": True, "motion_sens": 26},
}

# AI sliders are uniform fleet-wide (verified 2026-12-12).
EXPECTED_AI = {"person": 50, "vehicle": 50, "dog_cat": 30}
EXPECTED_AI_STAY = 2

# Designed main-stream frame rate. All six cameras drifted 2 -> 15 fps in a
# firmware auto-update on 2026-11-11 and nothing caught it (US-119); the
# drift audit now FAILs any camera whose main stream is not at 2 fps.
EXPECTED_MAIN_FPS = 2


def evaluate_cam_recipe(
    alias: str, observed: dict[str, Any], webhook_ok: bool | None
) -> list[str]:
    """Pure: compare one camera's observed sliders to the expected recipe.

    observed keys: motion_en, motion_sens, ai_person, ai_vehicle, ai_pet,
    ai_stay, main_fps (None = read failed). webhook_ok: True/False, None =
    unreadable. Returns human-readable drift strings; empty list == compliant.
    An unreadable value FAILS the camera: an unreachable camera is drift
    for alerting purposes; silent is not compliant.
    """
    exp = EXPECTED_RECIPE.get(alias)
    if exp is None:
        return [f"no recipe entry for {alias}"]
    drift: list[str] = []
    for key in ("motion_en", "motion_sens"):
        want, got = exp[key], observed.get(key)
        if got is None:
            drift.append(f"{key} unreadable (want {want})")
        elif got != want:
            drift.append(f"{key}={got} want {want}")
    for t in ("person", "vehicle", "dog_cat"):
        want, got = EXPECTED_AI[t], observed.get(f"ai_{t}")
        if got is None:
            drift.append(f"ai_{t} unreadable (want {want})")
        elif got != want:
            drift.append(f"ai_{t}={got} want {want}")
    stay = observed.get("ai_stay")
    if stay is None:
        drift.append(f"ai_stay unreadable (want {EXPECTED_AI_STAY})")
    elif stay != EXPECTED_AI_STAY:
        drift.append(f"ai_stay={stay} want {EXPECTED_AI_STAY}")
    main_fps = observed.get("main_fps")
    if main_fps is None:
        drift.append(f"main_fps unreadable (want {EXPECTED_MAIN_FPS})")
    elif main_fps != EXPECTED_MAIN_FPS:
        drift.append(f"main_fps={main_fps} want {EXPECTED_MAIN_FPS}")
    if webhook_ok is False:
        drift.append("webhook slot0 not set/enabled")
    elif webhook_ok is None:
        drift.append("webhook unreadable")
    return drift


def _cli_detect(cam_ip: str, password: str, extra_args: list[str]) -> dict | None:
    """reolink-cli 'detect' subcommand via the local gateway. None on failure.

    Gateway (com.farm.reolink.gateway, 127.0.0.1:9000) is launchd-managed and
    already relied on by get_per_cam_status. Password via env, never argv.
    """
    if not REOLINK_CLI.exists() or not password:
        return None
    env = {**os.environ, "REOLINK_PASSWORD": password}
    try:
        r = subprocess.run(
            [
                str(REOLINK_CLI), "--gateway-addr", "127.0.0.1:9000",
                "--host", f"{cam_ip}:9000", "--user", "admin",
                "detect", *extra_args, "--output", "json",
            ],
            env=env, capture_output=True, text=True, timeout=8,
        )
        if r.returncode != 0:
            return None
        d = json.loads(r.stdout)
        return d.get("data") if d.get("ok") else None
    except (subprocess.TimeoutExpired, json.JSONDecodeError, OSError):
        return None


def _cli_encode_get(cam_ip: str, password: str) -> dict | None:
    """reolink-cli 'encode get' via the local gateway. None on failure.

    Top-level subcommand (not under 'detect'), same gateway/password shape
    as _cli_detect. Returns the parsed 'data' dict (data.main has fps).
    """
    if not REOLINK_CLI.exists() or not password:
        return None
    env = {**os.environ, "REOLINK_PASSWORD": password}
    try:
        r = subprocess.run(
            [
                str(REOLINK_CLI), "--gateway-addr", "127.0.0.1:9000",
                "--host", f"{cam_ip}:9000", "--user", "admin",
                "encode", "get", "--output", "json",
            ],
            env=env, capture_output=True, text=True, timeout=8, check=False,
        )
        if r.returncode != 0:
            return None
        d = json.loads(r.stdout)
        return d.get("data") if d.get("ok") else None
    except (subprocess.TimeoutExpired, json.JSONDecodeError, OSError):
        return None


def _parse_main_fps(enc: dict | None) -> int | float | None:
    """Main-stream fps from an encode-get data dict; None when unreadable."""
    main = (enc or {}).get("main") or {}
    v = main.get("fps")
    if v is None:
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return int(f) if f.is_integer() else f


def _cam_webhook_ok(cam_ip: str, password: str) -> bool | None:
    """True/False when readable, None when unreachable.

    CGI v20: plaintext JSON Login REQUIRES a ClientInfo block (without it the
    camera returns rspCode -7 even with correct credentials — verified live
    2026-12-12). GetMdAlarm/GetAiAlarm GET/POST are broken on this firmware
    generation (-3/-56); do NOT use them here — motion/AI come from the
    reolink-cli gateway instead. GetWebHook GET works.
    """
    if not password:
        return None
    try:
        body = [{"cmd": "Login", "action": 0, "param": {
            "User": {"userName": "admin", "password": password},
            "ClientInfo": {"name": "daily-status", "model": "Mac mini",
                          "apiVersion": "v0.1", "firmwareVersion": "n/a"},
        }}]
        r = httpx.post(f"http://{cam_ip}/cgi-bin/api.cgi?cmd=Login",
                       json=body, timeout=8)
        j = r.json()[0]
        if j.get("code") != 0:
            return None
        tok = j["value"]["Token"]["name"]
        r = httpx.get(
            f"http://{cam_ip}/cgi-bin/api.cgi?cmd=GetWebHook&token={tok}",
            timeout=8)
        slots = r.json()[0].get("value", {}).get("WebHook", [])
        # Exactly one ENABLED slot carrying the listener URL, on slot 0 or 1.
        # Zero = webhook dead (October OFP wipe mode). Two = duplicate-delivery
        # regression (FRONT carried slot0+slot1 dupes until 2026-12-12; note the
        # 833A firmware API would not move the survivor back to slot0, so slot
        # position is not part of the contract — count and URL are).
        active = [s for s in slots
                  if s.get("indexEnable") == 1
                  and WEBHOOK_URL_MARKER in (s.get("hookUrl") or "")]
        if len(active) == 0:
            return False
        if len(active) > 1:
            return False
        return active[0].get("index") in (0, 1)
    except Exception:
        return None


def get_recipe_drift() -> dict[str, Any]:
    """Per-camera camera-side settings vs EXPECTED_RECIPE.

    Returns {"fail": <n cams drifting>, "cams": [{alias, ok, drift[],
    observed{}}]}. Read-only by design — flags, never re-applies;
    re-application stays an operator-sanctioned action
    (scripts/reapply_motion_recipe.py).
    """
    out: dict[str, Any] = {"fail": 0, "cams": []}
    if not RECIPE_AUDIT_ENABLED:
        return out
    password = _get_shared_cam_password()
    for cam in CAMS():
        alias, ip = cam["alias"], cam["ip"]
        observed: dict[str, Any] = {}
        md = _cli_detect(ip, password, ["motion", "get"]) or {}
        observed["motion_en"] = md.get("enable")
        observed["motion_sens"] = md.get("sensitivity")
        stays: list[int] = []
        for t in ("person", "vehicle", "dog_cat"):
            ai = _cli_detect(ip, password, ["ai", "get", "--type", t]) or {}
            observed[f"ai_{t}"] = ai.get("sensitivity")
            if ai.get("stayTime") is not None:
                stays.append(int(ai["stayTime"]))
        observed["ai_stay"] = max(stays) if stays else None
        enc = _cli_encode_get(ip, password)
        observed["main_fps"] = _parse_main_fps(enc)
        wh = _cam_webhook_ok(ip, password)
        if not password:
            drift = ["camera password unavailable"]
        else:
            drift = evaluate_cam_recipe(alias, observed, wh)
        out["cams"].append({
            "alias": alias, "ok": not drift, "drift": drift,
            "observed": {**observed, "webhook": wh},
        })
        if drift:
            out["fail"] += 1
    return out


# ---------------------------------------------------------------------------
# Top-level build (pure: data only, no I/O).
# ---------------------------------------------------------------------------
def build_report(now: dt.datetime | None = None) -> dict[str, Any]:
    """Collect all daily-report data into a single dict.

    Args:
        now: Override the current time (for deterministic tests). Defaults to now().

    Returns:
        dict with keys: generated_at, listener, cams, webhooks_24h, errors_24h,
        disk, error_taxonomy, alert_coverage, error_histogram_24h,
        alert_crashes (card t_42dbd5be: persistent /alert pipeline crash
        counter, FAIL-only line when total > 0),
        history_24h (per_cam, funnel, vision, telegram, errors, restarts).
    """
    now = now or dt.datetime.now()
    return {
        "generated_at": now.isoformat(timespec="seconds"),
        "listener": get_listener_status(),
        "cams": get_per_cam_status(),
        "webhooks_24h": get_webhook_activity_24h(),
        "errors_24h": get_error_count_24h(),
        "disk": get_disk_usage(),
        # R-108a: classified taxonomy + per-alert coverage + hourly histogram.
        "error_taxonomy": get_error_taxonomy_24h(now=now),
        "alert_coverage": get_alert_coverage_24h(now=now),
        "error_histogram_24h": get_error_histogram_24h(now=now),
        # R-108b: per-camera latency/health from the metrics collector DB.
        "cam_health": get_camera_health_24h(now=now),
        # 2026-12-12: camera-side settings drift vs approved recipe.
        "recipe_drift": get_recipe_drift(),
        # Card t_42dbd5be: persistent /alert pipeline crash counter
        # (data/crash_metrics.json); FAIL-only line when total > 0.
        "alert_crashes": get_alert_crashes_24h(now=now),
        "history_24h": {
            "per_cam": get_per_cam_24h(),
            "funnel": get_pipeline_funnel_24h(now),
            "vision": get_vision_24h(),
            "telegram": get_telegram_24h(),
            "errors": get_error_breakdown_24h(),
            "restarts": get_listener_restart_count_24h(),
        },
    }


# ---------------------------------------------------------------------------
# Pure render: dict -> HTML.
# ---------------------------------------------------------------------------
def _fmt_uptime(s: int | None) -> str:
    if s is None:
        return "—"
    days, rem = divmod(s, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, _ = divmod(rem, 60)
    if days:
        return f"{days}d {hours}h {minutes}m"
    if hours:
        return f"{hours}h {minutes}m"
    return f"{minutes}m"


def _cpu_class(cpu: int | None) -> str:
    if cpu is None:
        return "cam-unknown"
    if cpu >= CPU_CRIT_PCT:
        return "cam-crit"
    if cpu >= CPU_WARN_PCT:
        return "cam-warn"
    return "cam-ok"


def _rtsp_class(conns: int) -> str:
    return "cam-ok" if conns >= 1 else "cam-crit"


# ---------------------------------------------------------------------------
# Pipeline funnel (per-cam, last 24h) — data/events/*/event.json.
# The authoritative stage records: every webhook that reaches the daemon
# writes an event.json with gate/vm1/vm2/dropped, keyed by camera_id.
# Counting log lines for VM stages double-counts (httpx emits per retry)
# and misses camera-side webhooks that never reach the pipeline, so we
# use the event records instead. (Added 2026-10-23.)
# ---------------------------------------------------------------------------

EVENTS_DIR = PROJECT_ROOT / "data" / "events"

_HEALTH_ID_TO_ALIAS = {v: k for k, v in _ALIAS_TO_HEALTH_ID.items()}


def get_pipeline_funnel_24h(now: dt.datetime | None = None) -> dict[str, dict[str, int]]:
    """Per-camera pipeline stage counts for the last 24 hours.

    Stages (each a subset of the previous):
      evaluated  — webhooks that reached the pipeline and got a gate decision
      gate_pass  — gate classified person/vehicle
      vm1        — VM1 verification ran
      vm2        — VM2 detail classification ran
      shipped    — notification sent (vm2 ran and not dropped)

    Returns:
        {alias: {evaluated, gate_pass, vm1, vm2, shipped}}
    """
    now = now or dt.datetime.now()
    cut = now - dt.timedelta(hours=24)
    out: dict[str, dict[str, int]] = {
        alias: {"evaluated": 0, "gate_pass": 0, "vm1": 0, "vm2": 0, "shipped": 0}
        for alias in _ALIAS_TO_HEALTH_ID
    }
    if not EVENTS_DIR.exists():
        return out
    for d in EVENTS_DIR.iterdir():
        f = d / "event.json"
        if not f.is_file():
            continue
        try:
            ev = json.loads(f.read_text())
        except Exception:
            continue
        ts_s = ev.get("started_at") or ev.get("finished_at") or ""
        try:
            ts = dt.datetime.fromisoformat(ts_s.replace("Z", "+00:00"))
            if ts.tzinfo is not None:
                ts = ts.astimezone().replace(tzinfo=None)
        except ValueError:
            continue
        if not (cut <= ts < now):
            continue
        alias = _HEALTH_ID_TO_ALIAS.get(ev.get("camera_id") or "")
        if alias is None:
            continue
        counts = out[alias]
        counts["evaluated"] += 1
        gate_cls = (ev.get("gate") or {}).get("classification")
        if gate_cls in ("person", "vehicle"):
            counts["gate_pass"] += 1
        if isinstance(ev.get("vm1"), dict):
            counts["vm1"] += 1
        if isinstance(ev.get("vm2"), dict):
            counts["vm2"] += 1
            if ev.get("dropped") in (None, "None"):
                counts["shipped"] += 1
    return out


def render_html(report: dict[str, Any]) -> str:
    """Render the report dict as a self-contained HTML document (no external assets)."""
    listener = report["listener"]
    cams = report["cams"]
    webhooks = report["webhooks_24h"]
    errors = report["errors_24h"]
    disk = report["disk"]
    gen = report["generated_at"]
    h24 = report.get("history_24h", {})
    per_cam = h24.get("per_cam", {})
    funnel = h24.get("funnel", {})
    vision = h24.get("vision", {})
    telegram = h24.get("telegram", {})
    error_breakdown = h24.get("errors", {})
    restarts = h24.get("restarts", 0)

    # Listener summary
    pid = listener.get("pid")
    pid_str = str(pid) if pid is not None else "DOWN"
    uptime_str = _fmt_uptime(listener.get("uptime_s"))
    ports_html = " ".join(
        f'<span class="port port-{"ok" if ok else "bad"}">:{p}</span>'
        for p, ok in sorted(listener.get("ports", {}).items())
    )
    listener_class = "section section-ok" if listener.get("all_ports_up") and pid else "section section-bad"

    # Per-cam table rows (current state)
    cam_rows = []
    for c in cams:
        cpu = c.get("cpu_pct")
        cpu_str = f"{cpu}%" if cpu is not None else "—"
        rtsp = c.get("rtsp_conns", 0)
        rtsp_str = f"{rtsp} conn" if rtsp == 1 else f"{rtsp} conns"
        encode_str = c.get("encode_main") or "—"
        row_class = f"{_rtsp_class(rtsp)} {_cpu_class(cpu)}"
        cam_rows.append(
            f'<tr class="{row_class}">'
            f"<td>{escape(c['alias'])}</td>"
            f"<td>{escape(c.get('label', ''))}</td>"
            f"<td>{escape(c.get('model', ''))}</td>"
            f"<td class='num'>{rtsp_str}</td>"
            f"<td class='num'>{cpu_str}</td>"
            f"<td><code>{escape(encode_str)}</code></td>"
            f"</tr>"
        )

    # Last-24h per-cam table rows
    cam_rows_24h = []
    for alias in ["FRONT", "BACK", "OFG", "OFP", "OFS", "OBS"]:
        d = per_cam.get(alias, {})
        uptime = d.get("uptime_pct", 0.0)
        reconnects = d.get("reconnects", 0)
        frames = d.get("frames_processed", 0)
        uptime_class = "cam-ok" if uptime >= 95 else ("cam-warn" if uptime >= 80 else "cam-crit")
        cam_rows_24h.append(
            f'<tr class="{uptime_class}">'
            f"<td>{escape(alias)}</td>"
            f"<td class='num'>{uptime}%</td>"
            f"<td class='num'>{reconnects}</td>"
            f"<td class='num'>{frames:,}</td>"
            f"</tr>"
        )

    # Pipeline funnel rows (webhook -> gate -> VM1 -> VM2 -> shipped)
    funnel_rows = []
    for alias in ["FRONT", "BACK", "OFG", "OFP", "OFS", "OBS"]:
        fn = funnel.get(alias, {})
        funnel_rows.append(
            "<tr>"
            f"<td>{escape(alias)}</td>"
            f"<td class='num'>{webhooks.get(alias, 0):,}</td>"
            f"<td class='num'>{fn.get('evaluated', 0):,}</td>"
            f"<td class='num'>{fn.get('gate_pass', 0):,}</td>"
            f"<td class='num'>{fn.get('vm1', 0):,}</td>"
            f"<td class='num'>{fn.get('vm2', 0):,}</td>"
            f"<td class='num'>{fn.get('shipped', 0):,}</td>"
            "</tr>"
        )
    funnel_totals = {
        k: sum(funnel.get(a, {}).get(k, 0) for a in funnel)
        for k in ("evaluated", "gate_pass", "vm1", "vm2", "shipped")
    }

    # Error breakdown rows
    error_rows = "".join(
        f"<tr><td>{escape(exc)}</td><td class='num'>{cnt}</td></tr>"
        for exc, cnt in sorted(error_breakdown.items(), key=lambda x: -x[1])
    )

    # R-108a: alert coverage + error taxonomy + hourly histogram
    coverage = report.get("alert_coverage") or {}
    taxonomy = report.get("error_taxonomy") or {}
    histogram = report.get("error_histogram_24h") or []

    cov_go = coverage.get("go", 0)
    cov_se = coverage.get("suppress_expected", 0)
    cov_sl = coverage.get("suppress_lowconf", 0)
    cov_di = coverage.get("dropped_infra", 0)
    cov_pct = coverage.get("coverage_pct", 0.0)
    cov_warn = coverage.get("warn", False)
    cov_class = "bad" if cov_warn else "good"
    cov_warn_html = (
        f'<p class="meta"><strong>WARN:</strong> coverage {cov_pct:.1f}% is below '
        "the 90% threshold.</p>"
        if cov_warn
        else ""
    )
    tax_rows = "".join(
        f"<tr><td>{escape(cls)}</td><td class='num'>{cnt:,}</td></tr>"
        for cls, cnt in sorted(taxonomy.items(), key=lambda x: -x[1])
    )
    hist_str = " ".join(f"{h:02d}:{c}" for h, c in enumerate(histogram) if c) or "no errors"

    # R-108b: camera latency/health from the metrics collector DB.
    cam_health = report.get("cam_health") or {}
    if cam_health.get("no_data"):
        cam_health_html = "<p class='meta'>collector: no data</p>"
    elif cam_health:
        cam_health_rows = "".join(
            "<tr>"
            f"<td>{escape(alias)}</td>"
            f"<td class='num'>{_fmt_num(h.get('latency_system_general', {}).get('median'))}</td>"
            f"<td class='num'>{_fmt_num(h.get('latency_system_general', {}).get('p95'))}</td>"
            f"<td class='num'>{_fmt_num(h.get('latency_encode', {}).get('median'))}</td>"
            f"<td class='num'>{_fmt_num(h.get('cpu', {}).get('avg'), 1)}</td>"
            f"<td>{escape(h.get('firmware') or 'n/a')}</td>"
            f"<td class='num'>{h.get('invalid_count', 0)}</td>"
            f"<td class='{'bad' if h.get('flagged') else 'good'}'>"
            f"{'FLAG' if h.get('flagged') else 'ok'}</td>"
            "</tr>"
            for alias, h in sorted(cam_health.items())
        )
        cam_health_html = (
            "<table><thead><tr><th>Camera</th><th>Lat med (s)</th>"
            "<th>Lat p95 (s)</th><th>Enc med (s)</th><th>CPU avg (%)</th>"
            "<th>Firmware</th><th>Invalid</th><th>Status</th></tr></thead>"
            f"<tbody>{cam_health_rows}</tbody></table>"
            "<p class='meta'>From data/camera_metrics.db (R-050a collector), last 24h. "
            "FLAG when median latency_system_general &gt; 3.0s or mean CPU (valid) "
            "&gt; 85%. 'n/a' = metric not sampled in the window.</p>"
        )
    else:
        cam_health_html = "<p class='meta'>no cameras in window</p>"

    # Recipe drift (2026-12-12). FAIL-only: green 'ok' rows, red FAIL rows
    # naming every drifted value.
    drift_data = report.get("recipe_drift") or {}
    drift_cams = drift_data.get("cams") or []
    if not RECIPE_AUDIT_ENABLED:
        recipe_drift_html = "<p class='meta'>audit disabled (RECIPE_AUDIT_ENABLED=0).</p>"
    elif not drift_cams:
        recipe_drift_html = "<p class='meta'>audit data unavailable.</p>"
    else:
        drift_rows = "".join(
            "<tr>"
            f"<td>{escape(c['alias'])}</td>"
            f"<td class='num'>{c['observed'].get('motion_sens', 'n/a')}</td>"
            f"<td class='num'>{c['observed'].get('ai_person', 'n/a')}</td>"
            f"<td class='num'>{c['observed'].get('ai_vehicle', 'n/a')}</td>"
            f"<td class='num'>{c['observed'].get('ai_dog_cat', 'n/a')}</td>"
            + (
                f"<td class='bad'>FAIL: {escape('; '.join(c['drift']))}</td>"
                if not c["ok"] else "<td class='good'>ok</td>"
            )
            + "</tr>"
            for c in drift_cams
        )
        recipe_drift_html = (
            "<table><thead><tr><th>Camera</th><th>Motion sens</th>"
            "<th>AI person</th><th>AI vehicle</th><th>AI pet</th>"
            "<th>Recipe</th></tr></thead>"
            f"<tbody>{drift_rows}</tbody></table>"
            "<p class='meta'>Camera-side settings vs approved recipe "
            "(EXPECTED_RECIPE in infra/daily_status_report.py). FAIL on any "
            "mismatch, on an unreadable value, and when webhook slot0 URL/"
            "enable is wrong. Re-apply with scripts/reapply_motion_recipe.py "
            "after operator sign-off.</p>"
        )

    # Alert pipeline crashes (card t_42dbd5be, hourly/type split t_8e7d8fb4).
    # FAIL-only: the section is empty when the window total is zero
    # (silent-when-OK convention). Store: data/crash_metrics.json
    # {date: {HH: {ExcType: n}}}; the collector sums only hour buckets inside
    # the 24h window, so the line carries total + per-exception-type split.
    crash_data = report.get("alert_crashes") or {}
    crash_total = crash_data.get("total", 0)
    crash_per_type = crash_data.get("per_type") or {}
    if crash_total > 0:
        crash_type_items = sorted(
            crash_per_type.items(), key=lambda x: (-x[1], x[0])
        )
        crash_rows_html = "".join(
            f"<tr><td>{escape(t)}</td><td class='num'>{n}</td></tr>"
            for t, n in crash_type_items
        )
        crash_type_html = (
            f" Type split: {escape(_format_crash_type_split(crash_per_type))}"
            if crash_type_items
            else ""
        )
        crash_html = (
            "<h3>Alert pipeline crashes</h3>"
            "<div class='section section-bad'>"
            "<p><strong>alert_pipeline_crashes: "
            f"{crash_total} (FAIL)</strong>{crash_type_html} — the generic "
            "/alert exception arm dropped this many alert(s) silently "
            "(HTTP 200 status:error; no event.json, no Telegram) in the last "
            "24h. Per-exception-type breakdown:</p>"
            "<table><thead><tr><th>Exception</th><th>Crashes</th></tr></thead>"
            f"<tbody>{crash_rows_html}</tbody></table>"
            "<p class='meta'>Source: data/crash_metrics.json "
            "(infra/crash_metrics.py). Counter survives listener restarts; "
            "written by the /alert pipeline.run exception arm.</p>"
            "</div>"
        )
    else:
        crash_html = ""

    # Webhook totals
    webhook_total = sum(v for k, v in webhooks.items() if k != "other")
    webhook_other = webhooks.get("other", 0)

    # Disk + errors
    disk_free = disk.get("free_gb")
    disk_log = disk.get("daemon_log_mb")
    # R-108b: free is 1024**3 math (GiB) and the log is 1024**2 (MiB) —
    # label per actual unit. Numbers unchanged; only the unit suffix is fixed.
    disk_html = (
        f"{disk_free} GiB free" if disk_free is not None else "—"
    )
    log_html = f"{disk_log} MiB" if disk_log is not None else "—"

    html = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Farm Surveillance — Daily Status — {gen[:10]}</title>
<style>
  body {{
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", system-ui, sans-serif;
    margin: 2em auto; max-width: 980px; color: #1a1a1a; line-height: 1.5;
    background: #fafafa; padding: 1em 2em;
  }}
  h1 {{ border-bottom: 2px solid #2e7d32; padding-bottom: 0.3em; }}
  h2 {{ margin-top: 2em; color: #2e7d32; }}
  h3 {{ margin-top: 1.5em; color: #333; font-size: 1.1em; }}
  .meta {{ color: #666; font-size: 0.9em; }}
  .section {{
    border-left: 4px solid #2e7d32; background: #fff; padding: 1em 1.5em;
    margin: 1em 0; border-radius: 4px; box-shadow: 0 1px 3px rgba(0,0,0,0.05);
  }}
  .section-ok {{ border-left-color: #2e7d32; }}
  .section-bad {{ border-left-color: #c62828; background: #fff5f5; }}
  table {{ border-collapse: collapse; width: 100%; margin: 1em 0; background: #fff; }}
  th, td {{ padding: 0.5em 0.75em; text-align: left; border-bottom: 1px solid #eee; }}
  th {{ background: #f1f8e9; font-weight: 600; }}
  td.num {{ text-align: right; font-variant-numeric: tabular-nums; }}
  code {{ background: #f5f5f5; padding: 0.1em 0.4em; border-radius: 3px; font-size: 0.9em; }}
  .port {{
    display: inline-block; padding: 0.2em 0.6em; margin: 0 0.2em;
    border-radius: 3px; font-family: monospace; font-size: 0.9em;
  }}
  .port-ok {{ background: #c8e6c9; color: #1b5e20; }}
  .port-bad {{ background: #ffcdd2; color: #b71c1c; }}
  .cam-ok td {{ background: #f1f8e9; }}
  .cam-warn td {{ background: #fff8e1; }}
  .cam-crit td {{ background: #ffebee; }}
  .cam-unknown td {{ background: #f5f5f5; color: #999; }}
  .summary-grid {{
    display: grid; grid-template-columns: repeat(auto-fit, minmax(200px, 1fr));
    gap: 1em; margin: 1em 0;
  }}
  .stat {{ background: #fff; padding: 1em; border-radius: 4px; text-align: center;
           box-shadow: 0 1px 3px rgba(0,0,0,0.05); }}
  .stat .label {{ color: #666; font-size: 0.85em; text-transform: uppercase;
                  letter-spacing: 0.05em; }}
  .stat .value {{ font-size: 1.8em; font-weight: 600; margin-top: 0.3em;
                  font-variant-numeric: tabular-nums; }}
  .stat.bad .value {{ color: #c62828; }}
  .stat.good .value {{ color: #2e7d32; }}
  .mini-grid {{
    display: grid; grid-template-columns: repeat(auto-fit, minmax(140px, 1fr));
    gap: 0.75em; margin: 1em 0;
  }}
  .mini-stat {{ background: #fff; padding: 0.75em; border-radius: 4px;
                text-align: center; box-shadow: 0 1px 2px rgba(0,0,0,0.04); }}
  .mini-stat .label {{ color: #888; font-size: 0.8em; text-transform: uppercase; }}
  .mini-stat .value {{ font-size: 1.3em; font-weight: 600; margin-top: 0.2em;
                       font-variant-numeric: tabular-nums; color: #333; }}
  .mini-stat.bad .value {{ color: #c62828; }}
  .mini-stat.good .value {{ color: #2e7d32; }}
  footer {{ margin-top: 3em; padding-top: 1em; border-top: 1px solid #ddd;
            color: #888; font-size: 0.85em; }}
</style>
</head>
<body>
  <h1>Farm Surveillance — Daily Status</h1>
  <p class="meta">Generated {escape(gen)} — automated daily report from farm-surveillance-v2</p>

  <h2>Last 24 hours</h2>
  <div class="section">
    <h3>Per-cam health</h3>
    <table>
      <thead>
        <tr>
          <th>Alias</th><th>Uptime</th><th>Reconnects</th><th>Frames decoded (RTSP)</th>
        </tr>
      </thead>
      <tbody>
        {"".join(cam_rows_24h)}
      </tbody>
    </table>
    <p class="meta">"Frames decoded" = frames pulled off the RTSP stream by the
    capture ring in 24h. These are NOT all examined by the AI pipeline — see the
    funnel below for what actually reached each analysis stage.</p>
    <h3>Pipeline funnel (what the AI actually looked at)</h3>
    <table>
      <thead>
        <tr>
          <th>Alias</th><th>Webhooks</th><th>Gate evaluated</th><th>Gate pass</th><th>VM1</th><th>VM2</th><th>Shipped</th>
        </tr>
      </thead>
      <tbody>
        {"".join(funnel_rows)}
        <tr><td><strong>Total</strong></td>
            <td class='num'><strong>{webhook_total:,}</strong></td>
            <td class='num'><strong>{funnel_totals['evaluated']:,}</strong></td>
            <td class='num'><strong>{funnel_totals['gate_pass']:,}</strong></td>
            <td class='num'><strong>{funnel_totals['vm1']:,}</strong></td>
            <td class='num'><strong>{funnel_totals['vm2']:,}</strong></td>
            <td class='num'><strong>{funnel_totals['shipped']:,}</strong></td></tr>
      </tbody>
    </table>
    <p class="meta">Webhooks = POST /alert received from camera. Gate evaluated =
    events reaching the motion gate (gap vs webhooks = camera-side spam filtered
    pre-pipeline). Gate pass = person/vehicle classified. VM1/VM2 = events sent to
    the vision models. Shipped = notification sent to Telegram. Counts from
    data/events/*/event.json.</p>
    <h3>Listener restarts</h3>
    <p><strong>{restarts}</strong> bootstrap event(s) in the last 24h.</p>
    <h3>Vision analyzer</h3>
    <div class="mini-grid">
      <div class="mini-stat"><div class="label">OK calls</div><div class="value">{vision.get("ok", 0)}</div></div>
      <div class="mini-stat"><div class="label">Timeouts</div><div class="value">{vision.get("timeout", 0)}</div></div>
    </div>
    <h3>Telegram sends</h3>
    <div class="mini-grid">
      <div class="mini-stat"><div class="label">Success</div><div class="value">{telegram.get("success", 0)}</div></div>
      <div class="mini-stat"><div class="label">Errors</div><div class="value">{telegram.get("error", 0)}</div></div>
    </div>
    <h3>Error breakdown</h3>
    {f'<table><thead><tr><th>Exception</th><th>Count</th></tr></thead><tbody>{error_rows}</tbody></table>' if error_rows else "<p>No errors in the last 24h.</p>"}
    <h3>Alert coverage</h3>
    <div class="mini-grid">
      <div class="mini-stat"><div class="label">GO (delivered)</div><div class="value">{cov_go:,}</div></div>
      <div class="mini-stat"><div class="label">Suppress expected</div><div class="value">{cov_se:,}</div></div>
      <div class="mini-stat"><div class="label">Suppress lowconf</div><div class="value">{cov_sl:,}</div></div>
      <div class="mini-stat"><div class="label">Dropped (infra)</div><div class="value">{cov_di:,}</div></div>
      <div class="mini-stat {cov_class}"><div class="label">Coverage</div><div class="value">{cov_pct:.1f}%</div></div>
    </div>
    {cov_warn_html}
    <p class="meta">GO = alerts that proceeded past the gate and were never dropped,
    suppressed, or failed delivery. Suppress expected = expected drops (no motion,
    class below threshold, no frames, quiet hours). Suppress lowconf = gate
    low-confidence verdicts. Dropped (infra) = pipeline crashes + Telegram dispatch
    failures. Coverage = GO / all four buckets.</p>
    {crash_html}
    <h3>Error taxonomy</h3>
    {f'<table><thead><tr><th>Class</th><th>Count</th></tr></thead><tbody>{tax_rows}</tbody></table>' if tax_rows else "<p>No errors in the last 24h.</p>"}
    <h3>Error histogram (hourly)</h3>
    <p><code>{hist_str}</code></p>
    <p class="meta">Hour-of-day:count of ERROR events — bursts localize to the hour.</p>
    <h3>Camera latency &amp; health (metrics collector)</h3>
    {cam_health_html}
    <h3>Camera recipe drift</h3>
    {recipe_drift_html}
  </div>

  <h2>Current state</h2>
  <h3>Listener</h3>
  <div class="{listener_class}">
    <p><strong>Status:</strong> {"Running" if pid else "DOWN"} |
       <strong>PID:</strong> {escape(pid_str)} |
       <strong>Uptime:</strong> {escape(uptime_str)}</p>
    <p><strong>Listening ports:</strong> {ports_html}</p>
  </div>

  <h3>Cameras ({len(cams)})</h3>
  <table>
    <thead>
      <tr>
        <th>Alias</th><th>Label</th><th>Model</th>
        <th>Connections</th><th>CPU</th><th>Main encode</th>
      </tr>
    </thead>
    <tbody>
      {"".join(cam_rows)}
    </tbody>
  </table>
  <p class="meta">CPU thresholds: green &lt; 70%, yellow 70-89%, red >= 90%.</p>

  <h2>Webhook activity (last 24h)</h2>
  <div class="summary-grid">
    {"".join(
        f'<div class="stat"><div class="label">{escape(c["alias"])}</div>'
        f'<div class="value">{webhooks.get(c["alias"], 0)}</div></div>'
        for c in CAMS()
    )}
  </div>
  <p class="meta">Total: {webhook_total} POST /alert from cams.
     {f"Other: {webhook_other}." if webhook_other else ""}</p>

  <h2>Health summary</h2>
  <div class="summary-grid">
    <div class="stat {'bad' if errors > 50 else 'good'}">
      <div class="label">Errors (24h)</div>
      <div class="value">{errors}</div>
    </div>
    <div class="stat">
      <div class="label">Disk free</div>
      <div class="value">{escape(disk_html)}</div>
    </div>
    <div class="stat">
      <div class="label">daemon.log</div>
      <div class="value">{escape(log_html)}</div>
    </div>
  </div>

  <footer>
    Report file: {escape(FILE_PREFIX)}-{gen[:10]}.html<br>
    Source: farm-surveillance-v2/infra/daily_status_report.py
  </footer>
</body>
</html>
"""
    return html


def render_text(report: dict[str, Any]) -> str:
    """Plain-text rendering of the report (used by --dry-run)."""
    cov = report.get("alert_coverage") or {}
    tax = report.get("error_taxonomy") or {}
    hist = report.get("error_histogram_24h") or []
    listener = report.get("listener") or {}
    webhooks = report.get("webhooks_24h") or {}
    wh_total = sum(v for k, v in webhooks.items() if k != "other")
    lines = [
        f"Daily status report — {report.get('generated_at', '')}",
        f"Listener: {'UP' if listener.get('pid') else 'DOWN'} | "
        f"Webhooks 24h: {wh_total} | Errors 24h: {report.get('errors_24h', 0)}",
        "",
        "Alert coverage",
        f"  GO: {cov.get('go', 0)}",
        f"  suppress_expected: {cov.get('suppress_expected', 0)}",
        f"  suppress_lowconf: {cov.get('suppress_lowconf', 0)}",
        f"  dropped_infra: {cov.get('dropped_infra', 0)}",
        f"  coverage: {cov.get('coverage_pct', 0.0):.1f}%"
        + ("  WARN <90%" if cov.get("warn") else ""),
        "",
    ]
    # Card t_42dbd5be: FAIL-only crash line. Zero crashes -> no line at all
    # (silent-when-OK convention, same shape as the recipe-drift flag).
    crash_data = report.get("alert_crashes") or {}
    crash_total = crash_data.get("total", 0)
    if crash_total > 0:
        crash_per_type = crash_data.get("per_type") or {}
        crash_breakdown = _format_crash_type_split(crash_per_type)
        lines.append("Alert pipeline crashes")
        line = f"  alert_pipeline_crashes: {crash_total} (FAIL)"
        if crash_breakdown:
            line += f" | {crash_breakdown}"
        lines.append(line)
        lines.append("")
    lines.append("Error taxonomy")
    for cls, cnt in sorted(tax.items(), key=lambda x: -x[1]):
        lines.append(f"  {cls}: {cnt}")
    if not tax:
        lines.append("  (no errors)")
    lines.append("")
    lines.append("Error histogram (hourly)")
    hist_str = " ".join(f"{h:02d}:{c}" for h, c in enumerate(hist) if c)
    lines.append("  " + (hist_str or "no errors"))
    lines.append("")
    lines.append("Camera health (24h)")
    cam_health = report.get("cam_health") or {}
    if cam_health.get("no_data"):
        lines.append("  collector: no data")
    elif cam_health:
        for alias in sorted(cam_health):
            h = cam_health[alias]
            med = h.get("latency_system_general", {}).get("median")
            p95 = h.get("latency_system_general", {}).get("p95")
            enc = h.get("latency_encode", {}).get("median")
            cpu = h.get("cpu", {}).get("avg")
            fw = h.get("firmware")
            med_s = f"{med:.2f}s" if med is not None else "n/a"
            p95_s = f"{p95:.2f}s" if p95 is not None else "n/a"
            enc_s = f"{enc:.2f}s" if enc is not None else "n/a"
            cpu_s = f"{cpu:.1f}%" if cpu is not None else "n/a"
            fw_s = fw if fw else "n/a"
            flag = "  FLAG" if h.get("flagged") else ""
            lines.append(
                f"  {alias}: lat med {med_s} / p95 {p95_s} | enc {enc_s} | "
                f"cpu {cpu_s} | fw {fw_s} | invalid {h.get('invalid_count', 0)}{flag}"
            )
    else:
        lines.append("  (no cameras)")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# I/O: save to disk.
# ---------------------------------------------------------------------------
def save_report(html: str, save_dir: Path, now: dt.datetime | None = None) -> Path:
    """Write the HTML report to save_dir with a date-stamped filename.

    Returns the absolute path of the written file.
    """
    now = now or dt.datetime.now()
    save_dir.mkdir(parents=True, exist_ok=True)
    fname = f"{FILE_PREFIX}-{now.strftime('%Y-%m-%d')}.html"
    out = save_dir / fname
    out.write_text(html, encoding="utf-8")
    log.info("daily_status_report: saved %s (%d bytes)", out, len(html))
    return out


# ---------------------------------------------------------------------------
# I/O: send to Telegram.
# ---------------------------------------------------------------------------
def send_document(file_path: Path, caption: str = "") -> bool:
    """Send the file as a Telegram document to the home chat.

    Returns True on success, False on failure (logs the error, never raises).
    """
    bot_token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    chat_id = os.environ.get("TELEGRAM_HOME_CHAT_ID", "")
    if not bot_token or not chat_id:
        log.warning(
            "daily_status_report.send_document: TELEGRAM_BOT_TOKEN or "
            "TELEGRAM_HOME_CHAT_ID not set — skipping send"
        )
        return False
    url = f"https://api.telegram.org/bot{bot_token}/sendDocument"
    try:
        with httpx.Client(timeout=20.0) as client:
            with open(file_path, "rb") as f:
                resp = client.post(
                    url,
                    data={"chat_id": chat_id, "caption": caption[:1024]},
                    files={"document": (file_path.name, f, "text/html")},
                )
        if 400 <= resp.status_code < 600:
            log.error(
                "daily_status_report.send_document: Telegram API returned %d: %s",
                resp.status_code, resp.text[:200],
            )
            return False
        log.info("daily_status_report: sent %s to chat %s", file_path.name, chat_id)
        return True
    except (httpx.HTTPError, OSError) as e:
        log.error("daily_status_report.send_document: failed: %s", e)
        return False


# ---------------------------------------------------------------------------
# Orchestrator.
# ---------------------------------------------------------------------------
def _load_env() -> None:
    """Load TELEGRAM_BOT_TOKEN + TELEGRAM_HOME_CHAT_ID from telegram-creds.env.

    Mirrors the loader the listener uses (per AGENTS.md: per-app creds files
    at project root, mode 600, never in the launchd plist).
    """
    from dotenv import dotenv_values
    creds_file = PROJECT_ROOT / "telegram-creds.env"
    if not creds_file.exists():
        return
    values = dotenv_values(str(creds_file)) or {}
    for k, v in values.items():
        if v:
            os.environ.setdefault(k, v)
    # Also load the project .env for any other knobs
    repo_env = PROJECT_ROOT / ".env"
    if repo_env.exists():
        for k, v in (dotenv_values(str(repo_env)) or {}).items():
            if v and k not in os.environ:
                os.environ[k] = v


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
    )
    _load_env()
    log.info("daily_status_report: building report")
    try:
        report = build_report()
    except Exception as e:
        log.exception("daily_status_report: build_report failed: %s", e)
        return 2

    if "--dry-run" in sys.argv[1:]:
        # R-108a: print the report body and exit; no save, no Telegram send.
        print(render_text(report))
        return 0

    log.info("daily_status_report: rendering HTML")
    html = render_html(report)

    log.info("daily_status_report: saving to %s", SAVE_DIR)
    out_path = save_report(html, SAVE_DIR)

    # Caption summarises the headline; HTML file is the detail.
    listener_pid = report["listener"].get("pid")
    listener_status = "UP" if listener_pid else "DOWN"
    total_webhooks = sum(
        v for k, v in report["webhooks_24h"].items() if k != "other"
    )
    errors = report["errors_24h"]
    caption = (
        f"Daily status — {report['generated_at'][:10]}\n"
        f"Listener: {listener_status} | "
        f"Webhooks 24h: {total_webhooks} | "
        f"Errors 24h: {errors}"
    )
    # 2026-12-12: FAIL-only drift flag in the caption so a settings revert is
    # visible on the notification itself, not just inside the HTML.
    drift_fail = (report.get("recipe_drift") or {}).get("fail", 0)
    if drift_fail:
        caption = f"⚠ RECIPE DRIFT on {drift_fail} camera(s)\n" + caption
    # Card t_42dbd5be: FAIL-only crash flag in the caption — silent alert loss
    # (339-alert burst, Dec 5-14) must be visible on the notification itself,
    # not just inside the HTML.
    crash_total = (report.get("alert_crashes") or {}).get("total", 0)
    if crash_total:
        caption = f"⚠ ALERT PIPELINE CRASHES: {crash_total} (FAIL)\n" + caption
    log.info("daily_status_report: sending to Telegram")
    if not send_document(out_path, caption=caption):
        log.warning("daily_status_report: Telegram send failed (file saved at %s)", out_path)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
