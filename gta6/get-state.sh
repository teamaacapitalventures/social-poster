#!/usr/bin/env bash
# Checks out the gta6-state branch into $1 (or starts it, the very first time) and remembers which commit it was,
# so save-state.sh can tell if the branch changed during the run.
set -euo pipefail
dir="$1"
if git fetch -q --depth 1 origin gta6-state 2>/dev/null; then
  git worktree add -q "$dir" FETCH_HEAD
  git -C "$dir" rev-parse HEAD > "$dir.base"
else
  git worktree add -q --detach "$dir"
  cd "$dir"
  git checkout -q --orphan gta6-state
  git rm -rqf .
  git clean -qfdx
  mkdir clips && touch clips/.gitkeep
  printf '*.mp4\n*.jpg\n*.png\n*.wav\n*.part\n*.ytdl\nsecrets/\nmedia/\nmodels/\n' > .gitignore
  cat > README.md <<'MD'
# gta6-state

What GTA VI Pro Max remembers between runs (written by `.github/workflows/gta6.yml` on `main`, see `gta6/CLOUD.md`):

- `state.db`: every Short posted, the Twitch clips seen, the streamer ranking and one-off job results
- `events.jsonl`: the log (the last 20,000 lines)
- `creators.yaml`: the streamers the channel may post. Edit it here to add or remove one.
- `clips/`: each clip's small `.json` (the videos themselves are never kept)

No keys are stored here. They're in the `GTA6_SECRETS` Actions secret.
MD
  : > "$dir.base"                                   # the branch doesn't exist yet
fi
