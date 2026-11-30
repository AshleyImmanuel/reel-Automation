#!/bin/bash
# Reel Studio KILL SWITCH: stops everything Reel Studio runs, and remembers what was rendering.
#   n8n (ports 5690/5691), dashboard (5700), pipeline steps, Blender renders (kit.py), Kokoro voice,
#   HyperFrames/Chrome compose, and Claude review calls started by the pipeline.
# Untouched: your other n8n (~/.n8n, port 5678), Blender opened by hand, other apps.
# Rendered frames stay on disk; start.sh resumes from the next frame.
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
STATE="$ROOT/studio/killed_jobs.txt"
cd "$ROOT" || exit 1
echo "Reel Studio: kill switch"

# 1. remember and pause the jobs that are running (claimed), so nothing restarts them
: > "$STATE.new"
for claim in "$ROOT"/jobs/*/.claim; do
  [ -e "$claim" ] || continue
  job="$(dirname "$claim")"
  touch "$job/PAUSED"
  basename "$job" >> "$STATE.new"
done
cat "$STATE" 2>/dev/null >> "$STATE.new"; sort -u "$STATE.new" | sed '/^$/d' > "$STATE"; rm -f "$STATE.new"

# 2. stop n8n first, so it cannot launch new steps
bash "$ROOT/n8n/stop.sh" >/dev/null 2>&1

# 3. everything started from this folder, children first (Blender, claude -p, Chrome under the pipeline)
descendants() { local p; for p in $(pgrep -P "$1"); do descendants "$p"; echo "$p"; done; }
PIDS=""
for pat in "$ROOT/pipeline.py" "$ROOT/run.py" "$ROOT/kit.py" "$ROOT/compose" "$ROOT/web/server.py" \
           "$ROOT/n8n" "$ROOT/assets.py" "$ROOT/review.py" "$ROOT/auto_reel.py"; do
  for p in $(pgrep -f "$pat"); do PIDS="$PIDS $(descendants "$p") $p"; done
done
for port in 5690 5691 5700; do PIDS="$PIDS $(lsof -tiTCP:$port -sTCP:LISTEN 2>/dev/null)"; done
PIDS="$(echo $PIDS | tr ' ' '\n' | grep -v "^$$\$" | sort -u)"
if [ -n "$PIDS" ]; then
  kill $PIDS 2>/dev/null
  for i in 1 2 3 4 5 6; do
    alive=""; for p in $PIDS; do kill -0 "$p" 2>/dev/null && alive="$alive $p"; done
    [ -z "$alive" ] && break; sleep 1
  done
  [ -n "$alive" ] && kill -9 $alive 2>/dev/null
fi
rm -f "$ROOT/n8n/n8n.pid"

# 4. release claims and mark paused (frames are kept)
while read -r name; do
  job="$ROOT/jobs/$name"; [ -d "$job" ] || continue
  rm -f "$job/.claim"
  "$ROOT/.venv/bin/python" - "$job" <<'PY'
import json, sys, datetime, os
p = os.path.join(sys.argv[1], "status.json")
try: st = json.load(open(p))
except Exception: st = {}
if st.get("state") not in ("done",):
    st.update(state="paused", at=datetime.datetime.now().isoformat(timespec="seconds"), paused_by="kill switch")
    json.dump(st, open(p, "w"), indent=1)
PY
done < "$STATE"

# 5. report
left="$(pgrep -fl "$ROOT" | grep -v "/studio/" ; for port in 5690 5691 5700; do lsof -iTCP:$port -sTCP:LISTEN 2>/dev/null | tail -n +2; done)"
if [ -z "$left" ]; then
  echo "All stopped: n8n, dashboard, Blender renders, pipeline."
else
  echo "Still running (check manually):"; echo "$left"
fi
[ -s "$STATE" ] && echo "Will resume on start: $(tr '\n' ' ' < "$STATE")"
