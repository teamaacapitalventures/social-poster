"""Offline self-test: builds a synthetic 16:9 'gameplay' video, renders a Short and runs the technical checks.

Needs only ffmpeg and the bundled fonts, no network or API keys. Run it on a new server before going live.
"""
from __future__ import annotations

import tempfile
from pathlib import Path

from . import edit, qc
from .media import probe, run
from .settings import FONTS_DIR, Creator

SCRIPT = ("no way he actually made that jump bro wait wait watch this the cops are right behind us "
          "go go go oh my god we made it that was insane let's go").split()


def selftest(s, out: Path | None = None) -> int:
    out = out or Path(tempfile.mkdtemp(prefix="gta6-selftest-"))
    out.mkdir(parents=True, exist_ok=True)
    ok = True
    print(f"fonts: {sorted(p.name for p in FONTS_DIR.glob('*.otf'))}")

    src = out / "source.mp4"
    run(["ffmpeg", "-y", "-v", "error",
         "-f", "lavfi", "-i", "testsrc2=size=1920x1080:rate=30:duration=40",
         "-f", "lavfi", "-i", "sine=frequency=220:sample_rate=48000:duration=40",
         "-filter_complex", "[1:a]volume='if(between(t,18,24),1.0,0.25)':eval=frame[a]",
         "-map", "0:v", "-map", "[a]", "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", str(src)])
    info = probe(src)
    words = [{"word": w, "start": round(10 + i * 0.45, 2), "end": round(10 + i * 0.45 + 0.38, 2)}
             for i, w in enumerate(SCRIPT)]
    clip = {"id": "selftest@100", "start": 9.8, "end": 31.0, "title": "Self-test clip #GTA6",
            "hook_text": "WAIT FOR IT", "description_hook": "Self-test.", "spoiler_level": "none"}
    for layout, cam in (("fit_blur", None), ("facecam", [0.72, 0.03, 0.26, 0.26])):
        creator = Creator(handle="@selftest", name="Self Test", facecam_box=cam,
                          credit={"youtube": "https://www.youtube.com/@selftest"})
        s.cfg.setdefault("clip", {})["layout"] = layout
        short = edit.render(s, src, info, clip, words, creator, out / layout)
        reasons = qc.technical(s, short)
        h = qc.dhash(short, probe(short)["duration"])
        run(["ffmpeg", "-y", "-v", "error", "-ss", "11", "-i", str(short), "-frames:v", "1", str(out / f"{layout}.png")])
        print(f"{layout}: {short}  technical issues: {reasons or 'none'}  dhash: {h[:35]}...")
        ok &= not reasons
    print("SELFTEST", "PASSED" if ok else "FAILED", f"(output in {out})")
    return 0 if ok else 1
