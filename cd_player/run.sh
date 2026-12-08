#!/bin/sh
set -eu

echo "[CD Player] Starting diagnostic web service"
echo "[CD Player] Architecture: $(uname -m)"
echo "[CD Player] Optical device: /dev/sr0"

exec python3 /app/main.py
