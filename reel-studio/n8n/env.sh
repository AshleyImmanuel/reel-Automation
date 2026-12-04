# Environment for the Reel Studio n8n instance. Sourced by the other scripts in this folder.
# This is a separate instance from ~/.n8n: its own data (n8n/.n8n), port 5690, localhost only.

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export REEL_ROOT="$(dirname "$HERE")"
export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"

export N8N_USER_FOLDER="$HERE"              # data lives in n8n/.n8n
export N8N_PORT=5690
export N8N_RUNNERS_BROKER_PORT=5691      # task broker (default 5679 would clash with another n8n)
export N8N_LISTEN_ADDRESS=127.0.0.1         # not reachable from other machines
export N8N_HOST=localhost
export N8N_SECURE_COOKIE=false              # plain http on localhost
export N8N_DIAGNOSTICS_ENABLED=false
export N8N_VERSION_NOTIFICATIONS_ENABLED=false
export N8N_PERSONALIZATION_ENABLED=false

# n8n 2.x disables Execute Command and Local File Trigger by default; this instance needs both.
# Anyone who can log in to this n8n can run shell commands, so keep it on 127.0.0.1.
export NODES_EXCLUDE='[]'
export N8N_RESTRICT_FILE_ACCESS_TO="$REEL_ROOT"

export GENERIC_TIMEZONE="$(readlink /etc/localtime | sed 's#.*/zoneinfo/##')"
export TZ="$GENERIC_TIMEZONE"
export EXECUTIONS_DATA_PRUNE=true
export EXECUTIONS_DATA_MAX_AGE=168          # keep 7 days of execution history

# Render queue: 1 = preview renders (540x960), 0 = full 1080x1920
export REEL_QUEUE_PREVIEW=0

# Daily automatic Reels (auto_reel.py via `claude -p` on your Claude plan; no API key)
export REEL_AUTO_ENABLED=1                  # 0 = only collect trends, write scripts yourself
export REEL_AUTO_COUNT=1                    # Reels written per day
export REEL_PICK_MODEL=sonnet               # lighter model rates the trends
export REEL_WRITE_MODEL=opus                # strongest model writes the script

# Review after rendering: free checks on every shot + one Claude vision call per Reel (contact sheet)
export REEL_REVIEW=fix                       # fix = may auto-fix once, check = report only, off = checks only
export REEL_REVIEW_MODEL=sonnet
export REEL_STORYBOARD_ROUNDS=3              # re-design rounds on fast stills before the Cycles render
export REEL_REVIEW_ROUNDS=2                  # re-render rounds after the Cycles render
export REEL_FINAL_STILLS_ROUNDS=2            # rounds on 3 final-quality frames per shot before the Cycles render (0 = off)
