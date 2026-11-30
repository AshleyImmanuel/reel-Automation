#!/bin/bash
# Reel Studio START SWITCH: starts n8n + dashboard and resumes what the kill switch stopped.
# A render resumes from the next unrendered frame (finished shots and frames are kept, same quality).
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
STATE="$ROOT/studio/killed_jobs.txt"
cd "$ROOT" || exit 1
echo "Reel Studio: start switch"

bash "$ROOT/n8n/start.sh" || { echo "n8n failed to start; see $ROOT/n8n/logs/n8n.log"; exit 1; }
bash "$ROOT/web/start.sh"

# clear stale claims (no process is rendering after a kill or a reboot)
pgrep -f "$ROOT/kit.py" >/dev/null || rm -f "$ROOT"/jobs/*/.claim

# un-pause only what the kill switch paused (jobs you paused yourself stay paused)
if [ -s "$STATE" ]; then
  while read -r name; do
    job="$ROOT/jobs/$name"; [ -d "$job" ] || continue
    rm -f "$job/PAUSED"
    echo "resuming: $name"
  done < "$STATE"
  rm -f "$STATE"
fi

# start the top job in the queue (one Reel at a time, by priority)
sleep 3
next="$("$ROOT/.venv/bin/python" -c "import sys; sys.path.insert(0, '$ROOT'); import pipeline; print(pipeline.kick_next() or '')" 2>/dev/null)"
if [ -n "$next" ]; then echo "rendering next: $next"; else echo "queue empty (nothing waiting)"; fi
echo "Dashboard: http://localhost:5700   n8n: http://localhost:5690"
open "http://localhost:5700" 2>/dev/null
