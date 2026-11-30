#!/bin/bash
# Called by n8n every morning: trends/<date>.txt and trends.txt, plus a macOS notification.
source "$(dirname "${BASH_SOURCE[0]}")/env.sh"
cd "$REEL_ROOT" || exit 1
mkdir -p trends
DAY="$(date +%F)"
.venv/bin/python collect_trends.py > "trends/$DAY.txt" 2> "trends/$DAY.log" || exit 1
cp "trends/$DAY.txt" trends.txt
N=$(grep -c '^- ' trends.txt)
if [ "$REEL_AUTO_ENABLED" != "1" ]; then   # in auto mode Claude reads the list itself
  osascript -e "display notification \"$N topics in trends.txt. Paste it into the Reel Studio Project.\" with title \"Reel Studio: trends ready\"" >/dev/null 2>&1
fi
echo "{\"file\": \"trends/$DAY.txt\", \"items\": $N}"
