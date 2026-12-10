"""GTA VI Pro Max on GitHub Actions: no computer needed.

Every run (about every 30 minutes):
  1. checks each streamer's most-watched Twitch clips from the last day (clips viewers made when something good
     happened) and keeps the GTA 6 ones with enough views;
  2. if a posting slot is open (daily cap, 2 per streamer, 90 min apart), makes the best one into a Short and
     posts it: the same edit as before (camera on top, captions, Claude's title, cover), ranked by
     views x how that streamer's Shorts do on the channel (learn.py);
  3. runs any one-off job in gta6/jobs/ and, once a day, the compilation.

Nothing is kept on the runner. The state (database, log, streamer list and each clip's small .json) lives on the
gta6-state branch: cloud.sh copies it in before the run and commits it after. Keys come from the GTA6_SECRETS
Actions secret and are never written inside the repository.
"""
from __future__ import annotations

import datetime as dt
import json
import math
import os
import re
import subprocess
import sys
import time
from pathlib import Path

GAME = "Grand Theft Auto VI"


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


# --- keys --------------------------------------------------------------------------------------------
def load_secrets(data_dir: Path, secrets_dir: Path, creators_path: Path) -> None:
    """GTA6_SECRETS (one JSON secret): youtube_token (the Google sign-in), anthropic_api_key, cartesia_api_key,
    instagram (if Instagram was set up on the Mac) and, the first time, creators (the streamer list from the Mac).
    Values are masked in the public log."""
    raw = os.environ.get("GTA6_SECRETS", "")
    if not raw:
        print("[warn] no GTA6_SECRETS: nothing can be posted (see gta6/CLOUD.md)", flush=True)
        return
    try:
        sec = json.loads(raw)
        assert isinstance(sec, dict) and sec.get("youtube_token")
    except (json.JSONDecodeError, AssertionError):
        # Never show the value: only whether it looks like what the Mac's move-to-cloud copies
        print(f"::error::The GTA6_SECRETS secret isn't what move-to-cloud copies ({len(raw)} characters; it "
              f"{'starts' if raw.lstrip().startswith('{') else 'does not start'} with {{ and "
              f"{'has' if 'youtube_token' in raw else 'has no'} YouTube sign-in in it). On the Mac run "
              "`bash ~/ClipBot/code/mac/start-on-mac.sh move-to-cloud` again and paste it as the secret's new value.",
              flush=True)
        sys.exit(1)
    token = sec.get("youtube_token")
    if isinstance(token, str):
        token = json.loads(token)
    ig = sec.get("instagram") or None
    for v in [sec.get("anthropic_api_key"), sec.get("cartesia_api_key"), (ig or {}).get("token")] + \
             [(token or {}).get(k) for k in ("refresh_token", "client_secret", "token")]:
        if v:
            print(f"::add-mask::{v}", flush=True)
    if sec.get("anthropic_api_key"):
        os.environ["ANTHROPIC_API_KEY"] = sec["anthropic_api_key"]
    if sec.get("cartesia_api_key"):
        os.environ["CARTESIA_API_KEY"] = sec["cartesia_api_key"]
    if token:
        secrets_dir.mkdir(parents=True, exist_ok=True)
        p = secrets_dir / "google-token.json"
        p.write_text(json.dumps(token))
        os.chmod(p, 0o600)
    if ig:
        secrets_dir.mkdir(parents=True, exist_ok=True)
        p = secrets_dir / "instagram.json"
        p.write_text(json.dumps(ig))
        os.chmod(p, 0o600)
    if sec.get("creators") and not creators_path.exists():
        # The streamer list goes on the (public) state branch, so it can be edited there: only the public fields
        # (handle, name, Twitch login, links, face boxes), never the permission notes.
        import yaml
        creators_path.parent.mkdir(parents=True, exist_ok=True)
        doc = sec["creators"] if isinstance(sec["creators"], dict) else {"creators": sec["creators"]}
        doc = {"creators": [{k: v for k, v in c.items() if not k.startswith("permission")}
                            for c in doc.get("creators") or []]}
        creators_path.write_text("# The streamers GTA VI Pro Max may post (listed = they agreed). Edit and commit.\n"
                                 + yaml.safe_dump(doc, sort_keys=False, allow_unicode=True))
        print(f"Streamer list set up from the Mac ({len(doc.get('creators') or [])} streamers).", flush=True)


# --- Twitch clips ------------------------------------------------------------------------------------
def _ytdlp(*args: str, timeout: int = 300) -> dict:
    r = subprocess.run([sys.executable, "-m", "yt_dlp", "-J", "--no-warnings", *args], capture_output=True,
                       text=True, timeout=timeout)
    try:
        return json.loads(r.stdout)
    except json.JSONDecodeError:
        return {}


def views_score(views: int) -> float:
    """Clip views as a 'score' on the same scale the chat spikes used: 300 views = 20, 700 = 30, 1500 = 40."""
    return round(10 * math.log2(1 + max(int(views), 0) / 100), 1)


def candidates(db) -> list[dict]:
    return [json.loads(r["value"]) for r in db.q("SELECT value FROM kv WHERE key LIKE 'tclip:%'")]


def _max_age(s) -> float:
    """Seconds: a day (twitch_clips.max_age_hours). A test run (dry_run) looks at the past week, so there's
    something to make even on a quiet day; it saves nothing."""
    return float(s.c("twitch_clips.max_age_hours", 24)) * 3600 if s.mode == "live" else 7 * 86400


def scan(s, db) -> int:
    """New Twitch clips of every streamer from the last day. Each is remembered (kv tclip:<id>) with its views and
    game; only clips with enough views are looked up in full (to read the game)."""
    min_views = int(s.c("cloud.min_clip_views", 150))
    per = int(s.c("cloud.clips_per_streamer", 20))
    max_age = _max_age(s)
    found = 0
    for creator in s.creators:
        login = creator.twitch_login
        if not login:
            continue
        listing = _ytdlp("--flat-playlist", "--playlist-end", str(per),
                         f"https://www.twitch.tv/{login}/clips?filter=clips&range={'24hr' if s.mode == 'live' else '7d'}", timeout=120)
        for e in listing.get("entries") or []:
            views, ts = int(e.get("view_count") or 0), float(e.get("timestamp") or 0)
            if views < min_views or not ts or time.time() - ts > max_age or float(e.get("duration") or 0) < 8:
                continue
            key = f"tclip:{e['id']}"
            rec = db.get(key)
            if rec is None:
                full = _ytdlp(e["url"], timeout=120)
                cats = full.get("categories") or []
                rec = {"id": str(e["id"]), "url": e["url"], "login": login, "creator": creator.handle,
                       "title": e.get("title") or "", "ts": ts, "duration": float(e.get("duration") or 0),
                       "views": views, "game": cats[0] if cats else "", "status": "new",
                       "shown": str(full.get("channel") or "")}     # the streamer's own spelling, e.g. KaiCenat
                found += 1
            else:
                rec["views"] = max(int(rec.get("views") or 0), views)
            db.set(key, rec)
    # same moment clipped by several viewers: keep the most watched (and never one already posted)
    recs = sorted(candidates(db), key=lambda r: -int(r["views"]))
    for r in recs:
        if r["status"] != "new":
            continue
        for o in recs:
            if o is r or o["login"] != r["login"] or abs(float(o["ts"]) - float(r["ts"])) > 120:
                continue
            if o["status"] == "posted" or (o["status"] == "new" and int(o["views"]) > int(r["views"])):
                r["status"] = "same moment"
                db.set(f"tclip:{r['id']}", r)
                break
    # forget clips older than 3 days
    for r in recs:
        if time.time() - float(r["ts"]) > max(3 * 86400, max_age):
            db.x("DELETE FROM kv WHERE key=?", f"tclip:{r['id']}")
    db.event("cloud.scan", msg=f"{found} new Twitch clip(s) with {min_views}+ views; "
             f"{sum(1 for r in candidates(db) if r['status'] == 'new' and r['game'] == GAME)} GTA 6 clip(s) waiting")
    return found


def ranked(s, db) -> list[dict]:
    """Waiting GTA 6 clips, best first: views score x the streamer's weight (learn.py)."""
    from . import learn
    favour = learn.weights(s, db)
    max_age = _max_age(s)
    ok = [r for r in candidates(db) if r["status"] == "new" and r["game"] == GAME
          and time.time() - float(r["ts"]) <= max_age and s.creator(r["creator"])]
    for r in ok:
        r["score"] = views_score(r["views"])
        r["rank"] = r["score"] * favour.get(r["creator"], 1.0)
    return sorted(ok, key=lambda r: -r["rank"])


def download(s, rec: dict) -> Path | None:
    """The clip into the clips folder with a .json beside it in the format post_clip reads (like a clipper clip)."""
    root = Path(str(s.c("twitch_clips.clips_dir"))).expanduser()
    t = dt.datetime.fromtimestamp(float(rec["ts"]), s.tz)
    out = root / rec["login"] / t.strftime("%Y-%m-%d") / f"{rec['login']}_{t.strftime('%H%M%S')}_clip{rec['id']}.mp4"
    out.parent.mkdir(parents=True, exist_ok=True)
    r = subprocess.run([sys.executable, "-m", "yt_dlp", "-q", "--no-warnings", "-f", "b[height<=1080]/b",
                        "-o", str(out), rec["url"]], capture_output=True, text=True, timeout=600)
    if r.returncode != 0 or not out.exists():
        print(f"  couldn't download {rec['url']}: {(r.stderr or '').strip()[-300:]}", flush=True)
        return None
    from .media import probe
    dur = probe(out)["duration"]
    creator = s.creator(rec["creator"])
    channel_url = f"https://www.twitch.tv/{rec['login']}"
    shown = rec.get("shown") if (rec.get("shown") or "").lower() == rec["login"].lower() else \
        (creator.name if creator else rec["login"])
    meta = {
        "id": f"{rec['login']}-clip-{rec['id']}", "channel": rec["login"], "name": shown,
        "platform": "twitch", "channel_url": channel_url, "label": "viewer clip", "source_url": rec["url"],
        "clip_title": rec["title"], "views": rec["views"],
        "hint": f"A viewer clipped this moment and titled it \"{rec['title']}\"; {rec['views']} people have watched "
                "the clip.",
        "detected_at": t.astimezone(dt.timezone.utc).isoformat(timespec="seconds"),
        "moment": {"score": views_score(rec["views"]), "onset": float(rec["ts"]), "peak_t": float(rec["ts"]),
                   "end": float(rec["ts"]) + dur, "views": rec["views"]},
        "clip": {"file": str(out.relative_to(root)), "start": float(rec["ts"]), "end": float(rec["ts"]) + dur,
                 "duration": dur},
        "video": {"chat_delay_seconds": 0},
        "stream": {"author": shown, "title": rec["title"], "category": GAME,
                   "url": channel_url},
        "chat": [],
    }
    old = out.with_suffix(".json")
    if old.exists():                                    # keep anything set on it before (title, hook, hint)
        meta = {**meta, **{k: v for k, v in json.loads(old.read_text()).items() if k in ("title", "hook")}}
    old.write_text(json.dumps(meta, ensure_ascii=False, indent=2))
    return out


def publish_one(s, db) -> bool:
    """If a slot is open, post the best waiting clip (trying the next one if it fails a check). In dry_run mode the
    best one is made into a Short (to check everything works) but not posted."""
    from .manual import post_clip
    from .run import shorts_paused
    from .schedule import can_post_now
    dry = s.mode != "live"
    if not dry and not s.c("posting_enabled", True):
        db.event("cloud.paused", msg="posting_enabled is false: nothing posted")
        return False
    if not dry and shorts_paused(s):
        db.event("cloud.paused", msg="YouTube Shorts are paused (pause_shorts_until)")
        return False
    wait = None if dry else can_post_now(s, db, "")
    if wait:
        db.event("cloud.waiting", msg=wait)
        return False
    tries = 0
    for rec in ranked(s, db):
        if not dry and can_post_now(s, db, rec["creator"]):
            continue                                    # this streamer's daily share is used up
        if tries >= int(s.c("cloud.max_tries_per_run", 3)):
            break
        tries += 1
        print(f"\nNext: {rec['creator']} \"{rec['title']}\" ({rec['views']} views, score {rec['score']}, "
              f"rank {rec['rank']:.1f}) {rec['url']}", flush=True)
        path = download(s, rec)
        rc = 1
        if path:
            try:
                rc = post_clip(s, path.stem, dry=dry)
            except Exception as e:  # noqa: BLE001 - one bad clip mustn't stop the rest
                print(f"  failed: {type(e).__name__}: {e}"[:400], flush=True)
                if "quota" in str(e).lower():
                    rec["status"] = "new"
                    db.set(f"tclip:{rec['id']}", rec)
                    return False
        rec.pop("score", None)
        rec.pop("rank", None)
        if dry:
            if rc == 0:
                return False                            # made, not posted: it can still be posted for real later
            continue
        rec["status"] = "posted" if rc == 0 else "failed"
        db.set(f"tclip:{rec['id']}", rec)
        if rc == 0:
            return True
    if not tries:
        db.event("cloud.nothing", msg="no GTA 6 clip waiting with enough views (or every streamer's share is used)")
    return False


# --- history -------------------------------------------------------------------------------------------
def bootstrap(s, db) -> None:
    """Reads the channel's Shorts from YouTube into the database: all of them the first time, then the newest 50 each
    run (anything posted from elsewhere, e.g. the Mac before it stopped). So the daily cap, the 90-minute gap and
    the streamer ranking carry on from where the Mac left off."""
    from . import google_auth, learn
    from .publish import youtube as yt_publish
    yt_publish.verify_channel(s)                        # never read or post on any channel but ours
    full = not db.get("cloud:bootstrapped")
    yt = google_auth.youtube(s)
    ch = yt.channels().list(part="contentDetails", mine=True).execute()["items"][0]
    uploads = ch["contentDetails"]["relatedPlaylists"]["uploads"]
    ids, token = [], None
    while True:
        page = yt.playlistItems().list(part="contentDetails", playlistId=uploads, maxResults=50,
                                       pageToken=token).execute()
        ids += [i["contentDetails"]["videoId"] for i in page.get("items", [])]
        token = page.get("nextPageToken")
        if not token or len(ids) >= 1000 or not full:
            break
    ids = [v for v in ids if not db.one("SELECT 1 FROM posts WHERE post_id=?", v)]
    names = {}
    for c in s.creators:
        for n in (c.name, c.handle.lstrip("@"), c.twitch_login):
            if n:
                names[n.lower()] = c.handle
    added = 0
    for i in range(0, len(ids), 50):
        for v in yt.videos().list(part="snippet,statistics,status", id=",".join(ids[i:i + 50])).execute()["items"]:
            sn = v["snippet"]
            tags = [t.lower() for t in re.findall(r"#(\w+)", sn.get("title", "")) if t.lower() != "gta6"]
            creator = next((names[t] for t in tags if t in names), None)
            if not creator:
                continue                                # a compilation, or a streamer no longer on the list
            sid, cid = f"import:{v['id']}", f"import:{v['id']}@0"
            db.add_source(sid, creator, "import", f"https://youtube.com/shorts/{v['id']}", sn.get("title", ""),
                          sn["publishedAt"])
            db.set_source(sid, status="done")
            db.add_clip({"id": cid, "source_id": sid, "creator": creator, "start": 0, "end": 0, "hook_score": 0,
                         "category": "", "spoiler_level": "none", "title": sn.get("title", ""), "hook_text": "",
                         "description_hook": "", "hashtags": []})
            db.set_clip(cid, status="posted")
            public = (v.get("status") or {}).get("privacyStatus") == "public"
            db.add_post(cid, "youtube", v["id"], "public" if public else v["status"]["privacyStatus"],
                        sn["publishedAt"].replace("Z", "+00:00"))
            db.x("UPDATE posts SET posted_at=? WHERE clip_id=?", sn["publishedAt"].replace("Z", "+00:00"), cid)
            if public:
                learn.remember(db, v["id"], int((v.get("statistics") or {}).get("viewCount", 0)))
            added += 1
    db.set("cloud:bootstrapped", True)
    if full or added:
        db.event("cloud.bootstrap", msg=f"added {added} of the channel's {len(ids)} new video(s) from YouTube")


# --- compilation -----------------------------------------------------------------------------------------
def restore_for_compilation(s, db) -> int:
    """Download again the big clips a compilation could use (the runner keeps nothing between runs)."""
    root = Path(str(s.c("twitch_clips.clips_dir"))).expanduser()
    bar = float(s.c("compilation.min_chat_score", 30))
    cutoff = time.time() - float(s.c("compilation.lookback_hours", 48)) * 3600
    got = 0
    for mp in root.glob("*/*/*.json"):
        try:
            meta = json.loads(mp.read_text())
        except (OSError, json.JSONDecodeError):
            continue
        m = meta.get("moment") or {}
        video = mp.with_suffix(".mp4")
        if video.exists() or not meta.get("source_url") or float(m.get("score") or 0) < bar \
                or float(m.get("onset") or 0) < cutoff or db.get(f"compiled:{meta.get('id')}"):
            continue
        r = subprocess.run([sys.executable, "-m", "yt_dlp", "-q", "--no-warnings", "-f", "b[height<=1080]/b", "-o",
                            str(video), meta["source_url"]], capture_output=True, text=True, timeout=600)
        got += int(r.returncode == 0 and video.exists())
    return got


def compilation(s, db) -> None:
    from . import compile as comp
    if not s.c("compilation.auto", False) or s.mode != "live":
        return
    ok, why = comp.due(s, db)
    if not ok:
        print(f"compilation: {why}", flush=True)
        return
    print(f"compilation: due; fetched {restore_for_compilation(s, db)} clip(s) for it", flush=True)
    comp.auto(s)


# --- the run -------------------------------------------------------------------------------------------
def main(s) -> int:
    from . import jobs, learn
    from .db import DB
    from .run import free_posted
    db = DB(s.db_path, s.log_path)
    if not (s.secrets_dir / "google-token.json").exists() and not s.fake_llm:
        print("Nothing to do until the GTA6_SECRETS secret is added (see gta6/CLOUD.md).", flush=True)
        return 0
    db.event("cloud.start", msg=f"mode={s.mode} streamers={len(s.creators)}")
    try:
        bootstrap(s, db)
        youtube_ok = True
    except Exception as e:  # noqa: BLE001 - e.g. the sign-in was revoked: post nothing this run
        db.event("cloud.bootstrap", msg=f"couldn't read the channel, so nothing is posted this run: "
                 f"{type(e).__name__}: {e}"[:300], level="error")
        youtube_ok = False
    if youtube_ok:
        try:
            jobs.run_pending(s)
        except Exception as e:  # noqa: BLE001
            db.event("jobs.error", msg=f"{type(e).__name__}: {e}"[:300], level="error")
        try:
            learn.refresh(s, db)
        except Exception as e:  # noqa: BLE001
            db.event("learn.error", msg=f"{type(e).__name__}: {e}"[:300], level="warn")
    scan(s, db)
    for r in ranked(s, db)[:8]:
        print(f"  waiting: {r['creator']:<16} {r['views']:>6} views  rank {r['rank']:>5.1f}  {r['title'][:60]}")
    if (youtube_ok or s.fake_llm) and publish_one(s, db):
        from . import crosspost
        if crosspost.ready(s, "instagram"):              # TikTok needs a logged-in browser, so it isn't done here
            try:
                print(f"instagram: {crosspost.post_next(s, db, 'instagram')}", flush=True)
            except Exception as e:  # noqa: BLE001
                db.event("crosspost.instagram_error", msg=f"{type(e).__name__}: {e}"[:300], level="error")
    try:
        if youtube_ok:
            compilation(s, db)
    except Exception as e:  # noqa: BLE001
        db.event("compilation.error", msg=f"{type(e).__name__}: {e}"[:300], level="error")
    free_posted(s, db)
    db.event("cloud.end")
    return 0
