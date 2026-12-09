"""One pipeline run: intake → analyze → edit → QC → publish → cleanup. Safe to re-run at any time."""
from __future__ import annotations

import datetime as dt
import fcntl
import json
import re
import shutil
from pathlib import Path

from . import edit, google_auth, intake, moments, qc, signals
from .db import DB
from .media import extract_wav, probe
from .publish import youtube
from .transcribe import transcribe

MIN_FREE_GB = 2


def run(s) -> None:
    try:
        from . import jobs
        jobs.run_pending(s)                             # one-off jobs pushed with the code (gta6/jobs/), e.g. a post
    except Exception as e:  # noqa: BLE001
        print(f"[warn] jobs: {type(e).__name__}: {e}", flush=True)
    lock = open(s.data_dir / "run.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("another run is in progress; exiting")
        return
    db = DB(s.db_path, s.log_path)
    if s.fake_llm and s.mode != "dry_run":
        db.event("run.refused", msg="GTA6_FAKE_LLM is only allowed with mode: dry_run", level="error")
        return
    db.event("run.start", msg=f"mode={s.mode} posting_enabled={s.c('posting_enabled', True)} creators={len(s.creators)}")
    if not s.creators:
        db.event("run.no_creators", msg="creators.yaml has no creators yet, so there is nothing to clip", level="warn")

    for name, fn in (("youtube_rss", intake.youtube_rss), ("drive_drops", intake.drive_drops),
                     ("twitch_clips", intake.twitch_clips)):
        try:
            fn(s, db)
        except google_auth.AuthMissing as e:
            db.event(f"intake.{name}", msg=str(e), level="warn")
        except Exception as e:  # noqa: BLE001
            db.event(f"intake.{name}", msg=f"{type(e).__name__}: {e}"[:400], level="error")

    requeue_passed(s, db)
    paused = shorts_paused(s)
    if paused:
        from . import crosspost
        elsewhere = [p for p in crosspost.PLATFORMS if crosspost.ready(s, p)]
        db.event("run.paused", msg=f"YouTube Shorts paused until {paused.astimezone():%a %d %b %H:%M}"
                 + (f"; Shorts still made for {' and '.join(elsewhere)}" if elsewhere else "; none made"))
        if not elsewhere:                                    # nowhere to post them: don't spend anything making them
            free_posted(s, db)
            cleanup(s, db)
            db.event("run.end", msg=summary(db))
            return
    remake_stale(s, db)
    if shutil.disk_usage(s.data_dir).free < MIN_FREE_GB * 1024**3:
        db.event("run.low_disk", msg=f"less than {MIN_FREE_GB} GB free; skipping new downloads", level="error")
    else:
        rows = db.q("SELECT * FROM sources WHERE status IN ('new','analyzed') AND kind != 'twitch' "
                    "ORDER BY published_at LIMIT ?", s.c("source.max_sources_per_run", 2))
        # Twitch chat-spike clips are a minute or two long, so many fit in one run. Freshest first.
        rows += db.q("SELECT * FROM sources WHERE status IN ('new','analyzed') AND kind = 'twitch' "
                     "ORDER BY published_at DESC LIMIT ?", s.c("twitch_clips.max_per_run", 8))
        for src in rows:
            process_source(s, db, dict(src))

    release_spoilers(s, db)
    recheck_stream_holds(s, db)
    retry_face_holds(s, db)
    try:
        from . import learn
        learn.refresh(s, db)                            # views per streamer, every few hours: who goes first
    except google_auth.AuthMissing:
        pass
    except Exception as e:  # noqa: BLE001
        db.event("learn.error", msg=f"checking views: {type(e).__name__}: {e}"[:300], level="warn")
    publish_ready(s, db)
    free_posted(s, db)
    cleanup(s, db)
    db.event("run.end", msg=summary(db))


def requeue_passed(s, db) -> None:
    """With always_post on: any recent Twitch clip that Claude passed on (before always_post) gets one more go,
    this time without the veto. Each clip is retried once, so a clip with no usable window doesn't loop."""
    if not s.c("twitch_clips.always_post", True):
        return
    cutoff = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=float(s.c("twitch_clips.max_age_hours", 24))))
    rows = [r for r in db.q("SELECT id FROM sources WHERE kind='twitch' AND status='done' AND discovered_at >= ? "
                            "AND id NOT IN (SELECT source_id FROM clips)", cutoff.isoformat(timespec="seconds"))
            if not db.get(f"forced:{r['id']}")]
    for r in rows:
        db.set_source(r["id"], status="new")
    if rows:
        db.event("intake.requeued", msg=f"{len(rows)} Twitch clip(s) Claude passed on will be made into Shorts")


def process_source(s, db, src: dict) -> None:
    sid = src["id"]
    creator = s.creator(src["creator"])
    if not creator or not creator.has_permission:
        db.set_source(sid, status="skipped", error="creator not approved in creators.yaml")
        return
    try:
        path = intake.download(s, src, creator)
        info = probe(path)
        d = intake.source_dir(s, sid)
        wav = d / "audio.wav"
        if not wav.exists():
            extract_wav(path, wav)
        tr = transcribe(s, wav, d / "transcript.json")
        if src["status"] == "new":
            score = signals.per_second(path, wav, tr["words"], info["duration"])
            chat = moments.twitch_chat_context(intake.twitch_meta(src)) if src["kind"] == "twitch" else None
            peaks = signals.peaks(score, k=12, spacing=8) if chat else signals.peaks(score)
            notes: list[str] = []
            force = src["kind"] == "twitch" and bool(s.c("twitch_clips.always_post", True))
            if force:
                db.set(f"forced:{sid}", True)
            picks = moments.pick(s, src, creator, info["duration"], tr, peaks, chat, notes, force=force)
            if src["kind"] == "twitch":
                off = [c for c in picks if c.get("about_gta6") is False]
                notes += [f"not a GTA 6 moment: {c.get('why') or c.get('title')}"[:160] for c in off]
                picks = [c for c in picks if c.get("about_gta6") is not False]
            for c in picks:
                db.add_clip({**c, "id": f"{sid}@{int(c['start'] * 10)}", "source_id": sid, "creator": creator.handle})
                if c.get("narration"):
                    db.set(f"narration:{sid}@{int(c['start'] * 10)}", c["narration"])
            db.set_source(sid, status="analyzed", media_path=str(path), duration=info["duration"])
            db.event("analyze.done", sid, f"{len(picks)} clip(s) picked" + (f"; passed over: {' | '.join(notes)}" if notes else ""))
            db.set(f"note:{sid}", {"picked": len(picks), "notes": notes})
        for row in db.q("SELECT * FROM clips WHERE source_id=? AND status='candidate'", sid):
            make_clip(s, db, dict(row), creator, path, info, tr["words"], d, src)
        db.set_source(sid, status="done", error=None)
    except intake.Skip as e:
        db.set_source(sid, status="skipped", error=str(e))
        db.event("source.skipped", sid, str(e))
    except intake.Wait as e:
        db.event("source.waiting", sid, str(e))
    except Exception as e:  # noqa: BLE001 - record and move on; retried on the next run
        attempts = (src.get("attempts") or 0) + 1
        db.set_source(sid, attempts=attempts, error=f"{type(e).__name__}: {e}"[:500],
                      status="error" if attempts >= 3 else src["status"])
        db.event("source.error", sid, f"attempt {attempts}: {type(e).__name__}: {e}"[:400], "error")


def thumb_time(clip: dict, src: dict | None) -> float:
    """Seconds into the Short for its cover: just before Twitch chat reacted, else a third of the way in."""
    dur = float(clip["end"]) - float(clip["start"])
    if src and src.get("kind") == "twitch":
        chosen = intake.twitch_meta(src).get("cover_at")             # picked by hand (post-link --cover)
        if chosen is not None:
            return min(max(float(chosen) - float(clip["start"]), 0.5), dur - 0.5)
        chat = moments.twitch_chat_context(intake.twitch_meta(src))
        if chat:
            at = chat["onset"] - 1.0 - float(clip["start"])
            if 0.5 <= at <= dur - 0.5:
                return at
    return dur / 3


def make_clip(s, db, clip: dict, creator, src_path: Path, info: dict, words: list[dict], d: Path,
              src: dict | None = None) -> None:
    cid = clip["id"]
    try:
        from . import faces
        creator = faces.for_clip(s, db, creator, clip, src_path)   # where this streamer's camera is in this clip
        layout = edit.layout_for(s, creator)
        face_shown = edit.bubble_on(s, creator, layout, info) or (layout == "facecam" and bool(creator.face_box))
        if src and src.get("kind") == "twitch" and s.c("clip.require_face", True) and not face_shown:
            why = ("the face finder (OpenCV) isn't installed on this machine yet" if not faces.available()
                   else "no streamer camera found in this clip")
            db.set_clip(cid, status="held", reasons=[f"no face: {why}"])
            db.event("clip.held", cid, f"{clip['title']}  [no face: {why}]")
            return
        db.set(f"bubble:{cid}", bool(face_shown))
        chat = None
        if src and src.get("kind") == "twitch":
            from . import chatoverlay
            chat = chatoverlay.from_meta(intake.twitch_meta(src), float(clip["start"]), float(clip["end"]))
        narration = narrator_line(s, db, cid)
        out = edit.render(s, src_path, info, clip, words, creator, d / f"clip_{int(clip['start'] * 10)}", chat=chat,
                          narration=narration)
        db.set(f"narrated:{cid}", narration is not None)
        db.set(f"layout:{cid}", edit.LAYOUT_VERSION)
        try:
            edit.thumbnail(s, src_path, info, clip, creator, thumb_time(clip, src), out.with_name("thumb.jpg"))
        except Exception as e:  # noqa: BLE001 - YouTube picks a frame itself if there's no cover
            db.event("clip.thumbnail", cid, f"couldn't make the cover: {type(e).__name__}: {e}"[:300], "warn")
        status, reasons, spoiler, h = qc.check(s, db, clip, creator, out, words)
        db.set_clip(cid, status=status, reasons=reasons, path=str(out), dhash=h, spoiler_level=spoiler)
        db.event(f"clip.{status}", cid, clip["title"] + (f"  [{'; '.join(reasons)}]" if reasons else ""))
    except Exception as e:  # noqa: BLE001
        db.set_clip(cid, status="failed", reasons=[f"{type(e).__name__}: {e}"[:400]])
        db.event("clip.failed", cid, f"{type(e).__name__}: {e}"[:400], "error")


def shorts_paused(s):
    """The time the Shorts pause ends (pause_shorts_until), if it's still on; else None."""
    until = s.c("pause_shorts_until")
    if not until:
        return None
    t = dt.datetime.fromisoformat(str(until))
    return t if t > dt.datetime.now(dt.timezone.utc) else None


def narrator_line(s, db, cid: str):
    """The narrator's opening line as audio for this Short, while the narration experiment is running
    (clip.narrate_next Shorts ready or posted with it), else None. Never stops a Short being made."""
    vo = db.get(f"voiceover:{cid}")
    if vo:                                     # chosen by hand (post-link --voiceover): an error stops the Short
        if vo.get("file"):
            if not Path(vo["file"]).exists():
                raise FileNotFoundError(f"voice-over file missing: {vo['file']}")
            return Path(vo["file"])
        from . import voice
        return voice.speak(s, vo["text"])
    text = db.get(f"narration:{cid}")
    want = int(s.c("clip.narrate_next", 0) or 0)
    if not text or want <= 0:
        return None
    done = sum(1 for r in db.q("SELECT id FROM clips WHERE status IN ('ready', 'posted') AND id != ?", cid)
               if db.get(f"narrated:{r['id']}"))
    if done >= want:
        return None
    from . import voice
    try:
        return voice.speak(s, text)
    except Exception as e:  # noqa: BLE001 - no key or Cartesia down: the Short is made without it
        db.event("clip.no_narration", cid, f"made without the narrator: {e}"[:300], "warn")
        return None


def remake_stale(s, db) -> None:
    """Twitch Shorts waiting to post that were made with an older layout (before an update) are made again from
    the clip, with today's layout and rules, so every post has the face bubble, chat and so on."""
    for row in db.q("""SELECT c.id, c.source_id, c.title FROM clips c JOIN sources src ON src.id = c.source_id
                       WHERE c.status IN ('ready', 'candidate') AND src.kind = 'twitch'
                       AND c.id NOT IN (SELECT clip_id FROM posts)"""):
        if db.get(f"layout:{row['id']}") == edit.LAYOUT_VERSION:
            continue
        src = db.one("SELECT media_path FROM sources WHERE id=?", row["source_id"])
        if not src or not src["media_path"] or not Path(src["media_path"]).exists():
            continue                                         # the clip itself is gone: nothing to re-make from
        if db.one("SELECT status FROM clips WHERE id=?", row["id"])["status"] == "candidate":
            continue                                         # not rendered yet: it'll be made with the current layout
        if not big_enough(s, db.one("SELECT * FROM sources WHERE id=?", row["source_id"])):
            db.set_clip(row["id"], status="held", reasons=["chat spike under the bar (twitch_clips.min_chat_score)"])
            continue                                         # won't post anyway: don't spend time re-making it
        db.x("DELETE FROM clips WHERE id=?", row["id"])
        db.set_source(row["source_id"], status="new", error=None, attempts=0)
        db.event("clip.remake", row["id"], f"made before the current layout; making it again: {row['title']}")


def retry_face_holds(s, db) -> None:
    """Shorts held only because the face finder wasn't installed yet are made again once it is."""
    from . import faces
    rows = [r for r in db.q("SELECT id, source_id, reasons FROM clips WHERE status='held' AND source_id LIKE 'twitch:%'")
            if "face finder" in (r["reasons"] or "")]
    if not rows or not faces.available():
        return
    for r in rows:
        db.x("DELETE FROM clips WHERE id=?", r["id"])
        db.x("DELETE FROM kv WHERE key=?", f"face:{r['id']}")
        db.set_source(r["source_id"], status="new", error=None, attempts=0)
        db.event("clip.remake", r["id"], "the face finder is installed now; making it again")


def recheck_stream_holds(s, db) -> None:
    """Twitch Shorts held only for black or frozen frames (before those stopped holding stream clips) get checked
    again once, under the current rules."""
    for row in db.q("SELECT * FROM clips WHERE status='held' AND source_id LIKE 'twitch:%'"):
        reasons = json.loads(row["reasons"] or "[]")
        if not reasons or not all(re.search(r"of (black frames|frozen video)$", r) for r in reasons):
            continue
        if db.get(f"rechecked:{row['id']}") or not row["path"] or not Path(row["path"]).exists():
            continue
        db.set(f"rechecked:{row['id']}", True)
        clip = dict(row)
        status, reasons, spoiler, h = qc.check(s, db, clip, s.creator(clip["creator"]), Path(clip["path"]), [])
        db.set_clip(clip["id"], status=status, reasons=reasons, dhash=h, spoiler_level=spoiler)
        db.event(f"clip.{status}", clip["id"], "checked again: " + (clip["title"] or "") +
                 (f"  [{'; '.join(reasons)}]" if reasons else ""))


def release_spoilers(s, db) -> None:
    if qc.spoiler_hold_active(s) and s.c("content_checks", True):
        return
    for row in db.q("SELECT id, reasons FROM clips WHERE status='held'"):
        if json.loads(row["reasons"] or "[]") == ["spoiler_hold"]:
            db.set_clip(row["id"], status="ready", reasons=[])
            db.event("clip.released", row["id"], "spoiler hold ended")


def send_elsewhere(s, db) -> None:
    """While YouTube Shorts are paused, Shorts that are ready (face, big spike, fresh) still go to TikTok and
    Instagram. They stay ready for YouTube, and aren't queued for the other apps twice."""
    from . import crosspost
    for row in db.q("SELECT * FROM clips WHERE status='ready' AND id NOT IN "
                    "(SELECT clip_id FROM posts WHERE platform='youtube')"):
        clip = dict(row)
        src = db.one("SELECT * FROM sources WHERE id=?", clip["source_id"])
        creator = s.creator(clip["creator"])
        if not (creator and src and clip["path"] and Path(clip["path"]).exists()):
            continue
        if not has_face(s, db, clip["id"]) or not big_enough(s, src) or too_old(s, src):
            continue
        try:
            crosspost.enqueue(s, db, clip, creator, dict(src), Path(clip["path"]), thumb_time(clip, dict(src)))
        except Exception as e:  # noqa: BLE001 - one bad clip never stops the rest
            db.event("crosspost.error", clip["id"], f"couldn't queue it: {e}"[:300], "warn")


def publish_ready(s, db) -> None:
    if s.mode == "dry_run":
        return
    if shorts_paused(s):
        send_elsewhere(s, db)
        return
    if not s.c("posting_enabled", True):
        db.event("publish.paused", msg="posting_enabled is false")
        return
    blocked = db.get("public_blocked_until")
    if s.mode == "live" and blocked and dt.datetime.fromisoformat(blocked) > dt.datetime.now(dt.timezone.utc):
        db.event("publish.blocked", msg=f"uploads paused until {blocked}: YouTube kept the last upload private "
                 "instead of publishing it. See README → 'Things that can go wrong'.", level="error")
        return
    finish_thumbnails(s, db)
    try:
        faceless_scheduled(s, db)
    except google_auth.AuthMissing:
        pass
    except Exception as e:  # noqa: BLE001
        db.event("publish.error", msg=f"checking scheduled Shorts for faces: {youtube.explain(e)}", level="warn")
    rows = db.q("""SELECT * FROM clips WHERE status='ready'
                   AND id NOT IN (SELECT clip_id FROM posts WHERE platform='youtube')
                   ORDER BY hook_score DESC, created_at""")
    from . import learn
    favour = learn.weights(s, db)                       # streamers whose Shorts get watched go first
    rows = sorted(rows, key=lambda r: -learn.rank(
        s, db, r["creator"], chat_score(s, db.one("SELECT * FROM sources WHERE id=?", r["source_id"])), favour))
    if not rows:
        return
    try:
        youtube.verify_channel(s)          # never upload to any channel but ours
    except youtube.WrongChannel as e:
        db.event("publish.wrong_channel", msg=f"posting stopped: {e}. Sign in again with the channel's account "
                 f"(youtube.channel_handle in config.yaml).", level="error")
        return
    except google_auth.AuthMissing as e:
        db.event("publish.auth", msg=str(e), level="error")
        return
    except Exception as e:  # noqa: BLE001
        db.event("publish.error", msg=f"can't reach YouTube: {youtube.explain(e)}", level="error")
        return
    from .schedule import can_post_now, next_slot
    asap = s.mode == "live" and s.c("publish_when", "slots") == "asap"
    if asap and release_scheduled(s, db):
        return                                             # that was this run's post; the gap applies to the rest
    for row in rows:
        clip = dict(row)
        creator = s.creator(clip["creator"])
        src = db.one("SELECT * FROM sources WHERE id=?", clip["source_id"])
        if not creator or not src or not clip["path"] or not Path(clip["path"]).exists():
            db.set_clip(clip["id"], status="failed", reasons=["missing creator, source or rendered file"])
            continue
        if not has_face(s, db, clip["id"]):
            db.set_clip(clip["id"], status="held", reasons=["no face: this Short has no streamer face in the corner"])
            db.event("publish.no_face", clip["id"], f"not posted, no face in the corner: {clip['title']}", "warn")
            continue
        if too_old(s, src):
            db.set_clip(clip["id"], status="held", reasons=["moment older than twitch_clips.max_age_hours"])
            db.event("publish.too_old", clip["id"], f"not posted, the moment is too old now: {clip['title']}")
            continue
        if not big_enough(s, src):
            bar = s.c("twitch_clips.min_chat_score", 0)
            db.set_clip(clip["id"], status="held", reasons=[f"chat spike under the bar (twitch_clips.min_chat_score {bar})"])
            db.event("publish.small_spike", clip["id"], f"not posted, chat spike under {bar}: {clip['title']}")
            continue
        publish_at = None
        if asap:
            wait = can_post_now(s, db, creator.handle)
            if wait:
                db.event("publish.waiting", clip["id"], wait)
                if "gap" in wait or "daily cap" in wait or "window" in wait:
                    break                                  # nothing else can go up yet either
                continue                                   # this creator's cap: another creator's clip may go
        elif s.mode == "live":
            publish_at = next_slot(s, db, creator.handle)
            if publish_at is None:
                continue                                   # schedule full for now; try again next run
        try:
            vid = youtube.upload(s, clip, creator, dict(src), Path(clip["path"]), publish_at, public_now=asap)
        except youtube.QuotaExhausted as e:
            db.event("publish.quota", msg=str(e), level="error")
            return
        except google_auth.AuthMissing as e:
            db.event("publish.auth", msg=str(e), level="error")
            return
        except youtube.PublicBlocked as e:
            # Record it so it's never uploaded twice, then stop: more uploads would only pile up private videos.
            db.add_post(clip["id"], "youtube", e.video_id, "private (YouTube blocked public)", None)
            db.set_clip(clip["id"], status="posted")
            until = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=24)).isoformat(timespec="seconds")
            db.set("public_blocked_until", until)
            db.event("publish.blocked", clip["id"], f"https://youtube.com/shorts/{e.video_id}: {e}. Uploads are "
                     f"paused until {until}. Usually this means the Google Cloud project needs YouTube's API audit.",
                     "error")
            return
        except Exception as e:  # noqa: BLE001
            fails = db.get(f"upload_fail:{clip['id']}", 0) + 1
            db.set(f"upload_fail:{clip['id']}", fails)
            if fails >= 3:
                db.set_clip(clip["id"], status="failed", reasons=[f"upload failed 3 times: {youtube.explain(e)}"[:400]])
            db.event("publish.error", clip["id"], youtube.explain(e)[:400], "error")
            continue
        if asap:
            privacy, publish_at = "public", dt.datetime.now(dt.timezone.utc)
        else:
            privacy = "scheduled" if publish_at else "private"
        db.add_post(clip["id"], "youtube", vid, privacy, publish_at.isoformat() if publish_at else None)
        db.set_clip(clip["id"], status="posted")
        when = ("public now" if asap else publish_at.astimezone(s.tz).strftime("%a %d %b %H:%M")) if publish_at else "private"
        db.event("publish.youtube", clip["id"], f"https://youtube.com/shorts/{vid} ({when}) {clip['title']}")
        try:
            from . import crosspost
            crosspost.enqueue(s, db, clip, creator, dict(src), Path(clip["path"]), thumb_time(clip, dict(src)))
        except Exception as e:  # noqa: BLE001 - TikTok/Instagram never block YouTube
            db.event("crosspost.error", clip["id"], f"couldn't queue it: {e}"[:300], "warn")
        try:
            youtube.add_to_playlist(s, db, vid, clip["category"])
        except Exception as e:  # noqa: BLE001 - a playlist hiccup never blocks posting
            db.event("publish.playlist", clip["id"], str(e)[:300], "warn")
        thumb = Path(clip["path"]).with_name("thumb.jpg")
        if thumb.exists():
            pending = db.get("thumb_pending", {})
            pending[vid] = {"clip": clip["id"], "path": str(thumb)}
            db.set("thumb_pending", pending)
            finish_thumbnails(s, db, only=vid, wait=90)


def chat_score(s, src) -> float | None:
    """The clipper's chat score for a chat-spike clip (None for other sources and clips chosen by hand)."""
    if not src or src["kind"] != "twitch":
        return None
    m = intake.twitch_meta(dict(src)).get("moment") or {}
    return float(m["score"]) if m.get("score") is not None else None


def too_old(s, src) -> bool:
    """A chat-spike moment older than twitch_clips.max_age_hours isn't worth posting any more."""
    if not src or src["kind"] != "twitch":
        return False
    import time
    m = intake.twitch_meta(dict(src)).get("moment") or {}
    onset = m.get("onset")
    return bool(onset) and time.time() - float(onset) > float(s.c("twitch_clips.max_age_hours", 24)) * 3600


def big_enough(s, src) -> bool:
    """Chat-spike clips post only when chat reacted at least twitch_clips.min_chat_score. Clips chosen by hand
    (post, post-link) aren't held to it."""
    if not src or src["kind"] != "twitch":
        return True
    m = intake.twitch_meta(dict(src)).get("moment")
    if not m:
        return True
    return float(m.get("score") or 0) >= float(s.c("twitch_clips.min_chat_score", 0))


def has_face(s, db, clip_id: str) -> bool:
    """A stream Short may only go up with the streamer's face in the corner (clip.require_face)."""
    if not s.c("clip.require_face", True) or not str(clip_id).startswith("twitch:"):
        return True
    return bool(db.get(f"bubble:{clip_id}"))


def faceless_scheduled(s, db) -> None:
    """Shorts uploaded earlier as private with a time to go public (the old scheduler) that have no face in the
    corner: YouTube would publish them by itself, so they're taken off YouTube and made again with the face, or,
    if their clip is gone, kept private (their publish time removed)."""
    now = dt.datetime.now(dt.timezone.utc).isoformat()
    rows = db.q("""SELECT p.clip_id, p.post_id, c.title, c.source_id FROM posts p JOIN clips c ON c.id = p.clip_id
                   WHERE p.platform='youtube' AND p.privacy='scheduled' AND p.publish_at > ?""", now)
    for r in rows:
        if has_face(s, db, r["clip_id"]):
            src = db.one("SELECT * FROM sources WHERE id=?", r["source_id"])
            if not big_enough(s, src):              # chat spike under the bar: keep it private, unscheduled
                google_auth.youtube(s).videos().update(part="status", body={"id": r["post_id"], "status": {
                    "privacyStatus": "private", "selfDeclaredMadeForKids": False}}).execute()
                db.x("UPDATE posts SET privacy='private (small spike)', publish_at=NULL WHERE post_id=?", r["post_id"])
                db.event("publish.kept_private", r["clip_id"], f"https://youtube.com/shorts/{r['post_id']}: chat spike "
                         "under twitch_clips.min_chat_score, so it stays private (no longer scheduled)", "warn")
            continue
        src = db.one("SELECT * FROM sources WHERE id=?", r["source_id"])
        yt = google_auth.youtube(s)
        if src and src["media_path"] and Path(src["media_path"]).exists():
            try:
                yt.videos().delete(id=r["post_id"]).execute()
            except Exception as e:  # noqa: BLE001
                if "videoNotFound" not in str(e) and "404" not in str(e):
                    raise
            db.x("DELETE FROM posts WHERE clip_id=? AND platform='youtube'", r["clip_id"])
            db.x("DELETE FROM clips WHERE id=?", r["clip_id"])
            db.x("DELETE FROM kv WHERE key IN (?, ?)", f"freed:{r['source_id']}", f"face:{r['clip_id']}")
            db.set_source(r["source_id"], status="new", error=None, attempts=0)
            db.event("clip.remake", r["clip_id"], f"private upload https://youtube.com/shorts/{r['post_id']} had no "
                     f"face, so it was deleted before going public and is being made again: {r['title']}")
        else:
            yt.videos().update(part="status", body={"id": r["post_id"], "status": {
                "privacyStatus": "private", "selfDeclaredMadeForKids": False}}).execute()
            db.x("UPDATE posts SET privacy='private (no face)', publish_at=NULL WHERE post_id=?", r["post_id"])
            db.event("publish.kept_private", r["clip_id"], f"https://youtube.com/shorts/{r['post_id']} has no face "
                     "and its clip is gone, so it stays private (no longer scheduled)", "warn")


def release_scheduled(s, db) -> bool:
    """Posting as soon as ready: Shorts still waiting for a time slot (from before) go public now, one at a time."""
    from .schedule import can_post_now
    now = dt.datetime.now(dt.timezone.utc)
    rows = db.q("""SELECT p.clip_id, p.post_id, p.publish_at, c.creator, c.title FROM posts p JOIN clips c ON c.id=p.clip_id
                   WHERE p.platform='youtube' AND p.privacy='scheduled' AND p.publish_at > ? ORDER BY p.publish_at""",
                now.isoformat())
    for r in rows:
        # Judge the gap without counting this post's own future slot.
        db.x("UPDATE posts SET publish_at=NULL WHERE post_id=?", r["post_id"])
        wait = can_post_now(s, db, r["creator"])
        if wait:
            db.x("UPDATE posts SET publish_at=? WHERE post_id=?", r["publish_at"], r["post_id"])
            return False
        try:
            resp = google_auth.youtube(s).videos().update(part="status", body={"id": r["post_id"], "status": {
                "privacyStatus": "public", "selfDeclaredMadeForKids": False, "embeddable": True,
                "license": "youtube"}}).execute()
            ok = (resp.get("status") or {}).get("privacyStatus") == "public"
        except Exception as e:  # noqa: BLE001
            ok = False
            db.event("publish.error", r["clip_id"], f"couldn't make the scheduled Short public: {youtube.explain(e)}", "warn")
        if not ok:
            db.x("UPDATE posts SET publish_at=? WHERE post_id=?", r["publish_at"], r["post_id"])
            return False
        db.x("UPDATE posts SET privacy='public', publish_at=? WHERE post_id=?", now.isoformat(), r["post_id"])
        db.event("publish.youtube", r["clip_id"], f"https://youtube.com/shorts/{r['post_id']} (was waiting for a slot: "
                 f"public now) {r['title']}")
        return True
    return False


def finish_thumbnails(s, db, only: str | None = None, wait: float = 0) -> None:
    """Set custom covers on uploaded Shorts once YouTube has processed them. A cover problem never blocks posting."""
    pending = db.get("thumb_pending", {})
    for vid, item in list(pending.items()):
        if only and vid != only:
            continue
        try:
            result = youtube.set_thumbnail(s, vid, Path(item["path"]), wait=wait)
        except Exception as e:  # noqa: BLE001
            result = "error"
            db.event("publish.thumbnail", item["clip"], f"cover not set: {youtube.explain(e)}"[:300], "warn")
        if result == "pending":
            continue                                       # still processing: next run
        if result == "set":
            db.event("publish.thumbnail", item["clip"], f"custom cover set on https://youtube.com/shorts/{vid}")
        elif result == "not_allowed":
            db.event("publish.thumbnail", item["clip"], "YouTube won't take custom covers from this channel yet "
                     "(verify it at youtube.com/verify); YouTube picks a frame instead", "warn")
        pending.pop(vid, None)
        db.set("thumb_pending", pending)


def wanted_for_compilation(s, db, src) -> bool:
    """A big chat spike stays on disk (after its Short posts) until a compilation uses or passes over it, for at most
    compilation.keep_days."""
    if not s.c("compilation.enabled", True):
        return False
    import time
    meta = intake.twitch_meta(dict(src))
    m = meta.get("moment") or {}
    if not m or float(m.get("score") or 0) < float(s.c("compilation.min_chat_score", 30)):
        return False
    if db.get(f"compiled:{meta.get('id')}"):
        return False
    return time.time() - float(m.get("onset") or 0) < float(s.c("compilation.keep_days", 7)) * 86400


def free_posted(s, db) -> None:
    """Once a Twitch Short is on YouTube (and its cover is set), delete its video files from this machine: the
    clipper's clip and everything made from it. The clip's small .json stays, for credits, refresh and the
    same-moment check."""
    if not s.c("twitch_clips.delete_after_posting", True):
        return
    pending = {v.get("clip") for v in (db.get("thumb_pending", {}) or {}).values()}
    for src in db.q("SELECT id, media_path FROM sources WHERE kind='twitch' AND media_path IS NOT NULL"):
        if db.get(f"freed:{src['id']}"):
            continue
        clips = db.q("SELECT id, status FROM clips WHERE source_id=?", src["id"])
        if not any(c["status"] == "posted" for c in clips):
            continue
        if any(c["status"] in ("ready", "candidate") or c["id"] in pending for c in clips):
            continue                                        # still waiting to post, or the cover isn't set yet
        raw = Path(src["media_path"])
        freed = 0
        d = s.media_dir / intake.safe(src["id"])
        if d.exists():                                      # the Short's own files: never needed again
            freed += sum(f.stat().st_size for f in d.rglob("*") if f.is_file())
            shutil.rmtree(d, ignore_errors=True)
        if wanted_for_compilation(s, db, src):
            if freed:
                db.event("cleanup.posted", src["id"], f"deleted its Short's files ({freed / 1e6:.0f} MB); keeping "
                         "the clip for the compilation")
            continue
        for f in (raw, raw.with_suffix(".jpg")):
            if f.exists():
                freed += f.stat().st_size
                f.unlink()
        db.set(f"freed:{src['id']}", True)
        db.event("cleanup.posted", src["id"], f"on YouTube, so deleted its video files ({freed / 1e6:.0f} MB)")


def cleanup(s, db) -> None:
    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=s.c("keep_media_days", 7))
    for row in db.q("SELECT id, discovered_at FROM sources WHERE status IN ('done','skipped','error')"):
        if dt.datetime.fromisoformat(row["discovered_at"]) > cutoff:
            continue
        pending = db.one("SELECT 1 FROM clips WHERE source_id=? AND (status='ready' OR "
                         "(status='held' AND reasons='[\"spoiler_hold\"]'))", row["id"])
        d = s.media_dir / intake.safe(row["id"])
        if not pending and d.exists():
            shutil.rmtree(d, ignore_errors=True)
            db.event("cleanup.media", row["id"], "deleted downloaded and rendered files")


def summary(db) -> str:
    src = {r["status"]: r["n"] for r in db.q("SELECT status, COUNT(*) n FROM sources GROUP BY status")}
    clips = {r["status"]: r["n"] for r in db.q("SELECT status, COUNT(*) n FROM clips GROUP BY status")}
    return f"sources={src} clips={clips}"
