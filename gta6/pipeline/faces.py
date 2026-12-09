"""Find the streamer's camera in a clip, for the face bubble.

A webcam overlay is a face that stays in the same place for most of the clip; faces in the game (cutscenes,
characters walking past) move or only show for a moment. So: sample frames across the clip, detect faces in each,
and keep the spot where a face keeps showing up, spread over the whole clip. Nothing found = no bubble (better than
a bubble of the wrong thing).
"""
from __future__ import annotations

import dataclasses
import json
import subprocess
from pathlib import Path

FRAMES = 24
WORK_W, WORK_H = 1280, 720          # frames are analysed at this size
# YuNet face detector (OpenCV model zoo, MIT licence): far better than Haar cascades with turned heads, headsets,
# caps and coloured stream lighting. Haar is the fallback if this OpenCV can't load it.
MODEL = Path(__file__).resolve().parent.parent / "assets" / "models" / "face_detection_yunet_2023mar.onnx"
CROP = 2.8                          # bubble shows this many face-widths around the face (hair, chin, a bit of shoulder)


def _frames(video: Path, start: float, end: float):
    dur = max(end - start, 1.0)
    p = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{max(start, 0):.2f}", "-t", f"{dur:.2f}", "-i", str(video),
                        "-vf", f"fps={FRAMES / dur:.4f},scale={WORK_W}:{WORK_H},format=bgr24", "-frames:v", str(FRAMES),
                        "-f", "rawvideo", "-"], capture_output=True, timeout=300)
    size = WORK_W * WORK_H * 3
    return [p.stdout[i:i + size] for i in range(0, len(p.stdout) - size + 1, size)]


def _detector(cv2):
    """A function image (BGR) -> [(x, y, w, h)] face boxes."""
    try:
        yunet = cv2.FaceDetectorYN.create(str(MODEL), "", (WORK_W, WORK_H), 0.6, 0.3, 50)

        def find(img):
            _, faces = yunet.detect(img)
            return [tuple(float(v) for v in f[:4]) for f in (faces if faces is not None else [])]
        return find
    except Exception:  # noqa: BLE001 - older OpenCV or a missing model file
        front = cv2.CascadeClassifier(cv2.data.haarcascades + "haarcascade_frontalface_default.xml")
        side = cv2.CascadeClassifier(cv2.data.haarcascades + "haarcascade_profileface.xml")

        def find(img):
            g = cv2.equalizeHist(cv2.cvtColor(img, cv2.COLOR_BGR2GRAY))
            boxes = list(front.detectMultiScale(g, 1.1, 5, minSize=(28, 28)))
            boxes += list(side.detectMultiScale(g, 1.1, 6, minSize=(28, 28)))
            boxes += [(WORK_W - x - w, y, w, h) for x, y, w, h in
                      side.detectMultiScale(cv2.flip(g, 1), 1.1, 6, minSize=(28, 28))]
            return boxes
        return find


def available() -> bool:
    """True when this machine can look for faces (OpenCV installed)."""
    try:
        import cv2  # noqa: F401
        return True
    except ImportError:
        return False


def detect(video: Path, start: float, end: float) -> list[float] | None:
    """[x, y, w, h] (fractions of the frame, a square in pixels) around the streamer's camera face, or None."""
    try:
        import cv2
        import numpy as np
    except ImportError:
        return None
    frames = _frames(video, start, end)
    if len(frames) < 6:
        return None
    find = _detector(cv2)
    found: list[tuple[int, float, float, float]] = []          # (frame index, centre x, centre y, size)
    for i, raw in enumerate(frames):
        img = np.frombuffer(raw, dtype=np.uint8).reshape(WORK_H, WORK_W, 3)
        for x, y, w, h in find(img):
            if h > WORK_H * 0.45:                               # a face filling the screen isn't a camera overlay
                continue
            found.append((i, x + w / 2, y + h / 2, float(w)))
    if not found:
        return None
    n = len(frames)
    best, best_key = None, None
    for _, cx, cy, sz in found:
        near = [f for f in found if abs(f[1] - cx) < 0.6 * sz and abs(f[2] - cy) < 0.6 * sz and 0.6 < f[3] / sz < 1.6]
        idx = sorted({f[0] for f in near})
        if len(idx) < max(5, 0.25 * n) or idx[-1] - idx[0] < 0.5 * n:
            continue                                            # not there for long enough, or only for a stretch
        edge = min(cx, WORK_W - cx, cy, WORK_H - cy) / WORK_W   # cameras sit near the edges
        key = (len(idx), -edge)
        if best_key is None or key > best_key:
            best, best_key = near, key
    if not best:
        return None
    cx = float(np.median([f[1] for f in best]))
    cy = float(np.median([f[2] for f in best]))
    sz = float(np.median([f[3] for f in best]))
    side_px = min(sz * CROP, WORK_H * 0.9)
    cy += sz * 0.12                                             # centre a little low: chin rather than ceiling
    x = min(max(cx - side_px / 2, 0), WORK_W - side_px)
    y = min(max(cy - side_px / 2, 0), WORK_H - side_px)
    return [round(x / WORK_W, 4), round(y / WORK_H, 4), round(side_px / WORK_W, 4), round(side_px / WORK_H, 4)]


def for_clip(s, db, creator, clip: dict, video: Path):
    """The creator with face_box set for this clip only when a face was actually found in it: where the camera is
    (remembered per clip). A hand-set box from faces.yaml is used when the face found is inside it (it's framed
    better), never on its own: the streamer may have moved their camera. No face found = face_box None."""
    if creator is None or not s.c("clip.face_bubble", True):
        return creator
    none = dataclasses.replace(creator, face_box=None)
    key = f"face:{clip['id']}"
    cached = db.get(key) if db is not None else None
    if cached is None:
        if not available():
            return none                                         # can't look yet: don't remember "no face"
        box = detect(video, float(clip["start"]), float(clip["end"]))
        cached = {"box": box}
        if db is not None:
            db.set(key, cached)
    box, hand = cached.get("box"), creator.face_box
    if not box:
        return none
    if hand:
        fx, fy = box[0] + box[2] / 2, box[1] + box[3] / 2
        hx, hy, hw, hh = (float(v) for v in hand)
        if hx <= fx <= hx + hw and hy <= fy <= hy + hh:
            box = [float(v) for v in hand]                      # same camera: keep the hand-set framing
    return dataclasses.replace(creator, face_box=box, facecam_box=creator.facecam_box or split_box(s, box, video))


TOP_ASPECT = 1080 / 620                                         # the camera strip across the top of a split Short


def split_box(s, face: list, video: Path) -> list | None:
    """With clip.layout split: the part of the frame to stretch across the top, around the face found (head and
    shoulders, as wide as the strip), as [x, y, w, h] fractions. None if the camera is too small to stay sharp."""
    if s.c("clip.layout", "fit_blur") != "split":
        return None
    from .media import probe
    info = probe(video)
    if info["width"] / info["height"] < 0.8:
        return None                                             # already vertical
    x, y, w, h = (float(v) for v in face)
    ch = min(h * 1.15, 1.0)                                     # a bit more than the bubble: chin and shoulders
    if ch * info["height"] < float(s.c("clip.split_min_cam_px", 120)):
        return None
    cw = min(ch * (info["height"] / info["width"]) * TOP_ASPECT, 1.0)
    cx, cy = x + w / 2, y + h / 2 + h * 0.05
    left = min(max(cx - cw / 2, 0.0), 1.0 - cw)
    top = min(max(cy - ch / 2, 0.0), 1.0 - ch)
    return [round(left, 4), round(top, 4), round(cw, 4), round(ch, 4)]


def describe(box) -> str:
    return json.dumps(box) if box else "none"
