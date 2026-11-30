#!/bin/bash
# Stop the Reel Studio n8n (a render already in progress keeps running until it finishes).
source "$(dirname "${BASH_SOURCE[0]}")/env.sh"
PIDFILE="$HERE/n8n.pid"
if [ -f "$PIDFILE" ] && kill -0 "$(cat "$PIDFILE")" 2>/dev/null; then
  kill "$(cat "$PIDFILE")"
  for i in $(seq 1 20); do kill -0 "$(cat "$PIDFILE")" 2>/dev/null || break; sleep 1; done
  echo "n8n stopped"
else
  echo "n8n not running"
fi
rm -f "$PIDFILE"
