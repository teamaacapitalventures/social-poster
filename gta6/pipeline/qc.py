"""Step 4: a clip posts only if it passes every check. Anything uncertain is held."""
from __future__ import annotations

import datetime as dt
import json
import re
from pathlib import Path

from . import llm
from .media import contact_sheet, detect, frames_gray, integrated_loudness, probe

QC_SCHEMA = {
    "type": "object",
    "properties": {
        "is_gta6_gameplay": {"type": "boolean"},
        "title_matches": {"type": "boolean"},
        "graphic_opening": {"type": "boolean"},
        "sexual_content": {"type": "boolean"},
        "hateful_content": {"type": "boolean"},
        "personal_info": {"type": "boolean"},
        "leak_suspected": {"type": "boolean"},
        "spoiler_level": {"type": "string", "enum": ["none", "minor", "story"]},
        "quality_ok": {"type": "boolean"},
        "verdict": {"type": "string", "enum": ["pass", "hold"]},
        "reasons": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["is_gta6_gameplay", "title_matches", "graphic_opening", "sexual_content", "hateful_content",
                 "personal_info", "leak_suspected", "spoiler_level", "quality_ok", "verdict", "reasons"],
    "additionalProperties": False,
}


# --- technical -------------------------------------------------------------------------------------
def technical(s, path: Path) -> list[str]:
    reasons = []
    info = probe(path)
    mn, mx = s.c("clip.min_seconds", 15), s.c("clip.max_seconds", 58)
    if not (mn - 0.6 <= info["duration"] <= mx + 1.0):
        reasons.append(f"length {info['duration']:.1f}s outside {mn}-{mx}s")
    if (info["width"], info["height"]) != (1080, 1920):
        reasons.append(f"size {info['width']}x{info['height']} is not 1080x1920")
    if not info["has_audio"]:
        reasons.append("no audio")
    black = sum(float(x) for x in re.findall(r"black_duration:([\d.]+)", detect(path, "blackdetect=d=0.5:pix_th=0.10")))
    if black > 1.0:
        reasons.append(f"{black:.1f}s of black frames")
    frozen = sum(float(x) for x in re.findall(r"freeze_duration: ?([\d.]+)", detect(path, "freezedetect=n=0.003:d=2.5")))
    if frozen > 2.5:
        reasons.append(f"{frozen:.1f}s of frozen video")
    if info["has_audio"]:
        lufs = integrated_loudness(path)
        if lufs is None or lufs < -24 or lufs > -9:
            reasons.append(f"loudness {lufs} LUFS outside -24..-9")
    return reasons


# --- duplicates ------------------------------------------------------------------------------------
def dhash(path: Path, duration: float) -> str:
    """8 frames x 64-bit difference hash, comma-separated hex."""
    out = []
    for fr in frames_gray(path, 8, 9, 8, duration):
        bits = 0
        for row in range(8):
            for col in range(8):
                bits = (bits << 1) | (fr[row * 9 + col] > fr[row * 9 + col + 1])
        out.append(f"{bits:016x}")
    return ",".join(out)


def twitch_window(db, clip: dict) -> tuple[str, float, float] | None:
    """(channel, start, end) of a Twitch clip in broadcast time, from the clipper's saved metadata."""
    if not str(clip.get("source_id", "")).startswith("twitch:"):
        return None
    src = db.one("SELECT media_path FROM sources WHERE id=?", clip["source_id"])
    try:
        meta = json.loads(Path(src["media_path"]).with_suffix(".json").read_text())
        zero = float(meta["clip"]["start"])
        return meta["channel"], zero + float(clip["start"]), zero + float(clip["end"])
    except (TypeError, KeyError, ValueError, OSError):
        return None


def same_moment(db, clip: dict) -> str | None:
    """Title of a ready or posted Twitch Short that shows the same stretch of the same stream (more than half of
    the shorter one), e.g. one moment clipped twice. Different video layouts don't hide it, unlike dhash."""
    mine = twitch_window(db, clip)
    if not mine:
        return None
    for row in db.q("SELECT * FROM clips WHERE id != ? AND source_id LIKE 'twitch:%' AND status IN ('ready','posted')",
                    clip["id"]):
        other = twitch_window(db, dict(row))
        if not other or other[0] != mine[0]:
            continue
        overlap = min(mine[2], other[2]) - max(mine[1], other[1])
        if overlap > 0.5 * min(mine[2] - mine[1], other[2] - other[1]):
            return row["title"] or row["id"]
    return None


def stream_ok(s, clip: dict, reasons: list[str], duration: float) -> list[str]:
    """Twitch clips that always post: loading screens, fades and paused cutscenes are part of a live stream, so
    black or frozen stretches don't hold the Short unless they're most of it."""
    if not (str(clip.get("source_id", "")).startswith("twitch:") and s.c("twitch_clips.always_post", True)):
        return reasons
    keep = []
    for r in reasons:
        m = re.match(r"([\d.]+)s of (black frames|frozen video)", r)
        if m and float(m.group(1)) < 0.5 * duration:
            continue
        keep.append(r)
    return keep


def is_duplicate(db, h: str, clip_id: str) -> bool:
    mine = [int(x, 16) for x in h.split(",") if x]
    if not mine:
        return False
    for row in db.q("SELECT id, dhash FROM clips WHERE dhash IS NOT NULL AND id != ? AND status IN ('ready','posted')",
                    clip_id):
        other = [int(x, 16) for x in row["dhash"].split(",") if x]
        close = sum(1 for a in mine if any(bin(a ^ b).count("1") <= 8 for b in other))
        if close >= 6:
            return True
    return False


# --- content (Claude looks at the clip) ------------------------------------------------------------
SEXUAL_SCHEMA = {
    "type": "object",
    "properties": {"nudity_or_sexual": {"type": "boolean"}, "what": {"type": "string"}},
    "required": ["nudity_or_sexual", "what"],
    "additionalProperties": False,
}


def sexual_frames(s, path: Path, duration: float) -> dict:
    """Whether the Short's frames show nudity or sexual content (game scenes included). Only what's on screen counts:
    streamers' crude talk doesn't. YouTube limits who it shows such Shorts to, and a channel full of them."""
    if s.fake_llm:
        return {"nudity_or_sexual": False, "what": ""}
    sheet = contact_sheet(path, path.with_name("sheet.jpg"), duration)
    return llm.structured(
        s, system="You check frames from a GTA 6 gameplay Short before it's posted to YouTube.",
        content=[llm.image_block(sheet), {"type": "text", "text":
                 "These are frames spread across the Short. Answer nudity_or_sexual=true if any frame shows nudity "
                 "(bare buttocks, genitals or breasts, including on game characters), a sex scene, strippers or a "
                 "strip-club dance, or a sexually suggestive close-up. Swimwear, a shirtless man, or a woman in normal "
                 "clothes is fine. Say briefly what you saw in `what`."}],
        schema=SEXUAL_SCHEMA, effort="low", max_tokens=1000)


def content(s, clip: dict, path: Path, duration: float, words: list[dict]) -> dict:
    if s.fake_llm:
        return {"verdict": "pass", "reasons": [], "spoiler_level": clip.get("spoiler_level", "none")}
    sheet = contact_sheet(path, path.with_name("sheet.jpg"), duration)
    said = " ".join(w["word"] for w in words if clip["start"] <= w["start"] < clip["end"]) or "(no speech)"
    text = (f"Title: {clip['title']}\nHook text: {clip['hook_text']}\nDescription line: {clip['description_hook']}\n"
            f"Transcript: {said}")
    return llm.structured(s, system=llm.prompt("qc"), content=[llm.image_block(sheet), {"type": "text", "text": text}],
                          schema=QC_SCHEMA, effort=s.c("llm.effort_qc", "medium"), max_tokens=4000)


# --- all checks --------------------------------------------------------------------------------------
def spoiler_hold_active(s) -> bool:
    until = s.c("spoiler_hold_until")
    return bool(until) and dt.date.today() < dt.date.fromisoformat(str(until))


def check(s, db, clip: dict, creator, path: Path, words: list[dict]) -> tuple[str, list[str], str, str]:
    """Returns (status, reasons, spoiler_level, dhash). status is 'ready' or 'held'."""
    reasons: list[str] = []
    if not creator or not creator.has_permission:
        reasons.append("rights: creator has no recorded permission")
    if creator and not (creator.name and creator.credit_link):
        reasons.append("rights: creator credit (name + link) missing from creators.yaml")
    duration = probe(path)["duration"]
    reasons += stream_ok(s, clip, technical(s, path), duration)
    h = dhash(path, duration)
    if is_duplicate(db, h, clip["id"]):
        reasons.append("duplicate of an earlier clip")
    else:
        twin = same_moment(db, clip)
        if twin:
            reasons.append(f"same moment as \"{twin}\"")
    spoiler = clip.get("spoiler_level", "none")
    checks_on = s.c("content_checks", True)
    if not reasons and checks_on:        # only spend a model call on clips that passed everything else
        r = content(s, clip, path, duration, words)
        if r["verdict"] != "pass":
            reasons += [f"content: {x}" for x in (r.get("reasons") or ["held by content check"])]
        if r.get("spoiler_level") == "story":
            spoiler = "story"
    if not reasons and not checks_on and s.c("clip.skip_sexual", False):
        r = sexual_frames(s, path, duration)
        if r.get("nudity_or_sexual"):
            reasons.append(f"nudity or sexual content: {r.get('what') or 'in the frames'}"[:200])
    if spoiler == "story" and checks_on and spoiler_hold_active(s):
        reasons.append("spoiler_hold")
    return ("ready" if not reasons else "held"), reasons, spoiler, h
