#!/usr/bin/env bash
# render_camera_metrics_plist.sh -- render the camera-metrics LaunchAgent.
#
# Mirrors the daily-status install pattern: template in deploy/, rendered
# copy in ~/Library/LaunchAgents/. Does the sed + plutil -lint and STOPS.
#
# This script does NOT load the job. Activation is operator-chair:
#   1. METRICS_COLLECT_ENABLED=1 in <repo>/.env  (collector exits 0 until then)
#   2. launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.farm.camera-metrics.plist
#
# Re-run after every merge to re-render against the current checkout.
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TEMPLATE="$REPO_DIR/deploy/com.farm.camera-metrics.plist"
DEST="$HOME/Library/LaunchAgents/com.farm.camera-metrics.plist"

[ -f "$TEMPLATE" ] || { echo "template missing: $TEMPLATE" >&2; exit 1; }

# METRICS_INTERVAL_SECONDS is a render-time knob: the collector is one-shot
# per launch, so the 5-min cadence lives in the plist StartInterval.
INTERVAL=300
if [ -f "$REPO_DIR/.env" ]; then
    # || true: absent var is a legitimate no-match (grep exit 1); pipefail would abort the render.
    v=$( (grep -E '^METRICS_INTERVAL_SECONDS=' "$REPO_DIR/.env" || true) | tail -1 | cut -d= -f2 | tr -d '[:space:]')
    [ -n "$v" ] && INTERVAL="$v"
fi

mkdir -p "$HOME/Library/LaunchAgents"
sed -e "s|<INSTALL_DIR>|$REPO_DIR|g" -e "s|<HOME>|$HOME|g" "$TEMPLATE" > "$DEST"
sed -i '' "s|<START_INTERVAL>|$INTERVAL|g" "$DEST"
plutil -lint "$DEST"

echo "rendered $DEST (StartInterval=$INTERVAL)"
echo "NOT loaded. Activation (operator-chair):"
echo "  1. METRICS_COLLECT_ENABLED=1 in $REPO_DIR/.env"
echo "  2. launchctl bootstrap gui/\$(id -u) $DEST"
