#!/bin/bash
# Start the Reel Studio control room in the background: http://localhost:5700
cd "$(dirname "${BASH_SOURCE[0]}")/.." || exit 1
mkdir -p logs
if curl -fs http://127.0.0.1:5700/api/actions >/dev/null 2>&1; then echo "already running: http://localhost:5700"; exit 0; fi
nohup .venv/bin/python web/server.py >> logs/web.log 2>&1 &
sleep 1; echo "Reel Studio control room: http://localhost:5700"
