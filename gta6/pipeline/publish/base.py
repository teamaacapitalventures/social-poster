"""Shared caption pieces for every platform: the creator credit, hashtags, title and description."""
from __future__ import annotations

import json
import re

# Moment category (from Claude) → the hashtag people browse for that kind of clip.
CATEGORY_TAGS = {"funny": "#GTA6Funny", "chase": "#GTA6PoliceChase", "stunt": "#GTA6Stunts",
                 "fail": "#GTA6Fails", "secret": "#GTA6Secrets", "other": "#GTA6Clips"}
MAX_HASHTAGS = 22         # YouTube ignores all hashtags past 60; every one here is about the clip (no unrelated
                          # tags: YouTube's spam policy can remove videos for those)
CATEGORY_EXTRA = {"funny": ["#FunnyMoments", "#GamingFunny"], "chase": ["#PoliceChase"], "stunt": ["#Stunts"],
                  "fail": ["#Fails", "#GamingFails"], "secret": ["#EasterEggs"], "other": []}


def _tag(text: str) -> str:
    return "#" + re.sub(r"[^A-Za-z0-9_]", "", str(text).lstrip("#"))


def display_name(creator, source: dict | None = None, clip: dict | None = None) -> str:
    """How the creator is credited. For Twitch clips, the streamer's own display name from Twitch (e.g.
    "KaiCenat") unless creators.yaml gives a name of its own; for older clips without it, the spelling Claude used
    in the title."""
    name = creator.name
    default = {creator.twitch_login.lower(), creator.handle.lstrip("@").lower()}
    if name.lower() not in default:
        return name                                   # a name set by hand in creators.yaml wins
    if source and source.get("kind") == "twitch":
        from ..intake import twitch_meta
        author = ((twitch_meta(source).get("stream") or {}).get("author") or "").strip()
        if author:
            return author
    if clip and creator.twitch_login:
        m = re.search(re.escape(creator.twitch_login), clip.get("title") or "", re.IGNORECASE)
        if m:
            return m.group(0)
    return name


def hashtags(clip: dict, creator_name: str = "", source_kind: str = "") -> list[str]:
    """Most valuable first: the game, the streamer (fans search for them), the kind of moment, then the rest."""
    extra = clip.get("hashtags") or []
    if isinstance(extra, str):
        extra = json.loads(extra or "[]")
    category = clip.get("category") or ""
    wanted = ["#GTA6"]
    if creator_name:
        wanted.append(_tag(creator_name))
    wanted += [CATEGORY_TAGS.get(category, "#GTA6Clips"), "#Shorts", "#GTAVI", "#GTA6Clips"]
    if creator_name:
        wanted += [_tag(creator_name) + "Clips", _tag(creator_name) + "GTA6"]   # fans search "<streamer> clips"
    wanted += list(extra)[:2]
    wanted += ["#GrandTheftAuto6", "#GrandTheftAutoVI", "#GTA6Gameplay", "#GTA6Moments", "#GTA6Funny"]
    wanted += CATEGORY_EXTRA.get(category, [])
    if source_kind == "twitch":
        wanted += ["#TwitchClips", "#Twitch", "#StreamHighlights"]
    elif source_kind == "kick":
        wanted += ["#KickClips", "#Kick", "#StreamHighlights"]
    wanted += ["#Gaming", "#GamingClips", "#GTA"]
    out: list[str] = []
    for tag in wanted:
        tag = _tag(tag)
        if len(tag) > 1 and tag.lower() not in (t.lower() for t in out):
            out.append(tag)
    return out[:MAX_HASHTAGS]


def search_tags(base_tags: list[str], clip: dict, creator_name: str, source_kind: str) -> list[str]:
    """YouTube's hidden tags field: the channel's tags, the creator's name variations, and the hashtags."""
    tags = list(base_tags)
    if creator_name:
        tags += [creator_name, f"{creator_name} GTA 6", f"{creator_name} clips"]
    tags += [t.lstrip("#") for t in hashtags(clip, creator_name, source_kind)]
    out: list[str] = []
    for t in tags:
        t = strip_angle(str(t)).strip()
        if t and t.lower() not in (x.lower() for x in out) and sum(len(x) + 3 for x in out) + len(t) < 480:
            out.append(t)
    return out


def platform(creator, source: dict) -> tuple[str, str]:
    """("Twitch" or "Kick", the streamer's channel link) for a stream clip."""
    from ..intake import twitch_meta
    meta = twitch_meta(source) if source.get("kind") == "twitch" else {}
    if meta.get("platform") == "kick":
        return "Kick", meta.get("channel_url") or f"https://kick.com/{meta.get('channel') or creator.twitch_login}"
    return "Twitch", creator.twitch_link or creator.credit_link


def tag_kind(creator, source: dict) -> str:
    kind = source.get("kind", "")
    return "kick" if kind == "twitch" and platform(creator, source)[0] == "Kick" else kind


def about_line(clip: dict, source: dict, name: str, where: str = "Twitch") -> str:
    """A line on where the clip comes from, with how hard chat reacted (Twitch clips)."""
    if source.get("kind") != "twitch":
        return ""
    from ..intake import twitch_meta
    m = twitch_meta(source).get("moment") or {}
    ratio = m.get("peak_ratio")
    line = f"🎥 Clipped live from {name}'s GTA 6 stream on {where}"
    if ratio and float(ratio) >= 1.5:
        line += f", right when chat went {float(ratio):.0f}x crazier than normal"
    return line + "."


def credit_lines(creator, source: dict, name: str) -> str:
    kind = source.get("kind")
    yt = creator.credit.get("youtube") or (
        f"https://www.youtube.com/channel/{creator.youtube_channel_id}" if creator.youtube_channel_id else "")
    if kind == "twitch":
        where, link = platform(creator, source)
        lines = [f"🎮 Credit: {name} → {link}  (go follow {name} on {where})"]
        if yt:
            lines.append(f"▶️ {name} on YouTube → {yt}")
    elif kind == "youtube":
        lines = [f"🎮 Credit: {name} → {creator.credit_link}", f"Full video: {source['url']}"]
    else:
        lines = [f"🎮 Credit: {name} → {creator.credit_link}"]
    return "\n".join(lines)


def strip_angle(text: str) -> str:
    """YouTube rejects < and > in titles and descriptions."""
    return text.replace("<", "").replace(">", "")


def description(template: str, clip: dict, creator, source: dict) -> str:
    name = display_name(creator, source, clip)
    kind = source.get("kind", "")
    if kind == "youtube":
        source_link, source_line = source["url"], f"Full video: {source['url']}"
    elif kind == "twitch":
        source_link = platform(creator, source)[1]
        source_line = f"Catch {name} live: {source_link}"
    else:
        source_link, source_line = creator.credit_link, f"Full video: {creator.credit_link}"
    text = template.format(
        hook=clip.get("description_hook") or "",
        credit=credit_lines(creator, source, name),
        about=about_line(clip, source, name, platform(creator, source)[0]),
        creator_name=name,
        creator_link=creator.credit_link,
        source_link=source_link,
        source_line=source_line,
        hashtags=" ".join(hashtags(clip, name, tag_kind(creator, source))),
    )
    text = re.sub(r"\n{3,}", "\n\n", text)
    return strip_angle(text).strip()[:4900]


def title(clip: dict, creator_name: str = "") -> str:
    """Claude's title, ending with #GTA6 and, when it fits, the streamer's hashtag (clickable in the title)."""
    t = strip_angle(clip["title"]).strip()
    if "#gta6" not in t.lower():
        t = f"{t} #GTA6"
    tag = _tag(creator_name) if creator_name else ""
    if len(tag) > 1 and tag.lower() not in t.lower() and len(t) + 1 + len(tag) <= 100:
        t = f"{t} {tag}"
    return t[:100]
