#!/bin/sh
# Installs Python dependencies into /data/.pylib once (re-installs when
# requirements.txt changes), then runs sync.py with whatever arguments
# were passed (default from docker-compose: --loop).
set -e
LIB=/data/.pylib
STAMP="$LIB/.requirements.sha"
WANT=$(sha256sum /app/requirements.txt | cut -d' ' -f1)
if [ ! -f "$STAMP" ] || [ "$(cat "$STAMP")" != "$WANT" ]; then
  echo "Installing Python packages (first run or requirements changed)…"
  rm -rf "$LIB"
  pip install --no-cache-dir --quiet --target "$LIB" -r /app/requirements.txt
  echo "$WANT" > "$STAMP"
fi
export PYTHONPATH="$LIB"
exec python -u /app/sync.py "$@"
