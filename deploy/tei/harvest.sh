#!/usr/bin/env bash
# Harvest the licensed databases in the background (docs/HARVEST.md).
#
#   harvest.sh                 all sources
#   harvest.sh --source himme  any arguments of `scripts.harvest run`
#
# A transient user unit: it outlives the ssh session, runs at low priority and
# starts again 30 minutes after a failure. Every restart continues where the
# last one stopped, so a server that is down for a night costs only the night.
set -euo pipefail
WORK="${OUTREMER_WORK:-$HOME/outremer/work}"
DATA="${OUTREMER_HARVEST_DIR:-$HOME/outremer/harvest}"
PYTHON="${OUTREMER_PYTHON:-$HOME/outremer/work/.venv/bin/python}"
mkdir -p "$DATA"
systemctl --user reset-failed outremer-harvest.service 2>/dev/null || true
systemd-run --user --unit=outremer-harvest --description="outremer: harvest licensed databases" \
  --working-directory="$WORK" --nice=15 \
  --setenv=OUTREMER_HARVEST_DIR="$DATA" ${HARVEST_USER_AGENT:+--setenv=HARVEST_USER_AGENT="$HARVEST_USER_AGENT"} \
  --property=Restart=on-failure --property=RestartSec=30min \
  --property=StartLimitIntervalSec=4d --property=StartLimitBurst=20 \
  --property=StandardOutput="append:$DATA/harvest.log" --property=StandardError="append:$DATA/harvest.log" \
  "$PYTHON" -m scripts.harvest run "$@"
echo "log: $DATA/harvest.log"
echo "stop: systemctl --user stop outremer-harvest"
