"""Word-level transcript with faster-whisper (same approach as aitrends-2d-studio/tools/transcribe.py)."""
from __future__ import annotations

import json
from pathlib import Path

_model = None


def load_wav(path: Path):
    """16 kHz mono PCM WAV (made by media.extract_wav) -> float32 samples.

    Reading it ourselves avoids faster-whisper's PyAV decoder, which breaks with newer PyAV releases."""
    import wave

    import numpy as np

    with wave.open(str(path), "rb") as w:
        if w.getframerate() != 16000 or w.getnchannels() != 1 or w.getsampwidth() != 2:
            raise ValueError(f"{path} must be 16 kHz mono 16-bit PCM")
        data = w.readframes(w.getnframes())
    return np.frombuffer(data, dtype=np.int16).astype(np.float32) / 32768.0


def transcribe(s, wav: Path, cache: Path) -> dict:
    if cache.exists():
        return json.loads(cache.read_text())
    global _model
    from faster_whisper import WhisperModel

    if _model is None:
        _model = WhisperModel(s.c("whisper.model", "small.en"), device="cpu",
                              compute_type=s.c("whisper.compute_type", "int8"),
                              download_root=str(s.data_dir / "models"))
    segments, _info = _model.transcribe(load_wav(wav), language=s.c("whisper.language") or None,
                                        word_timestamps=True, vad_filter=True, beam_size=5,
                                        initial_prompt=s.c("whisper.prompt") or None)
    words, segs = [], []
    for seg in segments:
        segs.append({"start": round(seg.start, 2), "end": round(seg.end, 2), "text": seg.text.strip()})
        for w in seg.words or []:
            text = w.word.strip()
            if text:
                words.append({"word": text, "start": round(w.start, 2), "end": round(w.end, 2)})
    out = {"words": words, "segments": segs}
    cache.write_text(json.dumps(out))
    return out
