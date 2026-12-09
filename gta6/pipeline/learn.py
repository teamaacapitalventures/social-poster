"""Learn from views: which streamers' Shorts actually get watched on this channel.

Every few hours the views of every Short this bot posted are checked on YouTube. A Short counts once it has been up a
day (before that YouTube is still testing it). Each streamer gets a weight from how often their Shorts became hits
compared with the channel as a whole, and the waiting Shorts are ranked by chat score x weight: a streamer whose
Shorts keep getting watched goes first, one whose Shorts never do drops down the line (but can still win with a huge
chat spike, so they get the odd chance to prove themselves again). New streamers start at x1.

Views of Shorts that were deleted (e.g. by `prune`) are remembered, so deleting flops doesn't make a streamer look
better than they are.
"""
from __future__ import annotations

import datetime as dt
import json
import re
from statistics import median

from .db import DB

DELETED = re.compile(r"shorts/([\w-]+) deleted \((\d+) views\)")


def _c(s, key: str, default):
    return s.c(f"learn.{key}", default)


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def remember(db, post_id: str, views: int) -> None:
    """Keep a Short's latest view count (so it still counts after the Short is deleted)."""
    db.set(f"views:{post_id}", {"views": int(views), "at": _now().isoformat(timespec="seconds")})


def _from_log(s) -> dict[str, int]:
    """View counts of Shorts deleted before views were remembered, from the event log ('... deleted (N views)')."""
    out: dict[str, int] = {}
    try:
        with open(s.log_path, encoding="utf-8") as f:
            for line in f:
                if "publish.deleted" not in line:
                    continue
                try:
                    m = DELETED.search(json.loads(line).get("msg") or "")
                except ValueError:
                    continue
                if m:
                    out[m.group(1)] = int(m.group(2))
    except OSError:
        pass
    return out


def refresh(s, db, force: bool = False) -> dict | None:
    """Re-check views on YouTube (at most every learn.refresh_hours) and work out each streamer's weight.
    Returns the stored table, or None when learning is off."""
    if not _c(s, "enabled", True):
        return None
    table = db.get("learn:table")
    if table and not force:
        age = (_now() - dt.datetime.fromisoformat(table["updated"])).total_seconds() / 3600
        if age < float(_c(s, "refresh_hours", 6)):
            return table
    rows = [dict(r) for r in db.q(
        """SELECT p.post_id, p.privacy, p.posted_at, p.publish_at, c.creator FROM posts p
           JOIN clips c ON c.id = p.clip_id WHERE p.platform='youtube' AND p.post_id IS NOT NULL""")]
    live = [r for r in rows if (r["privacy"] or "") != "deleted"]
    if live:
        from . import google_auth
        yt = google_auth.youtube(s)
        for i in range(0, len(live), 50):
            batch = live[i:i + 50]
            resp = yt.videos().list(part="statistics,status", id=",".join(r["post_id"] for r in batch)).execute()
            for v in resp.get("items", []):
                if ((v.get("status") or {}).get("privacyStatus")) == "public":
                    remember(db, v["id"], int((v.get("statistics") or {}).get("viewCount", 0)))
    table = build(s, db, rows)
    db.set("learn:table", table)
    return table


def build(s, db, rows: list[dict]) -> dict:
    """The weights from what's known: views per Short (remembered or from the log), Shorts up for a day or more."""
    logged = _from_log(s)
    min_age = float(_c(s, "min_age_hours", 24))
    now = _now()
    per: dict[str, list[int]] = {}
    for r in rows:
        when = r["publish_at"] or r["posted_at"]
        if not when or (now - dt.datetime.fromisoformat(when)).total_seconds() / 3600 < min_age:
            continue
        known = db.get(f"views:{r['post_id']}")
        views = known["views"] if known else logged.get(r["post_id"])
        if views is None:
            continue                                    # never public, or deleted before its views were seen
        per.setdefault(r["creator"], []).append(int(views))
    every = [v for vs in per.values() for v in vs]
    mid = median(every) if every else 0
    hit = max(int(_c(s, "hit_views", 30)), int(4 * mid))
    hits = sum(1 for v in every if v >= hit)
    rate = hits / len(every) if every else 0.0
    k = float(_c(s, "prior_shorts", 4))
    lo, hi = float(_c(s, "min_weight", 0.4)), float(_c(s, "max_weight", 2.5))
    creators = {}
    for name, vs in per.items():
        h = sum(1 for v in vs if v >= hit)
        weight = 1.0 if rate == 0 else min(max(((h + k * rate) / (len(vs) + k)) / rate, lo), hi)
        creators[name] = {"shorts": len(vs), "hits": h, "median": median(vs), "best": max(vs),
                          "weight": round(weight, 2)}
    return {"updated": now.isoformat(timespec="seconds"), "shorts": len(every), "median": mid, "hit_views": hit,
            "hits": hits, "creators": creators}


def weights(s, db) -> dict[str, float]:
    """creator handle -> weight (missing = 1.0). Nothing is fetched here: refresh() does that once per run."""
    if not _c(s, "enabled", True):
        return {}
    table = db.get("learn:table") or {}
    return {name: float(c["weight"]) for name, c in (table.get("creators") or {}).items()}


def rank(s, db, creator: str, score: float | None, cache: dict | None = None) -> float:
    """What the waiting Shorts are ordered by: chat score x the streamer's weight."""
    w = (cache if cache is not None else weights(s, db)).get(creator, 1.0)
    return (score or 0.0) * w


def lines(s, db, table: dict | None = None) -> list[str]:
    """The per-streamer table, best first, for `streamers` and `stats`."""
    table = table if table is not None else db.get("learn:table")
    if not table or not table.get("creators"):
        return ["  No Shorts have been up a day yet, so every streamer counts the same (x1)."]
    out = [f"  {table['shorts']} Shorts up a day or more; median {table['median']:.0f} views; a hit = "
           f"{table['hit_views']}+ views ({table['hits']} so far). Checked {_ago(table['updated'])}.",
           f"  {'streamer':<22} {'Shorts':>6} {'hits':>5} {'median':>7} {'best':>6}  weight"]
    for name, c in sorted(table["creators"].items(), key=lambda kv: (-kv[1]["weight"], -kv[1]["best"])):
        tag = "  (pushed down: no hits yet)" if c["hits"] == 0 and c["weight"] < 0.75 else ""
        out.append(f"  {name[:22]:<22} {c['shorts']:>6} {c['hits']:>5} {c['median']:>7.0f} {c['best']:>6}  "
                   f"x{c['weight']:.2f}{tag}")
    out.append("  Waiting Shorts go out by chat score x weight; streamers not listed yet count x1.")
    return out


def short_line(s, db) -> str:
    """One line for `why`: who's favoured and who's pushed down."""
    if not _c(s, "enabled", True):
        return "  Learning from views: off (config.yaml → learn.enabled)"
    table = db.get("learn:table") or {}
    cs = table.get("creators") or {}
    if not cs:
        return "  Learning from views: no Shorts up a day yet, every streamer counts the same"
    top = sorted(cs.items(), key=lambda kv: -kv[1]["weight"])
    up = ", ".join(f"{n} x{c['weight']:.1f}" for n, c in top[:3] if c["weight"] > 1.05)
    down = ", ".join(f"{n} x{c['weight']:.1f}" for n, c in top[::-1][:3] if c["weight"] < 0.95)
    return (f"  Learning from views (checked {_ago(table['updated'])}): favoured {up or 'nobody yet'}; "
            f"pushed down {down or 'nobody'}. `streamers` shows all")


def _ago(iso: str) -> str:
    mins = (_now() - dt.datetime.fromisoformat(iso)).total_seconds() / 60
    return f"{mins:.0f} min ago" if mins < 90 else f"{mins / 60:.0f} h ago"


def main(s) -> int:
    db = DB(s.db_path, s.log_path)
    table = refresh(s, db, force=True)
    if table is None:
        print("Learning from views is off (config.yaml → learn.enabled: false).")
        return 0
    print("== Streamers by how their Shorts do on YouTube ==")
    for line in lines(s, db, table):
        print(line)
    return 0
