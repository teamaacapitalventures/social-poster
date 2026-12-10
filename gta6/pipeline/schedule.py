"""Pick the next open posting slot: daily cap, per-creator cap and minimum spacing."""
from __future__ import annotations

import datetime as dt


def booked(db) -> list[tuple[dt.datetime, str]]:
    rows = db.q("""SELECT p.publish_at, c.creator FROM posts p JOIN clips c ON c.id = p.clip_id
                   WHERE p.platform = 'youtube' AND p.publish_at IS NOT NULL""")
    return [(dt.datetime.fromisoformat(r["publish_at"]), r["creator"]) for r in rows]


def next_slot(s, db, creator: str, now: dt.datetime | None = None) -> dt.datetime | None:
    tz = s.tz
    now = (now or dt.datetime.now(dt.timezone.utc)).astimezone(tz)
    taken = booked(db)
    gap = dt.timedelta(minutes=s.c("min_gap_minutes", 90))
    for offset in range(s.c("schedule_ahead_days", 2) + 1):
        day = (now + dt.timedelta(days=offset)).date()
        today = [b for b in taken if b[0].astimezone(tz).date() == day]
        if len(today) >= s.c("daily_cap", 6):
            continue
        if sum(1 for _, c in today if c == creator) >= s.c("per_creator_daily_cap", 3):
            continue
        for hhmm in s.c("slots", []):
            hh, mm = (int(x) for x in str(hhmm).split(":"))
            slot = dt.datetime.combine(day, dt.time(hh, mm), tz)
            if slot < now + dt.timedelta(minutes=20):
                continue
            if any(abs(slot - t) < gap for t, _ in taken):
                continue
            return slot.astimezone(dt.timezone.utc)
    return None


def window_start(s, t: dt.datetime) -> dt.datetime | None:
    """Start of the posting window that t is in (post_window_minutes long, counted from midnight in s.tz)."""
    win = float(s.c("post_window_minutes", 0) or 0)
    if win <= 0:
        return None
    local = t.astimezone(s.tz)
    midnight = dt.datetime.combine(local.date(), dt.time(0, 0), s.tz)
    n = int((local - midnight).total_seconds() // (win * 60))
    return midnight + dt.timedelta(minutes=win * n)


def can_post_now(s, db, creator: str, now: dt.datetime | None = None) -> str | None:
    """For posting as soon as a Short is ready: None if it can go up now, otherwise why it has to wait."""
    tz = s.tz
    now = (now or dt.datetime.now(dt.timezone.utc)).astimezone(tz)
    taken = booked(db)
    today = [b for b in taken if b[0].astimezone(tz).date() == now.date()]
    if len(today) >= s.c("daily_cap", 6):
        return f"daily cap of {s.c('daily_cap', 6)} reached"
    if sum(1 for _, c in today if c == creator) >= s.c("per_creator_daily_cap", 3):
        return f"{creator} already has {s.c('per_creator_daily_cap', 3)} today"
    start = window_start(s, now)
    if start is not None:
        end = start + dt.timedelta(minutes=float(s.c("post_window_minutes")))
        if any(start <= t.astimezone(tz) < end for t, _ in taken if t <= now):
            return f"one Short per window: this window's is up, the next window opens {end.astimezone():%H:%M}"
    gap = dt.timedelta(minutes=s.c("min_gap_minutes", 90))
    near = [t for t, _ in taken if abs(now - t) < gap]
    if near:
        return f"last post was {int(min(abs(now - t) for t in near).total_seconds() // 60)} min ago (gap {s.c('min_gap_minutes', 90)} min)"
    return None
