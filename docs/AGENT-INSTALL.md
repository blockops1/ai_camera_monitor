# Agent install guide — farm-surveillance-v2 on macOS

An agent-facing, copy-pasteable install walkthrough for a fresh Mac. Run the
steps in order. Every step ends with a check; if a check fails, stop and
report which step failed instead of continuing.

Conventions used below:

- `192.0.2.x` addresses are RFC 5737 documentation examples — replace them
  with your real LAN addresses.
- `<...>` means "fill this in".
- Paths created at install time (`.venv/`, `.env`, `*-creds.env`,
  `models/`, `logs/daemon.log`) are generated or gitignored and
  intentionally not in the tree.

## 0. Prerequisites

- macOS with launchd
- Python 3.11, git, curl
- Reolink IP cameras on firmware **v3.0.0+** that support motion webhooks
  and expose RTSP
- A Telegram bot token and a numeric chat ID (create a bot with BotFather,
  then message it and read `getUpdates` to find your chat ID)
- Optional but recommended: any vision model server meeting the
  requirements in step 4. Without one, the pipeline degrades to
  YOLO-gate-only and skips VM1/VM2 verification.
- Optional: the separate [Reolink CLI / MCP server](https://github.com/reolink/reolink-cli/releases)
  — install it in step 5

Check:

```bash
python3.11 --version && git --version && curl --version | head -1
```

## 1. Clone and install the Python environment

```bash
git clone https://github.com/blockops1/ai_camera_monitor.git
cd ai_camera_monitor
python3.11 -m venv .venv
.venv/bin/pip install -e .
```

Check:

```bash
.venv/bin/python -c "import flask, onnxruntime, av, suntime; print('deps ok')"
```

## 2. Download the pinned YOLO weights

`models/` is gitignored and does not exist in a fresh clone — create it
before downloading:

```bash
mkdir -p models
curl -sSL -o models/yolov8n.onnx \
  https://github.com/ultralytics/assets/releases/download/v8.4.0/yolov8n.onnx
shasum -a 256 models/yolov8n.onnx
```

The SHA256 must equal:

```
b2bc52f40e8e1c532427d5bde3575a5d5b571b739fab2c6df443733ed1589cbd
```

If it differs, delete the file and re-download; do not proceed with a
mismatched model (the classifier refuses to load a model whose hash does not
match the pin).

## 3. Create the 4 env files

```bash
cp .env.example .env
cp camera-creds.env.example camera-creds.env
cp telegram-creds.env.example telegram-creds.env
cp llm-creds.env.example llm-creds.env
chmod 600 .env camera-creds.env telegram-creds.env llm-creds.env
```

All 4 are gitignored — never commit them. Per-app creds files load after
`.env` and win per key, so keep secrets in the creds files, not in `.env`.

Required keys:

| File | Required keys | Notes |
|---|---|---|
| `.env` | `FARMSURV_FARM_LAT`, `FARMSURV_FARM_LON` | Required — the daemon refuses to boot without them (suntime twilight math). Keep the template's required gate booleans (`MOTION_GATE_NIGHT_SUPPRESS_ENABLED=1`, `FARMSURV_QUIET_HOURS_ENABLED=0`, `FARMSURV_BASELINE_OVERRIDE_ENABLED=0`) set. |
| `telegram-creds.env` | `TELEGRAM_BOT_TOKEN`, `TELEGRAM_HOME_CHAT_ID` | Both required at daemon startup. |
| `llm-creds.env` | `VISION_LLM_URL`, `VISION_LLM_MODEL` | Add `VISION_LLM_TOKEN` only if your endpoint needs bearer auth. `TEXT_LLM_*` is unused. |
| `camera-creds.env` | per camera: `<CAM>_IP`, `<CAM>_HTTP_USER`, `<CAM>_HTTP_PASS`, `<CAM>_RTSP_USER`, `<CAM>_RTSP_PASS`, `<CAM>_RTSP_URL` | Template defines 6 aliases: `FRONT`, `BACK`, `OUTSIDE_FRONT_GARAGE`, `OUTSIDE_FRONT_POWER`, `OUTSIDE_FRONT_SOLAR`, `OUTSIDE_BACK_SOLAR`. |

Edit `.env` (example coordinates — replace with your property's decimal
degrees):

```
FARMSURV_FARM_LAT=34.05
FARMSURV_FARM_LON=-118.24
```

Edit `telegram-creds.env`:

```
TELEGRAM_BOT_TOKEN=<token from BotFather>
TELEGRAM_HOME_CHAT_ID=<numeric chat id>
```

Edit `llm-creds.env` for your vision model server (requirements in step 4):

```
VISION_LLM_URL=<base URL or full /v1/chat/completions URL, e.g. http://127.0.0.1:8000>
VISION_LLM_MODEL=<model id your server exposes>
```

Edit `camera-creds.env` (one stanza per camera; example):

```
FRONT_IP=192.0.2.10
FRONT_HTTP_USER=admin
FRONT_HTTP_PASS=<from camera web UI>
FRONT_RTSP_USER=admin
FRONT_RTSP_PASS=<from camera web UI>
FRONT_RTSP_URL=rtsp://${FRONT_RTSP_USER}:${FRONT_RTSP_PASS}@${FRONT_IP}:554/Preview_01_main
```

The daemon rejects webhook POSTs from camera IPs that are not listed in
`camera-creds.env`.

## 4. Vision model requirements (optional, recommended)

This project does not recommend a specific vision model or hosting method.
Any OpenAI-compatible vision server that meets the minimum requirements below
works; without one, the pipeline degrades to YOLO-gate-only and skips VM1/VM2
verification.

Minimum requirements (derived from `infra/vision_analyzer.py`):

- **OpenAI-compatible HTTP endpoint.** The client POSTs to
  `{VISION_LLM_URL}/v1/chat/completions` (`VISION_LLM_URL` may be a bare base
  URL or a full `/v1/chat/completions` URL — both are accepted). The answer is
  read from `choices[0].message.content`.
- **Vision input format.** `messages[0].content` is an array containing a
  `{"type": "text", "text": ...}` part and one or more
  `{"type": "image_url", "image_url": {"url": "data:image/png;base64,..."}}`
  parts. Each call sends 2 crops (VM2 may add a 3rd motion-diff image).
- **Structured output enforced server-side.** The client sends
  `response_format: {"type": "json_schema", "json_schema": {"name": ...,
  "strict": true, "schema": ...}}` and relies on the server honoring it —
  enforcing key names, enums, and required fields. The flat form
  (`type`/`strict`/`schema` at the top level) is accepted with HTTP 200 but
  silently produces unconstrained output, so the nested shape must be honored.
- **Tolerate `chat_template_kwargs`.** Every request includes the extra field
  `chat_template_kwargs: {"enable_thinking": false}`; the server must ignore
  or honor it. A reasoning model must have thinking disabled, otherwise it
  spends the whole completion budget on reasoning and returns empty
  `content` with `finish_reason=length`.
- **Response size under the default `max_tokens`.** The client sends no
  `max_tokens`; the schema JSON response must complete within roughly 250
  tokens under the server's default completion limit.
- **Latency.** VM1 timeout is 30 s (2 crops); VM2 timeout is 60 s (2–3 crops).
  The client retries once after a 5 s wait on a connection error or a 5xx
  response. Crops are PNG images up to 2304×1296.
- **Classification.** VM1 classifies into `vehicle` / `person` / `animal` /
  `unsure`, plus a confidence enum; VM2 fills mode-specific schemas for
  those classes.
- **Auth.** Optional bearer token via `VISION_LLM_TOKEN` if your endpoint
  requires it.

Configure in `llm-creds.env` (step 3): `VISION_LLM_URL`, `VISION_LLM_MODEL`,
and `VISION_LLM_TOKEN` (only if needed). `TEXT_LLM_*` is unused. Without a
vision server, the pipeline degrades to YOLO-gate-only.

## 5. Install the Reolink CLI (recommended)

The separate, open-source [Reolink CLI / MCP server](https://github.com/reolink/reolink-cli/releases)
(v0.19.0+) is the recommended way to script camera configuration and to give
agents direct camera tools. It is not part of this repo — download it from its
own GitHub releases page. Pick the asset matching your platform; this is the
macOS arm64 example for v0.19.0:

```bash
curl -sL -o /tmp/reolink-cli.tar.gz \
  https://github.com/reolink/reolink-cli/releases/download/v0.19.0/reolink-cli-0.19.0-external-darwin-arm64.tar.gz
tar -xzf /tmp/reolink-cli.tar.gz -C /tmp
/tmp/reolink-cli-0.19.0-external-darwin-arm64/install.sh   # installs to ~/.local/bin
export PATH="$HOME/.local/bin:$PATH"
reolink-cli --version
```

Add the `export PATH` line to your shell profile if you want it to persist.

First-time setup:

```bash
reolink-cli init    # scaffolds ~/.config/reolink-cli/config.toml + aliases.toml
export REOLINK_PASSWORD='<camera admin password>'
reolink-cli device add front --host 192.0.2.10 --user admin
```

`device add` reads the password from the `REOLINK_PASSWORD` env var — never
pass it on argv, where it would land in shell history.

What it is for:

- Scripted camera configuration: `reolink-cli encode set --stream main --fps 2`,
  `reolink-cli detect ai get` / `set`, `reolink-cli detect motion get` / `set`,
  `reolink-cli info`, `reolink-cli doctor`
- `reolink-cli mcp-server` exposes 49 `camera_*` tools over stdio JSON-RPC 2.0
  so agents can drive camera configuration directly.

Note: if the daemon invokes `reolink-cli`, set `FARM_REOLINK_CLI_BIN` in `.env`
to its absolute path (`which reolink-cli`) — launchd's PATH is minimal and a
bare `reolink-cli` resolves to ENOENT.

## 6. Reolink camera setup (per camera)

1. Open the camera web UI: `http://<cam-ip>/` and log in as admin.
2. **Enable Push Notifications first.** Click the gear icon (top-right) →
   Surveillance → Push → toggle Push Notifications ON. On some firmware the
   web UI does not expose this toggle — use the Reolink mobile or desktop app
   for that camera. Webhooks do not fire until Push Notifications is ON.
3. **For Developer → Webhook → Add**: URL
   `http://<daemon-host>:8090/alert` (8090 is the default; override with
   `LISTEN_PORT`). The URL must be reachable from the camera's network.
4. **Set the main stream to 2 fps.** Web UI: Settings → Stream → Encode →
   main stream fps 2. Or with `reolink-cli`:

   ```bash
   reolink-cli --host 192.0.2.10 --user admin --password-stdin \
     encode set --stream main --fps 2
   ```

   RLC-510A firmware v3.2.0+ accepts only even fps values (2, 4, 6, 8, 10,
   12) — odd values return `param error`. `reolink-cli encode capability`
   lists accepted values. The listener asserts 2 fps at subscribe and the
   daily recipe audit FAILs any camera not at 2 fps.
5. **Add the camera stanza to `camera-creds.env`** (see step 3).
6. **Verify camera HTTP reachability:**

   ```bash
   curl -s -o /dev/null -w "%{http_code}\n" -u admin:<pass> \
     "http://192.0.2.10/cgi-bin/api.cgi?cmd=GetDevInfo"
   ```

   Must print `200`. `401` means the HTTP user/pass does not match the
   camera's actual credentials.

## 7. Load the daemon launchd job

Template: `infra/launchd/com.farm.surveillance.v2.plist`. It uses
`<INSTALL_DIR>` placeholders; launchd does not expand `~` or env vars, so
render it with `sed` first:

```bash
sed "s|<INSTALL_DIR>|$HOME/ai_camera_monitor|g" \
  infra/launchd/com.farm.surveillance.v2.plist \
  > ~/Library/LaunchAgents/com.farm.surveillance.v2.plist
plutil -lint ~/Library/LaunchAgents/com.farm.surveillance.v2.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.farm.surveillance.v2.plist
```

Replace `$HOME/ai_camera_monitor` with your absolute clone path. The plist
carries **no** env vars — the daemon loads `.env`, `~/.env`, and the 3 creds
files at boot. The template sets `RunAtLoad: true` and has no `KeepAlive`
key; add `<key>KeepAlive</key><true/>` to the rendered copy if you want
launchd to respawn the daemon on exit.

Check:

```bash
launchctl list | grep com.farm.surveillance.v2
tail -20 logs/daemon.log
```

Look for the boot lines `env: loaded ... total keys across all env files`
and `RTSP registry ready.` (plus the HTTP bind on port 8090).
`logs/` exists in the tree; `logs/daemon.log` is created at boot.

## 8. End-to-end verification

1. Trigger motion in front of a configured camera (walk past it or move a
   large object in frame) with the webhook URL set.
2. A Telegram alert should arrive in **5–10 seconds** — up to three
   messages: wide frame with motion box, cropped subject, and (if matched)
   the structured identity message.
3. If nothing arrives, check `logs/daemon.log` for connection errors against
   the camera IP, confirm the webhook URL is reachable from the camera,
   confirm the camera IP is in `camera-creds.env`, and confirm Push
   Notifications is ON in the camera settings.

## 9. Optional extras

- **MCP harness / HTTP API** — in `.env`:

  ```
  FARMSURV_MCP_ENABLED=1
  FARMSURV_MCP_TOKEN=<32+ char token>
  FARMSURV_API_ENABLED=1
  FARMSURV_API_TOKEN=<32+ char token>
  ```

  Generate a token with
  `.venv/bin/python -c "import secrets; print(secrets.token_urlsafe(32))"`.
  Both tokens are required when their surface is enabled (the daemon fails
  loud if missing). Bind defaults to tailnet-only
  (`FARMSURV_MCP_BIND`/`FARMSURV_API_BIND`, ports 8091/8092). Both surfaces
  are read-only; `FARMSURV_API_BIND=all` sends the bearer token over
  plaintext HTTP — use only on a trusted network.
- **Daily status report** — `.venv/bin/python -m infra.daily_status_report`
  builds `logs/daily-status/*.html` and posts it as a Telegram document to
  `TELEGRAM_HOME_CHAT_ID`. Schedule it with your own launchd job (e.g.
  daily `StartCalendarInterval`) if you want it once a day.
- **Smoke-mode listener** — `bin/com.farm.surveillance.v2.smoke.plist` is a
  launchd template that runs `bin/mcp_smoke_listener.sh` with
  `FARMSURV_SMOKE_MODE=1` (no real camera connections). Render it with the
  same `sed` + `plutil -lint` + `launchctl bootstrap` pattern as step 7.
- **Camera metrics collector** — `scripts/render_camera_metrics_plist.sh`
  renders `deploy/com.farm.camera-metrics.plist` to
  `~/Library/LaunchAgents/com.farm.camera-metrics.plist` (does not load).
  Set `METRICS_COLLECT_ENABLED=1` in `.env`, then
  `launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.farm.camera-metrics.plist`.
  Data-only: writes `data/camera_metrics.db` and never sends Telegram.

## 10. Config and restart notes

- Per-camera tunables live in `config/motion_gate_thresholds.json` and
  `config/camera_recipes.toml`. Config is cached at process start — restart
  the daemon after edits.
- Bounce the daemon:

  ```bash
  launchctl bootout gui/$(id -u) ~/Library/LaunchAgents/com.farm.surveillance.v2.plist
  launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.farm.surveillance.v2.plist
  ```

  or `launchctl kickstart -k gui/$(id -u)/com.farm.surveillance.v2`.
- Before any push, run `make check-privacy`. Never commit the 4 env files or
  downloaded model weights.
