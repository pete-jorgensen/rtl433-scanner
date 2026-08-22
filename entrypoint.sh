#!/bin/sh
# Seed /data on first run, then run the scanner. Never overwrites an existing file:
# presets.json is meant to be edited in the volume.
set -eu
[ -f /data/presets.json ] || cp /seed/presets.json /data/presets.json
exec python3 /app/scanner.py "$@"
