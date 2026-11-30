#!/bin/bash
# Run a Reel Studio workflow once, now, through n8n (same as its "Run now" button in the UI).
#   n8n/run_now.sh trends     # daily trends workflow
#   n8n/run_now.sh full       # full pipeline: trends -> Claude -> Blender -> final.mp4 (recommended)
#   n8n/run_now.sh queue      # (old) render queue workflow
source "$(dirname "${BASH_SOURCE[0]}")/env.sh"
case "$1" in
  trends) ID=RsTrendsDaily001 ;;
  queue)  ID=RsRenderQueue001 ;;
  full)   ID=RsFullPipeline01 ;;
  *) echo "usage: $0 full|trends|queue"; exit 2 ;;
esac
# the CLI run starts its own task broker, so give it a free port
N8N_RUNNERS_BROKER_PORT=5699 exec n8n execute --id="$ID"
