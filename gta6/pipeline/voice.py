"""The channel's narrator: Cartesia Sonic with the same voice as the aiTrends story videos (Romeo, "smooth depth and
calm pacing"), for the compilation's WatchMojo-style narration. Needs CARTESIA_API_KEY (on the Mac: in
~/ClipBot/keys.env). Every line is cached by (model, voice, speed, text), so re-building costs nothing extra."""
from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path

BASE, VERSION = "https://api.cartesia.ai", "2026-08-14"
ROMEO = "f688c0a6-dddd-48ba-8246-c099d494a162"


class NoVoice(RuntimeError):
    """The narrator can't be used (no API key, or Cartesia refused it)."""


def available() -> bool:
    return bool(os.environ.get("CARTESIA_API_KEY"))


def speak(s, text: str) -> Path:
    """A WAV of the narrator saying `text` (cached)."""
    import requests

    key = os.environ.get("CARTESIA_API_KEY", "")
    if not key:
        raise NoVoice("no CARTESIA_API_KEY: add your Cartesia API key to ~/ClipBot/keys.env as "
                      "CARTESIA_API_KEY=... (play.cartesia.ai → API keys)")
    model = str(s.c("compilation.voice_model", "sonic-3.6"))
    voice = str(s.c("compilation.voice_id", ROMEO))
    speed = s.c("compilation.voice_speed")
    cache = s.data_dir / "voice_cache"
    cache.mkdir(parents=True, exist_ok=True)
    path = cache / (hashlib.sha1(json.dumps([model, voice, speed, text]).encode()).hexdigest()[:20] + ".wav")
    if path.exists() and path.stat().st_size > 1000:
        return path
    body = {"model_id": model, "transcript": text, "voice": {"mode": "id", "id": voice}, "language": "en",
            "output_format": {"container": "wav", "encoding": "pcm_s16le", "sample_rate": 44100}}
    if speed:
        body["generation_config"] = {"speed": float(speed)}
    headers = {"Authorization": f"Bearer {key}", "Cartesia-Version": VERSION, "Content-Type": "application/json"}
    for attempt in range(3):
        try:
            r = requests.post(BASE + "/tts/bytes", json=body, headers=headers, timeout=120)
        except requests.RequestException:
            if attempt == 2:
                raise
            time.sleep(3)
            continue
        if r.status_code in (401, 403):
            raise NoVoice(f"Cartesia refused the API key (HTTP {r.status_code}): check CARTESIA_API_KEY in "
                          "~/ClipBot/keys.env")
        if r.status_code == 200 and len(r.content) > 1000:
            tmp = path.with_suffix(".part")
            tmp.write_bytes(r.content)
            tmp.replace(path)
            return path
        if attempt == 2:
            raise RuntimeError(f"Cartesia: HTTP {r.status_code}: {r.text[:300]}")
        time.sleep(3)
    raise RuntimeError("Cartesia: no audio")
