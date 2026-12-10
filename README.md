# Cloud poster

Posts on time for two YouTube channels' social accounts, without needing the studio PC to be switched on.

- **Instagram Reels:** Instagram's API can't schedule a post, so this workflow publishes each queued Reel on its minute.
- **YouTube comments:** it posts the channel's own comment (for example a vote's rules) once a scheduled Short has gone public.

YouTube uploads and Facebook Reels are scheduled on the platforms themselves when a Short is finished, so they don't
need this.

## GTA VI Pro Max
The GTA 6 Shorts channel also runs here: `.github/workflows/gta6.yml` every 30 minutes, code in `gta6/`, state on the
`gta6-state` branch. See [gta6/CLOUD.md](gta6/CLOUD.md).

## How it works
- **The queue:** the studio PC adds one JSON file per job to `queue/`.
- **The videos:** each Reel's video is attached to the release `media`, encrypted, so it can't be watched before it's posted.
- **The runs:** every 10 minutes `poster/run.py` checks the queue. It uploads a Reel up to 50 minutes before its time,
  waits until Instagram has processed it, publishes it on the minute, then deletes the video.
- **The record:** every step is written back into the job's file and committed.

The keys live in the repository's encrypted Actions secrets. The code never prints them, and the queue holds none.
