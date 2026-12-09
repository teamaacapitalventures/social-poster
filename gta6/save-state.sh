#!/usr/bin/env bash
# Commits the state the run left in $1 (the gta6-state checkout) as the branch's only commit, so the branch stays
# small (the database changes every run). If the branch was changed during the run (e.g. the streamer list edited),
# that change is kept: the run's database and log go on top of it instead.
set -euo pipefail
cd "$1"
git config user.name "gta6-bot"
git config user.email "41898282+github-actions[bot]@users.noreply.github.com"
base=$(cat "$1.base" 2>/dev/null || true)          # the commit get-state.sh checked out (empty: a new branch)
git add -A
[ -n "$base" ] && git diff --cached --quiet && { echo "state unchanged"; exit 0; }
tree=$(git write-tree)
commit=$(git commit-tree "$tree" -m "gta6 state $(date -u +%FT%TZ)")
for i in 1 2 3 4; do
  if git push -q --force-with-lease=gta6-state:"$base" origin "$commit":refs/heads/gta6-state; then
    echo "state saved"; exit 0
  fi
  # the branch moved during the run: take its version, put this run's database, log and clips on top
  git fetch -q --depth 1 origin gta6-state
  keep=$(mktemp -d); cp -a state.db events.jsonl clips "$keep"/ 2>/dev/null || true
  git reset -q --hard FETCH_HEAD
  cp -a "$keep"/. .
  git add -A
  base=$(git rev-parse HEAD)
  commit=$(git commit-tree "$(git write-tree)" -p "$base" -m "gta6 state $(date -u +%FT%TZ)")
  sleep $((i * 5))
done
echo "couldn't save the state"; exit 1
