#!/usr/bin/env bash
# Installs Trend OS on the box from a local checkout. Adds files only: deletes nothing outside /opt/trend-os/app.
# Refuses to run when the disk is short, because a full disk would turn every source red.
set -euo pipefail

MIN_FREE_KB=$((1024 * 1024))
PINNED_YTDLP="2026.08.19"
SRC="$(cd "$(dirname "$0")/.." && pwd)"

DATA=/mnt/data/trend-os/var
if ! mountpoint -q /mnt/data; then
  echo "refused: /mnt/data is not mounted, so data would land on the system disk." >&2
  exit 1
fi
for mount in / /mnt/data; do
  free_kb=$(df --output=avail -k "$mount" | tail -1 | tr -d ' ')
  if [ "$free_kb" -lt "$MIN_FREE_KB" ]; then
    echo "refused: only ${free_kb} KB free on ${mount}, need ${MIN_FREE_KB} KB." >&2
    exit 1
  fi
done
if [ "$(yt-dlp --version)" != "$PINNED_YTDLP" ]; then
  echo "refused: yt-dlp is not the pinned $PINNED_YTDLP." >&2
  exit 1
fi

mkdir -p /opt/trend-os/app "$DATA"
cp -R "$SRC/trend_os" "$SRC/config" /opt/trend-os/app/
cp "$SRC/deploy/trend-os.service" "$SRC/deploy/trend-os.timer" "$SRC/deploy/trend-os-save.service" /etc/systemd/system/

cd /opt/trend-os/app
python3 -m trend_os --root "$DATA" selftest
systemctl daemon-reload
systemctl enable --now trend-os.timer trend-os-save.service
systemctl list-timers trend-os.timer --no-pager
