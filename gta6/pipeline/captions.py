"""Word-by-word highlighted captions and the opening hook banner, as an ASS subtitle file for libass."""
from __future__ import annotations

WHITE = "&H00FFFFFF&"
GOLD = "&H006BE4FF&"          # brand gold #FFE46B (ASS colours are BGR)
PINK_BOX = "&H00872DFF"       # brand pink #FF2D87

HEADER = f"""[Script Info]
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920
WrapStyle: 0
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Cap,Inter Black,86,&H00FFFFFF,&H00FFFFFF,&H00000000,&H78000000,0,0,0,0,100,100,0,0,1,7,3,2,70,70,{{cap_margin}},1
Style: Hook,Inter Black,82,&H00FFFFFF,&H00FFFFFF,{PINK_BOX},&H00000000,0,0,0,0,100,100,1,0,3,18,0,8,90,90,250,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""


def t(sec: float) -> str:
    sec = max(sec, 0.0)
    h = int(sec // 3600)
    m = int(sec % 3600 // 60)
    s = sec % 60
    return f"{h}:{m:02d}:{s:05.2f}"


def clean(text: str) -> str:
    return text.replace("{", "").replace("}", "").replace("\\", "").replace("\n", " ").strip()


def chunks(words: list[dict], max_words: int = 3, max_chars: int = 16, gap: float = 0.6) -> list[list[dict]]:
    out, cur = [], []
    for w in words:
        if cur:
            text = " ".join(x["word"] for x in cur + [w])
            if (len(cur) >= max_words or len(text) > max_chars or w["start"] - cur[-1]["end"] > gap
                    or cur[-1]["word"][-1:] in ".?!,"):
                out.append(cur)
                cur = []
        cur.append(w)
    if cur:
        out.append(cur)
    return out


def build(words: list[dict], clip_start: float, clip_end: float, hook_text: str, cap_margin: int = 560,
          hook_margin: int = 250, hook_box: dict | None = None, chat_lines: list[str] | None = None) -> str:
    """hook_box: where the opening banner goes, {left, right, bottom, size}: it's centred between left and right
    margins and sits with its bottom edge `bottom` px above the bottom of the frame (so it can rest just above the
    gameplay instead of on it). chat_lines: ready-made Dialogue lines for the chat overlay."""
    """words are in source-video seconds; output times are relative to the clip."""
    dur = clip_end - clip_start
    rel = []
    for w in words:
        if w["end"] <= clip_start or w["start"] >= clip_end:
            continue
        text = clean(w["word"]).upper()
        if text:
            rel.append({"word": text, "start": max(0.0, w["start"] - clip_start), "end": min(dur, w["end"] - clip_start)})

    header = HEADER.replace("{cap_margin}", str(cap_margin)).replace(",8,90,90,250,1", f",8,90,90,{hook_margin},1")
    if hook_box:
        header = header.replace(
            f"Style: Hook,Inter Black,82,", f"Style: Hook,Inter Black,{hook_box.get('size', 82)},").replace(
            f",8,90,90,{hook_margin},1", f",2,{hook_box['left']},{hook_box['right']},{hook_box['bottom']},1")
    header = header.replace("\n[Events]", "Style: Chat,Inter ExtraBold,38,&H00FFFFFF,&H00FFFFFF,&H00000000,"
                            "&H00000000,0,0,0,0,100,100,0,0,1,3,0,7,0,0,0,1\n\n[Events]")
    lines = [header]
    if hook_text:
        lines.append(f"Dialogue: 1,{t(0)},{t(min(2.6, dur))},Hook,,0,0,0,,{{\\fad(100,220)}}{clean(hook_text).upper()}")

    groups = chunks(rel)
    for gi, g in enumerate(groups):
        g_end = g[-1]["end"] + 0.25
        if gi + 1 < len(groups):
            g_end = min(g_end, groups[gi + 1][0]["start"])
        g_end = min(g_end, dur)
        for i, w in enumerate(g):
            start = g[0]["start"] if i == 0 else w["start"]
            end = g[i + 1]["start"] if i + 1 < len(g) else g_end
            if end - start < 0.04:
                continue
            parts = [f"{{\\c{GOLD}}}{x['word']}{{\\c{WHITE}}}" if j == i else x["word"] for j, x in enumerate(g)]
            lines.append(f"Dialogue: 0,{t(start)},{t(end)},Cap,,0,0,0,,{' '.join(parts)}")
    lines += chat_lines or []
    return "\n".join(lines) + "\n"
