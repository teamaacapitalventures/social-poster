"""Step 2: pick the best moments with Claude, then snap them to word boundaries."""
from __future__ import annotations

import bisect

from . import llm

CATEGORIES = ["funny", "chase", "stunt", "fail", "secret", "other"]

SCHEMA = {
    "type": "object",
    "properties": {
        "clips": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "start": {"type": "number"},
                    "end": {"type": "number"},
                    "hook_score": {"type": "integer"},
                    "category": {"type": "string", "enum": CATEGORIES},
                    "title": {"type": "string"},
                    "hook_text": {"type": "string"},
                    "description_hook": {"type": "string"},
                    "narration": {"type": "string"},
                    "hashtags": {"type": "array", "items": {"type": "string"}},
                    "spoiler_level": {"type": "string", "enum": ["none", "minor", "story"]},
                    "risk_flags": {"type": "array", "items": {"type": "string"}},
                    "why": {"type": "string"},
                    "about_gta6": {"type": "boolean"},
                },
                "required": ["start", "end", "hook_score", "category", "title", "hook_text", "description_hook",
                             "narration", "hashtags", "spoiler_level", "risk_flags", "why", "about_gta6"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["clips"],
    "additionalProperties": False,
}


def ts(sec: float) -> str:
    m, s = divmod(max(sec, 0), 60)
    h, m = divmod(int(m), 60)
    return f"{h}:{m:02d}:{s:04.1f}" if h else f"{m}:{s:04.1f}"


def transcript_text(segments: list[dict]) -> str:
    return "\n".join(f"[{seg['start']:.1f}-{seg['end']:.1f}] {seg['text']}" for seg in segments)


def pick(s, src: dict, creator, duration: float, transcript: dict, peaks: list[tuple[int, float]],
         chat: dict | None = None, notes: list | None = None, force: bool = False, hint: str = "") -> list[dict]:
    """force: the owner chose this clip, so return the best Short in it whatever its score."""
    """chat: for Twitch chat-spike clips, what chat did (see twitch_chat_context). One Short per such clip."""
    limit = 1 if chat else None
    if s.fake_llm:
        raw = _fake(peaks, chat)
    else:
        user = (
            f"Creator: {creator.name} ({creator.handle})\n"
            f"{'Stream' if chat else 'Video'} title: {src['title']}\n"
            f"Video length: {duration:.0f} seconds ({ts(duration)})\n\n"
            + (chat["text"] + "\n\n" if chat else "")
            + "Excitement peaks (second: score, higher = more intense):\n"
            + ", ".join(f"{t}: {v}" for t, v in peaks) + "\n\n"
            f"Transcript (seconds):\n{transcript_text(transcript['segments']) or '(no speech detected)'}"
        )
        if hint:
            user += (f"\n\nWhat happens in this clip, from the channel owner: {hint}\nBuild the Short around that "
                     "moment, including its setup and payoff if they fit.")
        if force:
            user += ("\n\nThe channel owner has chosen to post this clip. Return exactly one candidate: the best "
                     "possible Short in it, with an honest hook_score, even if you would normally score it low.")
        raw = llm.structured(s, system=llm.prompt("moments"), content=user, schema=SCHEMA,
                             effort=s.c("llm.effort_moments", "high"))["clips"]
    if chat:
        raw = [hook_first(s, c, chat, duration) for c in raw]
    return select(s, raw, transcript["words"], duration, limit, notes, min_score=0 if force else None)


def hook_first(s, c: dict, chat: dict, duration: float) -> dict:
    """Stream clips open on the interesting part: never more than max_lead_seconds before chat started reacting
    (the thing chat reacted to happened a few seconds before that)."""
    lead = float(s.c("twitch_clips.max_lead_seconds", 6))
    earliest = max(0.0, float(chat["onset"]) - lead)
    start, end = float(c["start"]), float(c["end"])
    if start < earliest:
        start = earliest
        end = max(end, start + float(s.c("clip.min_seconds", 15)))
    return {**c, "start": round(start, 2), "end": round(min(end, duration), 2)}


def twitch_chat_context(meta: dict) -> dict | None:
    """What Twitch chat did during a chat-spike clip, in seconds from the start of the clip."""
    m, clip, video = meta.get("moment"), meta.get("clip"), meta.get("video") or {}
    if not m or not clip:
        return None
    if meta.get("label") == "viewer clip":              # made by a viewer on Twitch (the cloud runner's clips)
        dur = float(clip.get("duration") or 0)
        streamer = ((meta.get("stream") or {}).get("author") or meta.get("channel") or "").strip()
        text = (f"This is a Twitch clip a viewer made of {streamer}'s stream (twitch.tv/{meta.get('channel', '')}). "
                f"Viewers clip a stream when something good happens, so the moment is in here. The clip's title: "
                f"\"{meta.get('clip_title') or ''}\"; {meta.get('views') or 0} people have watched it.")
        return {"text": text, "onset": 0.0, "peak": 0.0, "end": dur}
    delay = float(video.get("chat_delay_seconds", 4))
    zero = float(clip["start"])                         # broadcast time of the clip's first frame

    def at(t: float) -> float:
        return round(t - delay - zero, 1)

    onset, peak, end = at(m["onset"]), at(m["peak_t"]), at(m["end"])
    dur = float(clip.get("duration") or 0)
    bins = [0] * (int(dur // 2) + 1)
    rate = meta.get("chat_rate") or {}
    for i, n in enumerate(rate.get("per_second") or []):  # full counts (newer clipper versions)
        t = onset + float(rate.get("from", -30)) + i
        if 0 <= t < dur:
            bins[int(t // 2)] += n
    lines = []
    for rel, user, text in meta.get("chat") or []:      # rel = seconds after chat started rising
        t = onset + float(rel)
        if 0 <= t < dur:
            if not rate:
                bins[int(t // 2)] += 1
            if onset - 6 <= t <= end + 2 and len(lines) < 60:
                lines.append(f"[{t:.1f}] {user}: {text[:90]}")
    summary = meta.get("summary") or {}
    words = ", ".join(f"{w} ×{n}" for w, n in (summary.get("top_tokens") or [])[:8])
    repeated = "; ".join(f'"{t}" ×{n}' for t, n in (summary.get("top_messages") or [])[:4])
    streamer = ((meta.get("stream") or {}).get("author") or "").strip()
    streamer_line = f"Streamer: {streamer} (twitch.tv/{meta.get('channel', '')}).\n" if streamer else ""
    text = (
        "This is a Twitch stream clip, cut automatically because the stream's chat suddenly exploded.\n"
        f"{streamer_line}"
        f"Chat started rising at {onset}s into this clip, was busiest at {peak}s and was back to normal by {end}s "
        f"({m.get('peak_ratio')}x its normal rate, {m.get('chatters')} people chatting). Chat reacts a few seconds "
        "after what happened on screen, so the cause is just before chat started rising.\n"
        f"Chat's mood: {meta.get('label', 'reaction')}. Most used words/emotes: {words or 'n/a'}."
        + (f" Most repeated messages: {repeated}." if repeated else "") + "\n"
        f"Chat messages per 2 seconds from the start of the clip: {', '.join(map(str, bins))}\n"
        "Chat during the moment (seconds into this clip):\n" + ("\n".join(lines) or "(none saved)")
    )
    return {"text": text, "onset": onset, "peak": peak, "end": end}


def select(s, raw: list[dict], words: list[dict], duration: float, limit: int | None = None,
           notes: list | None = None, min_score: int | None = None) -> list[dict]:
    """notes, if given, collects a line for every candidate that isn't kept, saying why (shown in logs/status)."""
    mn, mx = s.c("clip.min_seconds", 15), s.c("clip.max_seconds", 58)
    keep: list[dict] = []
    notes = notes if notes is not None else []
    if not raw:
        notes.append("Claude found nothing worth posting in it")
    for c in sorted(raw, key=lambda c: c.get("hook_score", 0), reverse=True):
        what = f"\"{c.get('title', '').strip()[:60]}\" (hook {c.get('hook_score')}/10)"
        if c["hook_score"] < (s.c("clip.min_hook_score", 6) if min_score is None else min_score):
            notes.append(f"{what}: under min_hook_score {s.c('clip.min_hook_score', 6)}. Claude: {c.get('why', '')[:120]}")
            continue
        if c.get("risk_flags") and s.c("content_checks", True):
            notes.append(f"{what}: risk flags {', '.join(c['risk_flags'])}")
            continue
        start, end = snap(float(c["start"]), float(c["end"]), words, duration, mn, mx)
        if end - start < mn - 0.01 or start >= duration:
            notes.append(f"{what}: shorter than {mn}s")
            continue
        if any(start < k["end"] and k["start"] < end for k in keep):
            continue
        keep.append({**c, "start": round(start, 2), "end": round(end, 2),
                     "title": c["title"].strip()[:100], "hook_text": c["hook_text"].strip()[:40]})
        if len(keep) >= (limit or s.c("clip.max_per_source", 3)):
            break
    return keep


def snap(start: float, end: float, words: list[dict], duration: float, mn: float, mx: float) -> tuple[float, float]:
    """Begin on a word's start and finish on a word's end, with a little breathing room."""
    if end < start:
        start, end = end, start
    if words:
        starts = [w["start"] for w in words]
        i = bisect.bisect_right(starts, start + 0.3) - 1
        if i >= 0 and start - words[i]["start"] < 1.5:
            start = words[i]["start"]
        j = bisect.bisect_left([w["end"] for w in words], end - 0.3)
        if j < len(words) and words[j]["end"] - end < 1.5:
            end = words[j]["end"]
    start = max(0.0, start - 0.25)
    end = min(duration, end + 0.4)
    if end - start > mx:
        end = start + mx
        inside = [w["end"] for w in words if start + mn <= w["end"] <= end]
        if inside:
            end = min(duration, inside[-1] + 0.3)
    if end - start < mn:
        end = min(duration, start + mn)
        if end - start < mn:
            start = max(0.0, end - mn)
    return start, end


def _fake(peaks: list[tuple[int, float]], chat: dict | None = None) -> list[dict]:
    """Offline stand-in for Claude (GTA6_FAKE_LLM=1): clip around the loudest peaks. Dry runs only."""
    out = []
    if chat:                                           # Twitch clip: around the moment chat reacted to
        peaks = [(int(max(chat["onset"], 0)), 99.0)]
    for t, v in sorted(peaks, key=lambda p: p[1], reverse=True)[:4]:
        out.append({"start": max(0, t - 12), "end": t + 14, "hook_score": 7, "category": "funny",
                    "title": f"Test clip at {ts(t)} #GTA6", "hook_text": "WAIT FOR IT",
                    "description_hook": "Test clip from the offline dry run.", "hashtags": ["#GTA6Clips"],
                    "narration": "He thought this would be easy. It was not.", "about_gta6": True,
                    "spoiler_level": "none", "risk_flags": [], "why": f"peak score {v}"})
    return out
