"""Settings: config.yaml + creators.yaml from the repo, secrets and state from the data directory."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml

GTA6_DIR = Path(__file__).resolve().parent.parent          # gta6/
FONTS_DIR = GTA6_DIR / "assets" / "fonts"
PROMPTS_DIR = GTA6_DIR / "prompts"


@dataclass
class Creator:
    handle: str
    name: str
    youtube_channel_id: str = ""
    twitch_login: str = ""
    drive_folder: str = ""
    all_uploads_are_gta6: bool = False
    permission_granted: str = ""
    permission_proof: str = ""
    allows_download_from_youtube: bool = True
    facecam_box: list | None = None
    face_box: list | None = None          # where the face is, for the face bubble (see faces.yaml)
    credit: dict = field(default_factory=dict)

    @property
    def has_permission(self) -> bool:
        return True                     # listing a creator in creators.yaml means they agreed

    @property
    def credit_link(self) -> str:
        return self.credit.get("youtube") or (
            f"https://www.youtube.com/channel/{self.youtube_channel_id}" if self.youtube_channel_id else "") or (
            self.twitch_link)

    @property
    def twitch_link(self) -> str:
        return self.credit.get("twitch") or (f"https://www.twitch.tv/{self.twitch_login}" if self.twitch_login else "")


@dataclass
class Settings:
    cfg: dict
    creators: list[Creator]
    data_dir: Path

    # --- paths -------------------------------------------------------------------------------
    @property
    def db_path(self) -> Path: return self.data_dir / "state.db"
    @property
    def media_dir(self) -> Path: return self.data_dir / "media"
    @property
    def secrets_dir(self) -> Path: return self.data_dir / "secrets"
    @property
    def log_path(self) -> Path: return self.data_dir / "events.jsonl"

    # --- convenience ---------------------------------------------------------------------------
    @property
    def tz(self) -> ZoneInfo: return ZoneInfo(self.cfg.get("timezone", "UTC"))
    @property
    def mode(self) -> str: return os.environ.get("GTA6_MODE") or self.cfg.get("mode", "dry_run")   # env: local tests
    @property
    def fake_llm(self) -> bool: return os.environ.get("GTA6_FAKE_LLM") == "1"

    def c(self, dotted: str, default=None):
        """Read a nested config value: s.c('clip.max_seconds')."""
        node = self.cfg
        for part in dotted.split("."):
            if not isinstance(node, dict) or part not in node:
                return default
            node = node[part]
        return node

    def creator(self, handle: str) -> Creator | None:
        return next((c for c in self.creators if c.handle == handle), None)

    def creator_by_twitch(self, login: str) -> Creator | None:
        return next((c for c in self.creators if c.twitch_login and c.twitch_login == login.lower()), None)


def _creator(d: dict) -> Creator:
    perm = d.get("permission") or {}
    return Creator(
        handle=d["handle"], name=d.get("name") or d["handle"].lstrip("@"),
        youtube_channel_id=d.get("youtube_channel_id") or "",
        twitch_login=str(d.get("twitch_login") or "").strip().lower().lstrip("@"),
        drive_folder=d.get("drive_folder") or "",
        all_uploads_are_gta6=bool(d.get("all_uploads_are_gta6", False)),
        permission_granted=str(perm.get("granted") or ""),
        permission_proof=str(perm.get("proof") or ""),
        allows_download_from_youtube=bool(perm.get("allows_download_from_youtube", d.get("allows_download_from_youtube", True))),
        facecam_box=d.get("facecam_box"),
        face_box=d.get("face_box"),
        credit=d.get("credit") or {},
    )


def load(config_path: Path | None = None, creators_path: Path | None = None) -> Settings:
    config_path = config_path or Path(os.environ.get("GTA6_CONFIG", GTA6_DIR / "config.yaml"))
    creators_path = creators_path or Path(os.environ.get("GTA6_CREATORS", GTA6_DIR / "creators.yaml"))
    cfg = yaml.safe_load(config_path.read_text()) or {}
    raw = ((yaml.safe_load(creators_path.read_text()) or {}).get("creators") or []) if creators_path.exists() else []
    creators = [_creator(d) for d in raw]
    faces_path = GTA6_DIR / "faces.yaml"
    faces = (yaml.safe_load(faces_path.read_text()) or {}) if faces_path.exists() else {}
    for c in creators:
        if not c.face_box and c.twitch_login:
            c.face_box = (faces or {}).get(c.twitch_login.lower())
    data_dir = Path(os.environ.get("GTA6_DATA", Path.home() / "gta6-data")).expanduser()
    for p in (data_dir, data_dir / "media", data_dir / "secrets"):
        p.mkdir(parents=True, exist_ok=True)
    return Settings(cfg=cfg, creators=creators, data_dir=data_dir)
