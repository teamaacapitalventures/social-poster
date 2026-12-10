"""Command line: python -m pipeline {run,status,digest,auth,selftest}"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
from pathlib import Path

from . import settings


def cmd_run(s, _a):
    from .run import run
    run(s)


def cmd_status(s, _a):
    from .db import DB
    from .run import summary
    db = DB(s.db_path)
    print(f"mode: {s.mode}   posting_enabled: {s.c('posting_enabled', True)}   creators: {len(s.creators)}")
    blocked = db.get("public_blocked_until")
    if blocked and dt.datetime.fromisoformat(blocked) > dt.datetime.now(dt.timezone.utc):
        print(f"UPLOADS PAUSED until {blocked}: YouTube kept the last upload private (see README, 'Things that can go wrong')")
    print(summary(db))
    print("\nNext scheduled posts:")
    rows = db.q("""SELECT p.publish_at, p.post_id, c.title FROM posts p JOIN clips c ON c.id=p.clip_id
                   WHERE p.publish_at >= ? ORDER BY p.publish_at LIMIT 10""",
                dt.datetime.now(dt.timezone.utc).isoformat())
    for r in rows:
        when = dt.datetime.fromisoformat(r["publish_at"]).astimezone(s.tz).strftime("%a %d %b %H:%M")
        print(f"  {when}  https://youtube.com/shorts/{r['post_id']}  {r['title']}")
    if not rows:
        print("  (none)")
    print("\nHeld clips:")
    for r in db.q("SELECT id, title, reasons FROM clips WHERE status='held' ORDER BY created_at DESC LIMIT 10"):
        print(f"  {r['title']}  -> {', '.join(json.loads(r['reasons']))}")
    print("\nRecently analysed (newest first):")
    rows = db.q("SELECT id, creator, status, error, discovered_at FROM sources ORDER BY discovered_at DESC LIMIT 8")
    for r in rows:
        when = dt.datetime.fromisoformat(r["discovered_at"]).astimezone(s.tz).strftime("%a %H:%M")
        note = db.get(f"note:{r['id']}") or {}
        n = db.one("SELECT COUNT(*) n FROM clips WHERE source_id=?", r["id"])["n"]
        if r["status"] == "done":
            what = f"{n} Short(s) made" if n else "no Short: " + ("; ".join(note.get("notes") or []) or "nothing picked")
        else:
            what = r["status"] + (f" ({r['error']})" if r["error"] else "")
        print(f"  {when}  {r['creator']:<16} {what}"[:400])
    if not rows:
        print("  (none yet)")


def cmd_digest(s, a):
    """What happened in the last N hours, from the event log."""
    since = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=a.hours)
    events = []
    if s.log_path.exists():
        for line in s.log_path.read_text().splitlines():
            e = json.loads(line)
            if dt.datetime.fromisoformat(e["ts"]) >= since:
                events.append(e)
    groups = {"New videos found": "intake.new", "Clips ready": "clip.ready", "Clips held": "clip.held",
              "Posted / scheduled": "publish.youtube"}
    print(f"GTA VI Pro Max: last {a.hours} hours ({s.mode} mode)\n")
    for title, kind in groups.items():
        items = [e for e in events if e["kind"] == kind]
        print(f"{title}: {len(items)}")
        for e in items[:15]:
            print(f"  - {e['msg']}")
    problems = [e for e in events if e["level"] in ("error", "warn")]
    print(f"\nProblems: {len(problems)}")
    for e in problems[-15:]:
        print(f"  - [{e['level']}] {e['kind']} {e['ref']} {e['msg']}")


def cmd_auth(s, a):
    from . import google_auth
    path = google_auth.authorize(s, Path(a.client_secret), no_browser=a.no_browser, port=a.port)
    print(f"Saved Google token to {path}. The pipeline can now upload without you.")


def cmd_facecam(s, a):
    """Find a creator's facecam_box: a grid over one frame, and a preview of the stacked vertical layout."""
    from .edit import video_graph, _esc
    from .media import probe, run
    from .settings import FONTS_DIR
    src = Path(a.media)
    info = probe(src)
    font = _esc(FONTS_DIR / "Inter-ExtraBold.otf")
    seek = ["-ss", f"{a.at:.2f}"] if info["duration"] > a.at else []
    fs = max(14, info["height"] // 28)
    labels = "".join(
        f",drawtext=fontfile='{font}':text='{i / 10:.1f}':x=w*{i / 10}+6:y=6:fontsize={fs}:fontcolor=yellow:borderw=3"
        f",drawtext=fontfile='{font}':text='{i / 10:.1f}':x=6:y=h*{i / 10}+4:fontsize={fs}:fontcolor=yellow:borderw=3"
        for i in range(1, 10))
    vf = "drawgrid=w=iw/10:h=ih/10:t=2:c=white@0.6" + labels
    box = [float(x) for x in a.box.split(",")] if a.box else None
    if box:
        x, y, w, h = box
        vf += f",drawbox=x=iw*{x}:y=ih*{y}:w=iw*{w}:h=ih*{h}:color=0xFF2D87:t=6"
    grid = src.with_name(src.stem + "-grid.png")
    run(["ffmpeg", "-y", "-v", "error", *seek, "-i", str(src), "-frames:v", "1", "-vf", vf, str(grid)])
    print(f"Grid: {grid}\n  Read the facecam's left edge, top edge, width and height as fractions of the frame.")
    if box:
        graph, _ = video_graph("facecam", info, float(s.c("clip.zoom", 1.3)), box)
        prev = src.with_name(src.stem + "-vertical.png")
        run(["ffmpeg", "-y", "-v", "error", *seek, "-i", str(src), "-filter_complex", graph + ";[base]scale=540:-2[v]",
             "-map", "[v]", "-frames:v", "1", str(prev)])
        print(f"Vertical preview: {prev}\n  If it looks right, add to the creator in creators.yaml:\n"
              f"    facecam_box: [{', '.join(f'{v:g}' for v in box)}]")


def cmd_check(s, a):
    """Make sure posting works, without posting anything: Claude, the Google sign-in, the channel, and a test
    upload scheduled to go public in 7 days, deleted again straight away."""
    import tempfile

    from . import google_auth, llm
    from .media import run as ffmpeg
    ok = True

    def line(good: bool, text: str) -> None:
        nonlocal ok
        ok &= good
        print(("  ✓ " if good else "  ✗ ") + text, flush=True)

    def note(text: str) -> None:              # worth knowing, but posting still works
        print("  ! " + text, flush=True)

    print("Checking that the pipeline can post:")
    try:
        r = llm.structured(s, system="You are a connectivity check.", content="Set ok to true.", effort="low",
                           schema={"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"],
                                   "additionalProperties": False}, max_tokens=2000)
        line(r.get("ok") is True, f"Claude API key works ({s.c('llm.model')})")
    except Exception as e:  # noqa: BLE001
        line(False, f"Claude API: {type(e).__name__}: {str(e)[:200]}  → check the Anthropic API key")
    from .publish import youtube as ytpub
    try:
        yt = google_auth.youtube(s)
        title = ytpub.verify_channel(s)
        line(True, f"posting to the right channel: \"{title}\" {s.c('youtube.channel_handle', '')}".rstrip())
    except ytpub.WrongChannel as e:
        line(False, f"WRONG CHANNEL: {e}. Sign in again and pick the GTA VI Pro Max channel. Nothing will post.")
        print("\nNOT READY: fix the ✗ lines above")
        sys.exit(1)
    except Exception as e:  # noqa: BLE001
        line(False, f"YouTube: {ytpub.explain(e)}")
        print("\nNOT READY: fix the ✗ lines above")
        sys.exit(1)
    if a.no_upload:
        print("\n(test upload skipped)")
        sys.exit(0 if ok else 1)
    from googleapiclient.http import MediaFileUpload
    with tempfile.TemporaryDirectory() as tmp:
        test = Path(tmp) / "upload-test.mp4"
        ffmpeg(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "color=c=0x4A1462:s=1080x1920:d=3:r=30",
                "-f", "lavfi", "-i", "sine=frequency=440:duration=3", "-shortest", "-c:v", "libx264",
                "-pix_fmt", "yuv420p", "-c:a", "aac", str(test)])
        when = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        body = {"snippet": {"title": "Upload test (deleted automatically)", "description": "Pipeline check.",
                            "categoryId": str(s.c("youtube.category_id", "20"))},
                "status": {"privacyStatus": "private", "publishAt": when, "selfDeclaredMadeForKids": False},
                "paidProductPlacementDetails": {"hasPaidProductPlacement": False}}
        try:
            req = yt.videos().insert(part="snippet,status,paidProductPlacementDetails", body=body,
                                     notifySubscribers=False,
                                     media_body=MediaFileUpload(str(test), mimetype="video/mp4", resumable=True))
            resp = None
            while resp is None:
                _, resp = req.next_chunk(num_retries=3)
        except Exception as e:  # noqa: BLE001
            line(False, f"test upload failed: {ytpub.explain(e)}")
            print("\nNOT READY: fix the ✗ lines above")
            sys.exit(1)
        vid = resp["id"]
        line(True, "test upload accepted")
        line(bool((resp.get("status") or {}).get("publishAt")),
             "YouTube accepts scheduled public releases" if (resp.get("status") or {}).get("publishAt")
             else "YouTube dropped the public release: Shorts would stay private")
        cover = Path(tmp) / "cover.jpg"
        ffmpeg(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "color=c=0xFF2D87:s=1080x1920", "-frames:v", "1",
                str(cover)])
        print("  … waiting for YouTube to process the test video so a cover can be set (up to 2 minutes)", flush=True)
        try:
            result = ytpub.set_thumbnail(s, vid, cover, wait=120)
            if result == "set":
                line(True, "custom covers (thumbnails) work on this channel")
            elif result == "not_allowed":
                note("YouTube won't take custom covers from this channel yet: verify it at youtube.com/verify "
                     "(phone number). Shorts still post; YouTube just picks the frame.")
            else:
                note("YouTube was still processing, so covers couldn't be tested now. Shorts still post.")
        except Exception as e:  # noqa: BLE001
            note(f"cover test: {ytpub.explain(e)}")
        try:
            yt.videos().delete(id=vid).execute()
            line(True, "test video deleted")
        except Exception as e:  # noqa: BLE001
            try:   # never let the test video go public: take the release date off
                yt.videos().update(part="status", body={"id": vid, "status": {"privacyStatus": "private"}}).execute()
            except Exception:  # noqa: BLE001
                pass
            line(False, f"couldn't delete the test video: delete it in YouTube Studio → Content (id {vid}). {e}"[:300])
    print("\nREADY TO POST" if ok else "\nNOT READY: fix the ✗ lines above")
    sys.exit(0 if ok else 1)


def cmd_post(s, a):
    from .manual import post_clip
    sys.exit(post_clip(s, a.clip, schedule=a.schedule))


def cmd_cover(s, a):
    from .manual import set_cover
    sys.exit(set_cover(s, a.clip, at=a.at, with_text=not a.no_text, choices=a.choices))


def cmd_refresh(s, a):
    from .manual import refresh_text
    sys.exit(refresh_text(s, a.clip, streamer=a.streamer))


def cmd_cloud(s, a):
    import os
    from pathlib import Path

    from . import cloud, settings
    cloud.load_secrets(s.data_dir, s.secrets_dir,
                       Path(os.environ.get("GTA6_CREATORS", settings.GTA6_DIR / "creators.yaml")))
    sys.exit(cloud.main(settings.load()))


def cmd_repost(s, a):
    from .manual import repost
    sys.exit(repost(s, a.clip, schedule=a.schedule, title=a.title, hook=a.hook, link=a.link))


def cmd_selftest(s, a):
    from .selftest import selftest
    sys.exit(selftest(s, Path(a.out) if a.out else None))


def main(argv=None):
    p = argparse.ArgumentParser(prog="python -m pipeline", description="GTA VI Pro Max clip pipeline")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run", help="one full run (the server timer calls this every 30 minutes)").set_defaults(fn=cmd_run)
    sub.add_parser("status", help="counts, upcoming posts and held clips").set_defaults(fn=cmd_status)
    d = sub.add_parser("digest", help="summary of recent activity")
    d.add_argument("--hours", type=int, default=24)
    d.set_defaults(fn=cmd_digest)
    au = sub.add_parser("auth", help="one-time Google sign-in for the channel account")
    au.add_argument("--client-secret", required=True, help="OAuth client JSON downloaded from Google Cloud")
    au.add_argument("--no-browser", action="store_true", help="print the sign-in link instead of opening a browser")
    au.add_argument("--port", type=int, default=8765)
    au.set_defaults(fn=cmd_auth)
    fc = sub.add_parser("facecam", help="find a creator's facecam_box: grid over a frame, preview the layout")
    fc.add_argument("media", help="a clip or still from the creator (e.g. a Twitch clip from the clipper)")
    fc.add_argument("--box", help="x,y,w,h as fractions of the frame, e.g. 0.0,0.55,0.2,0.25")
    fc.add_argument("--at", type=float, default=5.0, help="seconds into a video to take the frame from")
    fc.set_defaults(fn=cmd_facecam)
    po = sub.add_parser("post", help="post one clip you chose (public now, or --schedule for the next slot)")
    po.add_argument("clip", help="clip file, or part of its name / moment ID, e.g. jynxzi_154538")
    po.add_argument("--schedule", action="store_true", help="use the next posting slot instead of now")
    po.set_defaults(fn=cmd_post)
    pl = sub.add_parser("post-link", help="post a moment from a Kick or Twitch link (clip, or broadcast with --from/--to)")
    pl.add_argument("url", help="kick.com/... or twitch.tv/... clip or past-broadcast link (or any link with --streamer)")
    pl.add_argument("--from", dest="start", help="start time in a past broadcast, e.g. 6:09:30")
    pl.add_argument("--to", dest="end", help="end time in a past broadcast, e.g. 6:14:30")
    pl.add_argument("--about", default="", help="what happens, so Claude builds the Short around it")
    pl.add_argument("--whole", action="store_true", help="the Short is exactly --from to --to (up to 3 min); "
                    "otherwise Claude picks the best part of it")
    pl.add_argument("--cover", type=float, help="cover frame, seconds after --from")
    pl.add_argument("--schedule", action="store_true")
    pl.add_argument("--voiceover", default="", help="the narrator (Cartesia) says this over the start of the Short")
    pl.add_argument("--voiceover-file", default="", help="...or this ready-made narration audio (path, or relative "
                    "to the gta6 folder)")
    pl.add_argument("--title", default="", help="use this YouTube title instead of Claude's")
    pl.add_argument("--hook", default="", help="use this on-screen hook / cover text instead of Claude's")
    pl.add_argument("--streamer", default="", help="for a stream clip posted elsewhere (X, YouTube...): the "
                    "streamer's Twitch name (or kick:name), who is credited")
    pl.set_defaults(fn=lambda s, a: sys.exit(__import__("pipeline.manual", fromlist=["post_link"]).post_link(
        s, a.url, a.start, a.end, a.about, a.schedule, a.whole, a.cover, a.voiceover, a.voiceover_file, a.title,
        a.hook, a.streamer)))
    cv = sub.add_parser("cover", help="choose the cover of a posted Short")
    cv.add_argument("clip", help="part of the clip's name, e.g. jynxzi_154538")
    cv.add_argument("--choices", action="store_true", help="show numbered frames to choose from")
    cv.add_argument("--at", type=float, help="use the frame this many seconds into the Short")
    cv.add_argument("--no-text", action="store_true", help="no hook banner on the cover")
    cv.set_defaults(fn=cmd_cover)
    rf = sub.add_parser("refresh", help="rewrite a posted Short's title, description and tags with the current rules")
    rf.add_argument("clip", help="part of the clip's name, or the Short's YouTube link / video id")
    rf.add_argument("--streamer", default="", help="credit it to this streamer instead (their Twitch login)")
    rf.set_defaults(fn=cmd_refresh)
    wy = sub.add_parser("why", help="every chat spike, what happened to it, every stored clip, and what's blocking posts")
    wy.add_argument("--hours", type=float, default=48, help="how far back to list chat spikes (default 48)")
    wy.set_defaults(fn=lambda s, a: __import__("pipeline.why", fromlist=["report"]).report(s, a.hours))
    cp = sub.add_parser("compile", help="a long compilation of the funniest chat-spike moments across streamers")
    cp.add_argument("--hours", type=float, help="moments from this far back (default: compilation.lookback_hours)")
    cp.add_argument("--minutes", type=float, help="aim for about this long (default: compilation.minutes)")
    cp.add_argument("--min-rating", type=int, help="Claude's 1-10 rating a moment needs (default: compilation.min_rating)")
    cp.add_argument("--post", action="store_true", help="upload it to YouTube once it's built")
    cp.add_argument("--post-last", action="store_true", help="upload the last one built (after you've had a look)")
    cp.add_argument("--auto", action="store_true", help="make and post it if it's due (run by the background loop)")
    cp.set_defaults(fn=lambda s, a: sys.exit(__import__("pipeline.compile", fromlist=["auto"]).auto(s)) if a.auto
                    else sys.exit(__import__("pipeline.compile", fromlist=["main"]).main(
        s, a.hours or float(s.c("compilation.lookback_hours", 48)), a.minutes or float(s.c("compilation.minutes", 10)),
        a.min_rating or int(s.c("compilation.min_rating", 7)), a.post, a.post_last)))
    pr = sub.add_parser("prune", help="delete this bot's Shorts that got (almost) no views; lists them first")
    pr.add_argument("--max-views", type=int, default=10, help="delete Shorts with this many views or fewer (default 10)")
    pr.add_argument("--older-than", type=float, default=12, help="...that have been up at least this many hours (12)")
    pr.add_argument("--yes", action="store_true", help="actually delete them (without it, it only lists them)")
    pr.set_defaults(fn=lambda s, a: sys.exit(__import__("pipeline.manual", fromlist=["prune"]).prune(
        s, a.max_views, a.older_than, a.yes)))
    xp = sub.add_parser("crosspost", help="TikTok and Instagram: status, or post the next queued Short now")
    xp.add_argument("--auto", action="store_true", help="post if due (run by the background loop)")
    xp.add_argument("--now", action="store_true", help="post the next queued Short now (ignores the spacing)")
    xp.add_argument("--dry", action="store_true", help="TikTok: go through the upload but stop before Post")
    xp.add_argument("--platform", choices=["tiktok", "instagram"])
    xp.set_defaults(fn=lambda s, a: sys.exit(__import__("pipeline.crosspost", fromlist=["main"]).main(s, a)))
    tl = sub.add_parser("tiktok-login", help="log in to TikTok once in a browser window on this machine")
    tl.add_argument("--chrome", action="store_true", help="log in with ordinary Google Chrome (if TikTok refuses the "
                                                          "login in the bot's browser), then quit it with Cmd+Q")
    tl.add_argument("--cookies", help="import tiktok.com cookies exported from a browser you're logged in on")
    tl.set_defaults(fn=lambda s, a: sys.exit(__import__("pipeline.crosspost", fromlist=["tiktok_login"]).tiktok_login(
        s, a.chrome, a.cookies)))
    ig = sub.add_parser("instagram-setup", help="connect the Instagram professional account (once)")
    ig.add_argument("--app-id", required=True)
    ig.add_argument("--app-secret", required=True)
    ig.add_argument("--token", required=True, help="short-lived user token from Meta's Graph API Explorer")
    ig.set_defaults(fn=lambda s, a: sys.exit(__import__("pipeline.crosspost", fromlist=["instagram_setup"]).instagram_setup(
        s, a.app_id, a.app_secret, a.token)))
    cl = sub.add_parser("cloud", help="one GitHub Actions run: new Twitch clips, post the best if a slot is open")
    cl.set_defaults(fn=cmd_cloud)
    sl = sub.add_parser("streamers", help="each streamer's Shorts: views, hits, and the weight that decides who posts first")
    sl.set_defaults(fn=lambda s, a: sys.exit(__import__("pipeline.learn", fromlist=["main"]).main(s)))
    sa = sub.add_parser("stats", help="views and likes of every Short next to its chat score, and how they relate")
    sa.set_defaults(fn=lambda s, a: __import__("pipeline.why", fromlist=["stats"]).stats(s))
    qu = sub.add_parser("queue", help="what posted lately and what posts next, in order, with rough times")
    qu.set_defaults(fn=lambda s, a: __import__("pipeline.why", fromlist=["queue"]).queue(s))
    rp = sub.add_parser("repost", help="delete a posted Short from YouTube and post it again, re-made")
    rp.add_argument("clip", help="part of the clip's name, or the Short's YouTube link / video id")
    rp.add_argument("--schedule", action="store_true")
    rp.add_argument("--title", default="", help="post it with this title")
    rp.add_argument("--hook", default="", help="...and this on-screen hook / cover text")
    rp.add_argument("--link", default="", help="make the new one from this Twitch clip / VOD link of the same moment")
    rp.set_defaults(fn=cmd_repost)
    ck = sub.add_parser("check", help="make sure posting works: Claude, Google sign-in, a test upload (deleted)")
    ck.add_argument("--no-upload", action="store_true", help="skip the test upload")
    ck.set_defaults(fn=cmd_check)
    st = sub.add_parser("selftest", help="offline check: render and QC a synthetic clip")
    st.add_argument("--out", help="folder for the test output")
    st.set_defaults(fn=cmd_selftest)
    a = p.parse_args(argv)
    a.fn(settings.load(), a)


if __name__ == "__main__":
    main()
