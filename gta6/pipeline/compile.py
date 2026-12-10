"""Long-form compilation: the funniest chat-spike moments across GTA 6 streamers in one 16:9 video (up to ~10 min).

Candidates are the clipper's clips with big chat spikes from the last couple of days. Each starts from the part already
chosen for its Short, or else the stretch chat reacted to. Claude can't watch them, but reads each moment's transcript
and what chat typed, keeps only the genuinely great ones (quality over length), orders them, and writes the title,
chapters and description. Every moment keeps the stream as it was (the streamer's own camera included) with a name tag
crediting them; an intro and outro card frame it. `compile` builds it for a look; `compile --post` also uploads it.
"""
from __future__ import annotations

import datetime as dt
import json
import shutil
import subprocess
import sys
import textwrap
import time
from pathlib import Path

from . import chatoverlay, intake, llm, moments
from .db import DB
from .media import extract_wav, probe, run
from .publish import base
from .settings import FONTS_DIR
from .transcribe import transcribe

W, H = 1920, 1080
PINK = "0xFF2D87"
ENC = ["-c:v", "libx264", "-profile:v", "high", "-pix_fmt", "yuv420p", "-r", "30", "-video_track_timescale", "30000",
       "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2"]

SCHEMA = {
    "type": "object",
    "properties": {
        "picks": {"type": "array", "items": {
            "type": "object",
            "properties": {"id": {"type": "string"}, "rating": {"type": "integer"}, "start": {"type": "number"},
                           "end": {"type": "number"}, "chapter": {"type": "string"}, "narration": {"type": "string"}},
            "required": ["id", "rating", "start", "end", "chapter", "narration"], "additionalProperties": False}},
        "title": {"type": "string"},
        "description_intro": {"type": "string"},
        "thumbnail_text": {"type": "string"},
        "intro_narration": {"type": "string"},
        "outro_narration": {"type": "string"},
    },
    "required": ["picks", "title", "description_intro", "thumbnail_text", "intro_narration", "outro_narration"],
    "additionalProperties": False,
}


def _esc(p: Path) -> str:
    return str(p).replace("\\", "\\\\").replace(":", "\\:").replace("'", "\\'")


def _audio_seconds(path: Path) -> float:
    out = run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)]).stdout
    return float(out.strip() or 0)


def _say(msg: str) -> None:
    print(msg, flush=True)


# --- candidates -------------------------------------------------------------------------------------------------
def candidates(s, db, hours: float) -> list[dict]:
    root = Path(str(s.c("twitch_clips.clips_dir", "/var/lib/twitch-clipper/clips"))).expanduser()
    bar = float(s.c("compilation.min_chat_score", 30))
    cutoff = time.time() - hours * 3600
    found = []
    for mp in root.glob("*/*/*.json"):
        try:
            meta = json.loads(mp.read_text())
        except (OSError, json.JSONDecodeError):
            continue
        m = meta.get("moment") or {}
        video = mp.with_suffix(".mp4")
        if not m or not video.exists() or float(m.get("score") or 0) < bar or float(m.get("onset") or 0) < cutoff:
            continue
        if db.get(f"compiled:{meta['id']}"):
            continue                                            # already in an earlier compilation
        creator = s.creator_by_twitch(meta.get("channel", ""))
        if not creator:
            continue
        stream = meta.get("stream") or {}
        if s.c("twitch_clips.gta6_only", True) and not intake.is_gta6(
                s, creator, f"{stream.get('category') or ''} | {stream.get('title') or ''}"):
            continue
        dur = probe(video)["duration"]
        source = {"kind": "twitch", "media_path": str(video)}
        row = db.one("SELECT start, end, title FROM clips WHERE source_id=? AND status IN ('posted','ready') "
                     "ORDER BY status='posted' DESC LIMIT 1", f"twitch:{meta['id']}")
        if row:
            a, b, title = float(row["start"]), float(row["end"]), row["title"] or ""
        else:
            chat = moments.twitch_chat_context(meta)
            if not chat:
                continue
            a = max(0.0, float(chat["onset"]) - 6)
            b = min(dur, max(float(chat["end"]) + 2, a + 15), a + 45)
            title = ""
        where, link = base.platform(creator, source)
        found.append({"id": meta["id"], "channel": meta["channel"], "name": base.display_name(creator, source),
                      "where": where, "link": link, "score": float(m["score"]), "ratio": m.get("peak_ratio"),
                      "onset": float(m["onset"]), "video": video, "duration": dur, "start": a, "end": min(b, dur),
                      "title": title, "meta": meta})
    found.sort(key=lambda c: -c["score"])
    kept: list[dict] = []
    for c in found:                                            # one moment clipped twice: keep the bigger
        if any(k["channel"] == c["channel"] and abs(k["onset"] - c["onset"]) < 60 for k in kept):
            continue
        kept.append(c)
    return kept[: int(s.c("compilation.max_candidates", 30))]


def _words(s, c: dict) -> list[dict]:
    """Transcript of the moment's window (and 10 s either side), in seconds into its clip. Cached."""
    d = s.data_dir / "compile_cache" / intake.safe(c["id"])
    d.mkdir(parents=True, exist_ok=True)
    a = max(0.0, c["start"] - 10)
    wav = d / "audio.wav"
    if not wav.exists():
        extract_wav(c["video"], wav, a, (c["end"] + 10) - a)
    tr = transcribe(s, wav, d / "transcript.json")
    return [{**w, "start": w["start"] + a, "end": w["end"] + a} for w in tr.get("words", [])]


def _chat_lines(c: dict, limit: int = 25) -> list[str]:
    msgs = chatoverlay.from_meta(c["meta"], c["start"], c["end"])
    return [f"{u}: {t}" for _, u, t in msgs[:limit]]


# --- choosing ---------------------------------------------------------------------------------------------------
def choose(s, cands: list[dict], minutes: float, min_rating: int) -> dict:
    target = minutes * 60
    if s.fake_llm:                                              # offline stand-in: biggest spikes first
        picks, total = [], 0.0
        for c in cands:
            d = c["end"] - c["start"]
            if total + d <= target + 30:
                picks.append({"id": c["id"], "rating": 8, "start": c["start"], "end": c["end"],
                              "chapter": f"{c['name']} loses it",
                              "narration": f"{c['name']} thought this would go smoothly. It did not."})
                total += d
        plan = {"picks": picks, "title": "Top {count} Funniest GTA 6 Streamer Moments", "thumbnail_text": "GTA 6 CHAOS",
                "description_intro": "Test compilation from the offline dry run.",
                "intro_narration": "These are the funniest GTA 6 streamer moments so far. Let's get into it.",
                "outro_narration": "That's the list. Subscribe for new GTA 6 moments every day."}
    else:
        blocks = []
        for c in cands:
            words = _words(s, c)
            said = " ".join(f"[{w['start']:.0f}] {w['word'].strip()}" if i % 12 == 0 else w["word"].strip()
                            for i, w in enumerate(words)) or "(no speech)"
            chat = "\n".join(_chat_lines(c)) or "(no chat saved)"
            blocks.append(f"### id: {c['id']}\nStreamer: {c['name']} ({c['where']})\nChat score: {c['score']:.0f}"
                          f" (chat {c['ratio']}x normal)\nWindow: {c['start']:.1f}-{c['end']:.1f} s of a "
                          f"{c['duration']:.0f} s clip" + (f"\nIts Short was titled: {c['title']}" if c['title'] else "")
                          + f"\nTranscript (seconds into the clip):\n{said}\nChat:\n{chat}")
        user = (f"Target: about {minutes:g} minutes ({target:.0f} s) of moments in total. Return every moment rated "
                f"{min_rating}+ even past the target (extras are kept for the next compilation); never weaker ones. "
                f"{len(cands)} candidates:\n\n" + "\n\n".join(blocks))
        plan = llm.structured(s, system=llm.prompt("compilation"), content=user, schema=SCHEMA,
                              effort=s.c("llm.effort_moments", "high"))
    by_id = {c["id"]: c for c in cands}
    picks, seen, total = [], set(), 0.0
    for p in plan.get("picks") or []:
        c = by_id.get(p.get("id"))
        if not c or p["id"] in seen or int(p.get("rating") or 0) < min_rating:
            continue
        a = min(max(float(p["start"]), max(0.0, c["start"] - 10)), c["duration"] - 6)
        b = max(min(float(p["end"]), min(c["duration"], c["end"] + 10)), a + 6)
        if b - a > 75:
            b = a + 75
        seen.add(p["id"])
        picks.append({**p, "start": round(a, 2), "end": round(b, 2), "c": c})
        total += b - a
    # Quality first: if Claude went well over, drop the lowest-rated until it fits (never pad the other way).
    spare = []
    while picks and total > target + 90:
        worst = min(picks, key=lambda p: (p["rating"], p["c"]["score"]))
        picks.remove(worst)
        spare.append(worst["id"])                               # good, just didn't fit: kept for the next one
        total -= worst["end"] - worst["start"]
    plan["picks"] = picks
    plan["spare"] = spare
    plan["rejected"] = [c["id"] for c in cands if c["id"] not in seen]   # Claude left them out or rated them low
    return plan


# --- rendering --------------------------------------------------------------------------------------------------
def _segment(p: dict, out: Path, preset: str) -> Path:
    c = p["c"]
    a, d = p["start"], p["end"] - p["start"]
    tag = out.with_suffix(".tag.txt")
    tag.write_text(f"{c['name']}   ·   {c['link'].replace('https://', '').replace('www.', '')}", encoding="utf-8")
    shown = "if(lt(t,0.3),0,if(lt(t,0.7),(t-0.3)/0.4,if(lt(t,5.5),1,if(lt(t,6),(6-t)/0.5,0))))"
    vf = (f"scale={W}:{H}:force_original_aspect_ratio=decrease,pad={W}:{H}:(ow-iw)/2:(oh-ih)/2:black,fps=30,"
          f"format=yuv420p,drawtext=fontfile='{_esc(FONTS_DIR / 'Inter-ExtraBold.otf')}':textfile='{_esc(tag)}':"
          f"fontsize=40:fontcolor=white:box=1:boxcolor={PINK}:boxborderw=16:x=(w-text_w)/2:y=36:alpha='{shown}',"
          f"fade=t=in:st=0:d=0.25,fade=t=out:st={max(d - 0.3, 0):.2f}:d=0.3")
    af = (f"loudnorm=I=-14:TP=-1.5:LRA=11,aresample=48000,afade=t=in:d=0.15,"
          f"afade=t=out:st={max(d - 0.3, 0):.2f}:d=0.3")
    run(["ffmpeg", "-y", "-v", "error", "-ss", f"{a:.3f}", "-t", f"{d:.3f}", "-i", str(c["video"]), "-vf", vf,
         "-af", af, "-map", "0:v:0", "-map", "0:a:0", "-preset", preset, "-crf", "20", *ENC, str(out)], timeout=1800)
    return out


def _card(frame_from: dict, at: float, lines: list[tuple[str, int, str]], seconds: float, out: Path, preset: str,
          voice: Path | None = None):
    """A title card: a blurred frame from a moment, with lines of (text, size, font) centred on it, and the narrator
    reading over it (the card lasts as long as the line, plus a beat)."""
    if voice is not None:
        seconds = max(seconds, _audio_seconds(voice) + 0.9)
    still = out.with_suffix(".png")
    run(["ffmpeg", "-y", "-v", "error", "-ss", f"{at:.2f}", "-i", str(frame_from["video"]), "-frames:v", "1",
         str(still)], timeout=120)
    draw, y = [], 0
    total = sum(int(size * 1.35) for _, size, _ in lines)
    for i, (text, size, font) in enumerate(lines):
        tf = out.with_suffix(f".{i}.txt")
        tf.write_text(text, encoding="utf-8")
        top = f"(h-{total})/2+{y}"
        box = f":box=1:boxcolor={PINK}:boxborderw=22" if i == 0 else ""
        draw.append(f"drawtext=fontfile='{_esc(FONTS_DIR / font)}':textfile='{_esc(tf)}':fontsize={size}:"
                    f"fontcolor=white:x=(w-text_w)/2:y={top}{box}")
        y += int(size * 1.35)
    vf = (f"scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},boxblur=24:2,eq=brightness=-0.18,"
          + ",".join(draw) + f",fade=t=in:st=0:d=0.3,fade=t=out:st={seconds - 0.3:.2f}:d=0.3,format=yuv420p")
    if voice is None:
        audio_in, af = ["-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo"], ["-map", "1:a"]
    else:
        audio_in = ["-i", str(voice)]
        af = ["-filter:a", "aresample=48000,pan=stereo|c0=c0|c1=c0,loudnorm=I=-14:TP=-1.5:LRA=11,"
                           "adelay=300|300,apad", "-map", "1:a"]
    run(["ffmpeg", "-y", "-v", "error", "-loop", "1", "-framerate", "30", "-i", str(still), *audio_in,
         "-vf", vf, "-t", f"{seconds:.2f}", "-map", "0:v", *af,
         "-preset", preset, "-crf", "20", *ENC, str(out)], timeout=600)
    return out


def _thumbnail(s, p: dict, text: str, out: Path) -> Path:
    """1280x720 cover: the moment's frame, the streamer's face big in a round bubble on the right (when their camera
    is found), and the text on the left, clear of the face."""
    from . import edit, faces
    c = p["c"]
    at = min(max(p["start"] + (p["end"] - p["start"]) * 0.4, 0), c["duration"] - 0.5)
    lines = textwrap.wrap(text.upper(), 10)[:3] or ["GTA 6"]
    tf = out.with_suffix(".txt")
    tf.write_text("\n".join(lines), encoding="utf-8")
    words = (f"drawtext=fontfile='{_esc(FONTS_DIR / 'Inter-Black.otf')}':textfile='{_esc(tf)}':fontsize=96:"
             f"fontcolor=white:line_spacing=12:box=1:boxcolor={PINK}:boxborderw=26:x=56:y=(h-text_h)/2")
    bg = "scale=1280:720:force_original_aspect_ratio=increase,crop=1280:720,eq=saturation=1.25:contrast=1.08"
    box = faces.detect(c["video"], p["start"], p["end"]) if faces.available() else None
    if not box:
        run(["ffmpeg", "-y", "-v", "error", "-ss", f"{at:.2f}", "-i", str(c["video"]), "-frames:v", "1",
             "-vf", f"{bg},{words}", "-q:v", "2", str(out)], timeout=120)
        return out
    ring, mask = edit.bubble_assets(s)
    info = probe(c["video"])
    x, y, w, h = box
    side = int(min(info["width"] * w, info["height"] * h)) // 2 * 2
    cx = int(min(max(info["width"] * (x + w / 2) - side / 2, 0), info["width"] - side))
    cy = int(min(max(info["height"] * (y + h / 2) - side / 2, 0), info["height"] - side))
    big = 440                                                  # bubble size on the cover
    graph = (f"[0:v]split=2[a][b];[a]{bg},boxblur=2:1[bg];"
             f"[b]crop={side}:{side}:{cx}:{cy},scale={big}:{big}:flags=lanczos,format=rgba[f];"
             f"[2:v]format=gray,scale={big}:{big}[m];[f][m]alphamerge[fm];"
             f"[1:v]format=rgba,scale={big + 2 * edit.RING * big // edit.BUBBLE}:-1[r];"
             f"[r][fm]overlay={edit.RING * big // edit.BUBBLE}:{edit.RING * big // edit.BUBBLE}[bub];"
             f"[bg][bub]overlay=W-w-48:(H-h)/2,{words}")
    run(["ffmpeg", "-y", "-v", "error", "-ss", f"{at:.2f}", "-i", str(c["video"]), "-i", str(ring), "-i", str(mask),
         "-frames:v", "1", "-filter_complex", graph, "-q:v", "2", str(out)], timeout=120)
    return out


def _stamp(sec: float) -> str:
    sec = int(sec)
    return f"{sec // 3600}:{sec % 3600 // 60:02d}:{sec % 60:02d}" if sec >= 3600 else f"{sec // 60}:{sec % 60:02d}"


def description(s, plan: dict, chapters: list[tuple[float, str]]) -> str:
    seen, credits, tags = set(), [], ["#GTA6", "#GTAVI", "#GTA6Funny", "#GTA6Moments", "#GrandTheftAuto6"]
    for p in plan["picks"]:
        c = p["c"]
        if c["channel"] in seen:
            continue
        seen.add(c["channel"])
        credits.append(f"• {c['name']} → {c['link']}")
        tags.append(base._tag(c["name"]))
    handle = s.c("youtube.channel_handle", "")
    text = (f"{plan.get('description_intro', '').strip()}\n\n"
            f"🎮 Streamers in this video (go follow them):\n" + "\n".join(credits) + "\n\n"
            f"⏱️ Chapters\n" + "\n".join(f"{_stamp(t)} {name}" for t, name in chapters) + "\n\n"
            f"🔔 New GTA 6 moments every day → subscribe {handle}\n"
            "Clipped with permission. Fan channel, not affiliated with Rockstar Games.\n\n"
            + " ".join(dict.fromkeys(tags[:15])))
    return base.strip_angle(text)[:4900]


def build(s, db, hours: float, minutes: float, min_rating: int, min_minutes: float = 0) -> Path | None:
    out_root = s.data_dir / "compilations"
    out_root.mkdir(parents=True, exist_ok=True)
    for old in out_root.iterdir():                              # finished ones older than 3 days
        if old.is_dir() and time.time() - old.stat().st_mtime > 3 * 86400:
            shutil.rmtree(old, ignore_errors=True)
    narrate = bool(s.c("compilation.narration", True))
    if narrate:
        from . import voice
        if not voice.available():
            narrate = False                                     # still make it, just without the narrator
            _say("No Cartesia key (the CARTESIA_API_KEY secret), so this compilation has no narrator.")
    _say(f"Finding the biggest chat spikes from the last {hours:g} hours...")
    cands = candidates(s, db, hours)
    if len(cands) < 3:
        _say(f"Only {len(cands)} big moment(s) available (chat score {s.c('compilation.min_chat_score', 30)}+, "
             "not used before): not enough for a compilation yet.")
        return None
    _say(f"{len(cands)} candidates from {len({c['channel'] for c in cands})} streamers. "
         "Reading what was said and asking Claude which are genuinely great (a few minutes)...")
    plan = choose(s, cands, minutes, min_rating)
    picks = plan["picks"]
    if len(picks) < 3:
        _say(f"Only {len(picks)} moment(s) rated {min_rating}+: not enough for a good compilation yet.")
        return None
    total = sum(p["end"] - p["start"] for p in picks)
    _say(f"Kept {len(picks)} moments ({total / 60:.1f} min) from {len({p['c']['channel'] for p in picks})} streamers:")
    for p in picks:
        _say(f"  {p['rating']:>2}/10  {p['c']['name']:<16} {p['end'] - p['start']:>4.0f}s  {p['chapter']}")
    if total < min_minutes * 60:
        _say(f"That's under {min_minutes:g} minutes of great moments: not enough for a good compilation yet.")
        return None
    d = out_root / dt.datetime.now().strftime("%Y%m%d-%H%M")
    d.mkdir(parents=True, exist_ok=True)
    preset = s.c("compilation.preset", "medium")
    _say("Rendering (about as long as the video itself)...")
    first, last = picks[0], picks[-1]
    say = (lambda text: voice.speak(s, text)) if narrate else (lambda text: None)   # noqa: E731
    headline = (plan.get("thumbnail_text") or "GTA 6 CHAOS").upper()
    intro_voice = say(plan["intro_narration"]) if plan.get("intro_narration") else None
    parts = [_card(first["c"], first["start"] + 1, [(headline, 110, "Inter-Black.otf"),
                                                     ("GTA VI PRO MAX", 44, "Inter-ExtraBold.otf")],
                   3.0, d / "00_intro.mp4", preset, intro_voice)]
    chapters: list[tuple[float, str]] = []
    t = probe(parts[0])["duration"]
    n = len(picks)
    for i, p in enumerate(picks, 1):
        num = n - i + 1                                         # countdown: the last one is number 1
        label = f"#{num} {p['chapter']}"
        if not chapters:
            chapters.append((0.0, label))                       # first chapter starts at 0:00 (covers the intro)
        elif t - chapters[-1][0] >= 10:
            chapters.append((t, label))
        else:                                                   # previous chapter too short (YouTube needs 10 s)
            chapters[-1] = (chapters[-1][0], f"{chapters[-1][1]} / {label}")
        line = f"Number {num}. {p.get('narration') or p['chapter']}"
        card = _card(p["c"], p["start"] + 0.5, [(f"#{num}", 190, "Inter-Black.otf"), (p["chapter"], 72, "Inter-ExtraBold.otf"),
                                                (p["c"]["name"], 44, "Inter-ExtraBold.otf")],
                     2.5, d / f"{i:02d}_card.mp4", preset, say(line))
        seg = _segment(p, d / f"{i:02d}.mp4", preset)
        parts += [card, seg]
        t += probe(card)["duration"] + probe(seg)["duration"]
        _say(f"  {i}/{n} done")
    handle = s.c("youtube.channel_handle", "@GTAVIProMaxClips")
    parts.append(_card(last["c"], last["start"] + 1, [("THANKS FOR WATCHING", 96, "Inter-Black.otf"),
                                                      (f"Subscribe for daily GTA 6 moments  →  {handle}", 44,
                                                       "Inter-ExtraBold.otf")], 4.0, d / "99_outro.mp4", preset,
                       say(plan["outro_narration"]) if plan.get("outro_narration") else None))
    listing = d / "parts.txt"
    listing.write_text("".join(f"file '{x.name}'\n" for x in parts))
    video = d / "compilation.mp4"
    run(["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", str(listing), "-c", "copy",
         "-movflags", "+faststart", str(video)], timeout=1800)
    best = max(picks, key=lambda p: (p["rating"], p["c"]["score"]))
    _thumbnail(s, best, plan.get("thumbnail_text") or "GTA 6 CHAOS", d / "thumbnail.jpg")
    title = (plan.get("title") or "Top {count} Funniest GTA 6 Streamer Moments").replace("{count}", str(len(picks)))
    title = base.strip_angle(title).strip()[:100]
    desc = description(s, plan, chapters)
    (d / "description.txt").write_text(f"{title}\n\n{desc}\n", encoding="utf-8")
    (d / "plan.json").write_text(json.dumps({
        "title": title, "description": desc, "ids": [p["c"]["id"] for p in picks],
        "rejected": plan.get("rejected", []), "spare": plan.get("spare", []),
        "delete": [str(p["c"]["video"]) for p in picks] + [str(c["video"]) for c in cands
                                                           if c["id"] in set(plan.get("rejected", []))],
        "names": sorted({p["c"]["name"] for p in picks}), "duration": probe(video)["duration"],
        "picks": [{k: v for k, v in p.items() if k != "c"} for p in picks]}, indent=2, ensure_ascii=False))
    for x in parts:                                             # keep only the finished video, cover and text
        x.unlink(missing_ok=True)
    for x in d.glob("*.txt"):
        if x.name != "description.txt":
            x.unlink()
    for x in d.glob("*.png"):
        x.unlink()
    _say(f"\nBuilt: {video}  ({probe(video)['duration'] / 60:.1f} min)\nTitle: {title}\nCover: {d / 'thumbnail.jpg'}")
    return d


def upload(s, db, d: Path) -> int:
    from .publish import youtube
    plan = json.loads((d / "plan.json").read_text())
    if plan.get("video_id"):
        _say(f"Already on YouTube: https://youtube.com/watch?v={plan['video_id']}")
        return 0
    youtube.verify_channel(s)
    tags = base.search_tags(list(s.c("youtube.tags", [])), {"hashtags": "[]", "category": "funny"}, "", "")
    tags = list(dict.fromkeys(tags + plan.get("names", []) + ["GTA 6 compilation", "GTA 6 streamers"]))[:30]
    _say("Uploading the compilation to YouTube...")
    vid = youtube.upload_video(s, d / "compilation.mp4", plan["title"], plan["description"], tags)
    plan["video_id"] = vid
    (d / "plan.json").write_text(json.dumps(plan, indent=2, ensure_ascii=False))
    for i in plan["ids"]:
        db.set(f"compiled:{i}", vid)                            # not used again in the next compilation
    for i in plan.get("rejected", []):
        db.set(f"compiled:{i}", "rejected")
    freed = 0
    for f in [Path(x) for x in plan.get("delete", [])] + [d / "compilation.mp4"]:
        for g in (f, f.with_suffix(".jpg")) if f.name != "compilation.mp4" else (f,):
            if g.exists():
                freed += g.stat().st_size
                g.unlink()
    db.event("cleanup.compiled", vid, f"deleted the {len(plan.get('delete', []))} clips it used or passed over and the "
             f"video file ({freed / 1e9:.1f} GB); {len(plan.get('spare', []))} good spare clip(s) kept for the next one")
    db.event("publish.compilation", vid, f"https://youtube.com/watch?v={vid} {plan['title']}")
    _say(f"Posted: https://youtube.com/watch?v={vid}\nSetting the cover once YouTube has processed it...")
    result = youtube.set_thumbnail(s, vid, d / "thumbnail.jpg", wait=300)
    _say({"set": "  Cover set.", "pending": "  YouTube is still processing it; set the cover in YouTube Studio later "
          f"(it's at {d / 'thumbnail.jpg'}).", "not_allowed": "  YouTube won't take a custom cover from this channel yet."}
         .get(result, f"  {result}"))
    return 0


def due(s, db, now: dt.datetime | None = None) -> tuple[bool, str]:
    """Whether the automatic compilation should be made now: once every compilation.every_days, from post_at (in
    `timezone`) for window_hours, with retry_hours between tries when there weren't enough great moments."""
    now = now or dt.datetime.now(dt.timezone.utc)
    hh, mm = (int(x) for x in str(s.c("compilation.post_at", "14:00")).split(":"))
    local = now.astimezone(s.tz)
    start = dt.datetime.combine(local.date(), dt.time(hh, mm), s.tz)
    if local < start:
        start -= dt.timedelta(days=1)                           # the most recent start time
    end = start + dt.timedelta(hours=float(s.c("compilation.window_hours", 8)))
    nxt = start + dt.timedelta(days=1)
    when = lambda t: t.astimezone().strftime("%a %H:%M")      # noqa: E731 - this machine's clock
    last = db.get("compilation:last_post")
    if last:
        last_t = dt.datetime.fromisoformat(last).astimezone(s.tz)
        last_start = dt.datetime.combine(last_t.date(), dt.time(hh, mm), s.tz)
        if last_t < last_start:
            last_start -= dt.timedelta(days=1)                  # the start time the last one was made for
        following = last_start + dt.timedelta(days=int(s.c("compilation.every_days", 1)))
        if start < following:
            return False, f"posted {when(last_t)}; the next one is made from {when(following)}"
    if local > end:
        return False, f"the next one is made from {when(nxt)}"
    tried = db.get("compilation:last_try")
    if tried:
        tried_t = dt.datetime.fromisoformat(tried)
        again = tried_t + dt.timedelta(hours=float(s.c("compilation.retry_hours", 3)))
        if tried_t >= start.astimezone(dt.timezone.utc) and now < again:
            return False, f"not enough great moments at {when(tried_t)}; trying again at {when(again)}"
    return True, "due now"


def auto(s) -> int:
    """Run by the background loop every 30 minutes: makes and posts the day's compilation when it's due."""
    import fcntl
    if not s.c("compilation.auto", False):
        return 0
    db = DB(s.db_path, s.log_path)
    ok, why = due(s, db)
    if not ok:
        print(f"compilation: {why}")
        return 0
    lock = open(s.data_dir / "compile.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("compilation: already being made")
        return 0
    now = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    db.event("compilation.start", msg="making the automatic compilation")
    try:
        d = build(s, db, float(s.c("compilation.lookback_hours", 48)), float(s.c("compilation.minutes", 10)),
                  int(s.c("compilation.min_rating", 7)), float(s.c("compilation.min_minutes", 5)))
        if d is None:
            db.set("compilation:last_try", now)
            db.event("compilation.skipped", msg="not enough great moments yet; trying again later", level="warn")
            return 0
        rc = upload(s, db, d)
        if rc == 0:
            db.set("compilation:last_post", now)
        return rc
    except Exception as e:  # noqa: BLE001 - logged; the loop tries again later
        db.set("compilation:last_try", now)
        db.event("compilation.error", msg=f"{type(e).__name__}: {e}"[:400], level="error")
        return 1


def main(s, hours: float, minutes: float, min_rating: int, post: bool, post_last: bool) -> int:
    db = DB(s.db_path, s.log_path)
    if post_last:
        done = sorted((x for x in (s.data_dir / "compilations").glob("*/plan.json")), key=lambda x: x.stat().st_mtime)
        if not done:
            _say("No compilation built yet. Run compile first.")
            return 1
        return upload(s, db, done[-1].parent)
    from . import voice
    try:
        d = build(s, db, hours, minutes, min_rating)
    except voice.NoVoice as e:
        _say(f"Can't narrate it: {e}")
        return 1
    if d is None:
        return 1
    if post:
        return upload(s, db, d)
    _say("Have a look, then post it with:  compile --post-last")
    if sys.platform == "darwin":
        subprocess.run(["open", str(d / "compilation.mp4")])
    return 0
