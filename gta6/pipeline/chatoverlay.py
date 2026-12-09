"""Twitch chat under the video: the messages viewers sent during the moment, scrolling like on Twitch.

Only what's safe to put on screen: messages with slurs, links, emails or phone numbers are dropped (the channel,
not the streamer, would answer for them), and busy chats are thinned to a readable pace.
"""
from __future__ import annotations

import re
import zlib

# Bright Twitch-style name colours that read on a dark box (hex RGB).
NAME_COLORS = ["FF4F4F", "4FA3FF", "3DDC84", "FF9F43", "C77DFF", "FFD43B", "2ED1C4", "FF6FB5", "9ACD32", "00C2FF"]
LINES = 4             # messages visible at once
MAX_CHARS = 36        # per message, after the name
MIN_GAP = 0.34        # seconds between new messages (about 3 a second at most)

# Hate slurs and their common spellings (moderation list: a match means the message is never shown).
_BLOCK = re.compile("|".join([
    r"n[i1!|l]+[gq]{2,}", r"n[i1!|l]+[gq]+[ae3@]+r", r"\bf[a@4]+[gq]{1,2}(?:[o0]+t|s)?\b", r"\bdyke", r"tr[a@4]nn(?:y|ie)",
    r"\br[e3]t[a@4]rd", r"\bsp[i1]c?k?\b", r"\bch[i1]nk", r"\bk[i1]ke\b", r"\bwetback", r"\bcoon\b", r"\bgook",
    r"\bbeaner", r"\bpaki\b", r"\braghead", r"\bsandn", r"kys\b", r"kill\s*your\s*self",
]), re.IGNORECASE)
_LINK = re.compile(r"https?://|www\.|\b[\w-]+\.(com|net|org|gg|tv|ly|io|me|co|xyz)\b|discord\.gg", re.IGNORECASE)
_EMAIL = re.compile(r"\S+@\S+\.\w+")
_PHONE = re.compile(r"\d[\d\s().-]{6,}\d")
# Keep Latin text and punctuation; emoji and other scripts may not exist in the caption font.
_KEEP = re.compile(r"[^ -ɏ‐-‧‰-⁞]")


def safe(text: str) -> str | None:
    """The message as it may be shown, or None if it mustn't be."""
    if _BLOCK.search(text) or _LINK.search(text) or _EMAIL.search(text) or _PHONE.search(text):
        return None
    t = " ".join(_KEEP.sub("", text).split())
    if not t or t.startswith("!"):
        return None
    if len(t) > MAX_CHARS:
        t = t[:MAX_CHARS - 1].rstrip() + "…"
    return t


def from_meta(meta: dict, short_start: float, short_end: float) -> list[tuple[float, str, str]]:
    """(seconds into the Short, user, text) for the clipper's saved chat, mapped onto the video timeline the
    same way as the moment (chat time minus the stream delay)."""
    m, clip, video = meta.get("moment") or {}, meta.get("clip") or {}, meta.get("video") or {}
    if not m or not clip:
        return []
    onset_in_clip = float(m["onset"]) - float(video.get("chat_delay_seconds", 4)) - float(clip["start"])
    out = []
    for rel, user, text in meta.get("chat") or []:
        t = onset_in_clip + float(rel) - short_start
        if -4 <= t <= short_end - short_start:
            out.append((t, str(user), str(text)))
    return pick(out)


def pick(msgs: list[tuple[float, str, str]]) -> list[tuple[float, str, str]]:
    """Safe messages at a readable pace (at most one every MIN_GAP seconds)."""
    out: list[tuple[float, str, str]] = []
    for t, user, text in sorted(msgs):
        shown = safe(text)
        user = _KEEP.sub("", user)[:18]
        if not shown or not user:
            continue
        if out and t - out[-1][0] < MIN_GAP:
            continue
        out.append((max(t, 0.0), user, shown))
    return out


def _ass(text: str) -> str:
    return text.replace("\\", "").replace("{", "(").replace("}", ")")


def _color(user: str) -> str:
    rgb = NAME_COLORS[zlib.crc32(user.lower().encode()) % len(NAME_COLORS)]
    return f"&H00{rgb[4:6]}{rgb[2:4]}{rgb[0:2]}&"           # ASS colours are BGR


def events(msgs: list[tuple[float, str, str]], duration: float, x: int, y: int, t_fmt) -> list[str]:
    """ASS Dialogue lines: the last LINES messages, newest at the bottom, changing whenever one arrives."""
    lines = []
    for i, (t, _, _) in enumerate(msgs):
        end = msgs[i + 1][0] if i + 1 < len(msgs) else duration
        if end <= t:
            continue
        shown = msgs[max(0, i - LINES + 1): i + 1]
        body = "\\N".join(f"{{\\c{_color(u)}}}{_ass(u)}{{\\c&H00FFFFFF&}}: {_ass(m)}" for _, u, m in shown)
        lines.append(f"Dialogue: 2,{t_fmt(t)},{t_fmt(min(end, duration))},Chat,,0,0,0,,{{\\an7\\pos({x},{y})}}{body}")
    return lines
