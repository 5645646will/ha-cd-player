#!/bin/sh
set -eu

echo "[CD Player] Starting web UI (8099, Ingress) and Open Subsonic server (4040)"
echo "[CD Player] Architecture: $(uname -m)"
echo "[CD Player] Optical device: /dev/sr0"

exec python3 /app/main.py
