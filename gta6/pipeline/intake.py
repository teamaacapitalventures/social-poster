"""Step 1: find new GTA 6 videos from approved creators, and download them when it's their turn."""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import time
import xml.etree.ElementTree as ET
from pathlib import Path

import requests

from . import google_auth
from .media import probe

ATOM = {"a": "http://www.w3.org/2005/Atom", "yt": "http://www.youtube.com/xml/schemas/2015"}
UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) gta6-clips-bot/1.0"}


class Skip(Exception):
    """Source should not be clipped (wrong length, no permission to download, ...)."""


class Wait(Exception):
    """Source can't be processed yet; try again on a later run."""


def safe(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", name)[:80]


def is_gta6(s, creator, title: str) -> bool:
    t = title.lower()
    return creator.all_uploads_are_gta6 or any(k in t for k in s.c("source.title_keywords", []))


# --- discovery ---------------------------------------------------------------------------------------
def youtube_rss(s, db) -> int:
    """Each approved creator's public upload feed. Uses no API quota."""
    found = 0
    max_age = dt.timedelta(hours=s.c("source.max_age_hours", 72))
    for c in s.creators:
        if not c.youtube_channel_id:
            continue
        if not c.has_permission:
            db.event("intake.no_permission", c.handle, "skipped: no permission recorded in creators.yaml", "warn")
            continue
        try:
            r = requests.get("https://www.youtube.com/feeds/videos.xml", params={"channel_id": c.youtube_channel_id},
                             headers=UA, timeout=20)
            r.raise_for_status()
            root = ET.fromstring(r.content)
        except Exception as e:  # noqa: BLE001 - one bad feed shouldn't stop the others
            db.event("intake.feed_error", c.handle, str(e)[:300], "warn")
            continue
        for entry in root.findall("a:entry", ATOM):
            vid = entry.findtext("yt:videoId", "", ATOM)
            title = entry.findtext("a:title", "", ATOM)
            published = entry.findtext("a:published", "", ATOM)
            link_el = entry.find("a:link", ATOM)
            link = link_el.get("href") if link_el is not None else f"https://www.youtube.com/watch?v={vid}"
            try:
                age = dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(published)
            except ValueError:
                continue
            if not vid or age > max_age or "/shorts/" in link or not is_gta6(s, c, title):
                continue
            if db.add_source(f"yt:{vid}", c.handle, "youtube", f"https://www.youtube.com/watch?v={vid}", title, published):
                found += 1
                db.event("intake.new", f"yt:{vid}", f"{c.handle}: {title}")
    return found


def drive_drops(s, db) -> int:
    """Files creators drop into their subfolder of the shared Drive folder."""
    folder = s.c("drive.drop_folder_id")
    if not folder:
        return 0
    svc = google_auth.drive(s)
    by_folder = {}
    for c in s.creators:
        by_folder[(c.drive_folder or c.handle.lstrip("@")).lower()] = c
    found = 0
    subs = svc.files().list(q=f"'{folder}' in parents and mimeType='application/vnd.google-apps.folder' and trashed=false",
                            fields="files(id,name)", pageSize=200).execute().get("files", [])
    for sub in subs:
        c = by_folder.get(sub["name"].lower().lstrip("@"))
        if not c or not c.has_permission:
            db.event("intake.unknown_drop_folder", sub["name"], "no approved creator with this folder name", "warn")
            continue
        files = svc.files().list(q=f"'{sub['id']}' in parents and mimeType contains 'video/' and trashed=false",
                                 fields="files(id,name,createdTime,webViewLink)", pageSize=200).execute().get("files", [])
        for fl in files:
            if db.add_source(f"drive:{fl['id']}", c.handle, "drive", fl.get("webViewLink", ""), fl["name"], fl["createdTime"]):
                found += 1
                db.event("intake.new", f"drive:{fl['id']}", f"{c.handle}: {fl['name']}")
    return found


def twitch_clips(s, db) -> int:
    """Clips saved by the Twitch chat-spike clipper (twitch-clipper/), one source per clip.

    The clipper already cut each one from 20 s before chat exploded until chat calmed down, and saved what chat
    was saying next to it. Here they're matched to approved creators by `twitch_login`."""
    if not s.c("twitch_clips.enabled", False):
        return 0
    root = Path(str(s.c("twitch_clips.clips_dir", "/var/lib/twitch-clipper/clips"))).expanduser()
    if not root.is_dir():
        db.event("intake.twitch_missing", str(root), "the clipper's clips folder isn't there or isn't readable", "warn")
        return 0
    max_age = float(s.c("twitch_clips.max_age_hours", 24)) * 3600
    min_score = float(s.c("twitch_clips.min_chat_score", 0))
    since = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=24)).isoformat(timespec="seconds")
    taken = db.one("SELECT COUNT(*) n FROM sources WHERE kind='twitch' AND discovered_at >= ?", since)["n"]
    budget = int(s.c("twitch_clips.max_per_day", 40)) - taken
    found, unknown, candidates = 0, set(), []
    for meta_path in root.glob("*/*/*.json"):
        try:
            if time.time() - meta_path.stat().st_mtime > max_age:
                continue
            meta = json.loads(meta_path.read_text())
        except (OSError, json.JSONDecodeError):
            continue
        clip = meta.get("clip") or {}
        if not clip.get("file") or "moment" not in meta:
            continue
        sid = f"twitch:{meta['id']}"
        if db.one("SELECT 1 FROM sources WHERE id=?", sid):
            continue
        c = s.creator_by_twitch(meta.get("channel", ""))
        if not c or not c.has_permission:
            unknown.add(meta.get("channel", "?"))
            continue
        stream = meta.get("stream") or {}
        title = f"{stream.get('category') or ''} | {stream.get('title') or ''}".strip(" |")
        if meta["moment"].get("score", 0) < min_score:
            continue
        if s.c("twitch_clips.gta6_only", True) and not is_gta6(s, c, title):
            continue
        video = root / clip["file"]
        if not video.exists():
            continue
        candidates.append((meta["moment"].get("score", 0), sid, c, title, video, meta))
    # Biggest reactions first, within a daily budget (each candidate costs a Claude call or two).
    for score, sid, c, title, video, meta in sorted(candidates, key=lambda x: -x[0]):
        if found >= budget:
            db.event("intake.twitch_budget", msg=f"{len(candidates) - found} clip(s) left for later: "
                     f"twitch_clips.max_per_day ({s.c('twitch_clips.max_per_day', 40)}) reached")
            break
        when = meta.get("detected_at") or dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
        if db.add_source(sid, c.handle, "twitch", c.twitch_link, title or meta["id"], when):
            db.set_source(sid, media_path=str(video), duration=meta["clip"].get("duration"))
            found += 1
            m = meta["moment"]
            db.event("intake.new", sid, f"{c.handle}: chat {m.get('peak_ratio')}x normal, score {score:.0f} "
                                        f"({meta.get('label')}) in '{((meta.get('stream') or {}).get('title') or '')[:60]}'")
    for login in sorted(unknown):
        db.event("intake.twitch_unapproved", login, "clips from this channel are ignored: no creator in "
                 "creators.yaml has this twitch_login with permission recorded")
    # Stale moments aren't worth posting late; drop any still waiting.
    cutoff = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=max_age)).isoformat(timespec="seconds")
    for row in db.q("SELECT id FROM sources WHERE kind='twitch' AND status='new' AND published_at < ?", cutoff):
        db.set_source(row["id"], status="skipped", error="older than twitch_clips.max_age_hours")
    return found


def twitch_meta(src: dict) -> dict:
    """The clipper's sidecar JSON for a Twitch clip source."""
    try:
        return json.loads(Path(src["media_path"]).with_suffix(".json").read_text())
    except (OSError, TypeError, json.JSONDecodeError):
        return {}


# --- download ----------------------------------------------------------------------------------------
def source_dir(s, sid: str) -> Path:
    d = s.media_dir / safe(sid)
    d.mkdir(parents=True, exist_ok=True)
    return d


def download(s, src, creator) -> Path:
    d = source_dir(s, src["id"])
    existing = sorted(d.glob("source.*"))
    if existing:
        return existing[0]
    if src["kind"] == "youtube":
        return _download_youtube(s, src, creator, d)
    if src["kind"] == "drive":
        return _download_drive(s, src, d)
    if src["kind"] == "twitch":
        p = Path(src.get("media_path") or "")
        if not p.is_file():
            raise Skip(f"Twitch clip file is gone: {p}")
        return p                                       # read in place; the clipper owns the file
    raise Skip(f"unknown source kind {src['kind']}")


def _download_youtube(s, src, creator, d: Path) -> Path:
    if not creator.allows_download_from_youtube:
        raise Skip("creator only allows Drive drops (allows_download_from_youtube: false)")
    import yt_dlp

    opts = {
        "format": "bv*[height<=1080][ext=mp4]+ba[ext=m4a]/b[height<=1080][ext=mp4]/bv*[height<=1080]+ba/b",
        "outtmpl": str(d / "source.%(ext)s"),
        "merge_output_format": "mp4",
        "quiet": True, "no_warnings": True, "noprogress": True, "retries": 3,
    }
    cookies = os.environ.get("YTDLP_COOKIES")
    if cookies and Path(cookies).exists():
        opts["cookiefile"] = cookies
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(src["url"], download=False)
        if info.get("is_live") or info.get("live_status") in ("is_live", "is_upcoming"):
            raise Wait("still live; will clip the VOD once the stream ends")
        _check_length(s, float(info.get("duration") or 0))
        ydl.download([src["url"]])
    files = sorted(d.glob("source.*"))
    if not files:
        raise Wait("download produced no file")
    return files[0]


def _download_drive(s, src, d: Path) -> Path:
    from googleapiclient.http import MediaIoBaseDownload

    fid = src["id"].split(":", 1)[1]
    svc = google_auth.drive(s)
    ext = Path(src["title"] or "x.mp4").suffix or ".mp4"
    tmp = d / f"partial{ext}"
    with open(tmp, "wb") as fh:
        dl = MediaIoBaseDownload(fh, svc.files().get_media(fileId=fid), chunksize=32 * 1024 * 1024)
        done = False
        while not done:
            _, done = dl.next_chunk(num_retries=3)
    out = d / f"source{ext}"
    tmp.rename(out)
    _check_length(s, probe(out)["duration"])
    return out


def _check_length(s, seconds: float) -> None:
    if seconds and seconds < s.c("source.min_minutes", 3) * 60:
        raise Skip(f"too short to clip ({seconds:.0f}s)")
    if seconds > s.c("source.max_minutes", 300) * 60:
        raise Skip(f"too long ({seconds / 60:.0f} min)")
