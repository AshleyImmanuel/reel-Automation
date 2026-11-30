"""Final compose with HyperFrames: shots + narration + kinetic captions + restrained sound effects.

    python compose.py jobs/<name> [--preview]

1. Joins the shot clips (0.3 s cross-fades, same timing as assemble.py) into one silent base video.
2. Writes a HyperFrames project in jobs/<name>/compose/: base video, narration, word-timed captions
   (the spoken word lights up in the accent colour), and sound effects.
3. Renders final.mp4 offline with telemetry off (HyperFrames CLI pinned in compose/node_modules).

Sound effects follow one rule: only on a real event on screen, never as decoration.
  * at most 1 per shot and MAX_SFX per Reel, at least MIN_GAP seconds apart
  * landing -> bass impact, second object appearing -> pop, parts exploding -> cinematic whoosh,
    a journey starting -> soft whoosh, the hook's crash zoom -> short whoosh
  * calm shots (x-ray, orbit ending, comparisons without a new arrival) stay silent
  * mixed well under the voice; whoosh takes rotate so repeats don't sound canned
Bundled effects are Pixabay-licensed (no attribution required).
"""

import argparse
import json
import os
import shutil
import subprocess
import sys

import spec
from assemble import concat_wavs, group_times

ROOT = spec.ROOT
HF_DIR = os.path.join(ROOT, "compose")
HF_BIN = os.path.join(HF_DIR, "node_modules", ".bin", "hyperframes")
SFX_DIR = os.path.join(HF_DIR, "node_modules", "hyperframes", "dist", "skills", "media-use", "audio", "assets", "sfx")
GSAP = os.path.join(HF_DIR, "node_modules", "hyperframes", "dist", "vendor", "npm", "gsap@3.15.0", "dist", "gsap.min.js")
FONT = "/System/Library/Fonts/Supplemental/Arial Black.ttf"
MAX_SFX, MIN_GAP = 4, 2.5
SFX_VOLUME = {"impact": 0.32, "pop": 0.28, "whoosh": 0.22}
ENV = dict(os.environ, HYPERFRAMES_NO_TELEMETRY="1", DO_NOT_TRACK="1")


def esc(s):
    return (str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;"))


# --- timing helpers ----------------------------------------------------------------------

def shot_timeline(reel, durations, fps):
    D = [round(durations[str(s["id"])]["duration"] * fps) / fps for s in reel["shots"]]
    starts = [sum(D[:i]) for i in range(len(D))]
    return D, starts, sum(D)


def anim_time(shot, t, speak):
    """Animation times are written for duration_est; kit scales them to the voiced length."""
    k = speak / shot["duration_est"] if shot.get("duration_est") else 1.0
    return min(t * k, speak)


# --- sound design ------------------------------------------------------------------------------

def plan_sfx(reel, durations, starts):
    """Few, exact effects with a cause on screen. Returns [(time, kind, file)]."""
    candidates = []
    for s, st in zip(reel["shots"], starts):
        speak = durations[str(s["id"])]["duration"]
        sc = s.get("scene", {})
        anims = sc.get("animations", [])
        tpl = s.get("template", "custom")
        cam = sc.get("camera", {}).get("preset")
        ev = None
        if tpl == "object_fall":
            mv = next((a for a in anims if a["type"] == "move"), None)
            if mv:
                ev = (st + anim_time(s, mv["end"], speak), "impact")
        elif tpl == "compare_split":
            b = next((a for a in anims if a["type"] == "appear" and a["target"] == "b"), None)
            if b:
                ev = (st + anim_time(s, b["start"], speak) + 0.05, "pop")
        elif tpl == "explode_parts":
            ex = next((a for a in anims if a["type"] == "explode"), None)
            if ex:
                ev = (st + anim_time(s, ex["start"], speak), "whoosh")
        elif tpl in ("body_journey", "journey_path"):
            fp = next((a for a in anims if a["type"] == "follow_path"), None)
            if fp:
                ev = (st + anim_time(s, fp["start"], speak), "whoosh")
        elif cam == "crash_zoom" and s is reel["shots"][0]:
            ev = (st + 0.02, "whoosh")
        if ev:
            candidates.append(ev)
    chosen, last = [], -99.0
    takes = {"whoosh": ["whoosh-short.mp3", "whoosh.mp3", "whoosh-cinematic.mp3"],
             "impact": ["impact-bass-1.mp3", "impact-bass-2.mp3"], "pop": ["pop.mp3"]}
    used = {k: 0 for k in takes}
    for t, kind in sorted(candidates):
        if len(chosen) >= MAX_SFX or t - last < MIN_GAP:
            continue
        f = takes[kind][used[kind] % len(takes[kind])]
        used[kind] += 1
        chosen.append((round(max(0.0, t), 3), kind, f))
        last = t
    return chosen


# --- captions ------------------------------------------------------------------------------------

def caption_groups(reel, durations, starts, D):
    out = []
    for s, st, dur in zip(reel["shots"], starts, D):
        meta = durations[str(s["id"])]
        groups = s.get("captions") or [s["narration"]]
        limit = min(meta["speech"] + 0.15, dur - 0.05)
        words = meta.get("words")
        times = group_times(groups, words, meta["speech"])
        wi = 0
        for (a, b), text in zip(times, groups):
            a, b = min(a, limit - 0.1), min(b, limit)
            toks = text.split()
            wt = []
            for k, tok in enumerate(toks):       # per-word start for the highlight
                if words and wi + k < len(words) and len(words) == sum(len(g.split()) for g in groups):
                    wt.append(st + words[wi + k][1])
                else:
                    wt.append(st + a + (b - a) * k / max(1, len(toks)))
            wi += len(toks)
            out.append({"start": round(st + max(a, 0.12 if st == 0 else a), 3), "end": round(st + b, 3),
                        "words": toks, "word_starts": [round(x, 3) for x in wt]})
    return out


# --- project -----------------------------------------------------------------------------------------

def build_base_video(reel, job, durations, preview, out_path):
    res = spec.PREVIEW if preview else spec.FINAL
    W, H, fps = res["width"], res["height"], res["fps"]
    shots_dir = os.path.join(job, "shots_preview" if preview else "shots")
    D, starts, total = shot_timeline(reel, durations, fps)
    cmd = ["ffmpeg", "-y", "-loglevel", "error"]
    for s in reel["shots"]:
        cmd += ["-i", os.path.join(shots_dir, f"{s['id']:02d}.mp4")]
    f = [f"[{i}:v]fps={fps},scale={W}:{H}:flags=lanczos,setsar=1,format=yuv420p,settb=AVTB,setpts=PTS-STARTPTS[s{i}]"
         for i in range(len(reel["shots"]))]
    cur = "s0"
    for i in range(1, len(reel["shots"])):
        f.append(f"[{cur}][s{i}]xfade=transition=fade:duration={spec.FADE}:offset={starts[i]:.4f}[x{i}]")
        cur = f"x{i}"
    cmd += ["-filter_complex", ";".join(f), "-map", f"[{cur}]", "-an", "-c:v", "libx264", "-crf", "14",
            "-preset", "medium", "-pix_fmt", "yuv420p", "-t", f"{total:.3f}", out_path]
    subprocess.run(cmd, check=True)
    return total


def write_project(reel, job, durations, preview, proj):
    res = spec.PREVIEW if preview else spec.FINAL
    W, H, fps = res["width"], res["height"], res["fps"]
    shutil.rmtree(proj, ignore_errors=True)
    assets = os.path.join(proj, "assets")
    os.makedirs(os.path.join(assets, "sfx"))
    os.makedirs(os.path.join(assets, "fonts"))
    total = build_base_video(reel, job, durations, preview, os.path.join(assets, "base.mp4"))
    concat_wavs([os.path.join(job, "audio", f"{s['id']:02d}.wav") for s in reel["shots"]], os.path.join(assets, "voice.wav"))
    shutil.copyfile(GSAP, os.path.join(assets, "gsap.min.js"))
    if os.path.exists(FONT):
        shutil.copyfile(FONT, os.path.join(assets, "fonts", "caption.ttf"))
    D, starts, _ = shot_timeline(reel, durations, fps)
    sfx = plan_sfx(reel, durations, starts)
    for _, _, f in sfx:
        shutil.copyfile(os.path.join(SFX_DIR, f), os.path.join(assets, "sfx", f))
    caps = caption_groups(reel, durations, starts, D)
    accent = reel.get("style", {}).get("palette", ["#F2E8DC", "#E4572E", "#29335C"])[1]
    scale = W / 1080
    font_px = int(86 * scale)

    groups_html, tl_js = [], []
    for i, g in enumerate(caps):
        words = "".join(f'<span class="w" id="c{i}w{k}">{esc(w.upper())}</span> ' for k, w in enumerate(g["words"]))
        dur = max(0.2, g["end"] - g["start"])
        groups_html.append(f'<div id="c{i}" class="cap clip" data-start="{g["start"]}" data-duration="{dur:.3f}" '
                           f'data-track-index="2"><div class="inner">{words.strip()}</div></div>')
        tl_js.append(f'tl.fromTo("#c{i} .inner", {{opacity: 0, scale: 0.92, y: 10}}, '
                     f'{{opacity: 1, scale: 1, y: 0, duration: 0.09, ease: "power2.out"}}, {g["start"]});')
        for k, ws in enumerate(g["word_starts"]):
            tl_js.append(f'tl.set("#c{i}w{k}", {{color: "{accent}"}}, {ws});')
            if k + 1 < len(g["word_starts"]):
                tl_js.append(f'tl.set("#c{i}w{k}", {{color: "#ffffff"}}, {g["word_starts"][k + 1]});')
        tl_js.append(f'tl.to("#c{i} .inner", {{opacity: 0, duration: 0.08, ease: "power2.in"}}, {g["end"] - 0.08:.3f});')
    sfx_html = [f'<audio id="sfx{i}" class="clip" src="assets/sfx/{f}" data-start="{t}" data-track-index="4" '
                f'data-volume="{SFX_VOLUME[kind]}"></audio>' for i, (t, kind, f) in enumerate(sfx)]

    html = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width={W}, height={H}" />
<script src="assets/gsap.min.js"></script>
<style>
  @font-face {{ font-family: "Caption"; src: url("assets/fonts/caption.ttf"); }}
  * {{ margin: 0; padding: 0; box-sizing: border-box; }}
  html, body {{ width: {W}px; height: {H}px; overflow: hidden; background: #000; }}
  #root {{ position: relative; width: 100%; height: 100%; }}
  #base {{ position: absolute; inset: 0; width: 100%; height: 100%; object-fit: cover; }}
  .cap {{ position: absolute; left: 0; width: 100%; top: {int(H * 0.64)}px; text-align: center; overflow: visible; z-index: 5; }}
  .cap .inner {{ display: inline-block; max-width: {int(W * 0.82)}px; font-family: "Caption", "Arial Black", sans-serif;
    font-size: {font_px}px; line-height: 1.08; color: #fff; letter-spacing: 0.01em;
    -webkit-text-stroke: {max(4, int(11 * scale))}px #000; paint-order: stroke fill;
    text-shadow: 0 {int(6 * scale)}px {int(14 * scale)}px rgba(0,0,0,.45); }}
</style>
</head>
<body>
<div id="root" data-composition-id="main" data-start="0" data-duration="{total:.3f}" data-width="{W}" data-height="{H}" data-fps="{fps}">
  <video id="base" class="clip" src="assets/base.mp4" data-start="0" data-duration="{total:.3f}" data-track-index="0" muted playsinline></video>
  <audio id="voice" class="clip" src="assets/voice.wav" data-start="0" data-track-index="3" data-volume="1"></audio>
  {chr(10).join("  " + s for s in sfx_html)}
  {chr(10).join("  " + g for g in groups_html)}
</div>
<script>
  const tl = gsap.timeline({{ paused: true }});
  {chr(10).join("  " + j for j in tl_js)}
  window.__timelines["main"] = tl;
  tl.seek(0);
</script>
</body>
</html>
"""
    with open(os.path.join(proj, "index.html"), "w", encoding="utf-8") as fh:
        fh.write(html)
    with open(os.path.join(proj, "hyperframes.json"), "w") as fh:
        json.dump({"name": os.path.basename(job)}, fh)
    with open(os.path.join(proj, "sfx_plan.json"), "w") as fh:
        json.dump([{"time": t, "kind": k, "file": f} for t, k, f in sfx], fh, indent=1)
    return total, sfx


def compose(reel, job, durations, preview=False):
    if not os.path.exists(HF_BIN):
        raise RuntimeError("HyperFrames CLI missing: cd compose && npm install")
    proj = os.path.join(job, "compose")
    total, sfx = write_project(reel, job, durations, preview, proj)
    out = os.path.join(job, "final_preview.mp4" if preview else "final.mp4")
    tmp_out = out + ".part.mp4"
    res = spec.PREVIEW if preview else spec.FINAL
    p = subprocess.run([HF_BIN, "render", proj, "-o", tmp_out, "--fps", str(res["fps"]),
                        "--quality", "draft" if preview else "delivery"],
                       capture_output=True, text=True, env=ENV, cwd=proj)
    if p.returncode != 0 or not os.path.exists(tmp_out):
        raise RuntimeError("hyperframes render failed: " + (p.stderr or p.stdout)[-600:])
    # social loudness: -15 LUFS integrated, true peak <= -1.5 dB (two-pass loudnorm, video copied)
    meas = subprocess.run(["ffmpeg", "-hide_banner", "-i", tmp_out, "-af",
                           "loudnorm=I=-15:TP=-1.5:LRA=11:print_format=json", "-f", "null", "-"],
                          capture_output=True, text=True).stderr
    m = json.loads(meas[meas.rindex("{"):meas.rindex("}") + 1])
    ln = (f"loudnorm=I=-15:TP=-1.5:LRA=11:measured_I={m['input_i']}:measured_TP={m['input_tp']}:"
          f"measured_LRA={m['input_lra']}:measured_thresh={m['input_thresh']}:offset={m['target_offset']}:linear=true")
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", tmp_out, "-c:v", "copy", "-af", ln,
                    "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-movflags", "+faststart", out], check=True)
    os.remove(tmp_out)
    print(f"  composed {out} ({total:.1f}s, {len(sfx)} sound effects)", file=sys.stderr)
    return out


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("job")
    ap.add_argument("--preview", action="store_true")
    a = ap.parse_args()
    r = json.load(open(os.path.join(a.job, "reel.json")))
    d = json.load(open(os.path.join(a.job, "audio", "durations.json")))
    print(compose(r, os.path.abspath(a.job), d, a.preview))
