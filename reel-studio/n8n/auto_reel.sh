#!/bin/bash
# Called by n8n after the trends step: Claude picks topics and writes reel.txt files.
# The render queue workflow notices the new reel.txt and renders it.
source "$(dirname "${BASH_SOURCE[0]}")/env.sh"
cd "$REEL_ROOT" || exit 1
if [ "$REEL_AUTO_ENABLED" != "1" ]; then echo '{"skipped": "REEL_AUTO_ENABLED is not 1"}'; exit 0; fi
exec .venv/bin/python auto_reel.py --count "$REEL_AUTO_COUNT"
