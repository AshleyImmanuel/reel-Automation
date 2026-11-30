#!/bin/bash
# Called by n8n (folder watcher and 15-minute sweep). Keeps the Mac awake while rendering.
source "$(dirname "${BASH_SOURCE[0]}")/env.sh"
cd "$REEL_ROOT" || exit 1
exec caffeinate -i .venv/bin/python render_queue.py "$@"
