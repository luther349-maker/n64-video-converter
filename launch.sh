#!/usr/bin/env bash
set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export N64_INST="${N64_INST:-/home/goereaver/.local/opt/libdragon}"
export PATH="$N64_INST/bin:$PATH"

exec python3 "$APP_DIR/n64_video_app.py" "$@"
