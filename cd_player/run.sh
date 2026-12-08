#!/bin/sh
set -eu

echo "[CD Player] Starting web UI (8099, Ingress) and CD stream (8098)"
echo "[CD Player] Architecture: $(uname -m)"
echo "[CD Player] Optical device: /dev/sr0"

exec python3 /app/main.py
