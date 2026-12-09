"""`python -m pipeline why`: every chat spike from the last N hours and what happened to it, from the clipper
noticing it to the Short on YouTube, plus whatever is stopping posts right now. Read-only."""
from __future__ import annotations

import datetime as dt
import json
import shutil
import sqlite3
import subprocess
import time
from pathlib import Path

from .db import DB
from .intake import is_gta6


def _local(s, iso_or_epoch) -> str:
    if isinstance(iso_or_epoch, (int, float)):
        t = dt.datetime.fromtimestamp(iso_or_epoch, dt.timezone.utc)
    else:
        t = dt.datetime.fromisoformat(str(iso_or_epoch))
    return t.astimezone().strftime("%a %H:%M")       # this machine's own clock


def _caps(s) -> str:
    cap, per = int(s.c("daily_cap", 6)), int(s.c("per_creator_daily_cap", 3))
    parts = ["no daily cap" if cap >= 999 else f"up to {cap} a day"]
    if per < 999:
        parts.append(f"{per} per streamer")
    return ", ".join(parts)


def _events(s, hours: float) -> list[dict]:
    since = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=hours)
    out = []
    if s.log_path.exists():
        for line in s.log_path.read_text(errors="replace").splitlines()[-20000:]:
            try:
                e = json.loads(line)
                if dt.datetime.fromisoformat(e["ts"]) >= since:
                    out.append(e)
            except (ValueError, KeyError):
                continue
    return out


def _short_status(s, db, sid: str, last_wait: dict) -> str:
    src = db.one("SELECT * FROM sources WHERE id=?", sid)
    if not src:
        return ""
    clips = db.q("SELECT * FROM clips WHERE source_id=? ORDER BY hook_score DESC", sid)
    if not clips:
        if src["status"] in ("new", "analyzed"):
            if src["error"]:
                return f"Short not made yet; try {src['attempts'] or 1} of 3 failed: {src['error']}"
            return "Short not made yet (next run, every 10 min)"
        if src["status"] == "error" or src["error"]:
            return f"Short FAILED: {src['error'] or src['status']}"
        note = db.get(f"note:{sid}") or {}
        return "no Short: " + ("; ".join(note.get("notes") or []) or src["status"])
    parts = []
    for c in clips:
        post = db.one("SELECT * FROM posts WHERE clip_id=? AND platform='youtube'", c["id"])
        reasons = ", ".join(json.loads(c["reasons"] or "[]"))
        if post:
            parts.append(f"ON YOUTUBE ({post['privacy']}) https://youtube.com/shorts/{post['post_id']}")
        elif c["status"] == "ready":
            parts.append("made, WAITING to post: " + (last_wait.get(c["id"]) or "goes up on the next run"))
        elif c["status"] == "held":
            parts.append(f"HELD: {reasons}")
        elif c["status"] == "failed":
            parts.append(f"FAILED: {reasons}")
        elif c["status"] == "candidate":
            parts.append("moment picked, Short being made")
        else:
            parts.append(c["status"])
    return " | ".join(parts)


def _intake_reason(s, db, meta: dict, root: Path) -> str:
    """Why the Shorts side never picked up a clip the clipper saved (mirrors intake.twitch_clips)."""
    clip = meta.get("clip") or {}
    if not clip.get("file") or not (root / clip["file"]).exists():
        return "clip file missing (deleted, or the cut failed)"
    c = s.creator_by_twitch(meta.get("channel", ""))
    if not c:
        return f"'{meta.get('channel')}' isn't in creators.yaml (add-streamer adds it)"
    if float((meta.get("moment") or {}).get("score", 0)) < float(s.c("twitch_clips.min_chat_score", 0)):
        return f"chat score under twitch_clips.min_chat_score ({s.c('twitch_clips.min_chat_score')})"
    stream = meta.get("stream") or {}
    title = f"{stream.get('category') or ''} | {stream.get('title') or ''}".strip(" |")
    if s.c("twitch_clips.gta6_only", True) and not is_gta6(s, c, title):
        return f"not GTA 6 (Twitch category: {stream.get('category') or 'unknown'})"
    return "not picked up yet (next run, every 10 min)"


def report(s, hours: float = 48) -> None:
    from .schedule import can_post_now
    db = DB(s.db_path)
    now = dt.datetime.now(dt.timezone.utc)
    root = Path(str(s.c("twitch_clips.clips_dir", "/var/lib/twitch-clipper/clips"))).expanduser()
    events = _events(s, hours)

    print("== Posting ==")
    try:
        repo = Path(__file__).resolve().parents[2]
        ver = subprocess.run(["git", "-C", str(repo), "log", "-1", "--format=%h (%cd)", "--date=format:%a %d %b %H:%M"],
                             capture_output=True, text=True, timeout=10).stdout.strip()
        print(f"  Code version on this machine: {ver or 'unknown'}")
    except Exception:  # noqa: BLE001
        pass
    print(f"  YouTube limits now: up to {s.c('daily_cap')} a day, {s.c('per_creator_daily_cap')} per streamer, "
          f"{s.c('min_gap_minutes')} min apart, chat score {s.c('twitch_clips.min_chat_score')}+ (biggest waiting first)")
    from . import jobs, learn
    print(learn.short_line(s, db))
    for line in jobs.lines(s, db)[-5:]:
        print(line)
    problems = []
    if s.mode != "live":
        problems.append(f"mode is {s.mode}: nothing is uploaded (config.yaml → mode: live)")
    if not s.c("posting_enabled", True):
        problems.append("posting_enabled is false in config.yaml")
    from .run import shorts_paused
    paused = shorts_paused(s)
    if paused:
        print(f"  YouTube Shorts PAUSED until {paused.astimezone():%a %d %b %H:%M} (this Mac's clock); Shorts still go "
              "to TikTok/Instagram if they're set up, and clips are still saved")
    blocked = db.get("public_blocked_until")
    if blocked and dt.datetime.fromisoformat(blocked) > now:
        problems.append(f"uploads PAUSED until {_local(s, blocked)}: YouTube kept an upload private")
    since = (now - dt.timedelta(hours=24)).isoformat()
    n24 = db.one("SELECT COUNT(*) n FROM posts WHERE platform='youtube' AND posted_at >= ?", since)["n"]
    print(f"  Shorts uploaded in the last 24 h: {n24}   ({_caps(s)}, {s.c('min_gap_minutes')} min apart)")
    wait = can_post_now(s, db, "")
    print("  Right now: " + ("a Short could go up" if not wait else f"waiting: {wait}"))
    free = shutil.disk_usage(s.data_dir).free / 1024 ** 3
    print(f"  Free disk: {free:.1f} GB" + ("   ← LOW: under 2 GB, no new clips or Shorts are made" if free < 2 else
                                           "   (low: free some space)" if free < 10 else ""))
    low = [e for e in events if e["kind"] == "run.low_disk"]
    if low:
        problems.append(f"{len(low)} Shorts run(s) skipped making Shorts for lack of disk space (last {_local(s, low[-1]['ts'])})")
    for e in events:
        if e["kind"] in ("publish.auth", "publish.wrong_channel", "publish.quota") or (
                e["kind"] == "publish.error" and not e.get("ref")):
            problems.append(f"{_local(s, e['ts'])} {e['kind']}: {e['msg']}")
    for p in problems[-6:]:
        print("  PROBLEM: " + p)
    if s.c("compilation.auto", False):
        from .compile import due
        ok, msg = due(s, db)
        posted = next((e for e in reversed(events) if e["kind"] == "publish.compilation"), None)
        from . import voice
        if s.c("compilation.narration", True) and not voice.available():
            print("  PROBLEM: the compilation narrator needs a Cartesia API key: add CARTESIA_API_KEY=... to "
                  "~/ClipBot/keys.env")
        print("  Compilation: " + ("due now (the compile loop makes it within 30 min)" if ok else msg)
              + (f"; last posted https://youtube.com/watch?v={posted['ref']}" if posted else ""))
    from .crosspost import status_lines
    for line in status_lines(s, db):
        print("  " + line)
    last_run = next((e for e in reversed(events) if e["kind"] == "run.end"), None)
    print("  Last Shorts run finished: " + (_local(s, last_run["ts"]) if last_run else
                                            f"none in the last {hours:g} h: the Shorts loop isn't running (start it)"))

    print("\n== Streamers right now (clipper) ==")
    st_path = root.parent / "status.json"
    try:
        st = json.loads(st_path.read_text())
        age = time.time() - st.get("updated", 0)
        if age > 180:
            print(f"  The clipper isn't running (last update {int(age // 60)} min ago): start it")
        chans = st.get("channels", [])
        live = [c for c in chans if c.get("live")]
        print(f"  {len(live)} of {len(chans)} live")
        for c in live:
            cr = s.creator_by_twitch(c["login"])
            gta = "GTA 6" if cr and is_gta6(s, cr, f"{c.get('category') or ''} | {c.get('title') or ''}") \
                else f"NOT GTA 6 ({c.get('category') or '?'}): its clips won't post"
            learn = "" if (c.get("learning_pct") or 0) >= 100 else f", still learning normal chat ({c['learning_pct']}%)"
            print(f"  {c['login']:<18} {gta}, chat {c.get('rate_now')}/s (normal {c.get('normal_rate')}, "
                  f"spike at {c.get('trigger_rate')}){learn}")
    except (OSError, ValueError):
        print(f"  no clipper status at {st_path}")

    print(f"\n== Chat spikes in the last {hours:g} h (newest first) ==")
    state = root.parent / "state.db"
    rows = []
    if state.exists():
        con = sqlite3.connect(f"file:{state}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        rows = con.execute("SELECT * FROM moments WHERE onset >= ? ORDER BY onset DESC",
                           (time.time() - hours * 3600,)).fetchall()
    else:
        print(f"  no clipper database at {state}")
    last_wait = {e["ref"]: e["msg"] for e in events if e["kind"] == "publish.waiting"}
    counts: dict[str, int] = {}
    max_age = float(s.c("twitch_clips.max_age_hours", 24)) * 3600
    for r in rows:
        name = Path(r["clip_path"]).stem if r["clip_path"] else r["channel"]
        head = f"  {_local(s, r['onset'])}  {name:<24} {r['peak_ratio'] or 0:>4.1f}x chat, score {r['score'] or 0:>3.0f}  "
        if r["status"] in ("skipped", "failed", "logged"):
            what = {"skipped": "not clipped", "failed": "clip FAILED", "logged": "not clipped (watch-only)"}[r["status"]]
            line = f"{what}: {r['reason'] or ''}".rstrip(": ")
            key = what
        elif r["status"] == "pending":
            line, key = "being cut now", "being cut"
        else:
            meta = json.loads(r["meta"] or "{}")
            sid = f"twitch:{meta.get('id') or r['id']}"
            line = _short_status(s, db, sid, last_wait)
            if not line:
                line = ("too old to post (over twitch_clips.max_age_hours)" if time.time() - r["onset"] > max_age
                        else _intake_reason(s, db, meta, root))
            key = line.split(":")[0].split(" (")[0].split(" https")[0]
        counts[key] = counts.get(key, 0) + 1
        print((head + line)[:300])
    if not rows and state.exists():
        print("  none: no streamer's chat spiked enough while they were live")
    print("\n== Totals ==")
    for k, n in sorted(counts.items(), key=lambda x: -x[1]):
        print(f"  {n:>3}  {k}")
    stored(s, db, root, last_wait)


def stored(s, db, root: Path, last_wait: dict | None = None) -> None:
    """Every clip and Short file on this machine."""
    print(f"\n== Stored clips (posted ones are deleted after posting; the rest after 3 days) ==")
    vids = sorted(root.glob("*/*/*.mp4"), key=lambda x: x.stat().st_mtime, reverse=True) if root.is_dir() else []
    per: dict[str, list] = {}
    for v in vids:
        per.setdefault(v.parts[-3], []).append(v)
    for ch, vs in sorted(per.items(), key=lambda x: -len(x[1])):
        size = sum(v.stat().st_size for v in vs) / 1e9
        print(f"  {ch:<18} {len(vs):>3} clips, {size:.1f} GB")
    print(f"  total: {len(vids)} clips, {sum(v.stat().st_size for v in vids) / 1e9:.1f} GB in {root}")
    print("\n  Newest 25 (use the name with post / repost / cover):")
    for v in vids[:25]:
        sid = f"twitch:{v.stem}"
        try:
            meta = json.loads(v.with_suffix(".json").read_text())
            sid = f"twitch:{meta.get('id') or v.stem}"
            m = meta.get("moment") or {}
            dur = (meta.get("clip") or {}).get("duration") or 0
            info = f"{float(m.get('peak_ratio') or 0):.1f}x chat, {float(dur):.0f}s"
        except (OSError, ValueError):
            info = ""
        when = _local(s, v.stat().st_mtime)
        short = _short_status(s, db, sid, last_wait or {}) or "no Short made from it"
        print(f"  {when}  {v.stem:<26} {info:<18} {short}"[:300])
    shorts = sorted(s.media_dir.glob("**/short.mp4")) if s.media_dir.exists() else []
    print(f"\n== Shorts made (kept {s.c('keep_media_days', 7)} days) ==")
    rows = db.q("SELECT c.id, c.title, c.status, c.reasons, c.created_at, p.post_id, p.privacy FROM clips c "
                "LEFT JOIN posts p ON p.clip_id=c.id AND p.platform='youtube' ORDER BY c.created_at DESC LIMIT 30")
    for r in rows:
        if r["post_id"]:
            what = f"on YouTube ({r['privacy']}) https://youtube.com/shorts/{r['post_id']}"
        else:
            label = {"ready": "made, waiting to post", "candidate": "being made", "held": "HELD", "failed": "FAILED"}
            what = label.get(r["status"], r["status"]) + (
                f": {', '.join(json.loads(r['reasons'] or '[]'))}" if r["reasons"] not in (None, "[]") else "")
        print(f"  {_local(s, r['created_at'])}  {(r['title'] or '')[:46]:<46}  {what}"[:300])
    if not rows:
        print("  none yet")
    print(f"  ({len(shorts)} Short video files on disk in {s.media_dir})")


def queue(s) -> None:
    """What has posted lately and what posts next, in order, with rough times (this machine's clock)."""
    from . import edit
    from .schedule import booked
    db = DB(s.db_path)
    now = dt.datetime.now(dt.timezone.utc)
    gap = dt.timedelta(minutes=float(s.c("min_gap_minutes", 90)))
    cap, per = int(s.c("daily_cap", 6)), int(s.c("per_creator_daily_cap", 3))

    from . import intake
    from .run import big_enough

    def _score(source_id: str) -> str:
        src = db.one("SELECT * FROM sources WHERE id=?", source_id)
        m = (intake.twitch_meta(dict(src)).get("moment") or {}) if src else {}
        return f"score {float(m['score']):.0f}" if m.get("score") is not None else "by hand"

    def name(source_id: str) -> str:
        src = db.one("SELECT media_path FROM sources WHERE id=?", source_id)
        return Path(src["media_path"]).stem if src and src["media_path"] else source_id

    print("== Posted in the last 12 hours ==")
    rows = db.q("""SELECT p.post_id, p.privacy, p.publish_at, p.posted_at, c.title, c.source_id, c.id AS clip_id
                   FROM posts p
                   JOIN clips c ON c.id = p.clip_id WHERE p.platform='youtube' AND p.posted_at >= ?
                   ORDER BY p.posted_at""", (now - dt.timedelta(hours=12)).isoformat())
    for r in rows:
        when = r["publish_at"] or r["posted_at"]
        state = "" if r["privacy"] == "public" else f"  [{r['privacy']}]"
        if str(r["source_id"]).startswith("twitch:") and not db.get(f"bubble:{r['clip_id']}"):
            state += "  [NO FACE]"
        print(f"  {_local(s, when)}  {name(r['source_id']):<26} {_score(r['source_id']):>9}  "
              f"https://youtube.com/shorts/{r['post_id']}  "
              f"{(r['title'] or '')[:50]}{state}"[:240])
    if not rows:
        print("  none")

    # Same order as the runs post in: Shorts still waiting for an old time slot first, then best first.
    waiting = [dict(r, kind="scheduled") for r in db.q(
        """SELECT p.clip_id AS id, c.title, c.creator, c.source_id, c.hook_score FROM posts p
           JOIN clips c ON c.id = p.clip_id WHERE p.platform='youtube' AND p.privacy='scheduled' AND p.publish_at > ?
           ORDER BY p.publish_at""", now.isoformat())]
    waiting += [dict(r, kind="ready") for r in db.q(
        """SELECT id, title, creator, source_id, hook_score FROM clips WHERE status='ready'
           AND id NOT IN (SELECT clip_id FROM posts WHERE platform='youtube') ORDER BY hook_score DESC, created_at""")]
    from . import learn
    from .run import chat_score
    favour = learn.weights(s, db)
    waiting = [w for w in waiting if w["kind"] == "scheduled"] + sorted(
        (w for w in waiting if w["kind"] == "ready"),
        key=lambda w: -learn.rank(s, db, w["creator"],
                                  chat_score(s, db.one("SELECT * FROM sources WHERE id=?", w["source_id"])), favour))
    # Only posts already up count: the only future bookings are old time slots, which go public now instead.
    taken = [(t, c) for t, c in booked(db) if t <= now]
    past = [t for t, _ in taken]
    slot = max(now, max(past) + gap) if past else now
    from .schedule import window_start
    win = float(s.c("post_window_minutes", 0) or 0)

    def free_window(t):
        # first moment at or after t in a window that has no post yet
        while win > 0:
            start = window_start(s, t)
            end = start + dt.timedelta(minutes=win)
            if not any(start <= x.astimezone(s.tz) < end for x, _ in taken):
                return max(t, start.astimezone(dt.timezone.utc))
            t = end.astimezone(dt.timezone.utc)
        return t
    slot = free_window(slot)
    pace = f"one per {win / 60:.1f}-hour window, biggest chat spike first" if win > 0 else \
        f"one every {s.c('min_gap_minutes')} min"
    limit = f", up to {cap} a day" if cap < 999 else ""
    print(f"\n== Up next ({len(waiting)} waiting; {pace}{limit}; checked every 10 min) ==")
    if win > 0:
        print("  (a bigger spike that comes in before a window opens goes ahead of these)")
    later: list[str] = []
    for w in waiting:
        while True:
            day = slot.astimezone(s.tz).date()
            today = [c for t, c in taken if t.astimezone(s.tz).date() == day]
            if len(today) < cap:
                break
            midnight = dt.datetime.combine(day + dt.timedelta(days=1), dt.time(0, 1), s.tz)
            slot = midnight.astimezone(dt.timezone.utc)                  # daily limit reached: next day
        src_row = db.one("SELECT * FROM sources WHERE id=?", w["source_id"])
        if not big_enough(s, src_row):
            what = "stays private" if w["kind"] == "scheduled" else "won't post"
            later.append(f"  held       {name(w['source_id']):<26} {_score(w['source_id']):>9}  chat spike under "
                         f"{s.c('twitch_clips.min_chat_score')}: {what}")
            continue
        if sum(1 for c in today if c == w["creator"]) >= per:
            later.append(f"  later      {name(w['source_id']):<26} {w['creator']} already has {per} today")
            continue
        note = ""
        if w["kind"] == "scheduled":
            note = ("  [uploaded earlier, still private: goes public]" if db.get(f"bubble:{w['id']}") else
                    "  [uploaded earlier without a face: deleted and re-made with the face]")
        elif db.get(f"layout:{w['id']}") != edit.LAYOUT_VERSION or not db.get(f"bubble:{w['id']}"):
            note = "  [re-made with the face first]"
        else:
            note = "  [face ✓]"
        boost = favour.get(w["creator"], 1.0)
        print(f"  ~{_local(s, slot.isoformat())}  {name(w['source_id']):<26} {_score(w['source_id']):>9}"
              f"{f' x{boost:.1f}' if abs(boost - 1) > 0.04 else '':<5}  {(w['title'] or '')[:50]}{note}"[:240])
        taken.append((slot, w["creator"]))
        slot = free_window(slot + gap)
    for line in later:
        print(line)
    if not waiting:
        print("  nothing made and waiting right now")

    print("\n== Being made now (they join the line when ready) ==")
    rows = db.q("SELECT id, status, error, attempts FROM sources WHERE kind='twitch' AND status IN ('new','analyzed') "
                "ORDER BY published_at DESC")
    for r in rows:
        what = f"last try failed ({r['attempts'] or 1} of 3): {r['error']}" if r["error"] else "next run (every 10 min)"
        print(f"  {name(r['id']):<26} {what}"[:240])
    if not rows:
        print("  none")
    reset = dt.datetime.combine(now.astimezone(s.tz).date() + dt.timedelta(days=1), dt.time(0, 0), s.tz)
    if cap < 999 or per < 999:
        print(f"\nDaily limits ({_caps(s)}) reset at {_local(s, reset.isoformat())} on this Mac's clock.")
    else:
        print("\nNo daily limit: everything posts, one at a time, as fast as the spacing allows.")


def _ranks(xs: list[float]) -> list[float]:
    order = sorted(range(len(xs)), key=lambda i: xs[i])
    ranks = [0.0] * len(xs)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and xs[order[j + 1]] == xs[order[i]]:
            j += 1
        for k in range(i, j + 1):
            ranks[order[k]] = (i + j) / 2 + 1                     # ties share their average rank
        i = j + 1
    return ranks


def spearman(xs: list[float], ys: list[float]) -> float | None:
    """Rank correlation: 1 = the higher x, the higher y every time; 0 = no link; -1 = the opposite."""
    if len(xs) < 3:
        return None
    rx, ry = _ranks(xs), _ranks(ys)
    mx, my = sum(rx) / len(rx), sum(ry) / len(ry)
    cov = sum((a - mx) * (b - my) for a, b in zip(rx, ry))
    vx, vy = sum((a - mx) ** 2 for a in rx), sum((b - my) ** 2 for b in ry)
    return cov / (vx * vy) ** 0.5 if vx and vy else None


def stats(s) -> None:
    """Views and likes of every Short on YouTube next to the chat score of its moment, and whether they go together."""
    from statistics import median

    from . import google_auth, intake
    db = DB(s.db_path)
    rows = [dict(r) for r in db.q(
        """SELECT p.post_id, p.privacy, p.posted_at, p.publish_at, c.id AS clip_id, c.title, c.creator, c.start, c.end,
                  c.source_id FROM posts p JOIN clips c ON c.id = p.clip_id
           WHERE p.platform='youtube' AND p.post_id IS NOT NULL ORDER BY p.posted_at""")]
    if not rows:
        print("No Shorts on YouTube yet.")
        return
    yt = google_auth.youtube(s)
    info: dict[str, dict] = {}
    ids = [r["post_id"] for r in rows]
    for i in range(0, len(ids), 50):
        resp = yt.videos().list(part="statistics,status", id=",".join(ids[i:i + 50])).execute()
        for v in resp.get("items", []):
            info[v["id"]] = v
    now = dt.datetime.now(dt.timezone.utc)
    table = []
    for r in rows:
        src = db.one("SELECT * FROM sources WHERE id=?", r["source_id"])
        meta = intake.twitch_meta(dict(src)) if src else {}
        m = meta.get("moment") or {}
        v = info.get(r["post_id"])
        st = (v or {}).get("statistics") or {}
        when = dt.datetime.fromisoformat(r["publish_at"] or r["posted_at"])
        name = Path(src["media_path"]).stem if src and src["media_path"] else r["clip_id"]
        table.append({
            "when": when, "name": name, "score": m.get("score"), "ratio": m.get("peak_ratio"),
            "views": int(st.get("viewCount", 0)) if v else None, "likes": int(st.get("likeCount", 0)) if v else None,
            "privacy": ((v or {}).get("status") or {}).get("privacyStatus") or ("deleted" if not v else "?"),
            "age_h": max((now - when).total_seconds() / 3600, 0.1), "len": float(r["end"]) - float(r["start"]),
            "face": bool(db.get(f"bubble:{r['clip_id']}")), "post_id": r["post_id"],
            "narrated": bool(db.get(f"narrated:{r['clip_id']}")),
        })
    table.sort(key=lambda t: t["when"])
    print(f"== Every Short on YouTube ({len(table)}), oldest first ==")
    print(f"  {'posted':<10} {'clip':<28} {'score':>5} {'chat':>5} {'views':>7} {'likes':>5} {'age':>5} {'len':>4}  notes")
    for t in table:
        notes = []
        if t["privacy"] != "public":
            notes.append(t["privacy"])
        if not t["face"]:
            notes.append("no face")
        if t["narrated"]:
            notes.append("NARRATED")
        print(f"  {_local(s, t['when'].isoformat()):<10} {t['name'][:28]:<28} "
              f"{'-' if t['score'] is None else f"{float(t['score']):.0f}":>5} "
              f"{'-' if not t['ratio'] else f"{float(t['ratio']):.1f}x":>5} "
              f"{'-' if t['views'] is None else t['views']:>7} {'-' if t['likes'] is None else t['likes']:>5} "
              f"{t['age_h']:>4.0f}h {t['len']:>3.0f}s  {', '.join(notes)}")
    from . import learn
    print("\n== Streamers: how their Shorts do (decides who posts first) ==")
    try:
        lt = learn.refresh(s, DB(s.db_path, s.log_path), force=True)
        for line in learn.lines(s, db, lt) if lt is not None else ["  off (learn.enabled: false)"]:
            print(line)
    except Exception as e:  # noqa: BLE001
        print(f"  couldn't work it out: {type(e).__name__}: {e}")
    scored = [t for t in table if t["score"] is not None and t["views"] is not None and t["privacy"] == "public"]
    print("\n== Views by chat score (public Shorts from chat spikes) ==")
    for lo, hi, label in ((0, 20, "under 20"), (20, 30, "20-29"), (30, 999, "30 and up")):
        group = [t for t in scored if lo <= float(t["score"]) < hi]
        if group:
            print(f"  {label:<10} {len(group):>3} Shorts   median {median(t['views'] for t in group):>7.0f} views   "
                  f"median {median(t['views'] / t['age_h'] for t in group):>6.1f} views/hour")
    narrated = [t for t in table if t["narrated"] and t["views"] is not None and t["privacy"] == "public"]
    if narrated:
        newest = min(t["when"] for t in narrated)
        others = [t for t in table if not t["narrated"] and t["views"] is not None and t["privacy"] == "public"
                  and t["when"] >= newest - dt.timedelta(hours=12)]
        print("\n== Narrator experiment: narrated Shorts vs the others posted around the same time ==")
        for label, group in (("narrated", narrated), ("not narrated", others)):
            if group:
                print(f"  {label:<13} {len(group):>3} Shorts   median {median(t['views'] for t in group):>7.0f} views   "
                      f"median {median(t['views'] / t['age_h'] for t in group):>6.1f} views/hour")
    r_views = spearman([float(t["score"]) for t in scored], [float(t["views"]) for t in scored])
    r_rate = spearman([float(t["score"]) for t in scored], [t["views"] / t["age_h"] for t in scored])
    if r_views is None:
        print("  Not enough public Shorts with a chat score yet to compare (need 3 or more).")
        return
    print(f"\n  Chat score vs views:          {r_views:+.2f}")
    print(f"  Chat score vs views per hour: {r_rate:+.2f}   (allows for older Shorts having had longer)")
    weak = min(2 / len(scored) ** 0.5, 1.0)
    print("  (+1 = bigger chat spikes always got more views, 0 = no link, -1 = the opposite."
          f" With {len(scored)} Shorts, only values beyond ±{weak:.2f} mean much; more Shorts make this clearer.)")
