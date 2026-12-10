"""SQLite state: every source, clip and post has a row, so a crash or re-run never repeats work or posts twice."""
from __future__ import annotations

import datetime as dt
import json
import sqlite3
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS sources (
  id TEXT PRIMARY KEY,            -- yt:<videoId> | drive:<fileId>
  creator TEXT NOT NULL,
  kind TEXT NOT NULL,             -- youtube | drive
  url TEXT, title TEXT, published_at TEXT, discovered_at TEXT,
  status TEXT NOT NULL,           -- new | analyzed | done | skipped | error
  error TEXT, attempts INTEGER DEFAULT 0,
  media_path TEXT, duration REAL
);
CREATE TABLE IF NOT EXISTS clips (
  id TEXT PRIMARY KEY,            -- <source id>@<start in 0.1 s>
  source_id TEXT NOT NULL, creator TEXT NOT NULL,
  start REAL, end REAL, hook_score INTEGER, category TEXT, spoiler_level TEXT,
  title TEXT, hook_text TEXT, description_hook TEXT, hashtags TEXT, why TEXT,
  status TEXT NOT NULL,           -- candidate | ready | held | posted | failed
  reasons TEXT, path TEXT, dhash TEXT, created_at TEXT
);
CREATE TABLE IF NOT EXISTS posts (
  clip_id TEXT NOT NULL, platform TEXT NOT NULL,
  post_id TEXT, privacy TEXT, publish_at TEXT, posted_at TEXT,
  PRIMARY KEY (clip_id, platform)
);
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT);
"""


def now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


class DB:
    def __init__(self, path: Path, log_path: Path | None = None):
        self.conn = sqlite3.connect(path)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        self.log_path = log_path

    # --- generic ---------------------------------------------------------------------------------
    def q(self, sql: str, *args) -> list[sqlite3.Row]:
        return self.conn.execute(sql, args).fetchall()

    def one(self, sql: str, *args) -> sqlite3.Row | None:
        return self.conn.execute(sql, args).fetchone()

    def x(self, sql: str, *args) -> None:
        self.conn.execute(sql, args)
        self.conn.commit()

    def event(self, kind: str, ref: str = "", msg: str = "", level: str = "info", **extra) -> None:
        rec = {"ts": now(), "level": level, "kind": kind, "ref": ref, "msg": msg, **extra}
        print(f"[{level}] {kind} {ref} {msg}".rstrip(), flush=True)
        if self.log_path:
            with open(self.log_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")

    def get(self, key: str, default=None):
        row = self.one("SELECT value FROM kv WHERE key=?", key)
        return json.loads(row["value"]) if row else default

    def set(self, key: str, value) -> None:
        self.x("INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
               key, json.dumps(value))

    # --- sources ---------------------------------------------------------------------------------
    def add_source(self, sid: str, creator: str, kind: str, url: str, title: str, published_at: str) -> bool:
        if self.one("SELECT 1 FROM sources WHERE id=?", sid):
            return False
        self.x("INSERT INTO sources(id,creator,kind,url,title,published_at,discovered_at,status) VALUES(?,?,?,?,?,?,?,?)",
               sid, creator, kind, url, title, published_at, now(), "new")
        return True

    def set_source(self, sid: str, **fields) -> None:
        cols = ", ".join(f"{k}=?" for k in fields)
        self.x(f"UPDATE sources SET {cols} WHERE id=?", *fields.values(), sid)

    # --- clips -----------------------------------------------------------------------------------
    def add_clip(self, c: dict) -> None:
        self.x("""INSERT OR IGNORE INTO clips(id,source_id,creator,start,end,hook_score,category,spoiler_level,title,
                  hook_text,description_hook,hashtags,why,status,reasons,created_at)
                  VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
               c["id"], c["source_id"], c["creator"], c["start"], c["end"], c["hook_score"], c["category"],
               c["spoiler_level"], c["title"], c["hook_text"], c["description_hook"], json.dumps(c["hashtags"]),
               c.get("why", ""), "candidate", "[]", now())

    def set_clip(self, cid: str, **fields) -> None:
        if "reasons" in fields and not isinstance(fields["reasons"], str):
            fields["reasons"] = json.dumps(fields["reasons"])
        cols = ", ".join(f"{k}=?" for k in fields)
        self.x(f"UPDATE clips SET {cols} WHERE id=?", *fields.values(), cid)

    # --- posts -----------------------------------------------------------------------------------
    def add_post(self, clip_id: str, platform: str, post_id: str, privacy: str, publish_at: str | None) -> None:
        self.x("INSERT OR REPLACE INTO posts(clip_id,platform,post_id,privacy,publish_at,posted_at) VALUES(?,?,?,?,?,?)",
               clip_id, platform, post_id, privacy, publish_at, now())
