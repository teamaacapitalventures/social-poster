"""Step 3: cut the moment into a 1080x1920 Short with captions, hook banner and normalized audio."""
from __future__ import annotations

import textwrap
from pathlib import Path

from . import captions
from .media import run
from .settings import FONTS_DIR

W, H = 1080, 1920
# Bump whenever the look of a Short changes (layout, bubble, chat, captions, cover). A Short made with an older
# version that hasn't posted yet is made again before it posts, so nothing goes up in an old style.
LAYOUT_VERSION = 6          # 6: split layout (camera on top, gameplay below) when the camera is big enough


def _even(x: float) -> int:
    return max(2, int(round(x / 2)) * 2)


def _esc(path: Path) -> str:
    return str(path).replace("\\", "/").replace(":", "\\:").replace("'", "\\'")


def video_graph(layout: str, info: dict, zoom: float = 1.3, facecam_box: list | None = None) -> tuple[str, int]:
    """Returns (filtergraph ending in [base], caption bottom margin). See hook_margin() for the hook banner."""
    if info["width"] / info["height"] < 0.8:          # already vertical: just fill the frame
        layout = "crop"
    if layout == "facecam" and facecam_box:
        x, y, w, h = facecam_box
        cam_h = _even(min(760, max(300, W * (info["height"] * h) / (info["width"] * w))))
        game_h = H - cam_h
        g = (f"[0:v]fps=30,split=2[a][b];"
             f"[a]crop=iw*{w}:ih*{h}:iw*{x}:ih*{y},scale={W}:{cam_h}[cam];"
             f"[b]scale=-2:{game_h},crop={W}:{game_h}[game];"
             f"[cam][game]vstack=inputs=2[base]")
        return g, 470
    if layout == "crop":
        g = f"[0:v]fps=30,scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H}[base]"
        return g, 470
    fw = _even(W * zoom)                               # fit_blur
    g = (f"[0:v]fps=30,split=2[bg][fg];"
         f"[bg]scale=270:480:force_original_aspect_ratio=increase,crop=270:480,gblur=sigma=10,"
         f"scale={W}:{H},eq=brightness=-0.12:saturation=1.15[bgb];"
         f"[fg]scale={fw}:-2,crop='min(iw,{W})':ih[fgs];"
         f"[bgb][fgs]overlay=(W-w)/2:(H-h)/2-120[base]")
    return g, 560


BUBBLE = 330           # face bubble diameter (px, in the 1080x1920 Short)
RING = 12              # pink ring around it
BUBBLE_X, BUBBLE_Y = 36, 70


def layout_for(s, creator) -> str:
    """The layout this Short uses: 'facecam' (camera stacked on top) when the creator has a camera box (set by hand,
    or found for this clip by faces.for_clip with clip.layout split), else clip.layout (split falls back to fit_blur)."""
    if creator is not None and creator.facecam_box:
        return "facecam"
    lay = s.c("clip.layout", "fit_blur")
    return "fit_blur" if lay == "split" else lay


def bubble_on(s, creator, layout: str, info: dict) -> bool:
    return bool(getattr(creator, "face_box", None)) and layout != "facecam" and bool(s.c("clip.face_bubble", True)) \
        and info["width"] / info["height"] >= 0.8


def bubble_assets(s) -> tuple[Path, Path]:
    """Ring (pink disc) and mask (white disc) PNGs, drawn at 4x and scaled down for smooth edges. Made once."""
    d = s.data_dir / "assets"
    d.mkdir(parents=True, exist_ok=True)
    full = BUBBLE + 2 * RING
    ring, mask = d / f"bubble-ring-{full}.png", d / f"bubble-mask-{BUBBLE}.png"
    if not ring.exists():
        big, r = full * 4, full * 2
        run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", f"color=c=0xFF2D87:s={big}x{big}", "-frames:v", "1",
             "-vf", f"format=rgba,geq=r='r(X,Y)':g='g(X,Y)':b='b(X,Y)':a='if(lte(hypot(X-{r},Y-{r}),{r - 2}),255,0)',"
                    f"scale={full}:{full}:flags=lanczos", str(ring)])
    if not mask.exists():
        big, r = BUBBLE * 4, BUBBLE * 2
        run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", f"color=c=black:s={big}x{big}", "-frames:v", "1",
             "-vf", f"format=gray,geq=lum='if(lte(hypot(X-{r},Y-{r}),{r - 2}),255,0)',scale={BUBBLE}:{BUBBLE}:flags=lanczos",
             str(mask)])
    return ring, mask


def add_bubble(s, graph: str, info: dict, creator, layout: str) -> tuple[str, list[str]]:
    """Overlay the creator's face (from creators face_box) as a round bubble in the top-left corner. Takes a graph
    ending in [base] and returns one that still does, plus the extra ffmpeg inputs it needs."""
    if not bubble_on(s, creator, layout, info):
        return graph, []
    ring, mask = bubble_assets(s)
    x, y, w, h = (float(v) for v in creator.face_box)
    side = _even(min(info["width"] * w, info["height"] * h))
    cx = int(min(max(info["width"] * (x + w / 2) - side / 2, 0), info["width"] - side))
    cy = int(min(max(info["height"] * (y + h / 2) - side / 2, 0), info["height"] - side))
    graph = "[0:v]split=2[vmain][vface];" + graph.replace("[0:v]", "[vmain]", 1).replace("[base]", "[base0]")
    graph += (f";[vface]fps=30,crop={side}:{side}:{cx}:{cy},scale={BUBBLE}:{BUBBLE}:flags=lanczos,format=rgba[fc]"
              f";[2:v]format=gray[fm];[fc][fm]alphamerge[face]"
              f";[1:v]format=rgba[ring];[ring][face]overlay={RING}:{RING}[bubble]"
              f";[base0][bubble]overlay={BUBBLE_X}:{BUBBLE_Y}[base]")
    return graph, ["-loop", "1", "-framerate", "30", "-i", str(ring), "-loop", "1", "-framerate", "30", "-i", str(mask)]


def hook_margin(layout: str, info: dict, facecam_box: list | None, bubble: bool = False) -> int:
    """Top margin of the opening hook banner: just under a stacked facecam, so it never covers a face."""
    if bubble:
        return BUBBLE_Y + BUBBLE + 2 * RING + 24          # just under the face bubble
    if layout == "facecam" and facecam_box and info["width"] / info["height"] >= 0.8:
        _, _, w, h = facecam_box
        cam_h = _even(min(760, max(300, W * (info["height"] * h) / (info["width"] * w))))
        return cam_h + 36                                      # just below the seam, on the gameplay: face stays clear
    return 250


def band(s, layout: str, info: dict) -> tuple[int, int] | None:
    """Top and bottom of the gameplay in the 1080x1920 frame for the fit_blur layout (None for other layouts)."""
    if layout != "fit_blur" or info["width"] / info["height"] < 0.8:
        return None
    fw = _even(W * float(s.c("clip.zoom", 1.3)))
    fh = _even(fw * info["height"] / info["width"])
    top = int((H - fh) / 2 - 120)
    return top, top + fh


def hook_box(s, layout: str, info: dict, bubble: bool) -> dict | None:
    """Keep the hook banner in the dark area above the gameplay (beside the face bubble when there is one)."""
    b = band(s, layout, info)
    if not b:
        return None
    left = BUBBLE_X + BUBBLE + 2 * RING + 24 if bubble else 60
    return {"left": left, "right": 36 if bubble else 60, "bottom": H - b[0] + 24, "size": 72 if bubble else 82}


CHAT_X, CHAT_W, CHAT_LINE = 48, 860, 46     # chat box: left edge, width (clear of YouTube's buttons), line height


def render(s, src: Path, info: dict, clip: dict, words: list[dict], creator, out_dir: Path,
           chat: list | None = None, narration: Path | None = None) -> Path:
    """chat: (seconds into the Short, user, text) messages to show under the video (see chatoverlay)."""
    from . import chatoverlay
    out_dir.mkdir(parents=True, exist_ok=True)
    start, end = float(clip["start"]), float(clip["end"])
    dur = end - start
    layout = layout_for(s, creator)
    graph, cap_margin = video_graph(layout, info, float(s.c("clip.zoom", 1.3)), creator.facecam_box)
    graph, extra = add_bubble(s, graph, info, creator, layout)
    b = band(s, layout, info)
    chat_lines: list[str] = []
    if b and chat and s.c("clip.chat_overlay", True):
        cap_bottom = b[1] + 125                       # captions sit right under the gameplay, as before
        cap_margin = H - cap_bottom
        top = cap_bottom + 22
        chat_lines = chatoverlay.events(chat, dur, CHAT_X + 18, top + 10, captions.t)
        box_h = chatoverlay.LINES * CHAT_LINE + 20
        graph += f";[base]drawbox=x={CHAT_X}:y={top}:w={CHAT_W}:h={box_h}:color=black@0.45:t=fill[base]"
        graph = _relabel_last_base(graph)
    (out_dir / "captions.ass").write_text(captions.build(words, start, end, clip.get("hook_text", ""), cap_margin,
                                                         hook_margin(layout, info, creator.facecam_box, bool(extra)),
                                                         hook_box(s, layout, info, bool(extra)), chat_lines),
                                          encoding="utf-8")
    graph += f";[base]subtitles=captions.ass:fontsdir='{_esc(FONTS_DIR)}',format=yuv420p[v]"
    out = out_dir / "short.mp4"
    cmd = ["ffmpeg", "-y", "-v", "error", "-ss", f"{start:.3f}", "-i", str(src.resolve()), *extra, "-t", f"{dur:.3f}",
           "-filter_complex", graph, "-map", "[v]"]
    if narration is not None and info.get("has_audio", True):
        # The narrator over the first seconds, the game turned down to a quarter under them, then back up.
        said = float(run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0",
                          str(narration)]).stdout.strip() or 0) + 0.3
        k = 1 + extra.count("-i")
        duck = (f"volume='if(lt(t,{said:.2f}),0.25,if(lt(t,{said + 0.4:.2f}),0.25+(t-{said:.2f})/0.4*0.75,1))'"
                ":eval=frame")
        graph = cmd[cmd.index("-filter_complex") + 1]
        graph += (f";[0:a]afade=t=in:d=0.12,{duck}[ga];[{k}:a]aresample=48000,pan=stereo|c0=c0|c1=c0,"
                  f"adelay=150|150,volume=1.0[na];[ga][na]amix=inputs=2:duration=first:dropout_transition=0:"
                  f"normalize=0,afade=t=out:st={max(0.0, dur - 0.3):.2f}:d=0.3,loudnorm=I=-14:TP=-1.5:LRA=11,"
                  f"aresample=48000[a]")
        cmd[cmd.index("-filter_complex") + 1] = graph
        at = cmd.index("-t")
        cmd[at:at] = ["-i", str(narration)]
        cmd += ["-map", "[a]", "-c:a", "aac", "-b:a", "160k", "-ar", "48000"]
    elif info.get("has_audio", True):
        cmd += ["-map", "0:a:0", "-af",
                f"afade=t=in:d=0.12,afade=t=out:st={max(0.0, dur - 0.3):.2f}:d=0.3,"
                "loudnorm=I=-14:TP=-1.5:LRA=11,aresample=48000",
                "-c:a", "aac", "-b:a", "160k", "-ar", "48000"]
    cmd += ["-c:v", "libx264", "-preset", "medium", "-crf", "20", "-profile:v", "high", "-pix_fmt", "yuv420p",
            "-r", "30", "-movflags", "+faststart", "-t", f"{dur:.3f}", str(out)]
    run(cmd, cwd=out_dir, timeout=1800)
    return out


def _relabel_last_base(graph: str) -> str:
    """After appending ';[base]filter...[base]', rename so labels stay unique: the earlier output becomes [base0c]."""
    head, sep, tail = graph.rpartition(";[base]")
    idx = head.rfind("[base]")
    head = head[:idx] + "[base0c]" + head[idx + len("[base]"):]
    return head + ";[base0c]" + tail


def thumbnail(s, src: Path, info: dict, clip: dict, creator, at: float, out: Path, with_text: bool = True) -> Path:
    """Cover image for the Short: a clean 1080x1920 frame `at` seconds into it, in the same layout, with the hook
    text in a full-width brand bar below the gameplay (or the banner, for layouts with no dark area)."""
    layout = layout_for(s, creator)
    graph, _ = video_graph(layout, info, float(s.c("clip.zoom", 1.3)), creator.facecam_box)
    graph, extra = add_bubble(s, graph, info, creator, layout)
    hb = hook_box(s, layout, info, bool(extra))
    b = band(s, layout, info)
    width = 15 if b else 11 if (hb and extra) else 14
    lines = textwrap.wrap(captions.clean(clip.get("hook_text") or "").upper(), width)[:3] if with_text else []
    if lines and b:
        # A full-width pink bar right under the gameplay, the text centred in it: nothing covers the game.
        text_file = out.with_suffix(".txt")
        text_file.write_text("\n".join(lines), encoding="utf-8")
        size, pad, gap = (100 if len(lines) < 3 else 88), 42, 14
        box_y = b[1] + 26
        box_h = int(len(lines) * size * 1.08 + (len(lines) - 1) * gap + 2 * pad)
        graph += (f";[base]drawbox=x=0:y={box_y}:w={W}:h={box_h}:color=0xFF2D87:t=fill[bar];"
                  f"[bar]drawtext=fontfile='{_esc(FONTS_DIR / 'Inter-Black.otf')}':textfile='{_esc(text_file)}':"
                  f"fontsize={size}:fontcolor=white:line_spacing={gap}:text_align=C:"
                  f"x=(w-text_w)/2:y={box_y}+({box_h}-text_h)/2[v]")
    elif lines:
        text_file = out.with_suffix(".txt")
        text_file.write_text("\n".join(lines), encoding="utf-8")
        if hb:     # in the dark area above the gameplay, never on it
            size = 84 if extra else 96
            x = f"{hb['left']}+({W - hb['left'] - hb['right']}-text_w)/2"
            y = f"{H - hb['bottom']}-text_h-30"
        else:
            size, x = 104, "(w-text_w)/2"
            y = str(hook_margin(layout, info, creator.facecam_box, bool(extra)) if layout == "facecam" else 230)
        graph += (f";[base]drawtext=fontfile='{_esc(FONTS_DIR / 'Inter-Black.otf')}':textfile='{_esc(text_file)}':"
                  f"fontsize={size}:fontcolor=white:line_spacing=14:text_align=C:box=1:boxcolor=0xFF2D87:"
                  f"boxborderw=30:x={x}:y={y}[v]")
    else:
        graph += ";[base]null[v]"
    run(["ffmpeg", "-y", "-v", "error", "-ss", f"{float(clip['start']) + max(at, 0):.2f}", "-i", str(src.resolve()),
         *extra, "-filter_complex", graph, "-map", "[v]", "-frames:v", "1", "-q:v", "3", str(out)], timeout=120)
    return out
