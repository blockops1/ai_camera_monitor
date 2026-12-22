"""
daemon.py — Flask webhook server + launchd plist generator for listener.

STATUS: stable
THREAD SAFETY: Flask dev server single-worker; alert pipeline runs on a
    bounded ThreadPoolExecutor (FARMSURV_PIPELINE_CONCURRENCY, default 4)
    and the request thread waits for the result (card t_42b3e675 / US-121)

INPUTS:
    - env var LISTEN_HOST (default 0.0.0.0) — bind interface
    - env var LISTEN_PORT (default 8090) — TCP port to bind (matches v1)
    - env var TELEGRAM_BOT_TOKEN, TELEGRAM_HOME_CHAT_ID, VISION_LLM_URL
    - POST body: JSON dict — camera alert payload (flat or Reolink shape)

OUTPUTS:
    - HTTP 200 with JSON pipeline result (via /alert, segmented stages)
    - HTTP 202 with alert_id on /alert accept
    - generate_plist() returns a str: a launchd plist XML

PUBLIC API:
    app — Flask app instance with POST /alert route
    generate_plist() -> str
        Return a plist XML string for manual installation.

DOES NOT DO:
    - Install or start the daemon (operator copies plist manually)
    - Auto-start the service (no auto-start, but plist has KeepAlive=true
      so launchd restarts on crash)
    - Validate camera request signatures (camera_creds handles that)
    - Run as a multi-worker server (dev server only)

WHY HERE:
    The operator needs a ready-to-review daemon before activation.
    Plist generation lives in the same module so the operator can
    pipe `python -m listener.daemon` to stdout and inspect before
    copying to ~/Library/LaunchAgents/.

CALLED BY:
    (external: Reolink camera sends POST /alert)

CALLS INTO:
    - listener.pipeline: 10+ stage functions for segmented pipeline
    - flask: HTTP server + request parsing
    - infra.camera_creds: validate_source_ip() for anti-spoof
    - infra.frame_capture: capture_around_now() for RTSP frame pull
    - infra.crash_metrics: record_alert_pipeline_crash() — persistent crash
      counter for the /alert generic exception arm (card t_42dbd5be)
    - uuid: generate alert_id strings
    - collections: defaultdict for learned camera maps
"""

from __future__ import annotations

import logging
import logging.handlers
import os
import shutil
import threading
import time
import uuid
from collections import deque
from collections.abc import MutableMapping
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path

from flask import Flask, jsonify, request

# ---------------------------------------------------------------------------
# Env loading (must happen BEFORE any infra imports, because infra modules
# capture env vars at import time.  US-069-regression root cause:
# quick_classifier.py read os.environ before _load_home_env ran,
# freezing values to [].  Solution: load .env FIRST, then infra imports.
# ---------------------------------------------------------------------------
_REPO_ENV_PATH: str = str(Path(__file__).resolve().parent.parent / ".env")


def _load_home_env() -> int:
    """Load .env files into os.environ.

    Resolution order (precedence, lowest to highest):

      1. <repo>/.env          — operator-owned, in-repo, mode 600
      2. ~/.env               — operator-global fallback (legacy)
      3. <repo>/telegram-creds.env -- per-app creds (highest precedence)
      4. <repo>/camera-creds.env   -- per-app creds
      5. <repo>/llm-creds.env      -- per-app creds

    For steps 1-2: existing env vars win over file values
    (``if k not in os.environ``). This lets launchd-injected env vars
    and prior file loads take priority.

    For steps 3-5 (per-app creds files): ALL keys override existing values.
    This is the core safety mechanism from US-101z -- if a worker uses
    write_file on <repo>/.env and clobbers the Telegram token with a
    placeholder, the real token in telegram-creds.env still wins.
    Incident 2026-10-05: 3 alerts lost to Telegram 404 when .env was
    overwritten.

    US-017b: secrets (telegram token, etc.) live in a gitignored .env file
    rather than the launchd plist so they can be rotated without plist edits
    and so the plist does not contain plaintext credentials.

    PRD-V2-022 (2026-09-09): operator directive — env file belongs INSIDE the
    app directory so the app is self-contained. ~/.env is retained only as a
    fallback for operators who keep their secrets at $HOME.

    NOTE: This function is called at module-import time, BEFORE any
    `from infra import ...` line below.  This ensures every infra module
    sees the correct env values when it reads os.environ at import time.

    CRITICAL IMPORT-ORDER FIX (US-103x-2, 2026-10-09):
    The .env load (steps 1-2) runs BEFORE the `from infra import paths`
    import. Without this ordering, the infra init chain (alert_overrides_baseline
    → quick_classifier) hits a RuntimeError because os.environ is empty at
    import time and _require_env_lower_bool() finds no value for
    MOTION_GATE_NIGHT_SUPPRESS_ENABLED.

    Returns:
        Total number of keys loaded/overridden across all files.
    """
    from dotenv import dotenv_values  # python-dotenv

    # Paths for steps 1-2: existing keys win (no override)
    candidate_paths = [
        _REPO_ENV_PATH,
        os.path.expanduser("~/.env"),
    ]

    # CRITICAL: load .env BEFORE importing infra, because
    # infra/__init__.py -> alert_overrides_baseline -> quick_classifier
    # calls _require_env_lower_bool() at module-import time.
    _keys_loaded_by_this_call: set[str] = set()
    for env_path in candidate_paths:
        if not os.path.exists(env_path):
            continue
        values = dotenv_values(env_path) or {}
        for k, v in values.items():
            if v is None:
                continue
            if k not in os.environ:
                os.environ[k] = v
                _keys_loaded_by_this_call.add(k)

    # NOW safe to import infra (env vars are already loaded)
    from infra import paths as _p  # for cred file paths

    # Paths for steps 3-5: override everything (last wins)
    creds_paths = [
        str(_p.TELEGRAM_CREDS_FILE),
        str(_p.CAMERA_CREDS_FILE),
        str(_p.LLM_CREDS_FILE),
    ]

    # Per-app creds file labels for boot logging (F6)
    creds_labels = {
        str(_p.TELEGRAM_CREDS_FILE): "telegram",
        str(_p.CAMERA_CREDS_FILE): "camera",
        str(_p.LLM_CREDS_FILE): "llm",
    }

    total_loaded = len(_keys_loaded_by_this_call)

    # Steps 3-5: per-app creds files (override everything)
    for env_path in creds_paths:
        if not os.path.exists(env_path):
            continue
        values = dotenv_values(env_path) or {}
        for k, v in values.items():
            if v is None:
                continue
            os.environ[k] = v  # always override (last wins)
            total_loaded += 1

    # F6: log which creds files were loaded and which were missing/empty
    _log_creds_status(creds_labels, total_loaded)

    return total_loaded


def _log_creds_status(creds_labels: dict[str, str], total_loaded: int) -> None:
    """Log the status of per-app creds files at boot time.

    Formats a summary like:
        "Loaded creds: telegram=ok camera=ok llm=missing"
    No secrets are logged.

    NOTE: This runs at import time (before the logging config is fully
    wired up), so it writes to stderr directly rather than through the
    logger. The logging setup at line 153+ captures this if basicConfig
    has already run; otherwise it's a fallback to stderr.
    """
    import logging

    # At import time, basicConfig hasn't run yet (it's at line 163+).
    # Use a temporary root logger that writes to stderr as a fallback.
    tmp_log = logging.getLogger("daemon._creds")
    if not tmp_log.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
        )
        tmp_log.addHandler(handler)
        tmp_log.setLevel(logging.INFO)

    statuses: dict[str, str] = {}
    for cred_path, label in creds_labels.items():
        if not os.path.exists(cred_path):
            statuses[label] = "missing"
            continue
        # Check for world-readable creds files (security warning, F4)
        try:
            file_stat = os.stat(cred_path)
            file_mode = file_stat.st_mode & 0o777
            if file_mode & 0o007:  # world-readable bits set
                tmp_log.warning(
                    "creds file %s is world-readable (mode=%s); "
                    "set mode 600 to restrict access",
                    cred_path, oct(file_mode),
                )
        except OSError:
            statuses[label] = "unreadable"
            continue
        # Check if file has any non-comment, non-blank content
        has_content = False
        try:
            with open(cred_path) as fh:
                for line in fh:
                    stripped = line.strip()
                    if stripped and not stripped.startswith("#"):
                        has_content = True
                        break
        except OSError:
            statuses[label] = "unreadable"
            continue
        statuses[label] = "ok" if has_content else "empty"

    parts = [f"{label}={status}" for label, status in statuses.items()]
    tmp_log.info("Loaded creds: %s", " ".join(parts))
    tmp_log.info("env: loaded %d total keys across all env files", total_loaded)


# Load .env BEFORE any infra imports.  The return value is stored in
# _ENV_TOTAL_LOADED for logging in main().
_ENV_TOTAL_LOADED = _load_home_env()

from infra import (
    night_corroborate,
    paths as infra_paths,
    pipeline_cooldown as infra_pipeline_cooldown,
    tg_upload_cleanup,
)
from infra.crash_metrics import record_alert_pipeline_crash
from infra.env_required import _require_env
from infra.event_record import write_event_record
from infra.quiet_hours import in_quiet_hours
from infra.vision_analyzer import (
    VisionAnalyzerError,
    VisionBackendInvalidError,
)
from listener.health import (  # type: ignore[attr-defined]
    _record_alert_run,
    record_suppress_unverified,
    record_vision_backend_invalid,
)
from listener.pipeline import (
    NoFramesCapturedError,
    stage_apply_baseline_override,
    stage_build_tg1,
    stage_build_tg2,
    stage_build_tg3,
    stage_cooldown_check,
    stage_detail_class_vm2,
    stage_load_frames,
    stage_perform_match,
    stage_prepare_artifacts,
    stage_verify_class_vm1,
)
from telegram_formatter import codec, dispatcher
from telegram_formatter.dispatcher import ConfigError, DeliveryError

# ---------------------------------------------------------------------------
# Logging — wire once at import time so every logger in the v2 codebase
# (daemon, frame_capture, gate, pipeline, quick_classifier, …) routes to
# logs/daemon.log via a RotatingFileHandler (50 MB × 5 backups).
#
# Honor LOG_LEVEL env var (default INFO). Setting it BEFORE basicConfig
# means operator can debug-class issues without redeploying code.
# ---------------------------------------------------------------------------
_LOG_LEVEL = os.environ.get("LOG_LEVEL", "INFO").upper()
LOG_FILE = str(Path(__file__).resolve().parent.parent / "logs" / "daemon.log")
handler = RotatingFileHandler(
    LOG_FILE,
    maxBytes=50 * 1024 * 1024,
    backupCount=5,
    delay=True,
)
handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
logging.basicConfig(
    level=getattr(logging, _LOG_LEVEL, logging.INFO),
    handlers=[handler],
    force=True,  # override any earlier basicConfig() (e.g. from a library)
)

app = Flask(__name__)
log = logging.getLogger("daemon")


# ---------------------------------------------------------------------------
# Bounded alert-pipeline worker pool (card t_42b3e675 / US-121, review F3).
#
# POST /alert used to run _run_pipeline() directly in the Flask request
# thread: under bursts (~700 webhooks/h, 202 threads observed) every
# concurrent alert held its own request thread through 30-60 s vision
# calls. The pipeline now runs on a bounded ThreadPoolExecutor; the handler
# submits and waits for the future, so the HTTP contract is unchanged.
# ---------------------------------------------------------------------------
_PIPELINE_CONCURRENCY_DEFAULT = 4


def _resolve_pipeline_concurrency() -> int:
    """Resolve pipeline max_workers from FARMSURV_PIPELINE_CONCURRENCY.

    Default 4; min 1. Read when the executor is built (after
    _load_home_env() populated os.environ at import time). A non-numeric
    value logs a WARNING and falls back to the default instead of crashing
    the listener at boot; values < 1 clamp to 1.
    """
    raw = os.environ.get("FARMSURV_PIPELINE_CONCURRENCY")
    if raw is None or not raw.strip():
        return _PIPELINE_CONCURRENCY_DEFAULT
    try:
        value = int(raw)
    except ValueError:
        log.warning(
            "FARMSURV_PIPELINE_CONCURRENCY=%r is not an integer; using default %d",
            raw,
            _PIPELINE_CONCURRENCY_DEFAULT,
        )
        return _PIPELINE_CONCURRENCY_DEFAULT
    return max(1, value)


def _build_pipeline_executor() -> ThreadPoolExecutor:
    """Build a fresh bounded executor from the current env value."""
    max_workers = _resolve_pipeline_concurrency()
    log.info("alert pipeline worker pool: max_workers=%d", max_workers)
    return ThreadPoolExecutor(
        max_workers=max_workers,
        thread_name_prefix="alert-pipeline",
    )


_pipeline_executor = _build_pipeline_executor()


# _format_local_timestamp is defined at the end of this module (after the
# Flask app setup) to avoid a circular-import deadlock:
#   daemon → pipeline → telegram_formatter.alert → daemon
# The actual logic lives in infra/format_ts.py.


# ---------------------------------------------------------------------------
# Learned camera name → camera_id cache (LRU 32)
# ---------------------------------------------------------------------------
class _LearnedCameraMap(MutableMapping):
    """LRU 32 cache mapping camera friendly names to camera IDs.

    Populated from the first sighting of a new camera name in a payload.
    Falls back to a fallback map derived from camera-creds env file.
    """

    def __init__(self, maxlen: int = 32):
        self._maxlen = maxlen
        self._cache: deque[str] = deque(maxlen=maxlen)
        self._map: dict[str, str] = {}

    def __getitem__(self, key: str) -> str:
        return self._map[key]

    def __setitem__(self, key: str, value: str) -> None:
        if key not in self._map:
            if len(self._map) >= self._maxlen:
                oldest = self._cache.popleft()
                self._map.pop(oldest, None)
            self._cache.append(key)
        self._map[key] = value

    def __delitem__(self, key: str) -> None:
        self._cache.remove(key)
        del self._map[key]

    def __iter__(self):
        return iter(self._map)

    def __len__(self):
        return len(self._map)

    def learn(self, friendly_name: str, camera_id: str) -> None:
        """Learn a mapping from friendly name to camera_id."""
        self[friendly_name] = camera_id


_learned_camera_map = _LearnedCameraMap(maxlen=32)


# ---------------------------------------------------------------------------
# Payload normalization helpers
# ---------------------------------------------------------------------------


def normalize_reolink(payload: dict, source_ip: str) -> dict | None:
    """Normalize a Reolink default webhook payload to v2 alert dict.

    Accepts:
        {
          "type": "motion",
          "alarm": {
            "alarmTime": "...",
            "channelName": "Front Door Outside",
            "device": "Front Door Outside",
            "name": "...",
            "time": "2026-09-07T20:00:00Z",
            "type": "person|vehicle|animal|motion",
            ...
          }
        }

    Returns None if required keys are missing.
    """
    alarm = payload.get("alarm")
    if not isinstance(alarm, dict):
        return None

    # Prefer channelName, then device, then name for camera identification
    device_name = alarm.get("channelName") or alarm.get("device") or alarm.get("name")
    if not device_name:
        return None

    event_type = alarm.get("type")
    if event_type is None:
        raise KeyError("alarm missing required key 'type'")
    outer_type = payload.get("type")
    if outer_type and outer_type != event_type:
        event_type = outer_type
    if not isinstance(event_type, str):
        raise TypeError(
            f"alarm 'type' must be a string, got {type(event_type).__name__}: {event_type!r}"
        )
    event_type = event_type.lower()

    ts_key = alarm.get("time") or alarm.get("alarmTime")
    if ts_key is None:
        log.warning("alarm missing timestamp keys 'time' and 'alarmTime'; using now()")
        timestamp = datetime.now(UTC).isoformat()
    else:
        timestamp = ts_key

    return {
        "id": str(uuid.uuid4()),
        "camera_id": device_name,
        "camera_label": device_name,
        "classification": event_type,
        "frames": [],
        "timestamp": timestamp,
    }


# ---------------------------------------------------------------------------
# Box identifier
# ---------------------------------------------------------------------------


def _write_event(
    alert_id: str,
    camera_id: str,
    frames: list,
    gate_result: dict | None,
    vm1_result: dict | None,
    started_at: str,
    dropped: str | None = None,
    vm2_result: dict | None = None,
    match_result: dict | None = None,
    artifact_dir: str = "",
) -> None:
    """Emit an event.json record for this pipeline run.

    Wraps ``write_event_record`` with pipeline-specific data assembly.
    Does not raise -- errors are logged and the alert proceeds.
    """
    try:
        finished_at = datetime.now(UTC).isoformat()
        frame_paths = [str(f) for f in frames]
        gate_summary = (gate_result or {}).get("gsum", {})
        write_event_record(
            alert_id=alert_id,
            camera_id=camera_id,
            box_id=_box_id(),
            started_at=started_at,
            finished_at=finished_at,
            gate=gate_summary,
            vm1=vm1_result,
            vm2=vm2_result,
            match=match_result,
            dropped=dropped,
            frame_paths=frame_paths,
            artifact_dir=artifact_dir,
        )
    except Exception:
        log.exception(
            "event_record: alert_id=%s camera=%s failed to write event.json",
            alert_id, camera_id,
        )


def _box_id() -> str:
    """Return the multi-box namespace identifier.

    Priority: FARMSURV_BOX_ID env > HOSTNAME env > "unknown".
    """
    box = os.environ.get("FARMSURV_BOX_ID")
    if box:
        return box
    box = os.environ.get("HOSTNAME")
    if box:
        return box
    return "unknown"


# ---------------------------------------------------------------------------
# Segmented pipeline orchestrator
# ---------------------------------------------------------------------------


def _read_min_subject_px() -> int:
    """Read ``MIN_SUBJECT_PX`` at call time (R-103, env-driven).

    Default 160. ``0`` disables the min-subject floor (off-switch).
    Non-integer values fall back to the 160 default.
    """
    raw = os.environ.get("MIN_SUBJECT_PX", "160").strip()
    try:
        return int(raw)
    except ValueError:
        return 160


def _read_vlm_crop_veto() -> bool:
    """Read ``VLM_CROP_VETO`` at call time (R-103, env-driven).

    Boolean flag: ``1`` = ON (default), ``0`` = OFF.
    """
    raw = os.environ.get("VLM_CROP_VETO", "1").strip().lower()
    return raw in ("1", "true", "yes", "on")


def _is_high_conf_vehicle_call(gsum: dict | None) -> bool:
    """True when the gate summary records a high-confidence vehicle call.

    The gate emits ``reason="high_conf_vehicle"`` with
    ``classification="vehicle"`` when ANY crop's YOLO top class is in
    VEHICLE_CLASSES above the confidence bar (infra/gate.py Rule 1).
    Either marker alone is accepted (card t_220a3107 wording: "gate reason
    high_conf_vehicle / classification vehicle"); in practice Rule 1 is the
    only producer of ``classification="vehicle"``, so the two coincide.
    """
    if not isinstance(gsum, dict):
        return False
    return (
        gsum.get("reason") == "high_conf_vehicle"
        or gsum.get("classification") == "vehicle"
    )


def _min_subject_floor_gate(gate_verdict) -> str | None:
    """R-103 min-subject floor suppression gate.

    If ALL motion-gate crop bboxes for the alert have ``max(w, h) <
    MIN_SUBJECT_PX``, return ``"sub_too_small"`` (drop the alert before
    Telegram send). Otherwise return ``None`` (pass). ``MIN_SUBJECT_PX=0``
    disables the gate.

    Uses ``crop_bbox_a``/``crop_bbox_b`` — the exact boxes the gate used to
    cut the crops the operator and the VLMs see (incident 3be6adc6: 96x128
    and 96x96 crops were too small for either to judge).

    A ``None`` verdict (night_rescue path, US-111a) passes: the gate
    classified nothing, so there are no crop bboxes to measure. Without
    this guard the deref below crashed with
    ``AttributeError: 'NoneType' object has no attribute 'crop_bbox_a'``
    (77 occurrences 2026-12-10..14; see
    docs/diagnostics/2026-12-14-crop-burst.md).
    """
    if gate_verdict is None:
        return None  # night_rescue path: no verdict, no boxes to measure
    floor = _read_min_subject_px()
    if floor <= 0:
        return None  # off-switch
    boxes = [
        b for b in (gate_verdict.crop_bbox_a, gate_verdict.crop_bbox_b)
        if b is not None
    ]
    if not boxes:
        return None
    if all(max(w, h) < floor for (_x, _y, w, h) in boxes):
        return "sub_too_small"
    return None


def _crop_veto_gate(vm2_result: dict, match_result: dict) -> str | None:
    """R-103 VLM crop-veto suppression gate.

    When ``VLM_CROP_VETO`` is ON and vm2 returned ``better_crop ==
    "neither"`` (the crops are abstract noise) AND no enrolled identity
    matched (``match_result["matched"]`` is falsy), return ``"crop_veto"``
    (drop the alert). Any matched identity overrides the veto.
    ``VLM_CROP_VETO=0`` disables the gate.
    """
    if not _read_vlm_crop_veto():
        return None  # off-switch
    if (vm2_result or {}).get("better_crop") != "neither":
        return None
    if (match_result or {}).get("matched"):
        return None  # any matched identity overrides the veto
    return "crop_veto"


# ---------------------------------------------------------------------------
# Night-rescue artifact helpers (card t_6ca909a5)
# ---------------------------------------------------------------------------


def _persist_rescue_crop(src_path: str | None, dst_path: Path) -> str | None:
    """Copy a night-rescue crop file to its canonical event-dir name.

    Card t_6ca909a5 (Change 2). The rescue crops night_rescue generated
    live next to their source frames (``crop_frame_to_bbox`` naming);
    this copies them to the canonical ``crop_a.png`` / ``crop_b.png``
    names under the event frame dir so flare audits and post-mortems
    have stable evidence -- for DELIVERED rescues and for US-114a
    suppressed ones alike. Returns the destination path string on
    success, None on missing source or copy failure. Never raises.
    """
    if not src_path:
        return None
    src = Path(src_path)
    if not src.is_file():
        log.warning(
            "night_rescue: crop source missing, cannot persist: %s", src_path
        )
        return None
    try:
        shutil.copyfile(src, dst_path)
        return str(dst_path)
    except OSError:
        log.warning(
            "night_rescue: failed to persist crop %s -> %s",
            src_path, dst_path,
        )
        return None


def _render_rescue_composite(
    frames: list, bbox, output_dir: str
) -> str | None:
    """Render the TG#1 composite for a night-rescue alert.

    Loads the event frames as PIL images and calls
    ``infra.motion_visualization.render_motion_composite`` -- the same
    renderer the normal path uses via ``prepare_alert_artifacts`` -- with
    the rescue bbox drawn as the green outline. Returns the composite
    path, or None on any failure (frame count != expected, unreadable
    frames, render error): the rescue alert still delivers text-only in
    that case (photos=[] in TG#1). Never raises.
    """
    if not frames:
        return None
    try:
        from PIL import Image

        from infra.motion_visualization import (
            N_FRAMES_EXPECTED,
            render_motion_composite,
        )

        pil_frames = []
        for f in frames:
            p = Path(str(f))
            if not p.is_file():
                return None
            pil_frames.append(Image.open(str(p)).convert("RGB"))
        if len(pil_frames) != N_FRAMES_EXPECTED:
            log.warning(
                "night_rescue: composite skipped -- %d frames, expected %d",
                len(pil_frames), N_FRAMES_EXPECTED,
            )
            return None
        path = render_motion_composite(pil_frames, bbox, None, output_dir)
        return path or None
    except Exception:
        log.warning("night_rescue: composite render failed", exc_info=True)
        return None


def _prepare_rescue_artifacts(
    gate_result: dict,
    frames: list,
    camera_id: str,
    alert_id: str,
) -> dict:
    """Persist rescue crops + render composite into the event frame dir.

    Card t_6ca909a5 (Changes 1+2). Replaces ``stage_prepare_artifacts``
    on the night-rescue path: the gate verdict is None (nothing was
    classified), so the crops and the composite come from the rescue
    result instead -- the ``crop_a_path`` / ``crop_b_path`` / ``bbox``
    keys carried by ``infra.night_rescue.night_rescue``. Returns the
    same ``{crop_a_path, crop_b_path, composite_path}`` shape
    ``stage_prepare_artifacts`` returns (values may be None on failure).
    """
    out_dir = Path(infra_paths.data_dir_for(camera_id, alert_id))
    crop_a_path = _persist_rescue_crop(
        gate_result.get("crop_a_path"), out_dir / "crop_a.png"
    )
    crop_b_path = _persist_rescue_crop(
        gate_result.get("crop_b_path"), out_dir / "crop_b.png"
    )
    composite_path = _render_rescue_composite(
        frames, gate_result.get("bbox"), str(out_dir)
    )
    return {
        "crop_a_path": crop_a_path,
        "crop_b_path": crop_b_path,
        "composite_path": composite_path,
    }


def _run_pipeline(alert: dict) -> dict:
    """Orchestrate the 10+ stage functions into the original result shape.

    This replaces the deleted monolithic ``run()`` from ``listener.pipeline``.
    The return dict has the same keys the rest of the /alert route expects
    (``status``, ``gate``, ``vm1_result``, ``tg1``, ``vm2_result``, ``tg2``,
    ``match_result``, ``tg3``, ``classification``, ``camera_id``, ``frames``).

    After every pipeline run (whether dropped or ok), writes a per-alert
    event.json record via ``infra.event_record.write_event_record``.
    """
    camera_id = alert.get("camera_id", "unknown")
    alert_id = alert.get("id", camera_id)
    classification = alert.get("classification", "motion")
    camera_label = alert.get("camera_label", camera_id)
    started_at = datetime.now(UTC).isoformat()

    # Parse the webhook's ISO 8601 timestamp so the gate can use it for
    # night-suppression checks.  _stage_gate falls back to datetime.now(UTC)
    # when the key is missing (same as the existing _parse_alarm fallback).
    ts_raw = alert.get("timestamp")
    if ts_raw:
        try:
            alert_ts = datetime.fromisoformat(ts_raw)
        except (TypeError, ValueError):
            alert_ts = datetime.now(UTC)
    else:
        alert_ts = datetime.now(UTC)

    # Stage 3: load frames (await capture future if present).
    try:
        frames = stage_load_frames(alert)
    except NoFramesCapturedError:
        # R-107: reader-not-subscribed / no frames is an EXPECTED suppression,
        # not a fault. Log at INFO with token suppress_unverified and drop
        # (was ERROR "pipeline.run failed" — part of the ~190/day noise).
        log.info(
            "suppress_unverified: no frames captured for alert_id=%s camera=%s",
            alert_id, camera_id,
        )
        record_suppress_unverified()
        _write_event(
            alert_id, camera_id, [], None, None,
            started_at, dropped="no_frames",
        )
        _record_alert_run()
        return {
            "id": alert_id,
            "status": "dropped",
            "reason": "no_frames",
            "classification": classification,
            "gate": None,
        }

    # Stage 4: YOLO gate.
    gate_result = _stage_gate(frames, camera_id, alert_id, alert_ts)
    if gate_result["status"] == "dropped":
        _write_event(
            alert_id, camera_id, frames, gate_result, None,
            started_at, dropped="gate_dropped",
        )
        _record_alert_run()
        return {
            "id": alert_id,
            "status": "dropped",
            "reason": gate_result["reason"],
            "classification": "none",
            "gate": gate_result["gsum"],
        }

    # Stage 7b: log proceeded past gate.
    gsum = gate_result["gsum"]
    log.info(
        f"pipeline: proceeded alert_id={alert_id} "
        f"camera={camera_id} classification={classification} "
        f"top_class='{gsum['class_label']}' "
        f"top_confidence={gsum['confidence']}"
    )

    # Stage 8a: R-103 min-subject floor — drop alerts whose motion-gate crops
    # are ALL too small for a human or the VLM to judge (incident 3be6adc6:
    # 96x128 / 96x96 crops, vm1 hallucinated a zebra from IR grass stripes).
    # Placed before artifact prep + VM1 so a tiny subject never reaches the
    # VLMs. MIN_SUBJECT_PX=0 disables the gate.
    gate_verdict = gate_result["gate_verdict"]

    # Null-verdict guard (card t_220a3107, Change 2) + night-rescue
    # delivery path (card t_6ca909a5, Change 1).
    #
    # The night_rescue path (US-111a) returns a gate_result with
    # gate_verdict=None: the gate classified nothing, so no crops or
    # composite can be derived from a verdict. Without a guard the None
    # fell through into _min_subject_floor_gate and crashed with
    # "AttributeError: 'NoneType' object has no attribute 'crop_bbox_a'"
    # (77 occurrences 2026-12-10..14; every crashed alert was silently
    # lost — no event.json, HTTP 200 {"status":"error"} from the generic
    # /alert arm). t_220a3107 turned the crash into a recorded no_crops
    # drop. t_6ca909a5 completes the path: the rescue dict now carries
    # the crop paths night_rescue generated at verify time
    # (crop_a_path / crop_b_path), so a rescue that passed its guards
    # (night + bbox + VM1 class/conf floor + US-114a corroboration, all
    # inside _stage_gate) takes the DELIVERY branch below instead of the
    # drop: persist the crops under the event frame dir, render the
    # composite, then continue through the same downstream stages as a
    # normal alert. VM1 is NOT re-run — the rescue dict carries the VM1
    # answer. A gate_result WITHOUT crop paths (pre-t_6ca909a5 rescue
    # shape) keeps the recorded no_crops drop. See
    # docs/diagnostics/2026-12-14-crop-burst.md.
    if gate_verdict is None:
        if gate_result.get("crop_a_path"):
            # --- Night-rescue delivery path (card t_6ca909a5, Change 1) ---
            log.info(
                "pipeline: night_rescue_delivery alert_id=%s camera=%s "
                "class=%s conf=%s reason=%s -- persisting crops + "
                "building delivery artifacts",
                alert_id, camera_id, gate_result.get("classification"),
                gate_result.get("confidence"), gate_result.get("reason"),
            )
            art = _prepare_rescue_artifacts(
                gate_result, frames, camera_id, alert_id
            )
            a_p = art["crop_a_path"]
            b_p = art["crop_b_path"]
            if a_p is None and b_p is None:
                # Both rescue crops missing on disk — fall back to the
                # recorded no_crops drop (e28f1fe shape). Never crash.
                log.info(
                    "pipeline: dropped alert_id=%s camera=%s reason=no_crops "
                    "night_rescue crops missing on disk",
                    alert_id, camera_id,
                )
                record_suppress_unverified()
                _write_event(
                    alert_id, camera_id, frames, gate_result, None,
                    started_at, dropped="no_crops",
                )
                _record_alert_run()
                return {
                    "id": alert_id,
                    "status": "dropped",
                    "reason": "no_crops",
                    "classification": classification,
                    "gate": gate_result["gsum"],
                }
            # VM1 already ran inside night_rescue (verify_class on these
            # crops) — the rescue dict carries the answer. Synthesize the
            # VM1 result shape instead of re-running the VLM call.
            vm1_result = {
                "class": gate_result.get("classification", ""),
                "confidence": gate_result.get("confidence"),
                "subclass": None,
                "count": None,
                "face_visible": None,
                "notes": "",
            }
            # Route on the rescue class, not the webhook's (the webhook
            # classification is "motion"/none-class for gate-dropped
            # alerts; stage 9c would catch this anyway, but set it here
            # so the log line and any early reader see the rescue class).
            classification = vm1_result["class"] or classification
        else:
            # No crops on the rescue result -> recorded no_crops drop
            # (e28f1fe shape, unchanged; also the shape of every
            # pre-t_6ca909a5 rescue dict).
            log.info(
                "pipeline: dropped alert_id=%s camera=%s reason=no_crops "
                "gate_verdict=None (night_rescue path; rescue crops are not "
                "returned to the pipeline)",
                alert_id, camera_id,
            )
            record_suppress_unverified()
            _write_event(
                alert_id, camera_id, frames, gate_result, None,
                started_at, dropped="no_crops",
            )
            _record_alert_run()
            return {
                "id": alert_id,
                "status": "dropped",
                "reason": "no_crops",
                "classification": classification,
                "gate": gate_result["gsum"],
            }

    # Non-rescue path (gate produced a verdict). Equivalent to
    # "not the rescue delivery branch": the rescue branch above either
    # returns or falls through with gate_verdict=None, so this condition
    # is False exactly on the rescue-delivery path -- and pyright narrows
    # gate_verdict to non-None inside the block.
    if gate_verdict is not None:
        if _min_subject_floor_gate(gate_verdict) is not None:
            _sizes = []
            for _label, _b in (
                ("crop_a", gate_verdict.crop_bbox_a),
                ("crop_b", gate_verdict.crop_bbox_b),
            ):
                if _b is not None:
                    _sizes.append(f"{_label}={_b[2]}x{_b[3]}")
            log.info(
                f"pipeline: dropped alert_id={alert_id} "
                f"camera={camera_id} reason=sub_too_small "
                f"{' '.join(_sizes)} min_subject_px={_read_min_subject_px()}"
            )
            _write_event(
                alert_id, camera_id, frames, gate_result, None,
                started_at, dropped="sub_too_small",
            )
            _record_alert_run()
            return {
                "id": alert_id,
                "status": "dropped",
                "reason": "sub_too_small",
                "classification": classification,
                "gate": gate_result["gsum"],
            }

        # Stage 8: prepare artifacts.
        art = stage_prepare_artifacts(
            gate_result["gate_verdict"], camera_id, alert_id
        )
        a_p = art["crop_a_path"]
        b_p = art["crop_b_path"]

        # Guard: gate must have produced crops — with the single-crop
        # high-confidence-vehicle exception (card t_220a3107, Change 1,
        # operator-approved 2026-12-17). Evidence: event
        # cf9e5870-4fce-4445-bc13-b8b2ab2fcbca (2026-12-16 12:59 OFS, gate
        # car 0.82 reason=high_conf_vehicle, crop_bbox_a=None,
        # crop_bbox_b=(1575,728,256,128)) was dropped no_crops before VM1 ever
        # ran. New rule: exactly one crop + a gate high-conf vehicle call ->
        # proceed to VM1 with the available crop. Both crops missing -> still
        # drop. Single-crop NON-vehicle events -> still drop (conservative,
        # operator scope).
        if a_p is None or b_p is None:
            if (a_p is None) != (b_p is None) and _is_high_conf_vehicle_call(gsum):
                log.info(
                    "pipeline: single_crop_high_conf_vehicle alert_id=%s "
                    "camera=%s gate_reason=%s crop_a=%s crop_b=%s — proceeding "
                    "to vm1 with the available crop",
                    alert_id, camera_id, gsum.get("reason"),
                    "present" if a_p is not None else "None",
                    "present" if b_p is not None else "None",
                )
            else:
                # R-107: no crops from the motion gate is an EXPECTED suppression, not
                # a fault. Log at INFO with token suppress_unverified and drop (was
                # ERROR "pipeline.run failed" — the ~190/day noise).
                log.info(
                    "suppress_unverified: no crops from motion gate for alert_id=%s camera=%s",
                    alert_id, camera_id,
                )
                record_suppress_unverified()
                _write_event(
                    alert_id, camera_id, frames, gate_result, None,
                    started_at, dropped="no_crops",
                )
                _record_alert_run()
                return {
                    "id": alert_id,
                    "status": "dropped",
                    "reason": "no_crops",
                    "classification": classification,
                    "gate": gate_result["gsum"],
                }

    # VM slot arguments (card t_220a3107). verify_class and detail_class
    # base64-encode BOTH slots unconditionally, and stage_build_tg2 wraps
    # them in Path() — a None would crash. When one crop is missing (the
    # single-crop vehicle path above), duplicate the available crop into
    # both slots; that is the established night_rescue precedent
    # (infra/night_rescue.py:141-143 "pass crop_a as both"). With both
    # crops present this is the identity, so the normal path is unchanged.
    # On the night-rescue path (card t_6ca909a5) the same null-safe
    # duplication applies when one persisted rescue crop is missing.
    vm1_a = a_p if a_p is not None else b_p
    vm1_b = b_p if b_p is not None else a_p

    # Normal path only: on the night-rescue path (card t_6ca909a5) VM1
    # already ran inside night_rescue and the rescue dict carries the
    # answer -- vm1_result was synthesized in the rescue branch above.
    if gate_verdict is not None:
        # Stage 9: verify_class VM1.
        # pyright: ignore[reportArgumentType] — vm1_a/vm1_b are dict-derived
        # (Unknown) but guaranteed non-None here: the guard above dropped the
        # both-missing case and the single-crop case duplicates the available
        # crop (card t_220a3107).
        vm1_result = stage_verify_class_vm1(vm1_a, vm1_b)  # pyright: ignore[reportArgumentType]

    # Stage 9b: VM1 unsure short-circuit (operator 2026-09-20 ~20:30 EDT).
    # Precedent: alert b1d400da-df87-4102-8d04-bdd7a9c16a1d. YOLO said
    # "cat 0.79" on grass-blade motion (motion-gate cleared it because
    # 0.79 > NIGHT_CONF_FLOOR=0.40 and cat isn't on the implausible-class
    # list). VM1 then returned {"class": "unsure", "subclass": "ambiguous"}
    # because there's no actual animal in the frame. The old pipeline still
    # built TG#1+TG#2+TG#3 with that unsure answer, sending a useless
    # notification. Now: if VM1 can't identify the class, drop the alert.
    if vm1_result.get("class") == "unsure":
        log.info(
            "pipeline: dropped alert_id=%s camera=%s reason=vm1_unsure "
            "vm1_class=unsure vm1_subclass=%r vm1_confidence=%r",
            alert_id, camera_id,
            vm1_result.get("subclass"),
            vm1_result.get("confidence"),
        )
        _write_event(
            alert_id, camera_id, frames, gate_result, vm1_result,
            started_at, dropped="vm1_unsure",
        )
        _record_alert_run()
        return {
            "id": alert_id,
            "status": "dropped",
            "reason": "vm1_unsure",
            "classification": classification,
            "gate": gate_result["gsum"],
            "vm1_result": vm1_result,
        }

    # Stage 9c: VM1 override — VM1 owns the routing decision (US-091, 2026-09-27).
    # If VM1 produced a valid class that differs from what the gate set,
    # override the classification. This fixes the case where YOLO misrouted
    # (e.g., "cat 0.81" on a person → VM1 says "person" → pipeline uses "person").
    vm1_class = vm1_result.get("class")
    if vm1_class in ("vehicle", "person", "animal") and vm1_class != classification:
        log.info(
            f"vm1_override_gate alert_id={alert_id} camera={camera_id} "
            f"gate={classification} vm1={vm1_class}"
        )
        classification = vm1_class

    # Stage 7a: cooldown check — NOW uses VM1-derived classification (moved
    # from before VM1 so cooldown keys on the final routing class, not gate's).
    cooldown_result = stage_cooldown_check(camera_id, classification)
    if cooldown_result["status"] == "dropped":
        _write_event(
            alert_id, camera_id, frames, gate_result, vm1_result,
            started_at, dropped="cooldown_dropped",
        )
        _record_alert_run()
        return {
            "id": alert_id,
            "status": "dropped",
            "reason": cooldown_result["reason"],
            "classification": classification,
            "gate": gate_result["gsum"],
            "vm1_result": vm1_result,
        }

    # Stage 10: build TG#1.
    # a_p/b_p stay as-is (may be None on the single-crop path): AlertArtifacts
    # fields are `str | None` and build_alert_message reads ONLY
    # composite_path — the crop fields are inert here (card t_220a3107).
    tg1 = stage_build_tg1(
        gate_result["gate_verdict"], vm1_result, a_p, b_p,
        art["composite_path"],
        camera_label, alert,
    )

    # Stage 10b: detail_class VM2.
    mode = vm1_result.get("class", "vehicle")
    vm2_result = stage_detail_class_vm2(mode, vm1_a, vm1_b)

    # US-114a: night vehicle corroboration gate — suppress flare-suspect
    # vehicles at night (low confidence + few/no VM2 features).
    if not night_corroborate.night_corroborate(
        vm1_result, vm2_result, alert_ts, alert_id, camera_id,
    ):
        log.info(
            f"pipeline: flare_suspect alert_id={alert_id} "
            f"camera={camera_id} classification={classification} "
            f"vm1_conf={vm1_result.get('confidence')} "
            f"vm2_feats={night_corroborate._count_vm2_features(vm2_result)}"
        )
        _write_event(
            alert_id, camera_id, frames, gate_result, vm1_result,
            started_at, dropped="flare_suspect",
            vm2_result=vm2_result,
        )
        _record_alert_run()
        return {
            "id": alert_id,
            "status": "dropped",
            "reason": "flare_suspect",
            "classification": classification,
            "gate": gate_result["gsum"],
            "vm1_result": vm1_result,
            "vm2_result": vm2_result,
        }

    # Stage 11: build TG#2.
    # vm1_a/vm1_b: stage_build_tg2 wraps both in Path() — None would crash
    # (card t_220a3107 null-safety; single-crop path duplicates the
    # available crop into both slots).
    tg2 = stage_build_tg2(mode, vm2_result, vm1_a, vm1_b, camera_label, alert)  # pyright: ignore[reportArgumentType]

    # Stage 12: per-class match (person branch gated to FRONT/BACK cameras).
    # crop_a_path forwarded for animal/person embedding (2026-12-03 fix:
    # animal read it from vm2_result where it never exists; person never
    # received it, so cosine Tier-2 could not run).
    # vm1_a: null-safe available crop (card t_220a3107) — the vehicle match
    # branch ignores it; a VM1-override to person/animal gets the crop the
    # VLMs actually saw.
    match_result = stage_perform_match(mode, vm2_result, camera_label, vm1_a)  # pyright: ignore[reportArgumentType]

    # Stage 12b: R-103 VLM crop-veto — drop alerts where vm2 said the crops
    # are abstract noise (better_crop == "neither") AND no enrolled identity
    # matched. Any matched identity overrides the veto. VLM_CROP_VETO=0
    # disables the gate. Placed after match (needs match_result) and before
    # TG#3 build + final event write, so a noise alert never reaches Telegram.
    if _crop_veto_gate(vm2_result, match_result) is not None:
        log.info(
            f"pipeline: dropped alert_id={alert_id} "
            f"camera={camera_id} reason=crop_veto "
            f"better_crop=neither matched=False"
        )
        _write_event(
            alert_id, camera_id, frames, gate_result, vm1_result,
            started_at, dropped="crop_veto",
            vm2_result=vm2_result, match_result=match_result,
            artifact_dir=art["composite_path"],
        )
        _record_alert_run()
        return {
            "id": alert_id,
            "status": "dropped",
            "reason": "crop_veto",
            "classification": classification,
            "gate": gate_result["gsum"],
            "vm1_result": vm1_result,
            "vm2_result": vm2_result,
            "match_result": match_result,
        }

    # Stage 13: build TG#3 (text only; dispatch handled by caller).
    tg3 = stage_build_tg3(
        mode, match_result, vm2_result,
        a_p, b_p, camera_label, alert,
    )

    # Stage 13b: distant-vehicle baseline override (third layer of defense).
    alert = stage_apply_baseline_override(
        alert, vm1_result, camera_id, datetime.now(UTC)
    )

    # Write final event record (non-dropped).
    _write_event(
        alert_id, camera_id, frames, gate_result, vm1_result,
        started_at,
        vm2_result=vm2_result, match_result=match_result,
        artifact_dir=art["composite_path"],
    )

    # Record pipeline run timestamp for health heartbeat alerts_last_10m.
    _record_alert_run()

    return {
        "id": alert_id,
        "status": "ok",
        "camera_id": camera_id,
        "classification": classification,
        "frames": frames,
        "gate": gate_result["gsum"],
        "vm1_result": vm1_result,
        "tg1": tg1,
        "vm2_result": vm2_result,
        "tg2": tg2,
        "match_result": match_result,
        "tg3": tg3,
    }


def _stage_gate(frames, camera_id, alert_id, timestamp):
    """Stage 4: run YOLO gate on frames.

    Thin wrapper around ``infra.gate.run`` to keep the orchestrator
    import-free (avoids a circular import with listener.pipeline).

    Args:
        timestamp: tz-aware datetime from the webhook (used by night-suppress).
    """
    from infra.gate import run as run_gate

    gate_verdict = run_gate(
        frame_paths=frames,
        camera_name=camera_id,
        alert_id=alert_id,
        output_dir=str(infra_paths.data_dir_for(camera_id, alert_id)),
        timestamp=timestamp,
    )

    if gate_verdict.is_none():
        # US-111a: try VM1 night rescue before dropping.
        # Rescue dict -> log + return status ok with gsum;
        # None -> byte-identical drop path (pre-change behavior).
        from infra.night_rescue import night_rescue as _night_rescue

        # Collect available bboxes from the gate verdict.
        _bboxes: list[tuple[int, int, int, int]] = []
        if gate_verdict.bbox_a is not None:
            _bboxes.append(gate_verdict.bbox_a)
        if gate_verdict.bbox_b is not None:
            _bboxes.append(gate_verdict.bbox_b)

        rescue = _night_rescue(
            frames=frames,
            bboxes=_bboxes,
            camera_id=camera_id,
            alert_id=alert_id,
            timestamp=timestamp,
        )

        if rescue is not None:
            log.info(
                f"night_rescue alert_id={alert_id} camera={camera_id} "
                f"vm1_class={rescue['classification']} "
                f"conf={rescue['confidence']} reason={rescue['reason']}"
            )
            # US-114a: night vehicle corroboration on rescue path.
            # Rescue dict has no vm2_result — only definite confidence passes.
            if not night_corroborate.night_corroborate(
                {
                    "class": rescue["classification"],
                    "confidence": rescue["confidence"],
                    "subclass": None,
                    "count": None,
                    "face_visible": None,
                    "notes": None,
                },
                None,
                timestamp,
                alert_id,
                camera_id,
            ):
                log.info(
                    f"night_corroborate: flare_suspect alert_id={alert_id} "
                    f"camera={camera_id} vm1_conf={rescue['confidence']} feats=0"
                )
                # Card t_6ca909a5 (Change 2): suppressed rescues persist
                # their crops under the event frame dir
                # (data/frames/<cam>/<alert_id>/crop_a.png + crop_b.png) --
                # this is the evidence base for the vehicle-suppression
                # (flare audit) review. Suppression semantics are UNCHANGED
                # (operator decision 2026-12-17): the alert still drops.
                _suppressed_dir = Path(
                    infra_paths.data_dir_for(camera_id, alert_id)
                )
                _persist_rescue_crop(
                    rescue.get("crop_a_path"), _suppressed_dir / "crop_a.png"
                )
                _persist_rescue_crop(
                    rescue.get("crop_b_path"), _suppressed_dir / "crop_b.png"
                )
                return {
                    "status": "dropped",
                    "reason": "flare_suspect",
                    "classification": "none",
                    "gate_verdict": gate_verdict,
                    "gsum": {
                        "classification": gate_verdict.classification,
                        "class_label": gate_verdict.class_label,
                        "confidence": gate_verdict.confidence,
                        "reason": "flare_suspect",
                    },
                }
            return rescue

        log.info(
            f"pipeline: dropped alert_id={alert_id} "
            f"camera={camera_id} classification=none "
            f"top_class='{gate_verdict.top_class}' "
            f"top_confidence={gate_verdict.top_confidence} "
            f"reason=no_class"
        )
        return {
            "status": "dropped",
            "reason": "no_class",
            "classification": "none",
            "gate_verdict": gate_verdict,
            "gsum": {
                "classification": gate_verdict.classification,
                "class_label": gate_verdict.class_label,
                "confidence": gate_verdict.confidence,
                "reason": gate_verdict.reason,
            },
        }

    return {
        "status": "ok",
        "gate_verdict": gate_verdict,
        "gsum": {
            "classification": gate_verdict.classification,
            "class_label": gate_verdict.class_label,
            "confidence": gate_verdict.confidence,
            "reason": gate_verdict.reason,
        },
    }


# ---------------------------------------------------------------------------
# /alert route
# ---------------------------------------------------------------------------


@app.post("/alert")
def alert():
    """Accept camera alerts from Reolink webhooks (v2 alert shape).

    Accepts two payload shapes:
    1. Flat: {camera, ip, event, timestamp} — v1 simple format
    2. Reolink default: {type, alarm: {...}} — nested Reolink format

    Normalizes to v2 alert dict, validates source IP, returns 202 + alert_id.
    """
    source_ip = (
        request.headers.get("X-Forwarded-For", request.remote_addr or "")
        .split(",")[0]
        .strip()
    )

    # Parse JSON
    payload = request.get_json(silent=True)
    if not payload:
        return jsonify({"status": "error", "reason": "invalid json"}), 400

    # Normalize Reolink nested payload to v2 alert dict.
    alert_dict = normalize_reolink(payload, source_ip)

    if alert_dict is None:
        return jsonify(
            {
                "status": "error",
                "reason": "unrecognized payload shape (Reolink nested expected)",
            }
        ), 400

    camera_id = alert_dict["camera_id"]
    camera_label = alert_dict["camera_label"]

    # Validate source IP via camera_creds
    from infra.camera_creds import validate_source_ip

    if not validate_source_ip(camera_id, source_ip):
        # Try to find a camera whose friendly name matches camera_label
        from infra.camera_creds import get_all_cameras

        all_cameras = get_all_cameras()
        matched_cam_id = None
        for cam in all_cameras.values():
            if cam.get("name") == camera_label and source_ip == cam.get("ip"):
                matched_cam_id = cam.get("prefix", camera_id)
                break
        if matched_cam_id is None:
            return jsonify({"status": "error", "reason": "IP validation failed"}), 403

        # Learn the mapping for next time
        _learned_camera_map.learn(camera_label, matched_cam_id)
        alert_dict["camera_id"] = matched_cam_id
        camera_id = matched_cam_id

    # Pull recent frames from the persistent RTSP reader.
    # Generate alert_id first so frames land in a per-alert directory,
    # preventing the shared-filename collision that caused TG#1 time-skew.
    alert_id = alert_dict.get("id") or str(uuid.uuid4())
    alert_dict["id"] = alert_id
    alert_dir = str(infra_paths.data_dir_for(camera_id, alert_id))

    n_frames = 4
    # capture_around_now spawns a daemon thread; Future returns immediately.
    frame_future = None
    from infra.frame_capture import CameraCaptureRegistry

    reader = CameraCaptureRegistry.get(camera_id)
    if reader is None:
        log.error(
            "No RTSP reader for camera %s — returning 503",
            camera_id,
        )
        return jsonify({"status": "error", "reason": "no_reader"}), 503

    try:
        frame_future = reader.capture_around_now(
            count=n_frames, stride_s=2.0, output_dir=alert_dir
        )
    except Exception:
        log.exception(
            "capture_around_now failed for %s — no fallback available",
            camera_id,
        )
        return jsonify({"status": "error", "reason": "capture_failed"}), 503

    alert_dict["frames"] = []  # placeholder; real frames from future
    alert_dict["frame_future"] = frame_future

    # Run the alert through the full segmented pipeline on the bounded
    # worker pool (card t_42b3e675): submit and wait — same synchronous
    # response, and future.result() re-raises pipeline exceptions into the
    # same except arms below (stage functions imported above so tests can
    # inspect them; dispatcher imported at module top so tests can patch
    # dispatcher.dispatch)
    try:
        result = _pipeline_executor.submit(_run_pipeline, alert_dict).result()
    except VisionBackendInvalidError as exc:
        # R-110: vision backend returned HTTP 200 with unparseable content
        # on both attempts (infra.vision_analyzer retried once). Classified
        # drop: ONE ERROR line (token vision_backend_invalid + alert_id +
        # camera), no traceback at ERROR (full traceback at DEBUG only),
        # metric pipeline.vision_backend_invalid incremented. Artifacts
        # built before the vision stage stay on disk for audit; the alert
        # is dropped, not an HTTP error.
        log.error(
            "vision_backend_invalid: alert_id=%s camera=%s (%s)",
            alert_id,
            camera_id,
            str(exc)[:200],
        )
        log.debug("vision_backend_invalid traceback", exc_info=exc)
        record_vision_backend_invalid()
        return (
            jsonify({"status": "error", "reason": "vision_backend_invalid"}),
            200,
        )
    except VisionAnalyzerError as exc:
        # 2026-11-12: vision-server connection/HTTP failures fell into the
        # generic arm below — traceback-only (timestampless continuation
        # lines), funnel-invisible. 31 real timeout drops on 2026-11-12
        # read as "Timeouts 0" in the daily report. Classified single-line
        # drop with stable token vm1_timeout (same shape as R-110 above).
        log.error(
            "vm1_timeout: alert_id=%s camera=%s dropped (%s)",
            alert_id,
            camera_id,
            str(exc)[:200],
        )
        return jsonify({"status": "error", "reason": "vm1_timeout"}), 200
    except Exception as exc:
        # R-108c: pipeline.run may raise (e.g. VisionAnalyzerError). Return
        # 200 with reason instead of a 500 — the alert is dropped, not an
        # HTTP error.
        # Card t_42dbd5be: this arm answered HTTP 200 {"status": "error"} with
        # no durable record — a 339-alert silent-loss burst (Dec 5-14, all
        # night-rescue person/animal; docs/diagnostics/2026-12-14-crop-burst.md)
        # stayed invisible until manual log forensics. Now: persist the crash
        # (data/crash_metrics.json {date: count}, survives process restart;
        # the daily report renders it as a FAIL-only line) and log alert_id +
        # camera + exception type on every hit. The ``pipeline.run failed``
        # token is preserved so the daily report's dropped_infra coverage math
        # keeps counting this arm. HTTP status/body UNCHANGED — camera
        # contract; the counter increment never raises (infra.crash_metrics).
        log.exception(
            "pipeline.run failed for alert alert_id=%s camera=%s exc=%s",
            alert_id,
            camera_id,
            type(exc).__name__,
        )
        record_alert_pipeline_crash(
            alert_id=alert_id,
            camera_id=camera_id,
            exc_type=type(exc).__name__,
        )
        return jsonify({"status": "error"}), 200

    alert_id = result.get("id", "unknown")
    chat_id = os.environ.get("TELEGRAM_HOME_CHAT_ID", "")
    bot_token = os.environ.get("TELEGRAM_BOT_TOKEN", "")

    # US-050b: per-stage Telegram dispatch.
    # Each TG-producing stage (TG#1, TG#2, TG#3) is dispatched
    # immediately after _run_pipeline() returns. A failure at any
    # stage N+1 logs.exception and returns HTTP 200 (no retry storm)
    # but does NOT continue to subsequent stages. Earlier-sent TGs
    # are NOT rolled back. No defensive fallbacks.
    #
    # record_hit fires BEFORE TG#1 dispatch (US-091, 2026-09-27).
    # Cooldown now suppresses the NEXT alert before the current alert's TG
    # messages finish sending. This is the ONLY call site for record_hit
    # in the production tree.

    # ---- record_hit (cooldown window starts) BEFORE TG#1 dispatch ----
    try:
        infra_pipeline_cooldown.record_hit(
            alert_dict["camera_id"],
            result.get("classification", "unknown"),
            time.monotonic(),
        )
    except Exception:
        log.exception("record_hit failed for alert_id=%s", alert_id)

    # ---- TG#1 dispatch (after stage 10: build_tg1) ----
    try:
        _send_tg1(result.get("tg1"), alert_id, chat_id, bot_token,
                  alert_dict["camera_id"])
    except Exception:
        log.exception("TG#1 dispatch failed for alert_id=%s", alert_id)
        return jsonify(result), 200

    # ---- TG#2 dispatch (after stage 11: build_tg2) ----
    try:
        _send_tg2(result.get("tg2"), alert_id, chat_id, bot_token,
                  alert_dict["camera_id"])
    except Exception:
        log.exception("TG#2 dispatch failed for alert_id=%s", alert_id)
        return jsonify(result), 200

    # ---- TG#3 dispatch (after stage 13: build_tg3) ----
    try:
        _send_tg3(result.get("tg3"), alert_id, chat_id, bot_token,
                  alert_dict["camera_id"])
    except Exception:
        log.exception("TG#3 dispatch failed for alert_id=%s", alert_id)
        return jsonify(result), 200

    # Sweep old cache dirs (24h retention) — after all per-stage dispatches.
    try:
        tg_upload_cleanup.sweep()
    except Exception:  # noqa: BLE001
        log.warning("tg_upload_cleanup: post-dispatch sweep failed (non-fatal)")

    return jsonify(result), 200


# ---------------------------------------------------------------------------
# Per-stage dispatch helpers (TG#1, TG#2, TG#3)
# Each helper pre-converts photos (TG#1/TG#2), then calls dispatcher.dispatch().
# TG#3 is text-only (no photo conversion). Failure is logged; does not raise.
# ---------------------------------------------------------------------------


def _quiet_hours_suppress_log(alert_id: str, camera_id: str, tg_slot: str) -> None:
    """Emit a single structured log line for quiet-hours suppression."""
    log.info(
        "quiet-hours: alert_id=%s camera=%s slot=%s suppressed",
        alert_id, camera_id, tg_slot,
    )


def _convert_photos(alert_id: str, photo_paths: list[str]) -> list[str]:
    """Pre-convert source photo paths to cached JPEGs.

    Returns the list of cached JPEG paths. Empty if none convert.
    """
    date_str = datetime.now(UTC).strftime("%Y-%m-%d")
    msg_cache_dir = str(Path(infra_paths.TG_UPLOADS_DIR) / date_str / alert_id)
    converted: list[str] = []
    for src_path in photo_paths:
        jpg = codec.encode_jpeg(src_path, msg_cache_dir, jpeg_quality=88, max_dim=1920)
        if jpg is not None:
            converted.append(jpg)
    return converted


def _send_tg1(tg_msg: dict | None, alert_id: str, chat_id: str, bot_token: str,
              camera_id: str = "") -> None:
    """Dispatch TG#1: alert message with photos."""
    # Quiet-hours gate: suppress during night for scoped cameras.
    if camera_id and in_quiet_hours(datetime.now(UTC), camera_id):
        _quiet_hours_suppress_log(alert_id, camera_id, "TG#1")
        return
    if not tg_msg or not bot_token:
        if tg_msg and not bot_token:
            log.warning(
                "tg-send: alert_id=%s TG#1 missing TELEGRAM_BOT_TOKEN, skipping",
                alert_id,
            )
        return
    orig_photos = tg_msg.get("photos") or []
    if orig_photos:
        tg_msg["photos"] = _convert_photos(alert_id, orig_photos)
    try:
        responses = dispatcher.dispatch(
            [tg_msg],
            bot_token=bot_token,
            chat_id=chat_id,
        )
        converted_photos = tg_msg.get("photos") or []
        upload_bytes = (
            sum(os.path.getsize(p) for p in converted_photos) if converted_photos else 0
        )
        method = "sendMediaGroup" if converted_photos else "sendMessage"
        log.info(
            "tg-send: alert_id=%s TG#1 chat=%s method=%s sources=%d converted=%d upload=%d response=HTTP %d",
            alert_id,
            chat_id,
            method,
            len(orig_photos),
            len(converted_photos),
            upload_bytes,
            responses[0].status_code if responses else 0,
        )
    except (ConfigError, DeliveryError) as exc:
        log.error(
            "tg-send: alert_id=%s TG#1 error=%s: %s", alert_id, type(exc).__name__, exc
        )
    except Exception as exc:  # noqa: BLE001
        log.error(
            "tg-send: alert_id=%s TG#1 unexpected %s: %s",
            alert_id,
            type(exc).__name__,
            exc,
        )


def _send_tg2(tg_msg: dict | None, alert_id: str, chat_id: str, bot_token: str,
              camera_id: str = "") -> None:
    """Dispatch TG#2: detail message with photos."""
    # Quiet-hours gate: suppress during night for scoped cameras.
    if camera_id and in_quiet_hours(datetime.now(UTC), camera_id):
        _quiet_hours_suppress_log(alert_id, camera_id, "TG#2")
        return
    if not tg_msg or not bot_token:
        if tg_msg and not bot_token:
            log.warning(
                "tg-send: alert_id=%s TG#2 missing TELEGRAM_BOT_TOKEN, skipping",
                alert_id,
            )
        return
    orig_photos = tg_msg.get("photos") or []
    if orig_photos:
        tg_msg["photos"] = _convert_photos(alert_id, orig_photos)
    try:
        responses = dispatcher.dispatch(
            [tg_msg],
            bot_token=bot_token,
            chat_id=chat_id,
        )
        converted_photos = tg_msg.get("photos") or []
        upload_bytes = (
            sum(os.path.getsize(p) for p in converted_photos) if converted_photos else 0
        )
        method = "sendMediaGroup" if converted_photos else "sendMessage"
        log.info(
            "tg-send: alert_id=%s TG#2 chat=%s method=%s sources=%d converted=%d upload=%d response=HTTP %d",
            alert_id,
            chat_id,
            method,
            len(orig_photos),
            len(converted_photos),
            upload_bytes,
            responses[0].status_code if responses else 0,
        )
    except (ConfigError, DeliveryError) as exc:
        log.error(
            "tg-send: alert_id=%s TG#2 error=%s: %s", alert_id, type(exc).__name__, exc
        )
    except Exception as exc:  # noqa: BLE001
        log.error(
            "tg-send: alert_id=%s TG#2 unexpected %s: %s",
            alert_id,
            type(exc).__name__,
            exc,
        )


def _send_tg3(tg_msg: dict | None, alert_id: str, chat_id: str, bot_token: str,
              camera_id: str = "") -> None:
    """Dispatch TG#3: match message (text-only)."""
    # Quiet-hours gate: suppress during night for scoped cameras.
    if camera_id and in_quiet_hours(datetime.now(UTC), camera_id):
        _quiet_hours_suppress_log(alert_id, camera_id, "TG#3")
        return
    if not tg_msg or not bot_token:
        if tg_msg and not bot_token:
            log.warning(
                "tg-send: alert_id=%s TG#3 missing TELEGRAM_BOT_TOKEN, skipping",
                alert_id,
            )
        return
    # TG#3 is text-only (photos=[]), no conversion needed.
    try:
        responses = dispatcher.dispatch(
            [tg_msg],
            bot_token=bot_token,
            chat_id=chat_id,
        )
        converted_photos = tg_msg.get("photos") or []
        upload_bytes = (
            sum(os.path.getsize(p) for p in converted_photos) if converted_photos else 0
        )
        method = "sendMediaGroup" if converted_photos else "sendMessage"
        log.info(
            "tg-send: alert_id=%s TG#3 chat=%s method=%s sources=%d converted=%d upload=%d response=HTTP %d",
            alert_id,
            chat_id,
            method,
            0,
            len(converted_photos),
            upload_bytes,
            responses[0].status_code if responses else 0,
        )
    except (ConfigError, DeliveryError) as exc:
        log.error(
            "tg-send: alert_id=%s TG#3 error=%s: %s", alert_id, type(exc).__name__, exc
        )
    except Exception as exc:  # noqa: BLE001
        log.error(
            "tg-send: alert_id=%s TG#3 unexpected %s: %s",
            alert_id,
            type(exc).__name__,
            exc,
        )


def generate_plist() -> str:
    """Return a launchd plist XML string for manual installation.

    The operator copies this output to
    ~/Library/LaunchAgents/com.farm.surveillance.v2.plist.

    Includes full environment so the daemon finds Telegram + LLM creds.
    """
    host = os.environ.get("LISTEN_HOST", "0.0.0.0")
    port = os.environ.get("LISTEN_PORT", "8090")

    tg_token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    tg_chat_id = os.environ.get("TELEGRAM_HOME_CHAT_ID", "")
    vision_url = os.environ.get("VISION_LLM_URL", "http://127.0.0.1:8000")

    # WorkingDirectory must be the v2 repo root so relative imports resolve.
    workdir = infra_paths.PROJECT_ROOT

    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN"
  "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>com.farm.surveillance.v2</string>

    <key>ProgramArguments</key>
    <array>
        <string>{os.path.join(workdir, ".venv", "bin", "python3.11")}</string>
        <string>-m</string>
        <string>listener.daemon</string>
    </array>

    <key>WorkingDirectory</key>
    <string>{workdir}</string>

    <key>EnvironmentVariables</key>
    <dict>
        <key>PATH</key>
        <string>{os.path.join(workdir, ".venv", "bin")}:/usr/local/bin:/usr/bin:/bin</string>
        <key>LISTEN_HOST</key>
        <string>{host}</string>
        <key>LISTEN_PORT</key>
        <string>{port}</string>
        <key>TELEGRAM_BOT_TOKEN</key>
        <string>{tg_token}</string>
        <key>TELEGRAM_HOME_CHAT_ID</key>
        <string>{tg_chat_id}</string>
        <key>VISION_LLM_URL</key>
        <string>{vision_url}</string>
    </dict>

    <key>RunAtLoad</key>
    <true/>

    <key>KeepAlive</key>
    <true/>

    <key>StandardOutPath</key>
    <string>{os.path.join(workdir, "logs", "daemon.log")}</string>

    <key>StandardErrorPath</key>
    <string>{os.path.join(workdir, "logs", "daemon-error.log")}</string>

    <key>SoftResourceLimits</key>
    <integer>256</integer>
</dict>
</plist>
"""


def _cleanup_loop(interval_min: int) -> None:
    """Periodically call ``infra.cleanup.run()`` every ``interval_min`` minutes.

    Runs in a daemon thread started at daemon boot.  Skips immediately if
    ``interval_min`` is 0 (the caller checks this too).
    """
    import infra.cleanup as _cleanup

    interval_s = interval_min * 60
    while True:
        try:
            result = _cleanup.run()
            log.info(
                "cleanup run: dirs=%d freed=%d errors=%d",
                result["deleted_dirs"],
                result["freed_bytes"],
                result["errors"],
            )
        except Exception:
            log.exception("cleanup loop: run() raised")
        time.sleep(interval_s)


# ---------------------------------------------------------------------------
# MCP server spawn (US-068g1)
# ---------------------------------------------------------------------------


def _mcp_server_thread_target() -> None:
    """Thread target: call infra.mcp_server.run() with error logging.

    Wraps run() so that any exception (including sys.exit/SystemExit
    from token validation failure) is caught and logged at ERROR level
    rather than silently killing the thread.
    """
    import infra.mcp_server as _mcp

    try:
        _mcp.run()
    except SystemExit as exc:
        log.error("mcp_server: run() SystemExit=%s", exc.code)
    except Exception:
        log.exception("mcp_server: run() raised")


def _start_mcp_server() -> None:
    """Spawn infra.mcp_server.run() on a daemon thread when enabled.

    Reads FARMSURV_MCP_ENABLED (1=ON, 0=OFF, default 0). When enabled,
    starts the MCP server on a daemon thread and logs spawn info.
    When disabled, logs a disabled message.

    The MCP server's own run() handles token validation and abort-on-error.
    We catch any failure and log it (never swallow silently).
    """
    mcp_enabled = os.environ.get("FARMSURV_MCP_ENABLED", "0") == "1"
    mcp_port = int(os.environ.get("FARMSURV_MCP_PORT", "8091"))
    mcp_bind = os.environ.get("FARMSURV_MCP_BIND", "tailnet-only")

    if not mcp_enabled:
        log.info(
            "{event: 'mcp_server_disabled', reason: 'FARMSURV_MCP_ENABLED!=1'}"
        )
        return

    token = os.environ.get("FARMSURV_MCP_TOKEN", "")

    thread = threading.Thread(
        target=_mcp_server_thread_target,
        name="mcp_server",
        daemon=True,
    )
    thread.start()

    log.info(
        "{event: 'mcp_server_spawned', port=%d, bind_address=%s, far_msurv_mcp_token_len=%d}",
        mcp_port,
        mcp_bind,
        len(token),
    )


# ---------------------------------------------------------------------------
# API server spawn (US-072c)
# ---------------------------------------------------------------------------


def _api_server_thread_target() -> None:
    """Thread target: call infra.api_server.run() with error logging.

    Wraps run() so that any exception (including sys.exit/SystemExit
    from token validation failure) is caught and logged at ERROR level
    rather than silently killing the thread.
    """
    import infra.api_server as _api

    try:
        _api.run()
    except SystemExit as exc:
        log.error("api_server: run() SystemExit=%s", exc.code)
    except Exception:
        log.exception("api_server: run() raised")


def _start_api_server() -> None:
    """Spawn infra.api_server.run() on a daemon thread when enabled.

    Reads FARMSURV_API_ENABLED (1=ON, 0=OFF, default 0). When enabled,
    starts the API server on a daemon thread and logs spawn info.
    When disabled, logs a disabled message.

    The API server's own run() handles token validation and abort-on-error.
    We catch any failure and log it (never swallow silently).
    """
    api_enabled = os.environ.get("FARMSURV_API_ENABLED", "0") == "1"
    api_port = int(os.environ.get("FARMSURV_API_PORT", "8092"))
    api_bind = os.environ.get("FARMSURV_API_BIND", "tailnet-only")

    if not api_enabled:
        log.info(
            "{event: 'api_server_disabled', reason: 'FARMSURV_API_ENABLED!=1'}"
        )
        return

    token = os.environ.get("FARMSURV_API_TOKEN", "")

    thread = threading.Thread(
        target=_api_server_thread_target,
        name="api-server",
        daemon=True,
    )
    thread.start()

    log.info(
        "{event: 'api_server_spawned', port=%d, bind_address=%s, api_token_len=%d}",
        api_port,
        api_bind,
        len(token),
    )


def main():
    """Entry point for `python -m listener.daemon`.

    Boots the persistent RTSP reader registry for all configured cameras
    BEFORE the Flask server accepts requests, so the first /alert has
    a reader ready. start_all() joins each reader's boot thread with a
    30s timeout, so this blocks briefly at startup.

    US-017b: also loads ~/.env (gitignored) into os.environ at boot so the
    daemon can pick up secrets like TELEGRAM_BOT_TOKEN without them living
    in the launchd plist. Existing env vars (set by launchd) take precedence.
    """
    # Env was already loaded at module-import time (before infra imports).
    # AC6: fail-loud for operator-significant Telegram credentials.
    # The listener cannot function without them; better to crash at startup
    # than fail silently on first alert send.
    _require_env("TELEGRAM_BOT_TOKEN")
    _require_env("TELEGRAM_HOME_CHAT_ID")

    # US-069-regression: log the night-suppress config now that env is loaded.
    # This proves the values were actually read (not frozen as [] at import).
    try:
        from infra.quick_classifier import _get_suppress_cameras, _get_suppress_classes

        log.info(
            "night_suppress: cameras=%s classes=%s",
            _get_suppress_cameras(),
            _get_suppress_classes(),
        )
    except Exception:  # noqa: BLE001 — non-fatal; gate still works without it
        log.warning("night_suppress: startup log failed (non-fatal)")

    host = os.environ.get("LISTEN_HOST", "0.0.0.0")
    port = int(os.environ.get("LISTEN_PORT", "8090"))

    import infra.camera_creds as _camera_creds
    from infra.frame_capture import CameraCaptureRegistry

    n_cameras = len(_camera_creds.get_all_cameras())
    log.info("Booting RTSP readers for %d camera(s)...", n_cameras)
    CameraCaptureRegistry.start_all()
    log.info("RTSP registry ready.")

    # US-030a: sweep stale tg_uploads dirs on boot (24h retention).
    try:
        sweep_result = tg_upload_cleanup.sweep()
        log.info(
            "tg_upload_cleanup: boot sweep done — dirs_removed=%d errors=%d",
            sweep_result["deleted_dirs"],
            sweep_result["errors"],
        )
    except Exception:  # noqa: BLE001
        log.warning("tg_upload_cleanup: boot sweep failed (non-fatal)")

    # US-061c: start the hourly cleanup thread (non-blocking, daemon=True).
    import infra.paths as _p

    interval_min = _p.FARMSURV_CLEANUP_INTERVAL_MIN
    if interval_min > 0:
        cleanup_thread = threading.Thread(
            target=_cleanup_loop,
            name="cleanup",
            daemon=True,
            kwargs={"interval_min": interval_min},
        )
        cleanup_thread.start()
        log.info(
            "cleanup thread started; interval=%dm, high=%d bytes, low=%d bytes",
            interval_min,
            _p.FARMSURV_FRAME_EVICT_HIGH_BYTES,
            _p.FARMSURV_FRAME_EVICT_LOW_BYTES,
        )
    else:
        log.info("cleanup thread skipped; interval=0")

    # US-068g1: spawn the MCP server on a daemon thread when enabled.
    _start_mcp_server()

    # US-072c: spawn the API server on a daemon thread when enabled.
    _start_api_server()

    # US-073h: start the periodic health heartbeat thread.
    from listener.health import HealthReporter, _read_plist_keepalive

    mcp_enabled = os.environ.get("FARMSURV_MCP_ENABLED", "0") == "1"
    api_enabled = os.environ.get("FARMSURV_API_ENABLED", "0") == "1"
    hr = HealthReporter(
        port=port,
        env_total=_ENV_TOTAL_LOADED,
        plist_keepalive=_read_plist_keepalive(),
        api_enabled=api_enabled,
    )
    hr.start(mcp_enabled=mcp_enabled)

    app.run(host=host, port=port)


# ---------------------------------------------------------------------------
# /debug/rtsp — live RTSP reader ring-buffer stats (operator introspection).
# Returns frame counts, ring fill levels, and last-frame age per camera.
# ---------------------------------------------------------------------------


@app.get("/debug/rtsp")
def debug_rtsp():
    """Return live stats for all persistent RTSP readers."""
    from infra.frame_capture import CameraCaptureRegistry

    stats = CameraCaptureRegistry.stats_all()
    payload = {
        "registry_present": bool(stats),
        "cameras": {
            cid: {
                "frames_decoded_total": s["frames_decoded_total"],
                "ring_size": s["ring_size"],
                "ring_capacity": s["ring_capacity"],
                "healthy_flag": s["healthy_flag"],
                "seconds_since_last_frame": s["seconds_since_last_frame"],
                "consecutive_errors": s["consecutive_errors"],
                "reconnects_total": s["reconnects_total"],
                "container_open": s["container_open"],
                "is_running": s["is_running"],
            }
            for cid, s in stats.items()
        },
    }
    return (payload, 200)


if __name__ == "__main__":
    main()


# ---------------------------------------------------------------------------
# _format_local_timestamp — UTC ISO → local display string
# ---------------------------------------------------------------------------
# Must be defined here (at module bottom) to avoid a circular-import deadlock:
#   daemon → pipeline → telegram_formatter.alert → daemon
# Display modules import directly from infra.format_ts to avoid the cycle.
def _format_local_timestamp(utc_iso: str) -> str:
    """Convert a UTC ISO-8601 timestamp to local display string.

    See :py:func:`infra.format_ts.format_local_timestamp` for full docs.
    """
    return __import__("infra.format_ts").format_ts.format_local_timestamp(
        utc_iso,
        tz_name=os.environ.get("DISPLAY_TZ"),
    )
