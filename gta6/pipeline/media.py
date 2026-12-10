"""ffmpeg / ffprobe helpers."""
from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path


class MediaError(RuntimeError):
    pass


def run(cmd: list[str], cwd: Path | None = None, timeout: int | None = None) -> subprocess.CompletedProcess:
    p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout)
    if p.returncode != 0:
        raise MediaError(f"{cmd[0]} failed ({p.returncode}): {p.stderr[-1500:]}")
    return p


def probe(path: Path) -> dict:
    """Duration, size, fps and whether there's audio."""
    out = run(["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(path)]).stdout
    info = json.loads(out)
    v = next((s for s in info.get("streams", []) if s.get("codec_type") == "video"), None)
    a = next((s for s in info.get("streams", []) if s.get("codec_type") == "audio"), None)
    if not v:
        raise MediaError(f"no video stream in {path}")
    num, _, den = (v.get("avg_frame_rate") or "30/1").partition("/")
    fps = float(num) / float(den or 1) if float(den or 1) else 30.0
    return {
        "duration": float(info["format"].get("duration") or v.get("duration") or 0),
        "width": int(v["width"]), "height": int(v["height"]), "fps": fps, "has_audio": a is not None,
    }


def extract_wav(src: Path, dst: Path, start: float | None = None, dur: float | None = None) -> Path:
    cmd = ["ffmpeg", "-y", "-v", "error"]
    if start is not None:
        cmd += ["-ss", f"{start:.3f}"]
    cmd += ["-i", str(src)]
    if dur is not None:
        cmd += ["-t", f"{dur:.3f}"]
    cmd += ["-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(dst)]
    run(cmd)
    return dst


def momentary_loudness(wav: Path) -> list[tuple[float, float]]:
    """(time, momentary LUFS) every 0.1 s, from ffmpeg's ebur128 filter."""
    p = subprocess.run(["ffmpeg", "-v", "info", "-nostats", "-i", str(wav), "-af", "ebur128=framelog=verbose",
                        "-f", "null", "-"], capture_output=True, text=True)
    pts = []
    for m in re.finditer(r"t:\s*([\d.]+)\s+TARGET:.*?M:\s*(-?[\d.]+|-inf)", p.stderr):
        val = m.group(2)
        pts.append((float(m.group(1)), -70.0 if val == "-inf" else float(val)))
    return pts


def integrated_loudness(path: Path) -> float | None:
    p = subprocess.run(["ffmpeg", "-v", "info", "-nostats", "-i", str(path), "-af", "ebur128", "-f", "null", "-"],
                       capture_output=True, text=True)
    m = re.findall(r"I:\s*(-?[\d.]+) LUFS", p.stderr)
    return float(m[-1]) if m else None


def scene_changes(video: Path, threshold: float = 0.35) -> list[float]:
    """Approximate scene-change times, decoding keyframes only so long videos stay fast."""
    p = subprocess.run(["ffmpeg", "-v", "info", "-nostats", "-skip_frame", "nokey", "-i", str(video), "-an",
                        "-vf", f"scale=160:-2,select='gt(scene,{threshold})',showinfo", "-f", "null", "-"],
                       capture_output=True, text=True)
    return [float(t) for t in re.findall(r"pts_time:([\d.]+)", p.stderr)]


def detect(path: Path, vf: str) -> str:
    p = subprocess.run(["ffmpeg", "-v", "info", "-nostats", "-i", str(path), "-vf", vf, "-an", "-f", "null", "-"],
                       capture_output=True, text=True)
    return p.stderr


def frames_gray(path: Path, n: int, w: int, h: int, duration: float) -> list[bytes]:
    """n evenly spaced grayscale frames of w x h pixels, as raw bytes."""
    fps = n / max(duration, 0.1)
    p = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-vf", f"fps={fps:.5f},scale={w}:{h},format=gray",
                        "-frames:v", str(n), "-f", "rawvideo", "-"], capture_output=True)
    if p.returncode != 0:
        raise MediaError(p.stderr.decode(errors="replace")[-800:])
    size = w * h
    return [p.stdout[i:i + size] for i in range(0, len(p.stdout) - size + 1, size)][:n]


def contact_sheet(path: Path, dst: Path, duration: float, cols: int = 3, rows: int = 3) -> Path:
    n = cols * rows
    fps = n / max(duration, 0.1)
    run(["ffmpeg", "-y", "-v", "error", "-i", str(path), "-vf",
         f"fps={fps:.5f},scale=300:-2,tile={cols}x{rows}:padding=6:color=black", "-frames:v", "1", "-q:v", "4", str(dst)])
    return dst
