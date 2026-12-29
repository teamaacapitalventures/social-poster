# Cloud poster

Posts on time for two YouTube channels' social accounts, without needing the studio PC to be switched on.

- **Instagram Reels:** Instagram's API can't schedule a post, so this workflow publishes each queued Reel on its minute.
- **YouTube comments:** it posts the channel's own comment (for example a vote's rules) once a scheduled Short has gone public.

YouTube uploads and Facebook Reels are scheduled on the platforms themselves when a Short is finished, so they don't
need this.

## GTA VI Pro Max
The GTA 6 Shorts channel also runs here: `.github/workflows/gta6.yml` every 30 minutes, code in `gta6/`, state on the
`gta6-state` branch. See [gta6/CLOUD.md](gta6/CLOUD.md).

## Dharmic Whys and पौराणिक क्यों (Pauranik Kyun)
Their videos are made by the studio's weekly cloud session, not the PC. When the owner approves a story there, the
session pushes a branch `intake/<slug>` with the two videos and `incoming/manifest.json`.
`.github/workflows/intake.yml` (`poster/intake.py`) encrypts the videos onto the release `media`, writes the jobs into
`queue/` and deletes the branch. Then `post.yml` does the rest:
- `yt_upload`: uploads the Short to YouTube at once, private, scheduled to go public at its time (it checks the
  sign-in belongs to the right channel first).
- `ig_reel`: publishes the Reel on its minute, like the other channels.

Secrets (Settings → Secrets and variables → Actions), channel codes `dw` (Dharmic Whys) and `pk` (पौराणिक क्यों):
- `DW_YT`, `PK_YT`: the YouTube sign-in, made once on your computer with `poster/yt_signin.py` (its header has the commands).
- `DW_META`, `PK_META`: `{"page_token", "ig_user_id", "page_id"}` for each Instagram account, made with `poster/meta_signin.py`
  (the Instagram account must be Professional and linked to a Facebook Page).
The intake can only queue jobs for `dw`, `pk` and `nc`.

## Nosy Cupboard
Channel code `nc`, YouTube channel `UCS4_2ReKE2PbV2ZAFxjWdFg`, Instagram `@nosycupboard`. The studio's
`product-films/publish.py` pushes the approved videos as `intake/nc-...`, and everything after that is as above.
Secrets `NC_YT` and `NC_META`:

    python poster/yt_signin.py client_secret.json UCS4_2ReKE2PbV2ZAFxjWdFg | gh secret set NC_YT -R teamaacapitalventures/social-poster
    python poster/meta_signin.py nosycupboard | gh secret set NC_META -R teamaacapitalventures/social-poster

## How it works
- **The queue:** the studio PC adds one JSON file per job to `queue/`.
- **The videos:** each Reel's video is attached to the release `media`, encrypted, so it can't be watched before it's posted.
- **The runs:** every 10 minutes `poster/run.py` checks the queue. It uploads a Reel up to 50 minutes before its time,
  waits until Instagram has processed it, publishes it on the minute, then deletes the video.
- **The record:** every step is written back into the job's file and committed.

The keys live in the repository's encrypted Actions secrets. The code never prints them, and the queue holds none.
