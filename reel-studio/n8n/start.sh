#!/bin/bash
# Start the Reel Studio n8n in the background: http://localhost:5690
source "$(dirname "${BASH_SOURCE[0]}")/env.sh"
PIDFILE="$HERE/n8n.pid"
mkdir -p "$HERE/logs"

if [ -f "$PIDFILE" ] && kill -0 "$(cat "$PIDFILE")" 2>/dev/null; then
  echo "n8n already running (pid $(cat "$PIDFILE")): http://localhost:$N8N_PORT"
  exit 0
fi

nohup n8n start >> "$HERE/logs/n8n.log" 2>&1 &
echo $! > "$PIDFILE"

for i in $(seq 1 90); do
  if curl -fs "http://127.0.0.1:$N8N_PORT/healthz" >/dev/null 2>&1; then
    echo "n8n running (pid $(cat "$PIDFILE")): http://localhost:$N8N_PORT"
    exit 0
  fi
  if ! kill -0 "$(cat "$PIDFILE")" 2>/dev/null; then
    echo "n8n exited; last log lines:"; tail -20 "$HERE/logs/n8n.log"; exit 1
  fi
  sleep 1
done
echo "n8n did not answer within 90 s; see $HERE/logs/n8n.log"; exit 1
