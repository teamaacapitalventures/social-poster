# gta6-state

What GTA VI Pro Max remembers between runs (written by `.github/workflows/gta6.yml` on `main`, see `gta6/CLOUD.md`):

- `state.db`: every Short posted, the Twitch clips seen, the streamer ranking and one-off job results
- `events.jsonl`: the log (the last 20,000 lines)
- `creators.yaml`: the streamers the channel may post. Edit it here to add or remove one.
- `clips/`: each clip's small `.json` (the videos themselves are never kept)

No keys are stored here. They're in the `GTA6_SECRETS` Actions secret.
