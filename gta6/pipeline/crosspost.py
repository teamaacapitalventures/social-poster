"""Cross-posting: each Short that goes up on YouTube is also posted to TikTok and Instagram.

When a Short is posted to YouTube, a copy (video + captions for each app) is queued. A background job (`crosspost
--auto`, every 15 minutes on the Mac) posts the best queued Short (biggest chat spike first) to each app that's set up,
within that app's daily cap and spacing. Queued Shorts older than crosspost.max_age_hours are dropped.

- TikTok: drives a normal, visible browser on this machine that's logged into the account (`tiktok-login`, once).
  It uploads on TikTok's own upload page like a person would and pastes the caption. No attempt is made to hide that
  it's automated; TikTok's rules don't allow automated posting through the website, so the account carries that risk.
- Instagram: the official Instagram Graph API (Reels, resumable upload from this machine), set up once with
  `instagram-setup`.
"""
from __future__ import annotations

import datetime as dt
import json
import re
import shutil
import sys
import time
from pathlib import Path

from . import intake
from .db import DB
from .publish import base

PLATFORMS = ("tiktok", "instagram")
TIKTOK_UPLOAD = "https://www.tiktok.com/creator-center/upload?lang=en"
TIKTOK_LOGIN = "https://www.tiktok.com/login"


def _say(msg: str) -> None:
    print(msg, flush=True)


def queue_dir(s) -> Path:
    d = s.data_dir / "crosspost"
    d.mkdir(parents=True, exist_ok=True)
    return d


# --- captions ---------------------------------------------------------------------------------------------------
def captions(clip: dict, creator, source: dict) -> dict:
    name = base.display_name(creator, source, clip)
    where, link = base.platform(creator, source)
    title = re.sub(r"\s*#\w+", "", clip.get("title") or "").strip() or "GTA 6 moment"
    credit = f"🎮 Credit: {name} ({link.replace('https://', '').replace('www.', '')})"
    tags = ["#GTA6", "#GTAVI", base._tag(name), base._tag(name) + "Clips", "#GTA6Clips", "#Gaming",
            "#Twitch" if where == "Twitch" else "#Kick"]
    tags = list(dict.fromkeys(t for t in tags if len(t) > 1))
    return {
        "tiktok": f"{title} {credit} " + " ".join(tags),
        "instagram": f"{title}\n\n{credit}\n\nFollow for daily GTA 6 moments.\n\n" + " ".join(tags + ["#GrandTheftAuto6",
                                                                                                    "#Reels"]),
    }


def ready(s, platform: str) -> bool:
    """Set up on this machine and turned on in config."""
    if not s.c(f"crosspost.{platform}.enabled", True):
        return False
    if platform == "tiktok":
        return (s.data_dir / "tiktok-profile" / ".logged-in").exists()
    return (s.data_dir / "secrets" / "instagram.json").exists()


def enqueue(s, db, clip: dict, creator, source: dict, short: Path, cover_at: float | None = None) -> None:
    """Called right after a Short goes up on YouTube (before its files are cleaned up)."""
    wanted = [p for p in PLATFORMS if ready(s, p)]
    if not wanted or not short.exists() or db.get(f"xqueued:{clip['id']}"):
        return                                               # nowhere to send it, or already sent there
    db.set(f"xqueued:{clip['id']}", True)
    d = queue_dir(s) / intake.safe(clip["id"])
    d.mkdir(parents=True, exist_ok=True)
    shutil.copy2(short, d / "short.mp4")
    m = (intake.twitch_meta(source).get("moment") or {}) if source.get("kind") == "twitch" else {}
    (d / "item.json").write_text(json.dumps({
        "clip_id": clip["id"], "title": clip.get("title"), "captions": captions(clip, creator, source),
        "score": m.get("score"), "queued_at": time.time(), "cover_ms": int((cover_at or 0) * 1000),
        "platforms": wanted}, ensure_ascii=False, indent=1))
    db.event("crosspost.queued", clip["id"], f"queued for {', '.join(wanted)}")


# --- scheduling ---------------------------------------------------------------------------------------------------
def _done(db, platform: str) -> list[dict]:
    return [json.loads(r["value"]) for r in db.q("SELECT value FROM kv WHERE key LIKE ?", f"xpost:{platform}:%")]


def can_post(s, db, platform: str, now: float | None = None) -> str | None:
    now = now or time.time()
    posted = [d for d in _done(db, platform) if d.get("id")]
    today = dt.datetime.fromtimestamp(now, s.tz).date()
    n_today = sum(1 for d in posted if dt.datetime.fromtimestamp(d["at"], s.tz).date() == today)
    cap = int(s.c(f"crosspost.{platform}.daily_cap", 10))
    if n_today >= cap:
        return f"{n_today} posted today (cap {cap})"
    gap = float(s.c(f"crosspost.{platform}.min_gap_minutes", 60)) * 60
    last = max((d["at"] for d in posted), default=0)
    if now - last < gap:
        return f"last post {int((now - last) // 60)} min ago (gap {int(gap // 60)} min)"
    return None


def queued(s, db, platform: str) -> list[tuple[Path, dict]]:
    """Waiting for this platform, biggest chat spike first; stale ones are removed."""
    out = []
    max_age = float(s.c("crosspost.max_age_hours", 24)) * 3600
    for f in queue_dir(s).glob("*/item.json"):
        try:
            item = json.loads(f.read_text())
        except (OSError, ValueError):
            continue
        if time.time() - item["queued_at"] > max_age:
            shutil.rmtree(f.parent, ignore_errors=True)
            continue
        key = f"xpost:{platform}:{item['clip_id']}"
        rec = db.get(key) or {}
        if platform in item["platforms"] and not rec.get("id") and rec.get("tries", 0) < 3:
            out.append((f.parent, item))
    return sorted(out, key=lambda x: -(x[1].get("score") or 0))


def _finish(s, d: Path, item: dict, db) -> None:
    """Delete the queued copy once every platform it was meant for has it (or gave up)."""
    if all((db.get(f"xpost:{p}:{item['clip_id']}") or {}).get("id") or
           (db.get(f"xpost:{p}:{item['clip_id']}") or {}).get("tries", 0) >= 3 for p in item["platforms"]):
        shutil.rmtree(d, ignore_errors=True)


class LoginNeeded(RuntimeError):
    pass


# --- TikTok (browser) ---------------------------------------------------------------------------------------------
def _browser(s, headless: bool | None = None):
    from playwright.sync_api import sync_playwright
    pw = sync_playwright().start()
    profile = s.data_dir / "tiktok-profile"
    profile.mkdir(parents=True, exist_ok=True)
    if headless is None:
        headless = bool(s.c("crosspost.tiktok.headless", False))
    if s.c("crosspost.tiktok.browser_path"):
        extra = {"executable_path": str(s.c("crosspost.tiktok.browser_path"))}
    elif Path("/Applications/Google Chrome.app").exists():
        extra = {"channel": "chrome"}                       # the Chrome already on this Mac: nothing to download
    else:
        extra = {}
    ctx = pw.chromium.launch_persistent_context(str(profile), headless=headless, viewport={"width": 1280, "height": 900},
                                                locale="en-US", **extra)
    return pw, ctx


def _logged_in(s, db=None) -> int:
    (s.data_dir / "tiktok-profile" / ".logged-in").write_text(str(time.time()))
    (db or DB(s.db_path, s.log_path)).set("tiktok:needs_login", False)
    _say(f"Logged in. Shorts will now also go to TikTok (up to {s.c('crosspost.tiktok.daily_cap', 10)} a day).")
    return 0


def _has_session(s) -> bool:
    pw, ctx = _browser(s, headless=True)
    try:
        return any(c["name"] == "sessionid" and c["value"] for c in ctx.cookies("https://www.tiktok.com"))
    finally:
        ctx.close()
        pw.stop()


def _read_cookies(path: Path) -> list[dict]:
    """tiktok.com cookies from a cookies.txt (Netscape) or JSON export of a browser cookie extension."""
    text = path.read_text(errors="replace").strip()
    out = []
    if text.startswith("["):
        for c in json.loads(text):
            dom = c.get("domain", "")
            if "tiktok.com" not in dom:
                continue
            same = str(c.get("sameSite") or "Lax").capitalize()
            out.append({"name": c["name"], "value": c["value"], "domain": dom, "path": c.get("path", "/"),
                        "expires": float(c.get("expirationDate") or c.get("expires") or -1),
                        "secure": bool(c.get("secure")), "httpOnly": bool(c.get("httpOnly")),
                        "sameSite": same if same in ("Lax", "Strict", "None") else "Lax"})
        return out
    for line in text.splitlines():
        if line.startswith("#HttpOnly_"):
            line, http_only = line[len("#HttpOnly_"):], True
        elif line.startswith("#") or not line.strip():
            continue
        else:
            http_only = False
        parts = line.split("\t")
        if len(parts) < 7 or "tiktok.com" not in parts[0]:
            continue
        out.append({"name": parts[5], "value": parts[6], "domain": parts[0], "path": parts[2],
                    "expires": float(parts[4] or -1) or -1, "secure": parts[3].upper() == "TRUE",
                    "httpOnly": http_only, "sameSite": "Lax"})
    return out


def tiktok_login(s, chrome: bool = False, cookies: str | None = None) -> int:
    """Log the bot's browser profile in to TikTok, once. Three ways:
    - default: a browser window opens on TikTok's login page; you log in yourself (2FA etc.).
    - chrome=True (Mac): ordinary Google Chrome (not driven by the bot) opens with the bot's profile; you log in and
      quit that Chrome window (Cmd+Q). Use this if TikTok refuses the login in the first way.
    - cookies=FILE: import your tiktok.com cookies, exported (cookies.txt or JSON) from a browser you're logged in on.
    """
    import subprocess
    profile = s.data_dir / "tiktok-profile"
    profile.mkdir(parents=True, exist_ok=True)
    if cookies:
        jar = _read_cookies(Path(cookies).expanduser())
        if not any(c["name"] == "sessionid" for c in jar):
            _say("That file has no TikTok 'sessionid' cookie: export the cookies while logged in on tiktok.com.")
            return 1
        pw, ctx = _browser(s, headless=True)
        try:
            ctx.add_cookies(jar)
        finally:
            ctx.close()
            pw.stop()
        if _has_session(s):
            return _logged_in(s)
        _say("The cookies didn't stick in the bot's browser profile.")
        return 1
    if chrome:
        if sys.platform != "darwin" or not Path("/Applications/Google Chrome.app").exists():
            _say("This needs Google Chrome installed on the Mac.")
            return 1
        subprocess.run(["open", "-na", "Google Chrome", "--args", f"--user-data-dir={profile}", "--no-first-run",
                        TIKTOK_LOGIN])
        _say("A separate Google Chrome window opened on TikTok's login page (the bot's own profile, not your usual "
             "Chrome). Log in there, check you're on your TikTok, then quit THAT Chrome window with Cmd+Q. "
             "Waiting up to 15 minutes...")
        time.sleep(5)
        for _ in range(450):
            p = subprocess.run(["pgrep", "-f", f"user-data-dir={profile}"], capture_output=True, text=True)
            if not p.stdout.strip():
                break
            time.sleep(2)
        else:
            _say("That Chrome window is still open after 15 minutes. Quit it (Cmd+Q) and run tiktok-login --chrome again.")
            return 1
        if _has_session(s):
            return _logged_in(s)
        _say("No TikTok login was saved in that window. Run tiktok-login --chrome again and log in before quitting.")
        return 1
    pw, ctx = _browser(s, headless=False)
    try:
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto(TIKTOK_LOGIN)
        _say("Log in to the TikTok account in the browser window that just opened (take your time; this waits up to "
             "10 minutes).")
        for _ in range(300):
            if any(c["name"] == "sessionid" and c["value"] for c in ctx.cookies()):
                return _logged_in(s)
            time.sleep(2)
        _say("Didn't see a login within 10 minutes. If TikTok refused it, try: tiktok-login --chrome")
        return 1
    finally:
        ctx.close()
        pw.stop()


def _find(page, selector: str):
    """The first frame (page or iframe) that has `selector`, with the element."""
    for frame in page.frames:
        try:
            el = frame.query_selector(selector)
        except Exception:  # noqa: BLE001 - frame went away
            continue
        if el:
            return frame, el
    return None, None


def _dismiss(frame) -> None:
    for text in ("Not now", "Got it", "Decline optional cookies", "Allow all"):
        try:
            b = frame.query_selector(f"button:has-text('{text}')")
            if b and b.is_visible():
                b.click()
                time.sleep(0.5)
        except Exception:  # noqa: BLE001
            pass


def tiktok_upload(s, video: Path, caption: str, dry: bool = False, upload_url: str = TIKTOK_UPLOAD) -> str:
    """Uploads one video on TikTok's upload page. Returns "posted" (or "dry" when dry). Raises on failure."""
    shots = s.data_dir / "crosspost"
    pw, ctx = _browser(s)
    page = ctx.pages[0] if ctx.pages else ctx.new_page()
    try:
        page.goto(upload_url, wait_until="domcontentloaded", timeout=60000)
        time.sleep(4)
        if "/login" in page.url:
            raise LoginNeeded("TikTok isn't logged in on this machine any more: run tiktok-login")
        frame, file_input = None, None
        for _ in range(30):
            frame, file_input = _find(page, "input[type='file']")
            if file_input:
                break
            time.sleep(1)
        if not file_input:
            raise RuntimeError("couldn't find TikTok's upload button")
        file_input.set_input_files(str(video))
        editor = None
        for _ in range(90):                                     # the caption box appears once the file is accepted
            _dismiss(frame)
            editor = frame.query_selector("div[contenteditable='true']")
            if editor and editor.is_visible():
                break
            time.sleep(1)
        if not editor:
            raise RuntimeError("TikTok didn't open the caption box after the upload")
        editor.click()
        page.keyboard.press("Meta+A" if sys.platform == "darwin" else "Control+A")
        page.keyboard.press("Backspace")
        for word in caption.split(" "):                         # hashtags: give TikTok's suggestion list a moment
            page.keyboard.type(word + " ", delay=25)
            if word.startswith("#"):
                time.sleep(1.2)
        post = None
        for _ in range(180):                                    # wait until the upload has finished processing
            _dismiss(frame)
            post = frame.query_selector("button[data-e2e='post_video_button']") or \
                frame.query_selector("button:has-text('Post')")
            if post and post.is_enabled() and (post.get_attribute("aria-disabled") or "false") != "true" and \
                    not frame.query_selector("text=Uploading"):
                break
            time.sleep(1)
        else:
            raise RuntimeError("the upload didn't finish in 3 minutes")
        if dry:
            page.screenshot(path=str(shots / "tiktok-dry-run.png"))
            return "dry"
        post.click()
        time.sleep(2)
        now_btn = frame.query_selector("button:has-text('Post now')")
        if now_btn and now_btn.is_visible():
            now_btn.click()
        for _ in range(60):
            if frame.query_selector("text=/Your video has been uploaded|Video published|Manage your posts/i") or \
                    "/content" in page.url:
                return "posted"
            time.sleep(1)
        page.screenshot(path=str(shots / "tiktok-unconfirmed.png"))
        return "unconfirmed"
    except Exception:
        try:
            page.screenshot(path=str(shots / "tiktok-error.png"))
        except Exception:  # noqa: BLE001
            pass
        raise
    finally:
        ctx.close()
        pw.stop()


# --- Instagram (official API) -----------------------------------------------------------------------------------------
def _ig(s) -> dict:
    return json.loads((s.data_dir / "secrets" / "instagram.json").read_text())


def _graph(s) -> str:
    return f"https://graph.facebook.com/{s.c('crosspost.instagram.graph_version', 'v25.0')}"


def instagram_upload(s, video: Path, caption: str, cover_ms: int = 0, http=None) -> str:
    """Posts a Reel with the resumable upload. Returns the Instagram media ID."""
    import requests
    http = http or requests
    cfg = _ig(s)
    token, ig = cfg["token"], cfg["ig_user_id"]
    r = http.post(f"{_graph(s)}/{ig}/media", data={
        "media_type": "REELS", "upload_type": "resumable", "caption": caption, "share_to_feed": "true",
        "thumb_offset": str(cover_ms), "access_token": token}, timeout=60)
    body = r.json()
    if "id" not in body:
        raise RuntimeError(f"Instagram: {body.get('error', body)}")
    container = body["id"]
    up = http.post(body.get("uri") or f"https://rupload.facebook.com/ig-api-upload/"
                   f"{s.c('crosspost.instagram.graph_version', 'v25.0')}/{container}",
                   headers={"Authorization": f"OAuth {token}", "offset": "0", "file_size": str(video.stat().st_size)},
                   data=video.read_bytes(), timeout=600)
    if not (up.json() or {}).get("success"):
        raise RuntimeError(f"Instagram upload: {up.text[:300]}")
    for _ in range(90):                                         # Instagram processes the video
        st = http.get(f"{_graph(s)}/{container}", params={"fields": "status_code,status", "access_token": token},
                      timeout=30).json()
        code = st.get("status_code")
        if code == "FINISHED":
            break
        if code in ("ERROR", "EXPIRED"):
            raise RuntimeError(f"Instagram couldn't process the video: {st.get('status')}")
        time.sleep(10)
    else:
        raise RuntimeError("Instagram took over 15 minutes to process the video")
    pub = http.post(f"{_graph(s)}/{ig}/media_publish", data={"creation_id": container, "access_token": token},
                    timeout=60).json()
    if "id" not in pub:
        raise RuntimeError(f"Instagram publish: {pub.get('error', pub)}")
    return pub["id"]


def instagram_setup(s, app_id: str, app_secret: str, short_token: str, http=None) -> int:
    """Turns a short-lived user token (Graph API Explorer) into a lasting Page token and finds the Instagram account."""
    import requests
    http = http or requests
    g = _graph(s)
    long = http.get(f"{g}/oauth/access_token", params={"grant_type": "fb_exchange_token", "client_id": app_id,
                                                       "client_secret": app_secret, "fb_exchange_token": short_token},
                    timeout=30).json()
    if "access_token" not in long:
        _say(f"Meta didn't accept that: {long.get('error', long)}")
        return 1
    pages = http.get(f"{g}/me/accounts", params={"fields": "name,access_token,instagram_business_account{id,username}",
                                                 "access_token": long["access_token"]}, timeout=30).json()
    found = [p for p in pages.get("data", []) if p.get("instagram_business_account")]
    if not found:
        _say("None of your Facebook Pages has an Instagram professional account linked. Link it in the Instagram app "
             "(Settings → Account Center or Edit profile → Page), then run this again.")
        return 1
    p = found[0]
    ig = p["instagram_business_account"]
    path = s.data_dir / "secrets" / "instagram.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"token": p["access_token"], "ig_user_id": ig["id"], "username": ig.get("username"),
                                "page": p.get("name"), "set_at": time.time()}))
    path.chmod(0o600)
    _say(f"Instagram set up: @{ig.get('username')} (via the Facebook Page \"{p.get('name')}\"). Shorts will now also "
         f"go to Instagram as Reels (up to {s.c('crosspost.instagram.daily_cap', 10)} a day).")
    return 0


# --- the background job ---------------------------------------------------------------------------------------------
def post_next(s, db, platform: str, dry: bool = False, force: bool = False) -> str:
    if platform == "tiktok" and db.get("tiktok:needs_login"):
        return "TikTok needs logging in again: run tiktok-login"
    wait = None if force else can_post(s, db, platform)
    if wait:
        return f"waiting: {wait}"
    items = queued(s, db, platform)
    if not items:
        return "nothing queued"
    d, item = items[0]
    key = f"xpost:{platform}:{item['clip_id']}"
    rec = db.get(key) or {}
    caption = item["captions"][platform]
    try:
        if platform == "tiktok":
            result = tiktok_upload(s, d / "short.mp4", caption, dry=dry)
            if result == "dry":
                return f"dry run done: screenshot in {s.data_dir / 'crosspost' / 'tiktok-dry-run.png'} (not posted)"
            vid = result                                        # "posted" or "unconfirmed" (never retried: no doubles)
        else:
            if dry:
                return "dry run: Instagram has no dry run (it would post)"
            vid = instagram_upload(s, d / "short.mp4", caption, item.get("cover_ms", 0))
        db.set(key, {"id": vid, "at": time.time(), "title": item["title"]})
        db.event(f"crosspost.{platform}", item["clip_id"], f"{vid}: {item['title']}")
        _finish(s, d, item, db)
        return f"posted to {platform}: {item['title']}" + (" (not confirmed: check the app)" if vid == "unconfirmed" else "")
    except LoginNeeded as e:
        db.set("tiktok:needs_login", True)
        db.event("crosspost.tiktok_login", msg=str(e), level="error")
        return str(e)
    except Exception as e:  # noqa: BLE001 - recorded; tried again later, at most 3 times
        rec["tries"] = rec.get("tries", 0) + 1
        db.set(key, rec)
        db.event(f"crosspost.{platform}_error", item["clip_id"], f"try {rec['tries']} of 3: {type(e).__name__}: {e}"[:400],
                 "error")
        _finish(s, d, item, db)
        return f"failed ({rec['tries']} of 3): {e}"


def auto(s) -> int:
    import fcntl
    lock = open(s.data_dir / "crosspost.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return 0
    db = DB(s.db_path, s.log_path)
    for p in PLATFORMS:
        if ready(s, p):
            print(f"{p}: {post_next(s, db, p)}", flush=True)
    return 0


def status_lines(s, db) -> list[str]:
    out = []
    for p in PLATFORMS:
        if not ready(s, p):
            how = "run tiktok-login" if p == "tiktok" else "run instagram-setup"
            out.append(f"{p.capitalize()}: not set up ({how})")
            continue
        posted = [d for d in _done(db, p) if d.get("id")]
        today = dt.datetime.now(s.tz).date()
        n = sum(1 for d in posted if dt.datetime.fromtimestamp(d["at"], s.tz).date() == today)
        note = "needs logging in again (run tiktok-login)" if p == "tiktok" and db.get("tiktok:needs_login") else \
            (can_post(s, db, p) or "can post now")
        out.append(f"{p.capitalize()}: {n} posted today, {len(queued(s, db, p))} queued; {note}")
    return out


def main(s, args) -> int:
    db = DB(s.db_path, s.log_path)
    if args.auto:
        return auto(s)
    for line in status_lines(s, db):
        _say(line)
    for p in ([args.platform] if args.platform else PLATFORMS):
        if (args.now or args.dry) and ready(s, p):
            _say(f"{p}: {post_next(s, db, p, dry=args.dry, force=True)}")
    return 0
