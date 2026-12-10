"""One-off jobs pushed with the code: a .yaml file in gta6/jobs/ (e.g. a Short to post from a link) runs once on the
Mac, the next time the Shorts pipeline runs after the update arrives (within about 15 minutes). Its result shows in
`why`. A failed job is tried again on the next runs, up to 3 times, but never once it got as far as uploading (so
nothing is posted twice).

    command: post-link                 # post-link or post
    args: ["https://www.twitch.tv/videos/123", "--from", "1:02:03", "--to", "1:02:40", "--title", "..."]
    not_after: "2026-11-27T00:00:00+00:00"   # skip it if the Mac only gets it after this
"""
from __future__ import annotations

import datetime as dt
import fcntl
import re
import subprocess
import sys

import yaml

from .db import DB
from .settings import GTA6_DIR

JOBS_DIR = GTA6_DIR / "jobs"
ALLOWED = {"post-link", "post", "repost", "prune", "refresh"}
TRIES = 3


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def run_pending(s) -> None:
    if not JOBS_DIR.is_dir() or s.mode != "live" or not s.c("posting_enabled", True):
        return
    lock = open(s.data_dir / "jobs.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return
    db = DB(s.db_path, s.log_path)
    for path in sorted(JOBS_DIR.glob("*.yaml")):
        name = path.stem
        state = db.get(f"job:{name}") or {}
        if state.get("done") or state.get("tries", 0) >= TRIES:
            continue
        try:
            job = yaml.safe_load(path.read_text()) or {}
        except yaml.YAMLError as e:
            db.set(f"job:{name}", {"done": True, "result": f"couldn't read the job file: {e}"[:300]})
            continue
        cmd, args = str(job.get("command") or ""), [str(a) for a in job.get("args") or []]
        if cmd not in ALLOWED:
            db.set(f"job:{name}", {"done": True, "result": f"'{cmd}' isn't a command jobs may run"})
            continue
        late = job.get("not_after")
        if late and dt.datetime.fromisoformat(str(late)) < _now():
            db.set(f"job:{name}", {"done": True, "result": "skipped: it arrived after its not_after time"})
            db.event("job.expired", name, "skipped: it arrived after its not_after time")
            continue
        db.event("job.start", name, f"{cmd} {' '.join(args)}"[:300])
        try:
            p = subprocess.run([sys.executable, "-m", "pipeline", cmd, *args], cwd=GTA6_DIR, capture_output=True,
                               text=True, timeout=3600)
            out, rc = (p.stdout or "") + (p.stderr or ""), p.returncode
        except subprocess.TimeoutExpired as e:
            out, rc = str(e.stdout or "") + "\ntook over an hour, stopped", -1
        urls = re.findall(r"Posted[^\n]*?(https://youtube\.com/shorts/[\w-]+)", out) or \
            re.findall(r"https://youtube\.com/shorts/[\w-]+", out)
        url = urls[-1] if urls else ""                        # the new Short (a repost also names the old one)
        uploaded = "Uploading to YouTube" in out or "Deleting https://youtube.com" in out
        tries = state.get("tries", 0) + 1
        done = rc == 0 or uploaded
        last = [ln for ln in out.strip().splitlines() if ln.strip()][-1:] or [""]
        result = (f"posted {url}" if rc == 0 and url else "done" if rc == 0 else
                  f"failed ({'after uploading, not retried' if uploaded else f'try {tries} of {TRIES}'}): {last[0]}")
        db.set(f"job:{name}", {"done": done, "tries": tries, "rc": rc, "at": _now().isoformat(timespec="seconds"),
                               "result": result[:400], "output": out[-3000:]})
        db.event("job.done" if rc == 0 else "job.failed", name, result[:400], "info" if rc == 0 else "error")


def lines(s, db) -> list[str]:
    """What happened to each job, for `why`."""
    if not JOBS_DIR.is_dir():
        return []
    out = []
    for path in sorted(JOBS_DIR.glob("*.yaml")):
        st = db.get(f"job:{path.stem}") or {}
        what = st.get("result") or ("waiting for the next run" if not st else "running")
        out.append(f"  job {path.stem}: {what}")
    return out
