"""Post one clip you chose: `python -m pipeline post <clip>`.

Takes a clip saved by the Twitch chat-spike clipper (a path, or part of its file name / moment ID), makes the Short
(Claude picks the window and writes the title even if it would normally pass on it), and uploads it to the channel:
public straight away, or with --schedule in the next posting slot. A clip that's already on YouTube is never posted
twice.
"""
from __future__ import annotations

import datetime as dt
import fcntl
import json
from pathlib import Path

from . import intake, moments, signals
from .db import DB
from .media import extract_wav, probe
from .publish import youtube
from .transcribe import transcribe


def find_clips(s, target: str) -> list[Path]:
    p = Path(target).expanduser()
    if p.suffix == ".mp4" and p.exists():
        return [p]
    root = Path(str(s.c("twitch_clips.clips_dir", "/var/lib/twitch-clipper/clips"))).expanduser()
    t = target.lower().removesuffix(".mp4")
    return sorted((x for x in root.glob("*/*/*.mp4") if t in x.stem.lower()), key=lambda x: x.stat().st_mtime)


def list_choices(s, clips: list[Path]) -> None:
    db = DB(s.db_path, s.log_path)
    print(f"{len(clips)} clips match. Run post again with the one you want, e.g.  post {clips[-1].stem}\n")
    for x in clips:
        try:
            meta = json.loads(x.with_suffix(".json").read_text())
            m = meta.get("moment") or {}
            sid = f"twitch:{meta['id']}"
            done = db.one("SELECT p.post_id, p.privacy, p.publish_at FROM posts p JOIN clips c ON c.id=p.clip_id "
                          "WHERE c.source_id=? AND p.platform='youtube' AND COALESCE(p.privacy, '') != 'deleted'", sid)
            note = db.get(f"note:{sid}") or {}
            vis = ""
            if done:
                vis = done["privacy"] or ""
                if vis == "scheduled" and done["publish_at"]:
                    t = dt.datetime.fromisoformat(done["publish_at"])
                    vis = ("scheduled " + t.astimezone(s.tz).strftime("%a %H:%M")) if t > dt.datetime.now(dt.timezone.utc) \
                        else "public"
            state = (f"on YouTube ({vis}): https://youtube.com/shorts/{done['post_id']}" if done else
                     ("Claude passed: " + "; ".join(note["notes"])[:90]) if note.get("notes") else "not posted")
            print(f"  {x.stem:<34} chat {m.get('peak_ratio')}x for {m.get('duration')}s, score {m.get('score') or 0:>4}  "
                  f"{meta.get('label', ''):<9} {state}")
        except (OSError, ValueError, KeyError):
            print(f"  {x.stem}")


def make_public(s, db, vid: str, schedule: bool, say) -> int:
    """The clip is already uploaded. If it's private or waiting for its slot, make it public now."""
    from . import google_auth
    yt = google_auth.youtube(s)
    items = yt.videos().list(part="status", id=vid).execute().get("items", [])
    if not items:
        say(f"It was uploaded before (video {vid}) but isn't on YouTube any more.")
        return 1
    st = items[0].get("status") or {}
    if st.get("privacyStatus") == "public":
        say(f"Already public: https://youtube.com/shorts/{vid}")
        return 0
    when = st.get("publishAt")
    if when:
        local = dt.datetime.fromisoformat(when.replace("Z", "+00:00")).astimezone(s.tz).strftime("%a %d %b %H:%M")
        say(f"It's on YouTube, scheduled to go public at {local} (YouTube Studio shows that as private until then).")
    else:
        say(f"It's on YouTube as {st.get('privacyStatus')}.")
    if schedule:
        say("Leaving it as it is (--schedule).")
        return 0
    say("Making it public now...")
    resp = yt.videos().update(part="status", body={"id": vid, "status": {
        "privacyStatus": "public", "selfDeclaredMadeForKids": False, "embeddable": True, "license": "youtube"}}).execute()
    if (resp.get("status") or {}).get("privacyStatus") != "public":
        say(f"YouTube didn't make it public (status: {(resp.get('status') or {}).get('privacyStatus')}).")
        return 1
    db.x("UPDATE posts SET privacy='public', publish_at=? WHERE post_id=?",
         dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), vid)
    db.event("publish.youtube", vid, f"https://youtube.com/shorts/{vid} made public by hand")
    say(f"Public now: https://youtube.com/shorts/{vid}")
    return 0


def post_clip(s, target: str, schedule: bool = False, dry: bool = False) -> int:
    def say(msg: str) -> None:
        print(msg, flush=True)

    found = [x for x in find_clips(s, target) if x.with_suffix(".json").exists()]
    if not found:
        say(f"Couldn't find a clip matching '{target}' in {s.c('twitch_clips.clips_dir')}")
        return 1
    if len(found) > 1:
        list_choices(s, found)
        return 2
    p = found[0]
    meta = json.loads(p.with_suffix(".json").read_text())
    if meta.get("whole"):
        # The owner chose the exact stretch: the Short is all of it (YouTube takes Shorts up to 3 minutes).
        dur = probe(p)["duration"]
        if dur > 179:
            say(f"That's {dur:.0f}s; a Short can be at most 3 minutes. Choose a shorter --from/--to.")
            return 1
        s.cfg.setdefault("clip", {})["max_seconds"] = max(float(s.c("clip.max_seconds", 58)), dur + 1)
    creator = s.creator_by_twitch(meta.get("channel", ""))
    if not creator:
        say(f"{meta.get('channel')} isn't in creators.yaml, so their clips can't be posted. Add them first.")
        return 1
    m = meta.get("moment") or {}
    say(f"Clip: {p.name}" + (f"  (chat {m.get('peak_ratio')}x normal, score {m.get('score')})" if m.get("peak_ratio") else
                             f"  ({meta['views']} views on Twitch, score {m.get('score')})" if meta.get("views") else
                             f"  (from {meta.get('source_url', 'a link')})"))

    lock = open(s.data_dir / "run.lock", "w")
    say("Waiting for any Shorts run in progress to finish...")
    fcntl.flock(lock, fcntl.LOCK_EX)                 # never race the scheduled runs (no double posts)
    db = DB(s.db_path, s.log_path)
    sid = f"twitch:{meta['id']}"
    stream = meta.get("stream") or {}
    if not db.one("SELECT 1 FROM sources WHERE id=?", sid):
        db.add_source(sid, creator.handle, "twitch", creator.twitch_link,
                      f"{stream.get('category') or ''} | {stream.get('title') or ''}".strip(" |"),
                      meta.get("detected_at") or dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"))
    db.set_source(sid, media_path=str(p))
    from .run import remake_stale
    remake_stale(s, db)                              # a Short made with an older layout is made again, not posted
    src = dict(db.one("SELECT * FROM sources WHERE id=?", sid))
    done = db.one("SELECT p.post_id FROM posts p JOIN clips c ON c.id=p.clip_id WHERE c.source_id=? "
                  "AND p.platform='youtube' AND COALESCE(p.privacy, '') != 'deleted'", sid)
    if done:
        return make_public(s, db, done["post_id"], schedule, say)

    info = probe(p)
    d = intake.source_dir(s, sid)
    wav = d / "audio.wav"
    if not wav.exists():
        extract_wav(p, wav)
    say("Transcribing for captions...")
    tr = transcribe(s, wav, d / "transcript.json")
    row = db.one("SELECT * FROM clips WHERE source_id=? AND status IN ('ready','candidate') "
                 "ORDER BY hook_score DESC LIMIT 1", sid)
    if row is None:
        say("Asking Claude for the best Short in it, a title, hook and hashtags...")
        chat = moments.twitch_chat_context(meta)
        score = signals.per_second(p, wav, tr["words"], info["duration"])
        notes: list[str] = []
        picks = moments.pick(s, src, creator, info["duration"], tr, signals.peaks(score, k=12, spacing=8), chat,
                             notes, force=True, hint=meta.get("hint", ""))
        if not picks:
            say("No usable window in this clip: " + "; ".join(notes))
            return 1
        c = picks[0]
        if meta.get("whole"):
            c = {**c, "start": 0.0, "end": round(info["duration"] - 0.05, 2)}
        if meta.get("title"):
            c = {**c, "title": meta["title"]}                # chosen by hand (post-link --title)
        if meta.get("hook"):
            c = {**c, "hook_text": meta["hook"]}             # chosen by hand (post-link --hook)
        cid = f"{sid}@{int(c['start'] * 10)}"
        if meta.get("voiceover") or meta.get("voiceover_file"):
            # post-link --voiceover / --voiceover-file: the narrator over the start of this Short, never left out
            db.set(f"voiceover:{cid}", {"text": meta.get("voiceover") or "", "file": meta.get("voiceover_file") or ""})
        elif c.get("narration"):
            db.set(f"narration:{cid}", c["narration"])
        db.add_clip({**c, "id": cid, "source_id": sid, "creator": creator.handle})
        row = db.one("SELECT * FROM clips WHERE id=?", cid)
    clip = dict(row)
    if clip["status"] == "ready" and not Path(clip.get("path") or "").exists():
        db.set_clip(clip["id"], status="candidate")      # made on an earlier cloud run (files gone): make it again
        clip["status"] = "candidate"
    if clip["status"] == "candidate":
        say(f"Making the Short: \"{clip['title']}\" ({clip['end'] - clip['start']:.0f}s)...")
        from .run import make_clip
        make_clip(s, db, clip, creator, p, info, tr["words"], d, src)
        clip = dict(db.one("SELECT * FROM clips WHERE id=?", clip["id"]))
    if clip["status"] != "ready":
        say(f"The Short didn't pass the checks: {', '.join(json.loads(clip['reasons'] or '[]'))}")
        return 1

    from .run import has_face
    if not has_face(s, db, clip["id"]):
        say("This Short has no streamer face in the corner, so it won't be posted.")
        return 1
    youtube.verify_channel(s)                        # (a dry run checks the sign-in is for the right channel too)
    if dry:
        say(f"Dry run: the Short is made and passed the checks, not posted: \"{clip['title']}\" {clip['path']}")
        return 0
    publish_at = None
    if schedule:
        from .schedule import next_slot
        publish_at = next_slot(s, db, creator.handle)
        if publish_at is None:
            say("No free posting slot in the next days; run without --schedule to post it now.")
            return 1
    say("Uploading to YouTube...")
    try:
        vid = youtube.upload(s, clip, creator, src, Path(clip["path"]), publish_at, public_now=not schedule)
    except youtube.PublicBlocked as e:
        db.add_post(clip["id"], "youtube", e.video_id, "private (YouTube blocked public)", None)
        db.set_clip(clip["id"], status="posted")
        say(f"Uploaded, but YouTube kept it private: https://youtube.com/shorts/{e.video_id} ({e})")
        return 1
    privacy = "scheduled" if publish_at else "public"
    db.add_post(clip["id"], "youtube", vid, privacy, (publish_at or dt.datetime.now(dt.timezone.utc)).isoformat())
    db.set_clip(clip["id"], status="posted")
    when = publish_at.astimezone(s.tz).strftime("%a %d %b %H:%M") if publish_at else "public now"
    db.event("publish.youtube", clip["id"], f"https://youtube.com/shorts/{vid} ({when}, posted by hand) {clip['title']}")
    try:
        from . import crosspost
        from .run import thumb_time
        crosspost.enqueue(s, db, clip, creator, src, Path(clip["path"]), thumb_time(clip, src))
    except Exception as e:  # noqa: BLE001
        say(f"  (couldn't queue it for TikTok/Instagram: {e})")
    say(f"Posted ({when}): https://youtube.com/shorts/{vid}\n  Title: "
        f"{youtube.base.title(clip, youtube.base.display_name(creator, src, clip))}")
    try:
        youtube.add_to_playlist(s, db, vid, clip["category"])
    except Exception as e:  # noqa: BLE001
        say(f"  (couldn't add it to a playlist: {e})")
    thumb = Path(clip["path"]).with_name("thumb.jpg")
    if thumb.exists():
        say("Setting the cover once YouTube finishes processing (up to 2 minutes)...")
        try:
            result = youtube.set_thumbnail(s, vid, thumb, wait=120)
        except Exception as e:  # noqa: BLE001
            result = f"error: {youtube.explain(e)}"
        if result == "pending":
            pending = db.get("thumb_pending", {})
            pending[vid] = {"clip": clip["id"], "path": str(thumb)}
            db.set("thumb_pending", pending)
        say({"set": "  Cover set.", "not_allowed": "  Cover not allowed yet (verify the channel at youtube.com/verify).",
             "pending": "  YouTube is still processing; the cover is set on the next run."}.get(result, f"  {result}"))
    return 0


GONE = ("{name}'s video file was deleted from this Mac after it posted (to save space), so {what}. "
        "The Short on YouTube is unchanged.")


def _by_video(s, target: str) -> list[Path]:
    """The clip of a posted Short given its YouTube link or video id (e.g. youtube.com/shorts/7LmqNWI64Wg)."""
    import re
    m = re.search(r"(?:shorts/|watch\?v=|youtu\.be/)?([A-Za-z0-9_-]{11})(?:[?&#].*)?$", target.strip())
    if not m:
        return []
    row = DB(s.db_path).one("SELECT src.media_path FROM posts p JOIN clips c ON c.id = p.clip_id JOIN sources src "
                            "ON src.id = c.source_id WHERE p.platform='youtube' AND p.post_id=?", m.group(1))
    return [Path(row["media_path"])] if row and row["media_path"] else []


def refetch(s, p: Path, meta: dict) -> bool:
    """Download a clip again from the streamer's Twitch VOD (after it was deleted from this Mac to save space), to
    the same file, using the times the clipper saved. False if there's no VOD that covers it any more."""
    import subprocess
    import sys
    login = meta.get("channel")
    c, v = meta.get("clip") or {}, meta.get("video") or {}
    t0, t1 = c.get("start") or v.get("planned_start"), c.get("end") or v.get("planned_end")
    if meta.get("platform") == "kick" or not (login and t0 and t1):
        return False
    t0, t1 = float(t0), float(t1)

    def info(url: str, *flags: str) -> dict:
        r = subprocess.run([sys.executable, "-m", "yt_dlp", "-J", "--no-warnings", *flags, url], capture_output=True,
                           text=True, timeout=300)
        try:
            return json.loads(r.stdout)
        except json.JSONDecodeError:
            return {}
    vods = info(f"https://www.twitch.tv/{login}/videos?filter=archives&sort=time", "--flat-playlist",
                "--playlist-end", "15").get("entries") or []
    for e in vods:
        url = e.get("url") or f"https://www.twitch.tv/videos/{str(e.get('id', '')).lstrip('v')}"
        d = info(url)
        ts, dur = d.get("timestamp"), d.get("duration")
        if ts is None or dur is None or not (ts - 120 <= t0 and t1 <= ts + dur + 5):
            continue
        a, b = max(t0 - ts, 0.0), t1 - ts
        print(f"Found it in the VOD {url} at {int(a // 3600)}:{int(a % 3600 // 60):02d}:{int(a % 60):02d}; "
              "downloading that part...", flush=True)
        tmp = p.with_name(p.stem + ".part.mp4")
        r = subprocess.run([sys.executable, "-m", "yt_dlp", "-q", "--no-warnings", "-f",
                            "b[height<=1080]/bv*[height<=1080]+ba/b", "--merge-output-format", "mp4",
                            "--download-sections", f"*{a:.1f}-{b:.1f}", "-o", str(tmp), url],
                           capture_output=True, text=True, timeout=1800)
        if r.returncode == 0 and tmp.exists():
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp.replace(p)
            return True
        print(f"The download failed: {(r.stderr or '').strip()[-300:]}")
        return False
    return False


def _posted(s, target: str):
    """(clip file, clipper metadata, clip row with post_id) for a clip that's on YouTube, or None."""
    found = _by_video(s, target) or [x for x in find_clips(s, target) if x.with_suffix(".json").exists()]
    if not found:      # posted clips' videos are deleted after posting; their small .json stays
        root = Path(str(s.c("twitch_clips.clips_dir", "/var/lib/twitch-clipper/clips"))).expanduser()
        t = target.lower().removesuffix(".mp4").removesuffix(".json")
        found = sorted(x.with_suffix(".mp4") for x in root.glob("*/*/*.json") if t in x.stem.lower())
    if not found:
        print(f"Couldn't find a clip matching '{target}'")
        return None
    db = DB(s.db_path, s.log_path)
    if len(found) > 1:
        on_yt = [x for x in found if db.one(
            "SELECT 1 FROM posts p JOIN clips c ON c.id=p.clip_id WHERE c.source_id=? AND p.platform='youtube' AND COALESCE(p.privacy, '') != 'deleted'",
            "twitch:" + json.loads(x.with_suffix(".json").read_text()).get("id", ""))]
        if len(on_yt) != 1:
            list_choices(s, found)
            return None
        found = on_yt                                   # the only one of them that's on YouTube
    p = found[0]
    meta = json.loads(p.with_suffix(".json").read_text())
    row = db.one("SELECT c.*, p.post_id FROM clips c JOIN posts p ON p.clip_id=c.id WHERE c.source_id=? "
                 "AND p.platform='youtube' AND COALESCE(p.privacy, '') != 'deleted'", f"twitch:{meta['id']}")
    if not row:
        print(f"{p.stem} isn't on YouTube yet. Post it first:  post {p.stem}")
        return None
    return p, meta, dict(row)


def set_cover(s, target: str, at: float | None = None, with_text: bool = True, choices: bool = False) -> int:
    """Choose the cover of a posted Short: --choices shows numbered frames, --at N uses the frame N seconds in."""
    import subprocess
    import sys

    from . import edit
    got = _posted(s, target)
    if not got:
        return 1
    p, meta, clip = got
    if not p.exists():
        print(GONE.format(name=p.stem, what="its cover can't be changed from this Mac"))
        return 1
    short = Path(clip["path"])
    if choices:
        sheet = short.with_name("cover-choices.jpg")
        from .settings import FONTS_DIR
        from .edit import _esc
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(short), "-vf",
                        f"fps=1,scale=270:-2,drawtext=fontfile='{_esc(FONTS_DIR / 'Inter-Black.otf')}':"
                        "text='%{eif\\:t\\:d}':x=10:y=10:fontsize=44:fontcolor=white:box=1:boxcolor=0xFF2D87:"
                        "boxborderw=8,tile=6x5:padding=6:color=black", "-frames:v", "1", "-q:v", "3", str(sheet)],
                       check=True)
        print(f"Frames, one per second, numbered by second: {sheet}\n"
              f"Pick one, then:  cover {p.stem} --at <number>   (add --no-text to leave the banner off)")
        if sys.platform == "darwin":
            subprocess.run(["open", str(sheet)])
        return 0
    creator = s.creator_by_twitch(meta.get("channel", ""))
    db = DB(s.db_path, s.log_path)
    src = dict(db.one("SELECT * FROM sources WHERE id=?", f"twitch:{meta['id']}"))
    if at is None and with_text and short.with_name("thumb.jpg").exists():
        cover = short.with_name("thumb.jpg")
    else:
        from .run import thumb_time
        dur = float(clip["end"]) - float(clip["start"])
        when = thumb_time(clip, src) if at is None else min(max(float(at), 0.0), dur - 0.2)
        from . import faces
        creator = faces.for_clip(s, db, creator, clip, p)
        cover = edit.thumbnail(s, p, probe(p), clip, creator, when, short.with_name("cover-chosen.jpg"), with_text)
    result = youtube.set_thumbnail(s, clip["post_id"], cover, wait=60)
    print({"set": f"Cover set on https://youtube.com/shorts/{clip['post_id']} (YouTube can take a few minutes to show it)",
           "not_allowed": "YouTube still won't take custom covers from this channel. If you just verified it, "
                          "give it a few minutes and try again.",
           "pending": "YouTube is still processing the video; try again in a minute.",
           "gone": "That video isn't on YouTube any more."}.get(result, result))
    return 0 if result == "set" else 1


def refresh_text(s, target: str, streamer: str = "") -> int:
    """Rewrite a posted Short's title, description and tags with the current credit and hashtag rules. With
    streamer (a Twitch login in creators.yaml), the Short is credited to them instead (e.g. it went to the wrong
    person)."""
    from .publish import base
    from . import google_auth
    got = _posted(s, target)
    if not got:
        return 1
    p, meta, clip = got
    db = DB(s.db_path, s.log_path)
    if streamer:
        new = s.creator_by_twitch(streamer.lstrip("@").lower())
        if not new:
            print(f"{streamer} isn't in creators.yaml.")
            return 1
        import re
        import subprocess
        import sys
        url = f"https://www.twitch.tv/{new.twitch_login}"
        shown = new.name                                 # their own spelling on Twitch (e.g. Agent00) if it can be read
        if meta.get("source_url") and "twitch.tv" in meta["source_url"]:
            r = subprocess.run([sys.executable, "-m", "yt_dlp", "-J", "--no-warnings", meta["source_url"]],
                               capture_output=True, text=True, timeout=120)
            try:
                ch = str(json.loads(r.stdout).get("channel") or "")
                shown = ch if ch.lower() == new.twitch_login.lower() else shown
            except json.JSONDecodeError:
                pass
        old = {x for x in (meta.get("channel"), meta.get("name"), (meta.get("stream") or {}).get("author")) if x}
        meta = {**meta, "channel": new.twitch_login, "name": shown, "channel_url": url,
                "stream": {**(meta.get("stream") or {}), "author": shown, "url": url}}
        p.with_suffix(".json").write_text(json.dumps(meta, ensure_ascii=False, indent=2))
        sid = f"twitch:{meta['id']}"
        db.x("UPDATE sources SET creator=?, url=? WHERE id=?", new.handle, new.twitch_link, sid)
        fixed = {}
        for k in ("title", "hook_text", "description_hook"):    # Claude's text may name the wrong person too
            text = clip.get(k) or ""
            for o in old:
                text = re.sub(rf"\b{re.escape(o)}\b", shown, text, flags=re.IGNORECASE)
            fixed[k] = text
        db.x("UPDATE clips SET creator=?, title=?, hook_text=?, description_hook=? WHERE source_id=?", new.handle,
             fixed["title"], fixed["hook_text"], fixed["description_hook"], sid)
        clip = {**clip, **fixed, "creator": new.handle}
        print(f"Credited to {shown} ({url}) now.")
    creator = s.creator_by_twitch(meta.get("channel", ""))
    src = dict(db.one("SELECT * FROM sources WHERE id=?", f"twitch:{meta['id']}"))
    name = base.display_name(creator, src, clip)
    snippet = {"title": base.title(clip, name),
               "description": base.description(s.c("youtube.description", "{hook}"), clip, creator, src),
               "tags": base.search_tags(list(s.c("youtube.tags", [])), clip, name, "twitch"),
               "categoryId": str(s.c("youtube.category_id", "20")),
               "defaultLanguage": s.c("youtube.language", "en"), "defaultAudioLanguage": s.c("youtube.language", "en")}
    google_auth.youtube(s).videos().update(part="snippet", body={"id": clip["post_id"], "snippet": snippet}).execute()
    print(f"Updated https://youtube.com/shorts/{clip['post_id']}\n  Title: {snippet['title']}\n")
    print("\n".join("  " + line for line in snippet["description"].splitlines()))
    return 0


def repost(s, target: str, schedule: bool = False, title: str = "", hook: str = "", link: str = "") -> int:
    """Delete a posted Short from YouTube and post it again, re-made with the current layout and text (and a new
    title / hook text if given). target: part of the clip's name, or the Short's YouTube link or id. If the clip
    was deleted from this Mac after posting, it's downloaded again from the Twitch VOD first. With link (a Twitch
    clip or VOD link of the same moment), the new Short is made from that instead."""
    if link:
        return _repost_from_link(s, target, link, schedule, title, hook)
    found = [x for x in find_clips(s, target) if x.with_suffix(".json").exists()]
    if len(found) == 1:
        sid = "twitch:" + json.loads(found[0].with_suffix(".json").read_text()).get("id", "")
        if not DB(s.db_path, s.log_path).one("SELECT 1 FROM posts p JOIN clips c ON c.id=p.clip_id WHERE c.source_id=? "
                                             "AND p.platform='youtube' AND COALESCE(p.privacy, '') != 'deleted'", sid):
            print("It isn't on YouTube right now, so posting it fresh...")
            return post_clip(s, found[0].stem, schedule)
    got = _posted(s, target)
    if not got:
        return 1
    p, meta, clip = got
    if not p.exists():                       # get it back before deleting anything from YouTube
        print(f"{p.stem} was deleted from this Mac after it posted; looking for it in {meta.get('channel')}'s "
              "Twitch VODs...", flush=True)
        if not refetch(s, p, meta):
            print(GONE.format(name=p.stem, what="it can't be re-made (and no Twitch VOD has it any more)"))
            return 1
        db0 = DB(s.db_path, s.log_path)
        src_id = f"twitch:{meta['id']}"
        db0.x("DELETE FROM kv WHERE key=?", f"freed:{src_id}")
        for k in ("audio.wav", "transcript.json"):          # made from the old file: make them again
            (intake.source_dir(s, src_id) / k).unlink(missing_ok=True)
    if title or hook or not meta.get("hint"):
        meta = {**meta, "title": title or meta.get("title", ""), "hook": hook or meta.get("hook", ""),
                "hint": meta.get("hint") or f"The moment in the earlier Short: {clip['title']}"}
        p.with_suffix(".json").write_text(json.dumps(meta, ensure_ascii=False, indent=2))
    vid, old = clip["post_id"], clip["id"]
    sid = clip["source_id"]
    db = DB(s.db_path, s.log_path)
    # Put the old Short aside (so it's re-made as a new one), post the new one, and only then delete the old one:
    # if the new one fails a check, nothing changes on YouTube.
    aside = f"{old}#replaced"
    db.x("UPDATE clips SET id=? WHERE id=?", aside, old)
    db.x("UPDATE posts SET clip_id=?, platform='youtube-replacing' WHERE clip_id=? AND platform='youtube'", aside, old)
    print("Making it again with the current layout...")
    try:
        rc = post_clip(s, p.stem, schedule)
    except BaseException:
        rc = 1
        raise
    finally:
        if rc != 0:                                   # put the old one back as it was
            db.x("DELETE FROM clips WHERE source_id=? AND id!=? AND status!='posted'", sid, aside)
            if not db.one("SELECT 1 FROM clips WHERE id=?", old):
                db.x("UPDATE clips SET id=? WHERE id=?", old, aside)
                db.x("UPDATE posts SET clip_id=?, platform='youtube' WHERE clip_id=?", old, aside)
    if rc != 0:
        print(f"The old Short is still up, unchanged: https://youtube.com/shorts/{vid}")
        return rc
    db.x("UPDATE posts SET platform='youtube' WHERE clip_id=?", aside)
    return _delete_replaced(s, db, vid, aside)


def _repost_from_link(s, target: str, link: str, schedule: bool, title: str, hook: str) -> int:
    import re
    m = re.search(r"(?:shorts/|watch\?v=|youtu\.be/)?([A-Za-z0-9_-]{11})(?:[?&#].*)?$", target.strip())
    db = DB(s.db_path, s.log_path)
    row = m and db.one("SELECT p.post_id, p.clip_id, c.title FROM posts p JOIN clips c ON c.id = p.clip_id "
                       "WHERE p.platform='youtube' AND p.post_id=? AND COALESCE(p.privacy, '') != 'deleted'", m.group(1))
    if not row:
        print(f"{target} isn't on the channel any more (or this bot didn't post it): posting the new one from {link}")
        return post_link(s, link, schedule=schedule, title=title, hook=hook)
    print(f"Posting the new one from {link} ...", flush=True)
    rc = post_link(s, link, hint=f"The moment in the earlier Short: {row['title']}", schedule=schedule,
                   title=title, hook=hook)
    if rc != 0:
        print(f"The old Short is still up, unchanged: https://youtube.com/shorts/{row['post_id']}")
        return rc
    return _delete_replaced(s, db, row["post_id"], row["clip_id"])


def _delete_replaced(s, db, vid: str, clip_id: str) -> int:
    """The old Short, once its replacement is up."""
    from . import google_auth
    yt = google_auth.youtube(s)
    try:
        from . import learn
        got = yt.videos().list(part="statistics", id=vid).execute().get("items") or []
        views = int((got[0].get("statistics") or {}).get("viewCount", 0)) if got else 0
        learn.remember(db, vid, views)                # the old one still counts for the streamer
    except Exception:  # noqa: BLE001
        views = None
    print(f"Deleting the old one, https://youtube.com/shorts/{vid} ...")
    try:
        yt.videos().delete(id=vid).execute()
    except Exception as e:  # noqa: BLE001
        if "videoNotFound" not in str(e) and "404" not in str(e):
            print(f"YouTube wouldn't delete the old one: {youtube.explain(e)}. Delete it in YouTube Studio.")
            return 0
    db.x("UPDATE posts SET privacy='deleted' WHERE post_id=?", vid)
    db.event("publish.deleted", clip_id, f"https://youtube.com/shorts/{vid} deleted"
             + (f" ({views} views)" if views is not None else "") + ", re-posted")
    print("Deleted the old one.")
    return 0


def prune(s, max_views: int, older_hours: float, yes: bool) -> int:
    """Delete the channel's Shorts that got max_views or fewer after at least older_hours. Lists them first; only
    deletes with yes=True. Only videos this bot posted are touched."""
    from . import google_auth
    db = DB(s.db_path, s.log_path)
    rows = [dict(r) for r in db.q(
        """SELECT p.post_id, p.posted_at, p.publish_at, p.privacy, c.title, c.id AS clip_id FROM posts p
           JOIN clips c ON c.id = p.clip_id WHERE p.platform='youtube' AND p.post_id IS NOT NULL
           AND COALESCE(p.privacy, '') != 'deleted' ORDER BY p.posted_at""")]
    if not rows:
        print("No Shorts on YouTube from this bot.")
        return 0
    yt = google_auth.youtube(s)
    views: dict[str, int] = {}
    for i in range(0, len(rows), 50):
        resp = yt.videos().list(part="statistics", id=",".join(r["post_id"] for r in rows[i:i + 50])).execute()
        for v in resp.get("items", []):
            views[v["id"]] = int((v.get("statistics") or {}).get("viewCount", 0))
    from . import learn
    for vid, n in views.items():
        learn.remember(db, vid, n)                            # still counts for the streamer once deleted
    now = dt.datetime.now(dt.timezone.utc)
    drop, keep = [], []
    for r in rows:
        if r["post_id"] not in views:                         # already gone from YouTube
            db.x("UPDATE posts SET privacy='deleted' WHERE post_id=?", r["post_id"])
            continue
        age = (now - dt.datetime.fromisoformat(r["publish_at"] or r["posted_at"])).total_seconds() / 3600
        (drop if views[r["post_id"]] <= max_views and age >= older_hours else keep).append((r, views[r["post_id"]], age))
    print(f"Keeping {len(keep)} Short(s):")
    for r, v, age in keep:
        print(f"  {v:>6} views  {age:>4.0f}h  {(r['title'] or '')[:60]}")
    print(f"\n{'Deleting' if yes else 'Would delete'} {len(drop)} Short(s) with {max_views} views or fewer after "
          f"{older_hours:g}+ hours:")
    for r, v, age in drop:
        print(f"  {v:>6} views  {age:>4.0f}h  https://youtube.com/shorts/{r['post_id']}  {(r['title'] or '')[:50]}")
    if not drop:
        return 0
    if not yes:
        print(f"\nNothing deleted yet. To delete these {len(drop)}, run the same command with --yes "
              "(it can't be undone).")
        return 0
    youtube.verify_channel(s)                                # never delete from any channel but ours
    gone = 0
    for r, v, _ in drop:
        try:
            yt.videos().delete(id=r["post_id"]).execute()
        except Exception as e:  # noqa: BLE001
            if "videoNotFound" not in str(e) and "404" not in str(e):
                print(f"  couldn't delete {r['post_id']}: {youtube.explain(e)}")
                continue
        db.x("UPDATE posts SET privacy='deleted' WHERE post_id=?", r["post_id"])
        db.event("publish.deleted", r["clip_id"], f"https://youtube.com/shorts/{r['post_id']} deleted ({v} views)")
        gone += 1
    print(f"\nDeleted {gone} of {len(drop)}.")
    return 0


def post_link(s, url: str, start: str | None = None, end: str | None = None, hint: str = "",
              schedule: bool = False, whole: bool = False, cover_at: float | None = None, voiceover: str = "",
              voiceover_file: str = "", title: str = "", hook: str = "", streamer: str = "") -> int:
    """Post a moment from a Kick or Twitch link (a clip, or a past broadcast with --from/--to): download it into the
    clips folder like a clipper clip, add the streamer to creators.yaml if needed (credited on their platform), then
    post it exactly like `post` (Claude picks the best Short in it, face bubble, captions, cover)."""
    import os
    import re
    import subprocess
    import sys

    import yaml

    from . import settings as settings_mod

    def say(msg: str) -> None:
        print(msg, flush=True)

    plat = "kick" if "kick.com" in url else "twitch" if "twitch.tv" in url else ""
    if streamer:                                     # a stream posted elsewhere (X, YouTube...): credit them here
        plat = "kick" if streamer.lower().startswith("kick:") else "twitch"
        streamer = streamer.split(":")[-1].strip().lstrip("@").lower()
    if not plat:
        say("That isn't a Kick or Twitch link (kick.com/... or twitch.tv/...). For a stream clip posted somewhere "
            "else (X, YouTube...), add --streamer with their Twitch name (or kick:name) so they're credited.")
        return 1
    if voiceover_file:
        vf = Path(voiceover_file).expanduser()
        vf = vf if vf.is_absolute() else settings_mod.GTA6_DIR / vf
        if not vf.exists():
            say(f"Voice-over file not found: {vf}")
            return 1
        voiceover_file = str(vf.resolve())
    say("Looking up the link...")
    p = subprocess.run([sys.executable, "-m", "yt_dlp", "-J", "--no-warnings", url], capture_output=True, text=True,
                       timeout=180)
    try:
        info = json.loads(p.stdout)
    except json.JSONDecodeError:
        say(f"Couldn't read that link: {(p.stderr or '').strip()[-400:]}")
        return 1
    # Whose stream it is: the name in the link (twitch.tv/<streamer>/clip/...), else what the site says. On a Twitch
    # clip, "uploader" is the viewer who made the clip, never the streamer, so a clip uses "channel".
    m = re.search(r"(?:kick\.com|(?<!clips\.)twitch\.tv)/([A-Za-z0-9_]+)", url)
    from_url = m.group(1).lower() if m and m.group(1).lower() not in ("videos", "clip", "clips") else ""
    is_clip = "/clip/" in url or "clips.twitch.tv" in url
    login = streamer or from_url or str((info.get("channel") if is_clip else info.get("uploader_id"))
                                         or info.get("channel") or "").lower()
    if not re.fullmatch(r"[a-z0-9_]{2,40}", login or "") or login.isdigit():
        say("Couldn't tell whose channel that is.")
        return 1
    name = str((info.get("channel") if is_clip else info.get("uploader")) or info.get("channel") or login)
    root = Path(str(s.c("twitch_clips.clips_dir", "/var/lib/twitch-clipper/clips"))).expanduser()
    now = dt.datetime.now()
    out = root / login / now.strftime("%Y-%m-%d") / f"{login}_{now.strftime('%H%M%S')}_link.mp4"
    out.parent.mkdir(parents=True, exist_ok=True)
    cmd = [sys.executable, "-m", "yt_dlp", "-q", "--no-warnings", "-f", "b[height<=1440]/bv*[height<=1440]+ba/b",
           "--merge-output-format", "mp4", "-o", str(out), url]
    if start or end:
        cmd[-1:-1] = ["--download-sections", f"*{start or '0'}-{end or 'inf'}"]
    say(f"Downloading {name}'s video" + (f" from {start or 'the start'} to {end or 'the end'}" if start or end else "")
        + " (a minute or two)...")
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
    if p.returncode != 0 or not out.exists():
        say(f"The download failed: {(p.stderr or '').strip()[-500:]}")
        return 1
    dur = probe(out)["duration"]
    channel_url = f"https://kick.com/{login}" if plat == "kick" else f"https://www.twitch.tv/{login}"
    meta = {"id": f"{login}-link-{int(now.timestamp())}", "channel": login, "platform": plat,
            "channel_url": channel_url, "label": "link", "source_url": url, "hint": hint, "whole": whole,
            "cover_at": cover_at, "voiceover": voiceover, "voiceover_file": voiceover_file, "title": title,
            "hook": hook,
            "detected_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
            "clip": {"file": str(out.relative_to(root)), "start": 0.0, "duration": dur},
            "stream": {"author": name, "title": info.get("title") or "", "category": "Grand Theft Auto VI"}}
    out.with_suffix(".json").write_text(json.dumps(meta, ensure_ascii=False, indent=2))
    if not s.creator_by_twitch(login):
        path = Path(os.environ.get("GTA6_CREATORS", settings_mod.GTA6_DIR / "creators.yaml"))
        doc = (yaml.safe_load(path.read_text()) if path.exists() else None) or {}
        doc["creators"] = (doc.get("creators") or []) + [
            {"handle": f"@{login}", "name": login, "twitch_login": login, "credit": {plat: channel_url}}]
        path.write_text(yaml.safe_dump(doc, sort_keys=False, allow_unicode=True))
        say(f"Added {name} to creators.yaml (credited as {channel_url}).")
        s = settings_mod.load()
    say(f"Saved {out.name} ({dur:.0f}s).")
    return post_clip(s, out.stem, schedule)
