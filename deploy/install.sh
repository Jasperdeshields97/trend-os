#!/usr/bin/env bash
# Installs Trend OS on the box from a local checkout. Adds files only: deletes nothing outside /opt/trend-os/app.
# Refuses to run when the disk is short, because a full disk would turn every source red.
set -euo pipefail

MIN_FREE_KB=$((1024 * 1024))
PINNED_YTDLP="2026.08.19"
SRC="$(cd "$(dirname "$0")/.." && pwd)"

free_kb=$(df --output=avail -k / | tail -1 | tr -d ' ')
if [ "$free_kb" -lt "$MIN_FREE_KB" ]; then
  echo "refused: only ${free_kb} KB free on /, need ${MIN_FREE_KB} KB. Free the disk first." >&2
  exit 1
fi
if [ "$(yt-dlp --version)" != "$PINNED_YTDLP" ]; then
  echo "refused: yt-dlp is not the pinned $PINNED_YTDLP." >&2
  exit 1
fi

mkdir -p /opt/trend-os/app /opt/trend-os/var
cp -R "$SRC/trend_os" "$SRC/config" /opt/trend-os/app/
cp "$SRC/deploy/trend-os.service" "$SRC/deploy/trend-os.timer" /etc/systemd/system/

cd /opt/trend-os/app
python3 -m trend_os --root /opt/trend-os/var selftest
systemctl daemon-reload
systemctl enable --now trend-os.timer
systemctl list-timers trend-os.timer --no-pager
