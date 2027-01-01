"""Cloud poster for Someone Look This Up, Your Real Odds and Give the Order (runs on GitHub Actions; each run relays to
the next while any job is open, so posting carries on while the studio PC sleeps).

It does the two posting jobs that can't be handed to a platform's own scheduler, so they no longer need the studio PC
to be switched on:
  ig_reel     publish an Instagram Reel on its minute (Instagram's API has no scheduling)
  fb_reel     publish a Facebook Page Reel at its minute (scheduled Reels were barely shown)
  yt_comment  post the channel's own YouTube comment once a scheduled Short has gone public, or (external: true)
              an approved comment on someone else's video
  yt_upload   upload a Short to YouTube as soon as it's queued, scheduled to go public at its public_at
              (Dharmic Whys and Pauranik Kyun: their videos come in through intake.yml, not the studio PC)

The studio PC adds work with publish/cloud.py: one JSON file per job in queue/, plus the Reel's video as AES-GCM
encrypted assets on the release "media", so nothing can be watched before it's posted. This script writes each job's
progress back into its file and commits it, so the PC (and anyone) can see what happened.

Environment: POSTER_KEY (base64 AES key), <CHANNEL>_META ({"page_token", "ig_user_id"}), <CHANNEL>_YT (an authorized-user
token JSON with client_id, client_secret and refresh_token), GH_TOKEN, GITHUB_REPOSITORY; DRY=true to prepare
everything but publish nothing; ONLY=<job id> to touch one job.
"""
import base64
import datetime as dt
import glob
import json
import os
import subprocess
import sys
import tempfile
import time

try:
    import requests
except ImportError:   # the --check step runs before packages are installed
    requests = None

FMT = "%Y-%m-%dT%H:%M:%SZ"
VERSION = "v27.0"
# Channel hold: jobs of a channel code listed here are skipped, e.g. {"sltu"}. (Someone Look This Up was held 9-31 Dec 2026.)
PAUSED_CHANNELS = set()
WINDOW = 3 * 3600          # a run handles every job due within this window, waiting in between (GitHub's timer is unreliable)
RUN_LIMIT = 5.3 * 3600     # stop starting new waits after this long (the job's timeout is 345 minutes)
COMMENT_DELAY = 45         # seconds after a Short goes public before its comment is posted
MAX_TRIES = 4
REPO = os.environ.get("GITHUB_REPOSITORY", "")
DRY = os.environ.get("DRY", "false").lower() == "true"
ONLY = os.environ.get("ONLY", "").strip()
FORCE = DRY and os.environ.get("FORCE", "false").lower() == "true"   # dry-run test: treat every open job as due
# Relay (8 Dec 2026): GitHub's own timer skips hours, and the studio laptop sleeps, so while any job is open a normal run
# stays up to RUN_LIMIT, checking the queue every minute, and starts the next run just before it ends. The concurrency
# group keeps one run going; the timer and the PC's kick restart the relay if it ever breaks.
KEEP = not DRY and not ONLY
GH = {"Authorization": f"Bearer {os.environ.get('GH_TOKEN', '')}", "Accept": "application/vnd.github+json"}


def now():
    return dt.datetime.now(dt.timezone.utc)


def when(e):
    return dt.datetime.strptime(e["publish_at"], FMT).replace(tzinfo=dt.timezone.utc)


def say(msg):
    print(f"{now():%H:%M:%S} {msg}", flush=True)


# ------------------------------------------------------------------ queue files (committed back to the repo)
def load():
    out = []
    for p in sorted(glob.glob("queue/*.json")):
        e = json.load(open(p, encoding="utf-8")); e["_path"] = p; out.append(e)
    return out


def save(e, msg):
    e["updated"] = now().strftime(FMT)
    body = {k: v for k, v in e.items() if k != "_path"}
    json.dump(body, open(e["_path"], "w", encoding="utf-8"), indent=1, ensure_ascii=False)
    subprocess.run(["git", "add", e["_path"]], check=True)
    if subprocess.run(["git", "diff", "--cached", "--quiet"]).returncode == 0:
        return
    subprocess.run(["git", "commit", "-q", "-m", f"{e['id']}: {msg}"], check=True)
    for _ in range(5):   # the PC may have added a job meanwhile; rebase onto it and try again
        if subprocess.run(["git", "push", "-q"]).returncode == 0:
            return
        subprocess.run(["git", "pull", "-q", "--rebase"], check=False)
        time.sleep(3)
    say(f"warning: couldn't push the update for {e['id']}")


def note(e, msg):
    say(f"{e['id']}: {msg}")
    e.setdefault("log", []).append(f"{now().strftime(FMT)} {msg}")
    e["log"] = e["log"][-20:]


def fail(e, err):
    e["tries"] = e.get("tries", 0) + 1
    e["retry_after"] = (now() + dt.timedelta(minutes=5)).strftime(FMT)   # space the retries out
    note(e, f"try {e['tries']} failed: {str(err)[:300]}")
    if e["tries"] >= MAX_TRIES:
        e["status"] = "failed"
    save(e, "failed" if e["status"] == "failed" else f"try {e['tries']} failed")
    if e["status"] == "failed":
        alert(e, err)


def alert(e, err):
    """Open a GitHub issue for a job that has given up, so the owner gets an email at once, PC on or off (8 Dec 2026: the
    Your Real Odds first comments failed for four days before anyone noticed). Never raises."""
    if DRY:
        return
    try:
        body = (f"**Job:** `{e['id']}`\n**Channel:** {e.get('channel')}\n**Kind:** {e.get('kind')}\n**Due:** {e.get('publish_at')} UTC\n"
                f"**Last error:** {str(err)[:500]}\n\nRecent log:\n```\n" + "\n".join((e.get("log") or [])[-6:]) + "\n```\n"
                "Fix the cause, then set the job back to `pending` (tries 0) in `queue/` or post it by hand. Close this issue when done.")
        r = requests.post(f"https://api.github.com/repos/{REPO}/issues", headers=GH, timeout=30,
                          json={"title": f"Posting failed: {e['id']}", "body": body})
        say(f"{e['id']}: failure alert {'opened' if r.status_code < 300 else f'not opened ({r.status_code})'}")
    except Exception as x:
        say(f"{e['id']}: couldn't open a failure alert: {x}")


# ------------------------------------------------------------------ secrets and media
def secret(channel, kind):
    raw = os.environ.get(f"{channel.upper()}_{kind}", "")
    if not raw:
        raise RuntimeError(f"no {channel.upper()}_{kind} secret")
    return json.loads(raw)


def asset_file(name):
    """Download one encrypted asset from the release "media" and return the path of the decrypted video."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    rel = requests.get(f"https://api.github.com/repos/{REPO}/releases/tags/media", headers=GH, timeout=60).json()
    a = [x for x in rel.get("assets", []) if x["name"] == name]
    if not a:
        raise RuntimeError(f"asset {name} isn't on the media release")
    blob = requests.get(a[0]["url"], headers={**GH, "Accept": "application/octet-stream"}, timeout=600).content
    data = AESGCM(base64.b64decode(os.environ["POSTER_KEY"])).decrypt(blob[:12], blob[12:], name.encode())
    path = os.path.join(tempfile.gettempdir(), name.replace(".enc", ""))
    open(path, "wb").write(data)
    return path


def drop_assets(names):
    rel = requests.get(f"https://api.github.com/repos/{REPO}/releases/tags/media", headers=GH, timeout=60).json()
    for a in rel.get("assets", []):
        if a["name"] in names:
            requests.delete(a["url"], headers=GH, timeout=60)


# ------------------------------------------------------------------ Instagram (Graph API)
class MetaError(RuntimeError):
    pass


class Graph:
    def __init__(self, token):
        self.base, self.s, self.h = f"https://graph.facebook.com/{VERSION}", requests.Session(), {"Authorization": f"OAuth {token}"}

    def _check(self, r):
        try:
            d = r.json()
        except ValueError:
            d = {}
        if r.status_code >= 400 or "error" in d:
            raise MetaError(f"{r.status_code}: {json.dumps(d.get('error', d))[:400]}")
        return d

    def get(self, path, **p):
        return self._check(self.s.get(f"{self.base}/{path}", params=p, headers=self.h, timeout=60))

    def post(self, path, **d):
        return self._check(self.s.post(f"{self.base}/{path}", data=d, headers=self.h, timeout=300))

    def upload(self, url, path, chunk=2 * 1024 * 1024):
        size, off = os.path.getsize(path), 0
        with open(path, "rb") as f:
            while off < size:
                f.seek(off); data = f.read(chunk)
                r = self.s.post(url, data=data, headers={**self.h, "offset": str(off), "file_size": str(size)}, timeout=300)
                if r.status_code == 206:
                    off += len(data); continue
                return self._check(r)
        return {}


def ig_already_posted(g, ig, e):
    """Did an earlier run publish this Reel and die before recording it? Look for its caption among recent posts."""
    head = e["caption"].strip()[:80]
    for m in g.get(f"{ig}/media", fields="id,caption,permalink,timestamp", limit=12).get("data", []):
        t = dt.datetime.strptime(m["timestamp"][:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=dt.timezone.utc)
        if (m.get("caption") or "").strip()[:80] == head and t >= when(e) - dt.timedelta(minutes=30):
            return m
    return None


def ig_fetch(e, g, ig, extra):
    """Full quality: let Instagram download the video itself. A pushed file must be processed within about 30 seconds, but a
    fetched one isn't timed, so 1080 wide goes through (30 Dec 2026). The plain video is on the public release only while
    Instagram downloads it, under a random name. Returns the container id, or None to fall back to the smaller versions."""
    api, asset = f"https://api.github.com/repos/{REPO}/releases", None
    try:
        path = asset_file(e["full"])
        rel = requests.get(f"{api}/tags/media", headers=GH, timeout=60).json()
        for a in rel.get("assets", []):          # left behind by a run that died
            if a["name"].startswith("reel-tmp-"):
                requests.delete(a["url"], headers=GH, timeout=60)
        with open(path, "rb") as f:
            r = requests.post(f"https://uploads.github.com/repos/{REPO}/releases/{rel['id']}/assets", timeout=600, data=f,
                              params={"name": f"reel-tmp-{os.urandom(12).hex()}.mp4"}, headers={**GH, "Content-Type": "video/mp4"})
        r.raise_for_status(); asset = r.json()
        cid = g.post(f"{ig}/media", media_type="REELS", video_url=asset["browser_download_url"], caption=e["caption"],
                     share_to_feed="true", **extra)["id"]
        t0 = time.time()
        while time.time() - t0 < 300:
            st = g.get(cid, fields="status_code,status")
            if st.get("status_code") == "FINISHED":
                note(e, f"uploaded {e['full']} (full quality)"); return cid
            if st.get("status_code") in ("ERROR", "EXPIRED"):
                raise MetaError(f"processing failed: {st}")
            time.sleep(5)
        raise MetaError("still processing after 5 minutes")
    except Exception as err:
        note(e, f"full quality didn't go through ({str(err)[:160]}); trying the smaller versions"); return None
    finally:
        if asset:
            try:
                requests.delete(asset["url"], headers=GH, timeout=60)
            except Exception:
                pass


def ig_prepare(e):
    """Upload the Reel and wait until Instagram has processed it (keeps the container id in the job)."""
    c = secret(e["channel"], "META"); g = Graph(c["page_token"]); ig = c["ig_user_id"]
    cid = e.get("container")
    if cid:
        st = g.get(cid, fields="status_code").get("status_code")
        if st == "FINISHED":
            return g, ig, cid
        if st in ("ERROR", "EXPIRED", "PUBLISHED"):
            cid = None
    if not cid:
        extra = {"cover_url": e["cover_url"]} if e.get("cover_url") else {"thumb_offset": "1500"}
        if e.get("full"):
            cid = ig_fetch(e, g, ig, extra)
        for name in [] if cid else e["assets"]:   # the largest that Instagram can process in time
            path = asset_file(name)
            box = g.post(f"{ig}/media", media_type="REELS", upload_type="resumable", caption=e["caption"], share_to_feed="true", **extra)
            try:
                g.upload(box.get("uri") or f"https://rupload.facebook.com/ig-api-upload/{VERSION}/{box['id']}", path)
                cid = box["id"]; note(e, f"uploaded {name}"); break
            except MetaError as err:
                if "ProcessingFailed" not in str(err):
                    raise
                note(e, f"Instagram couldn't process {name} in time; trying the next size")
        if not cid:
            raise MetaError("Instagram refused every size of this video")
        e["container"] = cid; e["status"] = "prepared"; save(e, "uploaded to Instagram")
    t0 = time.time()
    while True:
        st = g.get(cid, fields="status_code,status")
        if st.get("status_code") == "FINISHED":
            return g, ig, cid
        if st.get("status_code") in ("ERROR", "EXPIRED"):
            e.pop("container", None)
            raise MetaError(f"processing failed: {st}")
        if time.time() - t0 > 900:
            raise MetaError(f"still processing after 15 minutes: {st}")
        time.sleep(10)


def ig_publish(e, g=None, ig=None, cid=None):
    if g is None:
        c = secret(e["channel"], "META"); g, ig, cid = Graph(c["page_token"]), c["ig_user_id"], e["container"]
    if e.get("status") == "publishing":   # a run died mid-publish: don't post it twice
        m = ig_already_posted(g, ig, e)
        if m:
            e.update(status="published", media_id=m["id"], permalink=m.get("permalink", "")); save(e, "found already published"); return
    e["status"] = "publishing"; save(e, "publishing")
    mid = g.post(f"{ig}/media_publish", creation_id=cid)["id"]
    m = g.get(mid, fields="permalink,owner")
    if (m.get("owner") or {}).get("id") not in (None, ig):   # it must be on this channel's account
        raise MetaError(f"published media {mid} belongs to {m.get('owner')}, not {ig}")
    link = m.get("permalink", "")
    late = (now() - when(e)).total_seconds() / 60
    e.update(status="published", media_id=mid, permalink=link, published_at=now().strftime(FMT))
    note(e, f"published {link}" + (f" ({late:.0f} min late)" if late > 2 else ""))
    save(e, "published")
    if e.get("first_comment"):
        try:
            e["first_comment_id"] = g.post(f"{mid}/comments", message=e["first_comment"])["id"]; save(e, "first comment posted")
        except MetaError as err:
            note(e, f"first comment failed: {err}"); save(e, "first comment failed")
    try:
        drop_assets(e["assets"] + [e.get("full")])
    except Exception:
        pass


# ------------------------------------------------------------------ Facebook Reels, published at the minute
FB_LEAD = 75   # seconds before its time to start the upload, so the Reel goes live close to the minute


def fb_reel(e):
    """Upload and publish a Facebook Page Reel now. (Reels uploaded days ahead and scheduled were barely shown.)"""
    import re
    c = secret(e["channel"], "META"); g = Graph(c["page_token"]); page = c["page_id"]
    if e.get("status") == "publishing" and e.get("video_id"):   # a run died mid-way: was it published?
        st = g.get(e["video_id"], fields="status").get("status", {})
        if st.get("publishing_phase", {}).get("publish_status") == "published":
            e.update(status="published", permalink=f"https://www.facebook.com/reel/{e['video_id']}"); save(e, "found already published"); return
    path = asset_file(e["assets"][0])
    desc = e.get("description", "")
    for attempt in range(3):   # Facebook refuses posts linking some sites and names the domain: drop those links and retry
        start = g.post(f"{page}/video_reels", upload_phase="start"); vid = start["video_id"]
        e.update(status="publishing", video_id=vid); save(e, "uploading to Facebook")
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            g._check(g.s.post(start.get("upload_url") or f"https://rupload.facebook.com/video-upload/{VERSION}/{vid}", data=f,
                              headers={**g.h, "offset": "0", "file_size": str(size)}, timeout=1800))
        try:
            g.post(f"{page}/video_reels", upload_phase="finish", video_id=vid, video_state="PUBLISHED", description=desc, title=e.get("title", ""))
            break
        except MetaError as err:
            doms = [d for d in re.findall(r"[a-z0-9-]+(?:\.[a-z0-9-]+)*\.[a-z]{2,}", str(err))
                    if d in desc and not any(x in d for x in ("facebook.", "instagram.", "fb."))] if "400" in str(err) else []
            if not doms or attempt == 2:
                raise
            desc = re.sub(r"https?://(?:www\.)?" + re.escape(doms[0]) + r"\S*", "(link in the YouTube description)", desc)
            note(e, f"Facebook blocks links to {doms[0]}; posting without them")
    if e.get("cover_url"):
        try:
            img = requests.get(e["cover_url"], timeout=60).content
            g._check(g.s.post(f"{g.base}/{vid}/thumbnails", headers=g.h, files={"source": ("cover.jpg", img, "image/jpeg")}, data={"is_preferred": "true"}, timeout=120))
        except Exception as err:
            note(e, f"cover not set ({str(err)[:120]})")
    late = (now() - when(e)).total_seconds() / 60
    e.update(status="published", permalink=f"https://www.facebook.com/reel/{vid}", published_at=now().strftime(FMT))
    note(e, f"published {e['permalink']}" + (f" ({late:.0f} min late)" if late > 2 else "")); save(e, "published")
    try:
        drop_assets(e["assets"])
    except Exception:
        pass


# ------------------------------------------------------------------ YouTube comments
def yt_token(c):
    r = requests.post(c.get("token_uri", "https://oauth2.googleapis.com/token"), timeout=60,
                      data={"client_id": c["client_id"], "client_secret": c["client_secret"], "refresh_token": c["refresh_token"], "grant_type": "refresh_token"})
    if r.status_code >= 400:
        raise RuntimeError(f"YouTube sign-in refresh failed ({r.status_code}): {r.text[:200]}")
    return r.json()["access_token"]


def yt_comment(e):
    h = {"Authorization": f"Bearer {yt_token(secret(e['channel'], 'YT'))}"}
    api = "https://www.googleapis.com/youtube/v3"
    v = requests.get(f"{api}/videos", params={"part": "status", "id": e["video_id"]}, headers=h, timeout=60).json().get("items", [])
    if not v:
        raise RuntimeError(f"video {e['video_id']} not found")
    if v[0]["status"].get("privacyStatus") != "public":
        msg = f"not public yet ({v[0]['status'].get('privacyStatus')}); will try again"
        if not (e.get("log") or [""])[-1].endswith(msg):
            note(e, msg); save(e, "waiting for public")
        return False
    me = requests.get(f"{api}/channels", params={"part": "id", "mine": "true"}, headers=h, timeout=60).json()["items"][0]["id"]
    threads = requests.get(f"{api}/commentThreads", params={"part": "snippet", "videoId": e["video_id"], "maxResults": 50, "order": "time"},
                           headers=h, timeout=60).json().get("items", [])
    for t in threads:   # never post it twice
        s = t["snippet"]["topLevelComment"]["snippet"]
        if s.get("authorChannelId", {}).get("value") == me and (s.get("textOriginal") or "").strip()[:60] == e["text"].strip()[:60]:
            e.update(status="published", comment_id=t["id"]); save(e, "found already posted"); return
    if DRY:
        note(e, "dry run: would post the comment now"); save(e, "dry run"); return
    r = requests.post(f"{api}/commentThreads", params={"part": "snippet"}, headers=h, timeout=60,
                      json={"snippet": {"videoId": e["video_id"], "topLevelComment": {"snippet": {"textOriginal": e["text"]}}}})
    if r.status_code >= 400:
        raise RuntimeError(f"comment failed ({r.status_code}): {r.text[:300]}")
    e.update(status="published", comment_id=r.json()["id"], published_at=now().strftime(FMT))
    note(e, f"comment posted ({e['comment_id']})" + ("" if e.get("external") else "; pin it by hand")); save(e, "comment posted")


# ------------------------------------------------------------------ YouTube uploads (scheduled on YouTube itself)
def yt_upload(e):
    """Upload the Short now, private with publishAt = public_at, so YouTube publishes it on time. Checks first that the
    sign-in belongs to the expected channel and that the video isn't already there (a run may have died after uploading)."""
    tok = yt_token(secret(e["channel"], "YT")); h = {"Authorization": f"Bearer {tok}"}
    api = "https://www.googleapis.com/youtube/v3"
    me = requests.get(f"{api}/channels", params={"part": "id,snippet,contentDetails", "mine": "true"}, headers=h, timeout=60).json().get("items", [])
    if not me:
        raise RuntimeError("the YouTube sign-in has no channel")
    if e.get("expect_channel_id") and me[0]["id"] != e["expect_channel_id"]:
        raise RuntimeError(f"the {e['channel'].upper()}_YT sign-in posts to {me[0]['snippet']['title']} ({me[0]['id']}), not {e['expect_channel_id']}")
    uploads = me[0]["contentDetails"]["relatedPlaylists"]["uploads"]
    recent = requests.get(f"{api}/playlistItems", params={"part": "snippet", "playlistId": uploads, "maxResults": 25}, headers=h, timeout=60).json()
    for it in recent.get("items", []):   # never upload it twice
        if it["snippet"]["title"].strip() == e["title"].strip():
            vid = it["snippet"]["resourceId"]["videoId"]
            e.update(status="published", video_id=vid, permalink=f"https://youtube.com/shorts/{vid}"); save(e, "found already uploaded"); return
    path = asset_file(e["assets"][0])
    if DRY:
        note(e, "dry run: video downloaded and decrypted, sign-in checked; not uploaded"); save(e, "dry run ready"); return
    public_at = dt.datetime.strptime(e["public_at"], FMT).replace(tzinfo=dt.timezone.utc)
    status = {"privacyStatus": "private", "selfDeclaredMadeForKids": False, "embeddable": True, "license": "youtube",
              "containsSyntheticMedia": bool(e.get("synthetic"))}
    if public_at > now() + dt.timedelta(minutes=15):
        status["publishAt"] = public_at.strftime("%Y-%m-%dT%H:%M:%S.000Z")
    else:
        status["privacyStatus"] = "public"
    body = {"snippet": {"title": e["title"], "description": e.get("description", ""), "tags": e.get("tags", []),
                        "categoryId": e.get("category_id", "27"), "defaultLanguage": e.get("language", "en"),
                        "defaultAudioLanguage": e.get("language", "en")}, "status": status}
    size = os.path.getsize(path)
    start = requests.post("https://www.googleapis.com/upload/youtube/v3/videos", timeout=120,
                          params={"uploadType": "resumable", "part": "snippet,status"},
                          headers={**h, "Content-Type": "application/json; charset=UTF-8", "X-Upload-Content-Type": "video/mp4",
                                   "X-Upload-Content-Length": str(size)}, json=body)
    if start.status_code >= 400:
        raise RuntimeError(f"YouTube refused the upload ({start.status_code}): {start.text[:300]}")
    e["status"] = "publishing"; save(e, "uploading to YouTube")
    with open(path, "rb") as f:
        r = requests.put(start.headers["Location"], data=f, headers={**h, "Content-Type": "video/mp4", "Content-Length": str(size)}, timeout=3600)
    if r.status_code >= 400:
        raise RuntimeError(f"YouTube upload failed ({r.status_code}): {r.text[:300]}")
    vid = r.json()["id"]
    e.update(status="published", video_id=vid, permalink=f"https://youtube.com/shorts/{vid}", published_at=now().strftime(FMT))
    got = r.json().get("status", {})
    if status.get("publishAt") and not got.get("publishAt"):
        note(e, f"uploaded {vid}, but YouTube dropped the schedule (status {got}); check it in YouTube Studio")
        save(e, "uploaded without schedule"); alert(e, f"YouTube kept {vid} private without a schedule: {got}")
    else:
        note(e, f"uploaded {e['permalink']}, goes public {e['public_at']} UTC"); save(e, "uploaded to YouTube")
    try:
        drop_assets(e["assets"])
    except Exception:
        pass


# ------------------------------------------------------------------ main loop
def is_open(e):
    return e.get("channel") not in PAUSED_CHANNELS and e.get("status") not in ("published", "failed", "cancelled")


def open_jobs():
    return [e for e in load() if is_open(e)]


def relay():
    """Start the next run before this one ends, while any job is still open (the next one waits for this one to finish)."""
    if not KEEP or not open_jobs():
        return
    ref = os.environ.get("GITHUB_REF_NAME") or "main"
    try:
        r = requests.post(f"https://api.github.com/repos/{REPO}/actions/workflows/post.yml/dispatches", headers=GH, json={"ref": ref}, timeout=30)
        say(f"next run requested ({r.status_code})")
    except Exception as err:
        say(f"couldn't request the next run: {err}")


def todo(window=WINDOW):
    t = now(); out = []
    for e in load():
        if ONLY and e["id"] != ONLY:
            continue
        if not is_open(e):
            continue
        if e.get("retry_after") and not FORCE and dt.datetime.strptime(e["retry_after"], FMT).replace(tzinfo=dt.timezone.utc) > t:
            continue
        if FORCE or (when(e) - t).total_seconds() <= window:
            out.append(e)
    return sorted(out, key=when)


def act_at(e):
    lead = {"yt_comment": COMMENT_DELAY, "fb_reel": -FB_LEAD}.get(e["kind"], 0)
    return when(e) + dt.timedelta(seconds=lead)


def main():
    if "--check" in sys.argv:   # cheap first step: is anything due within the window? (no packages needed)
        print("due=" + ("true" if todo() or (KEEP and open_jobs()) else "false"))
        return
    subprocess.run(["git", "config", "user.name", "cloud-poster"], check=True)
    subprocess.run(["git", "config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com"], check=True)
    start = time.time(); said = set()
    while True:
        subprocess.run(["git", "pull", "-q", "--rebase"], check=False)   # pick up jobs the PC added meanwhile
        jobs = todo()
        if not jobs:
            if KEEP and open_jobs() and time.time() - start < RUN_LIMIT:
                time.sleep(60); continue
            say("nothing due within the window; done"); relay(); return
        for e in jobs:
            if e["id"] not in said:
                say(f"{e['id']}: due {e['publish_at']}" + (" (dry run)" if DRY else "")); said.add(e["id"])
        for e in [j for j in jobs if j["kind"] == "ig_reel" and not j.get("container")]:   # process Reels early
            try:
                ig_prepare(e)
            except Exception as err:
                fail(e, err)
        for e in sorted(todo(), key=act_at):
            if not FORCE and act_at(e) > now():
                continue
            try:
                if e["kind"] == "ig_reel":
                    if DRY:
                        ig_prepare(e); note(e, "dry run: processed and ready; not published"); save(e, "dry run ready"); continue
                    ig_publish(e, *ig_prepare(e))
                elif e["kind"] == "fb_reel":
                    if DRY:
                        asset_file(e["assets"][0]); note(e, "dry run: video downloaded and decrypted; not posted"); save(e, "dry run ready"); continue
                    fb_reel(e)
                elif e["kind"] == "yt_upload":
                    yt_upload(e)
                else:
                    yt_comment(e)
            except Exception as err:
                fail(e, err)
        if FORCE:
            return
        rest = [act_at(e) for e in todo()]
        if time.time() - start > RUN_LIMIT:
            say("run limit reached; the next run carries on"); relay(); return
        if not rest:
            if KEEP and open_jobs():
                time.sleep(60); continue
            say("all done"); return
        time.sleep(max(5, min(60, (min(rest) - now()).total_seconds())))


if __name__ == "__main__":
    main()
