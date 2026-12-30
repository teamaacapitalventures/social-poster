"""Intake for Dharmic Whys (dw), Pauranik Kyun (pk) and Nosy Cupboard (nc): turns an approved intake/<slug> branch into
queued jobs.

The studio's cloud session pushes intake/<slug> only after the owner has approved the videos. The branch holds
incoming/manifest.json and the MP4s. This script (run by .github/workflows/intake.yml):
  1. checks the manifest (only the channels in CHANNELS, times in the future, no job that already exists),
  2. encrypts each video with POSTER_KEY and attaches it to the release "media", as the studio PC does,
  3. writes the jobs into queue/ on main (yt_upload goes up to YouTube at once, scheduled; ig_reel waits for its minute),
  4. deletes the intake branch, so the plain videos don't stay in the repository, and starts post.yml.

manifest.json:
{"slug": "ravana-lessons", "items": [
  {"channel": "dw", "video": "incoming/dw.mp4",
   "youtube": {"title": "...", "description": "...", "tags": [], "language": "en", "category_id": "27",
               "expect_channel_id": "UC...", "public_at": "2026-12-11T19:00:00Z"},
   "instagram": {"caption": "...", "publish_at": "2026-12-11T19:00:00Z"}}]}
Either "youtube" or "instagram" may be left out of an item. An item may have its own "slug", so that one branch can
carry several videos for one channel; "youtube": {"synthetic": true} marks the video as made with AI on YouTube.

Comments on other people's YouTube videos (the daily comment drafts the owner approved) come the same way, as
{"slug": "comments-2026-12-16", "comments": [{"channel": "dw", "video_id": "...", "text": "...", "at": "2026-12-16T10:05:00Z"}]}
Each becomes a yt_comment job posted at its time. Checked here: no links or self-promotion, no text used before,
at most MAX_COMMENTS_A_DAY per channel per day.
"""
import base64, datetime as dt, glob, json, os, re, shutil, subprocess, sys, tempfile
import requests
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

FMT = "%Y-%m-%dT%H:%M:%SZ"
CHANNELS = {"dw", "pk", "nc"}       # this intake may only queue for these channels
MAX_COMMENTS_A_DAY = 10             # per channel, comments on other people's videos
BANNED = re.compile(r"https?://|www\.|\.com\b|youtu\.?be|subscribe|my channel|check out|सब्सक्राइब|मेरे चैनल", re.I)
REPO = os.environ["GITHUB_REPOSITORY"]
BRANCH = os.environ["BRANCH"]
GH = {"Authorization": f"Bearer {os.environ['GH_TOKEN']}", "Accept": "application/vnd.github+json"}


def now():
    return dt.datetime.now(dt.timezone.utc)


def stamp(s, what):
    try:
        t = dt.datetime.strptime(s, FMT).replace(tzinfo=dt.timezone.utc)
    except (TypeError, ValueError):
        sys.exit(f"{what}: {s!r} isn't a UTC time like 2026-12-11T19:00:00Z")
    if not now() < t < now() + dt.timedelta(days=30):
        sys.exit(f"{what}: {s} must be in the next 30 days")
    return s


def git(*a):
    subprocess.run(["git", *a], check=True)


def alert(msg):
    requests.post(f"https://api.github.com/repos/{REPO}/issues", headers=GH, timeout=30,
                  json={"title": f"Intake failed: {BRANCH}", "body": f"{msg}\n\nThe branch `{BRANCH}` was left in place so nothing is lost."})


# (width, target MB), largest first. Instagram gives up after about 30 seconds of processing, which depends on the picture
# size and the length, not the file size: for a 1:56 video 1080 and 720 wide mostly fail and 540 wide takes 22 s (26 Dec 2026).
# For a 2:30 video, 540 wide would take about 28 s, so the last one is 480 wide (about 23 s).
IG_VERSIONS = [(720, 6), (640, 6), (540, 6), (480, 5)]


# These channels' Reels also get the full-size video, which Instagram downloads itself (ig_fetch in run.py); the sizes above are
# then only the fallback.
FULL_REELS = {"dw", "pk"}


def ig_full(src, tmp, jid):
    """The approved video itself, unchanged apart from fast start."""
    path = os.path.join(tmp, f"{jid}-full.mp4")
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", src, "-c", "copy", "-movflags", "+faststart", path], check=True)
    return path


def ig_versions(src, tmp, jid):
    """Re-encode the video into the sizes in IG_VERSIONS (H.264 High, AAC, fast start), largest first."""
    dur = float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", src],
                               capture_output=True, text=True, check=True).stdout.strip())
    out = []
    for i, (w, mb) in enumerate(IG_VERSIONS):
        kbps = max(250, int(mb * 8 * 1024 / dur) - 96)
        path = os.path.join(tmp, f"{jid}-{i}.mp4")
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", src, "-vf", f"scale={w}:-2", "-c:v", "libx264", "-preset", "medium",
                        "-profile:v", "high", "-pix_fmt", "yuv420p", "-b:v", f"{kbps}k", "-maxrate", f"{int(kbps * 1.5)}k",
                        "-bufsize", f"{kbps * 2}k", "-c:a", "aac", "-b:a", "96k", "-ar", "44100", "-movflags", "+faststart", path],
                       check=True)
        print(f"{jid}: Instagram version {i}: {w} wide, {os.path.getsize(path) // 1048576} MB")
        out.append(path)
    return out


def norm(t):
    return re.sub(r"\W+", " ", t).strip().lower()


def comment_jobs(comments, slug):
    """yt_comment jobs for approved comments on other people's videos, after the checks in the docstring."""
    old = [json.load(open(f, encoding="utf-8")) for f in glob.glob("queue/*.json")]
    old = [j for j in old if j.get("kind") == "yt_comment" and j.get("external")]
    used = {norm(j["text"]) for j in old}
    per_day = {}
    for j in old:
        per_day[(j["channel"], j["publish_at"][:10])] = per_day.get((j["channel"], j["publish_at"][:10]), 0) + 1
    jobs = []
    for n, c in enumerate(comments, 1):
        ch, vid, text = c.get("channel"), c.get("video_id", ""), (c.get("text") or "").strip()
        jid = f"{ch}--{slug}--c{n:02d}"
        if ch not in CHANNELS:
            sys.exit(f"{jid}: channel {ch!r} isn't one this intake may post to")
        if not re.fullmatch(r"[A-Za-z0-9_-]{11}", vid):
            sys.exit(f"{jid}: {vid!r} isn't a YouTube video id")
        if not 10 <= len(text) <= 500 or BANNED.search(text):
            sys.exit(f"{jid}: the text must be 10 to 500 characters with no links or self-promotion")
        if norm(text) in used:
            sys.exit(f"{jid}: this text was already used in another comment")
        at = stamp(c.get("at"), f"{jid} at")
        key = (ch, at[:10]); per_day[key] = per_day.get(key, 0) + 1
        if per_day[key] > MAX_COMMENTS_A_DAY:
            sys.exit(f"{jid}: more than {MAX_COMMENTS_A_DAY} comments for {ch} on {at[:10]}")
        if os.path.exists(f"queue/{jid}.json"):
            sys.exit(f"job {jid} is already queued")
        used.add(norm(text))
        jobs.append({"id": jid, "channel": ch, "slug": slug, "kind": "yt_comment", "external": True, "video_id": vid,
                     "text": text, "publish_at": at, "assets": [], "status": "pending", "created": now().strftime(FMT), "log": []})
    return jobs


def main():
    m = json.load(open("incoming/manifest.json", encoding="utf-8"))
    slug = m["slug"]
    if not slug or any(c not in "abcdefghijklmnopqrstuvwxyz0123456789-" for c in slug):
        sys.exit(f"bad slug {slug!r}")
    jobs, files = comment_jobs(m.get("comments", []), slug), []
    tmp = tempfile.mkdtemp()
    for it in m.get("items", []):
        ch = it["channel"]
        if ch not in CHANNELS:
            sys.exit(f"channel {ch!r} isn't one this intake may post to")
        src = os.path.normpath(it["video"])
        if not src.startswith("incoming/") or not os.path.isfile(src):
            sys.exit(f"video {src} is missing")
        for kind, part in (("yt", it.get("youtube")), ("ig", it.get("instagram"))):
            if not part:
                continue
            own = it.get("slug", slug)
            if not re.fullmatch(r"[a-z0-9-]+", own):
                sys.exit(f"bad slug {own!r}")
            jid = f"{ch}--{own}--{kind}"
            if os.path.exists(f"queue/{jid}.json") or any(j["id"] == jid for j in jobs):
                sys.exit(f"job {jid} is already queued")
            if kind == "ig":      # Instagram gets smaller versions; the poster uses the first it accepts
                assets = []
                for i, version in enumerate(ig_versions(src, tmp, jid)):
                    asset = f"{jid}--{i}.mp4.enc"; files.append((None, version, asset)); assets.append(asset)
            else:
                asset = f"{jid}--0.mp4.enc"; files.append((None, src, asset)); assets = [asset]
            base = {"id": jid, "channel": ch, "slug": own, "assets": assets, "status": "pending",
                    "created": now().strftime(FMT), "log": []}
            if kind == "yt":
                y = part
                jobs.append({**base, "kind": "yt_upload", "publish_at": now().strftime(FMT),
                             "public_at": stamp(y["public_at"], f"{jid} public_at"), "title": y["title"][:100],
                             "description": y.get("description", "")[:4900], "tags": y.get("tags", [])[:30],
                             "language": y.get("language", "en"), "category_id": str(y.get("category_id", "27")),
                             "expect_channel_id": y.get("expect_channel_id"), "synthetic": bool(y.get("synthetic"))})
            else:
                jobs.append({**base, "kind": "ig_reel", "publish_at": stamp(part["publish_at"], f"{jid} publish_at"),
                             "caption": part["caption"][:2200], "cover_url": None, "first_comment": None})
                if ch in FULL_REELS:
                    full = f"{jid}--full.mp4.enc"; files.append((None, ig_full(src, tmp, jid), full)); jobs[-1]["full"] = full
    if not jobs:
        sys.exit("the manifest has nothing to post")

    # 2. encrypt and attach, exactly as poster/run.py's asset_file() reads them back
    key = AESGCM(base64.b64decode(os.environ["POSTER_KEY"]))
    rel = requests.get(f"https://api.github.com/repos/{REPO}/releases/tags/media", headers=GH, timeout=60).json()
    have = {a["name"] for a in rel.get("assets", [])}
    for out, src, asset in files:
        if asset in have:
            continue
        nonce = os.urandom(12)
        blob = nonce + key.encrypt(nonce, open(src, "rb").read(), asset.encode())
        r = requests.post(f"https://uploads.github.com/repos/{REPO}/releases/{rel['id']}/assets", params={"name": asset},
                          headers={**GH, "Content-Type": "application/octet-stream"}, data=blob, timeout=900)
        if r.status_code >= 300:
            sys.exit(f"couldn't attach {asset}: {r.status_code} {r.text[:200]}")
        print(f"attached {asset} ({len(blob) // 1024} KB)")

    # 3. queue on main
    keep = tempfile.mkdtemp()
    shutil.copy("incoming/manifest.json", keep)
    git("fetch", "-q", "origin", "main"); git("checkout", "-q", "-B", "main", "origin/main")
    git("config", "user.name", "cloud-poster"); git("config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com")
    for j in jobs:
        json.dump(j, open(f"queue/{j['id']}.json", "w", encoding="utf-8"), indent=1, ensure_ascii=False)
        git("add", f"queue/{j['id']}.json")
    git("commit", "-q", "-m", f"intake {slug}: " + ", ".join(j["id"] for j in jobs))
    for _ in range(5):
        if subprocess.run(["git", "push", "-q", "origin", "main"]).returncode == 0:
            break
        git("pull", "-q", "--rebase", "origin", "main")
    else:
        sys.exit("couldn't push the queue to main")
    for j in jobs:
        print(f"queued {j['id']} ({j['kind']}, {j.get('public_at') or j['publish_at']})")

    # 4. remove the plain videos from the repository and start the poster
    requests.delete(f"https://api.github.com/repos/{REPO}/git/refs/heads/{BRANCH}", headers=GH, timeout=30)
    r = requests.post(f"https://api.github.com/repos/{REPO}/actions/workflows/post.yml/dispatches", headers=GH,
                      json={"ref": "main"}, timeout=30)
    print(f"intake branch deleted; poster started ({r.status_code})")


if __name__ == "__main__":
    try:
        main()
    except SystemExit as e:
        if e.code not in (0, None):
            alert(str(e.code))
        raise
