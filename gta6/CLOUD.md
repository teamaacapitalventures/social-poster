# GTA VI Pro Max in the cloud (GitHub Actions)

The channel runs on GitHub Actions in the `social-poster` repository, like the other channels. No computer needs to be on.

## What each run does (every 30 minutes)
1. **Finds moments.** For each streamer in the list, it reads the most-watched Twitch clips that viewers made in the
   last day. It keeps the GTA 6 ones with at least 150 views (`cloud.min_clip_views` in `config.yaml`).
2. **Ranks them.** The order is the clip's views × how that streamer's Shorts do on the channel (`learn` in `config.yaml`).
3. **Posts one Short** if a slot is open (the daily cap, at most 2 per streamer, 90 minutes apart). It uses the same edit
   as before: the camera on top, captions, Claude's title, the cover and the credit. If Instagram was set up, the Short
   also goes there as a Reel.
4. **Does the rest:** any one-off job in `gta6/jobs/` (for example prune or post-link), the views ranking every 6 hours
   and the daily compilation.

## Where things live
- **Code:** `gta6/` on `main`. Change `config.yaml` there and the next run uses it.
- **State:** the `gta6-state` branch holds the database, the log, each clip's small `.json` and `creators.yaml` (the
  streamer list: edit and commit it to add or remove a streamer). There are no videos or keys on that branch, and it is
  public like the rest of the repository.
- **Keys:** one Actions secret, `GTA6_SECRETS`, holds the channel's YouTube sign-in, the Claude and Cartesia keys,
  Instagram (if set up) and, the first time, the streamer list. The Mac saves it on GitHub itself, after a one-time GitHub sign-in in the browser: `bash ~/ClipBot/code/mac/start-on-mac.sh move-to-cloud`.
  Its values are masked in the public run logs.
- **The narrator's voice (optional):** a second secret, `CARTESIA_API_KEY`, holding just the Cartesia API key
  (play.cartesia.ai → API keys). Settings → Secrets and variables → Actions → New repository secret.

## Checking on it
- **Runs:** the Actions tab → `gta6`. Each run's log shows what's waiting and what was posted.
- **Test run:** Actions → `gta6` → Run workflow → mode `dry_run`. It makes the best Short but posts nothing.
- **Stop it:** Actions → `gta6` → ⋯ → Disable workflow. Or set `posting_enabled: false` in `gta6/config.yaml`.

TikTok isn't posted from the cloud, because it needs a logged-in browser on a computer.
