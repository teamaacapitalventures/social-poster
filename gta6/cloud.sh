#!/usr/bin/env bash
# One run of GTA VI Pro Max on GitHub Actions (.github/workflows/gta6.yml). Nothing stays on the runner: the
# state (database, log, streamer list, each clip's small .json) is copied in from $STATE_DIR (the gta6-state branch)
# and copied back afterwards for the workflow to commit. Keys come from the GTA6_SECRETS secret, never from files.
set -euo pipefail
cd "$(dirname "$0")"
STATE="${STATE_DIR:?STATE_DIR is the gta6-state checkout}"
DATA="${GTA6_DATA:-${RUNNER_TEMP:-/tmp}/gta6-data}"
mkdir -p "$DATA" "$STATE/clips"
for f in state.db events.jsonl; do [ -f "$STATE/$f" ] && cp "$STATE/$f" "$DATA/$f"; done
sed "s#/var/lib/twitch-clipper/clips#$STATE/clips#" config.yaml > "$DATA/config.yaml"
export GTA6_DATA="$DATA" GTA6_CONFIG="$DATA/config.yaml" GTA6_CREATORS="$STATE/creators.yaml"
export HF_HUB_DISABLE_PROGRESS_BARS=1 PYTHONUNBUFFERED=1
[ -n "${MODE:-}" ] && export GTA6_MODE="$MODE"
if [ -z "${GTA6_SECRETS:-}" ] && [ "${MODE:-}" = dry_run ]; then
  export GTA6_FAKE_LLM=1     # no keys yet: a test run that makes a Short with a placeholder title, posts nothing
fi

save() {   # always, even after a failure: what was posted must be remembered, or it could be posted twice
  [ -f "$DATA/state.db" ] && python3 -c "import sqlite3,sys; c=sqlite3.connect(sys.argv[1]); \
c.execute('PRAGMA wal_checkpoint(TRUNCATE)'); c.close()" "$DATA/state.db" && cp "$DATA/state.db" "$STATE/state.db"
  [ -f "$DATA/events.jsonl" ] && tail -n 20000 "$DATA/events.jsonl" > "$STATE/events.jsonl"
  find "$STATE/clips" -type f ! -name '*.json' -delete    # videos and pictures never go in git
  find "$STATE/clips" -type d -empty -delete 2>/dev/null || true
  mkdir -p "$STATE/clips"
}
trap save EXIT
python -m pipeline cloud
