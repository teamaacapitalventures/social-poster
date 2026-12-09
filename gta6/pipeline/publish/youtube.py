"""YouTube Shorts: resumable upload, scheduled with publishAt, then filed into a playlist."""
from __future__ import annotations

import datetime as dt
import re
import time
from pathlib import Path

from .. import google_auth
from . import base


class QuotaExhausted(RuntimeError):
    pass


def explain(e: Exception) -> str:
    """Turn Google's API errors into what to do about them."""
    text = str(e)
    if "has not been used in project" in text or "accessNotConfigured" in text or "SERVICE_DISABLED" in text:
        m = re.search(r"project (\d+)", text)
        project = m.group(1) if m else ""
        return ("the YouTube Data API is switched off in your Google Cloud project. Turn it on: "
                f"https://console.cloud.google.com/apis/library/youtube.googleapis.com{'?project=' + project if project else ''}"
                " → Enable, wait a minute, then try again")
    if "quotaExceeded" in text:
        return "the daily YouTube API quota is used up; it resets at midnight Pacific time"
    if "invalid_grant" in text or "Token has been expired or revoked" in text:
        return "the Google sign-in expired or was revoked: sign in again"
    return f"{type(e).__name__}: {text[:250]}"


class WrongChannel(RuntimeError):
    pass


def signed_in_channel(s) -> tuple[str, str]:
    """(title, handle) of the channel the Google sign-in posts to."""
    items = google_auth.youtube(s).channels().list(part="snippet", mine=True).execute().get("items", [])
    if not items:
        return "", ""
    sn = items[0]["snippet"]
    return sn.get("title", ""), sn.get("customUrl", "")


def verify_channel(s) -> str:
    """Raises WrongChannel unless the sign-in posts to youtube.channel_handle. Returns the channel's title."""
    want = str(s.c("youtube.channel_handle", "") or "").strip().lstrip("@").lower()
    title, handle = signed_in_channel(s)
    if not title:
        raise WrongChannel("the Google account that signed in has no YouTube channel")
    if want and handle.lstrip("@").lower() != want:
        raise WrongChannel(f"signed in to \"{title}\" ({handle or 'no handle'}), not @{want}")
    return title


class PublicBlocked(RuntimeError):
    """The upload worked, but YouTube kept it private when it should go public (for example, an API project that
    hasn't passed Google's audit). Carries the video ID so it's recorded and never uploaded twice."""

    def __init__(self, video_id: str, message: str):
        super().__init__(message)
        self.video_id = video_id


def upload(s, clip: dict, creator, source: dict, path: Path, publish_at: dt.datetime | None,
           public_now: bool = False) -> str:
    from googleapiclient.errors import HttpError
    from googleapiclient.http import MediaFileUpload

    yt = google_auth.youtube(s)
    name = base.display_name(creator, source, clip)
    tags = base.search_tags(list(s.c("youtube.tags", [])), clip, name, base.tag_kind(creator, source))
    status = {"privacyStatus": "public" if public_now else "private", "selfDeclaredMadeForKids": False,
              "embeddable": True, "license": "youtube", "containsSyntheticMedia": False}
    if publish_at:
        status["publishAt"] = publish_at.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    body = {
        "snippet": {
            "title": base.title(clip, name),
            "description": base.description(s.c("youtube.description", "{hook}"), clip, creator, source),
            "tags": tags,
            "categoryId": str(s.c("youtube.category_id", "20")),
            "defaultLanguage": s.c("youtube.language", "en"),
            "defaultAudioLanguage": s.c("youtube.language", "en"),
        },
        "status": status,
        # Since Nov 16, 2026 YouTube no longer assumes "no paid promotion": say so explicitly.
        "paidProductPlacementDetails": {"hasPaidProductPlacement": False},
    }
    media = MediaFileUpload(str(path), mimetype="video/mp4", chunksize=8 * 1024 * 1024, resumable=True)
    req = yt.videos().insert(part="snippet,status,paidProductPlacementDetails", body=body, media_body=media,
                             notifySubscribers=True)
    try:
        response = None
        while response is None:
            _, response = req.next_chunk(num_retries=5)
    except HttpError as e:
        reason = str(e)
        if any(k in reason for k in ("quotaExceeded", "uploadLimitExceeded", "rateLimitExceeded")):
            raise QuotaExhausted(reason[:300]) from e
        raise
    vid = response["id"]
    got = response.get("status") or {}
    if public_now and got.get("privacyStatus") != "public":
        raise PublicBlocked(vid, f"YouTube didn't make it public (status: {got.get('privacyStatus')})")
    if publish_at and not got.get("publishAt"):
        raise PublicBlocked(vid, f"YouTube dropped the scheduled public release (status: {got.get('privacyStatus')}); "
                                 "the video stays private")
    return vid


def upload_video(s, path: Path, title: str, description: str, tags: list[str]) -> str:
    """A normal (long-form) public video, e.g. a compilation. Returns its ID."""
    from googleapiclient.errors import HttpError
    from googleapiclient.http import MediaFileUpload

    yt = google_auth.youtube(s)
    body = {
        "snippet": {"title": base.strip_angle(title)[:100], "description": base.strip_angle(description)[:4900],
                    "tags": tags, "categoryId": str(s.c("youtube.category_id", "20")),
                    "defaultLanguage": s.c("youtube.language", "en"),
                    "defaultAudioLanguage": s.c("youtube.language", "en")},
        "status": {"privacyStatus": "public", "selfDeclaredMadeForKids": False, "embeddable": True,
                   "license": "youtube", "containsSyntheticMedia": False},
        "paidProductPlacementDetails": {"hasPaidProductPlacement": False},
    }
    media = MediaFileUpload(str(path), mimetype="video/mp4", chunksize=16 * 1024 * 1024, resumable=True)
    req = yt.videos().insert(part="snippet,status,paidProductPlacementDetails", body=body, media_body=media,
                             notifySubscribers=True)
    try:
        response = None
        while response is None:
            _, response = req.next_chunk(num_retries=5)
    except HttpError as e:
        if any(k in str(e) for k in ("quotaExceeded", "uploadLimitExceeded", "rateLimitExceeded")):
            raise QuotaExhausted(str(e)[:300]) from e
        raise
    vid = response["id"]
    if (response.get("status") or {}).get("privacyStatus") != "public":
        raise PublicBlocked(vid, f"YouTube didn't make it public (status: {(response.get('status') or {}).get('privacyStatus')})")
    return vid


def set_thumbnail(s, video_id: str, image: Path, wait: float = 90) -> str:
    """Custom cover for the Short (YouTube allows it on Shorts once processing has finished; shown cropped to 9:16).
    Returns "set", "pending" (still processing: try again later) or "not_allowed" (the channel can't use custom
    thumbnails yet, e.g. it isn't phone-verified)."""
    from googleapiclient.errors import HttpError
    from googleapiclient.http import MediaFileUpload

    yt = google_auth.youtube(s)
    deadline = time.time() + wait
    while True:
        items = yt.videos().list(part="processingDetails,status", id=video_id).execute().get("items", [])
        if not items:
            return "gone"
        pd, st = items[0].get("processingDetails") or {}, items[0].get("status") or {}
        if pd.get("processingStatus") == "succeeded" or st.get("uploadStatus") == "processed":
            break
        if pd.get("processingStatus") in ("failed", "terminated") or st.get("uploadStatus") in ("failed", "rejected"):
            return "gone"
        if time.time() >= deadline:
            return "pending"
        time.sleep(10)
    try:
        yt.thumbnails().set(videoId=video_id, media_body=MediaFileUpload(str(image), mimetype="image/jpeg")).execute()
    except HttpError as e:
        if getattr(e, "resp", None) is not None and e.resp.status == 403:
            return "not_allowed"
        raise
    return "set"


def add_to_playlist(s, db, video_id: str, category: str) -> str | None:
    name = (s.c("youtube.playlists", {}) or {}).get(category)
    if not name:
        return None
    yt = google_auth.youtube(s)
    cache = db.get("yt_playlists", {})
    pid = cache.get(name)
    if not pid:
        token = None
        while not pid:
            resp = yt.playlists().list(part="snippet", mine=True, maxResults=50, pageToken=token).execute()
            pid = next((p["id"] for p in resp.get("items", []) if p["snippet"]["title"] == name), None)
            token = resp.get("nextPageToken")
            if not token:
                break
        if not pid:
            pid = yt.playlists().insert(part="snippet,status", body={
                "snippet": {"title": name, "description": f"{name}, updated daily. Every clip credits its creator."},
                "status": {"privacyStatus": "public"}}).execute()["id"]
        cache[name] = pid
        db.set("yt_playlists", cache)
    yt.playlistItems().insert(part="snippet", body={"snippet": {
        "playlistId": pid, "resourceId": {"kind": "youtube#video", "videoId": video_id}}}).execute()
    return pid
