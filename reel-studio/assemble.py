"""Join shot clips, lay the narration, burn in captions -> final.mp4.

    python assemble.py jobs/<name> [--preview] [--music track.mp3]

Captions are bold, centred, 2-4 words at a time, timed to each shot's audio
(Kokoro word timings when available, otherwise spread by word length). They
are drawn with Pillow and overlaid with ffmpeg, so the standard Homebrew
ffmpeg (which has no libass/drawtext) is enough.

Timeline: shot i starts exactly when its narration starts. Every shot but the
last is rendered 0.3 s longer, and that tail cross-fades into the next shot.
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
import wave

import spec

FONT_CANDIDATES = [
    os.environ.get("CAPTION_FONT", ""),
    "/System/Library/Fonts/Supplemental/Arial Black.ttf",
    "/System/Library/Fonts/Supplemental/Impact.ttf",
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
    "/Library/Fonts/Arial Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
]
CAPTION_Y = 0.70          # caption centre, fraction of frame height (lower-middle band)
CAPTION_SIZE = 0.083      # font size, fraction of frame width
UPPERCASE = True


def find_font():
    for f in FONT_CANDIDATES:
        if f and os.path.exists(f):
            return f
    return None


# --- audio -----------------------------------------------------------------------

def concat_wavs(paths, out):
    with wave.open(out, "wb") as w:
        params = None
        for p in paths:
            with wave.open(p, "rb") as r:
                if params is None:
                    params = r.getparams()
                    w.setparams(params)
                w.writeframes(r.readframes(r.getnframes()))


# --- caption timing ----------------------------------------------------------------

def group_times(groups, words, speech):
    """Return [(start, end)] within the shot for each caption group."""
    n_words = [len(g.split()) for g in groups]
    if words and len(words) == sum(n_words):
        out, i = [], 0
        for k, n in enumerate(n_words):
            st = words[i][1]
            i += n
            en = words[i][1] if i < len(words) else words[-1][2] + 0.2
            out.append((st, en))
        return out
    # proportional to characters, with a little extra weight after punctuation
    weights = [len(g) + (4 if g.rstrip()[-1:] in ".,?!;:" else 0) for g in groups]
    total = sum(weights) or 1
    out, t = [], 0.0
    for wgt in weights:
        d = speech * wgt / total
        out.append((t, t + d))
        t += d
    return out


def render_caption_png(text, path, W, font_path):
    from PIL import Image, ImageDraw, ImageFont
    size = int(W * CAPTION_SIZE)
    font = ImageFont.truetype(font_path, size) if font_path else ImageFont.load_default()
    stroke = max(2, int(size * 0.14))
    text = text.upper() if UPPERCASE else text
    draw = ImageDraw.Draw(Image.new("RGBA", (1, 1)))
    # wrap to two lines if wider than 88% of the frame
    lines = [text]
    bbox = draw.textbbox((0, 0), text, font=font, stroke_width=stroke)
    if bbox[2] - bbox[0] > W * 0.88 and " " in text:
        words = text.split()
        best = min(range(1, len(words)),
                   key=lambda k: abs(len(" ".join(words[:k])) - len(" ".join(words[k:]))))
        lines = [" ".join(words[:best]), " ".join(words[best:])]
    widths, heights = [], []
    for ln in lines:
        b = draw.textbbox((0, 0), ln, font=font, stroke_width=stroke)
        widths.append(b[2] - b[0])
        heights.append(b[3] - b[1])
    line_h = max(heights)
    gap = int(size * 0.12)
    img_w = min(W, max(widths) + stroke * 2 + 8)
    img_h = line_h * len(lines) + gap * (len(lines) - 1) + stroke * 2 + 8
    img = Image.new("RGBA", (img_w, img_h), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    y = stroke + 4
    for ln, wdt in zip(lines, widths):
        b = d.textbbox((0, 0), ln, font=font, stroke_width=stroke)
        x = (img_w - wdt) // 2 - b[0]
        d.text((x, y - b[1]), ln, font=font, fill=(255, 255, 255, 255),
               stroke_width=stroke, stroke_fill=(0, 0, 0, 255))
        y += line_h + gap
    img.save(path)
    return img_w, img_h


# --- main ---------------------------------------------------------------------------

def assemble(reel, job_dir, durations, preview=False, music=None, quiet=False):
    res = spec.PREVIEW if preview else spec.FINAL
    W, H, fps = res["width"], res["height"], res["fps"]
    shots_dir = os.path.join(job_dir, "shots_preview" if preview else "shots")
    work = os.path.join(job_dir, "captions_preview" if preview else "captions")
    shutil.rmtree(work, ignore_errors=True)
    os.makedirs(work)
    shots = reel["shots"]
    n = len(shots)

    # audio
    wavs = [os.path.join(job_dir, "audio", f"{s['id']:02d}.wav") for s in shots]
    nar = os.path.join(job_dir, "audio", "narration.wav")
    concat_wavs(wavs, nar)

    # timeline
    D = [round(durations[str(s["id"])]["duration"] * fps) / fps for s in shots]
    starts = [sum(D[:i]) for i in range(n)]
    total = sum(D)

    # captions
    font = find_font()
    caps = []
    for s, st, dur in zip(shots, starts, D):
        meta = durations[str(s["id"])]
        groups = s.get("captions") or [s["narration"]]
        limit = min(meta["speech"] + 0.15, dur - 0.05)     # never spill into the next shot
        for k, ((a, b), text) in enumerate(zip(group_times(groups, meta.get("words"), meta["speech"]), groups)):
            a, b = min(a, limit - 0.1), min(b, limit)
            png = os.path.join(work, f"c{s['id']:02d}_{k:02d}.png")
            w, h = render_caption_png(text, png, W, font)
            caps.append((png, st + a, st + b, w, h))

    # ffmpeg graph
    cmd = ["ffmpeg", "-y", "-loglevel", "error", "-stats"]
    for s in shots:
        cmd += ["-i", os.path.join(shots_dir, f"{s['id']:02d}.mp4")]
    cmd += ["-i", nar]
    a_idx = n
    m_idx = None
    if music:
        cmd += ["-stream_loop", "-1", "-i", music]
        m_idx = n + 1
    first_cap = n + 1 + (1 if music else 0)
    for png, *_ in caps:
        cmd += ["-i", png]

    f = []
    for i in range(n):
        f.append(f"[{i}:v]fps={fps},scale={W}:{H}:flags=lanczos,setsar=1,format=yuv420p,settb=AVTB,setpts=PTS-STARTPTS[s{i}]")
    cur = "s0"
    for i in range(1, n):
        f.append(f"[{cur}][s{i}]xfade=transition=fade:duration={spec.FADE}:offset={starts[i]:.4f}[x{i}]")
        cur = f"x{i}"
    cy = int(H * CAPTION_Y)
    for k, (png, a, b, w, h) in enumerate(caps):
        x, y = (W - w) // 2, cy - h // 2
        f.append(f"[{cur}][{first_cap + k}:v]overlay=x={x}:y={y}:enable='between(t,{a:.3f},{b:.3f})'[o{k}]")
        cur = f"o{k}"
    f.append(f"[{cur}]null[vout]")
    if music:
        f.append(f"[{m_idx}:a]volume=0.12,afade=t=out:st={max(0, total - 1.5):.2f}:d=1.5[mus]")
        f.append(f"[{a_idx}:a][mus]amix=inputs=2:duration=first:normalize=0[aout]")
        amap = "[aout]"
    else:
        amap = f"{a_idx}:a"

    graph = os.path.join(work, "graph.txt")
    with open(graph, "w") as fh:
        fh.write(";\n".join(f))
    out = os.path.join(job_dir, "final_preview.mp4" if preview else "final.mp4")
    filter_flag = "-/filter_complex" if _ffmpeg_major() >= 7 else "-filter_complex_script"
    cmd += [filter_flag, graph, "-map", "[vout]", "-map", amap,
            "-c:v", "libx264", "-preset", "veryfast" if preview else "medium", "-crf", "20" if preview else "18",
            "-pix_fmt", "yuv420p", "-r", str(fps), "-c:a", "aac", "-b:a", "192k", "-ar", "48000",
            "-t", f"{total:.3f}", "-movflags", "+faststart", out]
    subprocess.run(cmd, check=True)
    if not quiet:
        print(f"  assembled {out} ({total:.1f}s, {len(caps)} captions)")
    return out


def _ffmpeg_major():
    try:
        v = subprocess.run(["ffmpeg", "-version"], capture_output=True, text=True).stdout.split()[2]
        return int(v.split(".")[0].lstrip("n"))
    except Exception:
        return 6


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("job")
    ap.add_argument("--preview", action="store_true")
    ap.add_argument("--music")
    args = ap.parse_args()
    with open(os.path.join(args.job, "reel.json")) as fh:
        r = json.load(fh)
    with open(os.path.join(args.job, "audio", "durations.json")) as fh:
        d = json.load(fh)
    assemble(r, args.job, d, args.preview, args.music)
    sys.exit(0)
