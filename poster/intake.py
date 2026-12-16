"""Intake for Dharmic Whys (dw) and Pauranik Kyun (pk): turns an approved intake/<slug> branch into queued jobs.

The studio's cloud session pushes intake/<slug> only after the owner has approved the videos. The branch holds
incoming/manifest.json and the MP4s. This script (run by .github/workflows/intake.yml):
  1. checks the manifest (only the dw and pk channels, times in the future, no job that already exists),
  2. encrypts each video with POSTER_KEY and attaches it to the release "media", as the studio PC does,
  3. writes the jobs into queue/ on main (yt_upload goes up to YouTube at once, scheduled; ig_reel waits for its minute),
  4. deletes the intake branch, so the plain videos don't stay in the repository, and starts post.yml.

manifest.json:
{"slug": "ravana-lessons", "items": [
  {"channel": "dw", "video": "incoming/dw.mp4",
   "youtube": {"title": "...", "description": "...", "tags": [], "language": "en", "category_id": "27",
               "expect_channel_id": "UC...", "public_at": "2026-12-11T19:00:00Z"},
   "instagram": {"caption": "...", "publish_at": "2026-12-11T19:00:00Z"}}]}
Either "youtube" or "instagram" may be left out of an item.
"""
import base64, datetime as dt, json, os, shutil, subprocess, sys, tempfile
import requests
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

FMT = "%Y-%m-%dT%H:%M:%SZ"
CHANNELS = {"dw", "pk"}             # this intake may only queue for these two channels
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


def main():
    m = json.load(open("incoming/manifest.json", encoding="utf-8"))
    slug = m["slug"]
    if not slug or any(c not in "abcdefghijklmnopqrstuvwxyz0123456789-" for c in slug):
        sys.exit(f"bad slug {slug!r}")
    jobs, files = [], []
    tmp = tempfile.mkdtemp()
    for it in m["items"]:
        ch = it["channel"]
        if ch not in CHANNELS:
            sys.exit(f"channel {ch!r} isn't one this intake may post to")
        src = os.path.normpath(it["video"])
        if not src.startswith("incoming/") or not os.path.isfile(src):
            sys.exit(f"video {src} is missing")
        for kind, part in (("yt", it.get("youtube")), ("ig", it.get("instagram"))):
            if not part:
                continue
            jid = f"{ch}--{slug}--{kind}"
            if os.path.exists(f"queue/{jid}.json"):
                sys.exit(f"job {jid} is already queued")
            asset = f"{jid}--0.mp4.enc"
            files.append((os.path.join(tmp, asset), src, asset))
            base = {"id": jid, "channel": ch, "slug": slug, "assets": [asset], "status": "pending",
                    "created": now().strftime(FMT), "log": []}
            if kind == "yt":
                y = part
                jobs.append({**base, "kind": "yt_upload", "publish_at": now().strftime(FMT),
                             "public_at": stamp(y["public_at"], f"{jid} public_at"), "title": y["title"][:100],
                             "description": y.get("description", "")[:4900], "tags": y.get("tags", [])[:30],
                             "language": y.get("language", "en"), "category_id": str(y.get("category_id", "27")),
                             "expect_channel_id": y.get("expect_channel_id")})
            else:
                jobs.append({**base, "kind": "ig_reel", "publish_at": stamp(part["publish_at"], f"{jid} publish_at"),
                             "caption": part["caption"][:2200], "cover_url": None, "first_comment": None})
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
