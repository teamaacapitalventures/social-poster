"""Per-second excitement score: loudness spikes, reaction words and fast cutting."""
from __future__ import annotations

import re
import statistics
from pathlib import Path

from .media import momentary_loudness, scene_changes

REACTIONS = ["no way", "oh my god", "omg", "let's go", "lets go", "what the", "bro", "dude", "yo", "wait", "holy",
             "oh no", "nah", "haha", "lol", "run", "go go", "insane", "crazy", "wow", "help", "get out", "how"]


def _norm(t: str) -> str:
    return re.sub(r"[^a-z' ]", "", t.lower())


def per_second(video: Path, wav: Path, words: list[dict], duration: float, use_scenes: bool = True) -> list[float]:
    n = int(duration) + 1

    loud = [-70.0] * n
    for t, m in momentary_loudness(wav):
        i = int(t)
        if 0 <= i < n:
            loud[i] = max(loud[i], m)
    valid = [v for v in loud if v > -69] or [-30.0]
    med = statistics.median(valid)
    mad = statistics.median([abs(v - med) for v in valid]) or 1.0
    lz = [max(-2.0, min(4.0, (v - med) / (1.4826 * mad))) for v in loud]

    react = [0.0] * n
    toks = [(_norm(w["word"]), w["start"]) for w in words]
    for i, (tok, t) in enumerate(toks):
        pair = f"{tok} {toks[i + 1][0]}" if i + 1 < len(toks) else tok
        if any(pair.startswith(r) or tok == r for r in REACTIONS):
            j = int(t)
            if 0 <= j < n:
                react[j] += 1.0
    rate = [0.0] * n                      # fast, excited speech
    for _, t in toks:
        j = int(t)
        if 0 <= j < n:
            rate[j] += 1.0

    cuts = [0.0] * n
    if use_scenes:
        for t in scene_changes(video):
            for j in range(max(0, int(t) - 2), min(n, int(t) + 3)):
                cuts[j] += 0.5

    raw = [1.0 * lz[i] + 0.8 * min(react[i], 3) + 0.15 * min(rate[i], 6) + 0.3 * min(cuts[i], 3) for i in range(n)]
    smooth = []
    for i in range(n):
        win = raw[max(0, i - 2): i + 3]
        smooth.append(sum(win) / len(win))
    return smooth


def peaks(score: list[float], k: int = 25, spacing: int = 30) -> list[tuple[int, float]]:
    """Top-k seconds, at least `spacing` seconds apart."""
    order = sorted(range(len(score)), key=lambda i: score[i], reverse=True)
    chosen: list[int] = []
    for i in order:
        if all(abs(i - j) >= spacing for j in chosen):
            chosen.append(i)
        if len(chosen) >= k:
            break
    return [(i, round(score[i], 2)) for i in sorted(chosen)]
