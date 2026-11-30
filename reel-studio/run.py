"""One command: validate -> voice -> render -> assemble.

    python run.py jobs/<name>                 # full Reel, 1080x1920 @ 24 fps
    python run.py jobs/<name> --preview       # 540x960 @ 12 fps, quick check
    python run.py jobs/<name> --shot 3        # re-render one shot, then re-assemble
    caffeinate -i python run.py jobs/<name>   # keep the Mac awake for long renders

If the job has reel.txt (Claude's compact format) and it is newer than
reel.json, it is expanded first. Shots whose scene, length and settings have
not changed since the last render are skipped unless --force.
"""

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time

import spec
from assemble import assemble
from expand import apply_fix, expand_job
from validate import validate_job
from voice import synthesize

BLENDER_CANDIDATES = [
    os.environ.get("BLENDER", ""),
    shutil.which("blender") or "",
    "/Applications/Blender.app/Contents/MacOS/Blender",
    os.path.expanduser("~/Applications/Blender.app/Contents/MacOS/Blender"),
]


def find_blender():
    for b in BLENDER_CANDIDATES:
        if b and os.path.exists(b):
            return b
    sys.exit("Blender not found. Install it in /Applications or set BLENDER=/path/to/Blender")


def check_tools():
    missing = [t for t in ("ffmpeg", "ffprobe") if not shutil.which(t)]
    if missing:
        sys.exit(f"Missing: {', '.join(missing)}. Install with: brew install ffmpeg")


def kit_version():
    import re
    with open(os.path.join(spec.ROOT, "kit.py"), encoding="utf-8") as f:
        m = re.search(r"^KIT_VERSION = (\d+)", f.read(), re.M)
    return int(m.group(1)) if m else 0


def render_hash(shot, length, speak, preview, allow_custom):
    # quality settings and the kit's visual version are part of the hash: changing them marks clips stale
    key = json.dumps([shot["scene"], shot.get("duration_est"), round(length, 4), round(speak, 4), preview,
                      allow_custom, "kit-v%d" % kit_version(),
                      spec.PREVIEW if preview else spec.FINAL], sort_keys=True)
    return hashlib.sha1(key.encode()).hexdigest()[:12]


MOOD_GRADES = {
    # colour balance per lighting mood: shadows (s) / highlights (h), r g b
    "studio":   "rs=-0.03:bs=0.04:rh=0.04:gh=0.01:bh=-0.03",     # teal shadows, warm highlights
    "clinical": "rs=-0.02:bs=0.03:rh=0.01:bh=0.01",
    "dramatic": "rs=-0.04:bs=0.06:rh=0.05:gh=0.01:bh=-0.04",
    "sunset":   "rs=0.02:bs=-0.02:rh=0.06:gh=0.02:bh=-0.05",
    "night":    "rs=-0.03:bs=0.06:bm=0.02:rh=-0.01",
    "xray":     "rs=-0.04:gs=0.01:bs=0.06:bh=0.02",
}


def grade_filter(width, lighting="studio"):
    """Finishing pass on every shot, done in RGB: mood colour balance, highlight bloom,
    gentle contrast, a hint of chromatic fringing, vignette and fine film grain.
    Set REEL_GRADE=0 to turn it off."""
    sigma = max(4, width // 50)
    shift = max(1, width // 540)
    bal = MOOD_GRADES.get(lighting, MOOD_GRADES["studio"])
    return (f"format=gbrp,colorbalance={bal},split[a][b];"
            f"[b]curves=all='0/0 0.62/0 1/1',gblur=sigma={sigma}[g];"
            f"[a][g]blend=all_mode=screen:all_opacity=0.4,"
            f"eq=contrast=1.05:saturation=1.06,rgbashift=rh=-{shift}:bh={shift},"
            f"vignette=angle=PI/5,noise=alls=3:allf=t,format=yuv420p")


def prepare_frames(frames, h):
    """Keep frames from an interrupted render of exactly this shot version; drop anything else.
    Returns how many valid frames are kept."""
    marker = os.path.join(frames, ".render_hash")
    if os.path.isdir(frames):
        try:
            same = open(marker).read().strip() == h
        except OSError:
            same = False
        if not same:
            shutil.rmtree(frames, ignore_errors=True)
    os.makedirs(frames, exist_ok=True)
    with open(marker, "w") as f:
        f.write(h)
    pngs = sorted(f for f in os.listdir(frames) if f.startswith("f_") and f.endswith(".png"))
    kept = 0
    try:
        from PIL import Image
    except ImportError:
        Image = None
    for name in pngs:                     # a frame cut off mid-write is re-rendered
        p = os.path.join(frames, name)
        ok = os.path.getsize(p) > 0
        if ok and Image is not None:
            try:
                with Image.open(p) as im:
                    im.load()
            except Exception:
                ok = False
        if ok:
            kept += 1
        else:
            os.remove(p)
    return kept


def render_shot(blender, job, shot, length, speak, preview, allow_custom, shots_dir, verbose):
    sid = shot["id"]
    frames = os.path.join(shots_dir, f"{sid:02d}_frames")
    resumed = prepare_frames(frames, render_hash(shot, length, speak, preview, allow_custom))
    if resumed:
        print(f"  shot {sid}: resuming, {resumed} frames already rendered")
    cmd = [blender, "-b", "--factory-startup", "-noaudio", "-P", os.path.join(spec.ROOT, "kit.py"), "--",
           "--job", job, "--shot", str(sid), "--duration", f"{length:.4f}", "--speak", f"{speak:.4f}",
           "--out", frames]
    if preview:
        cmd.append("--preview")
    if allow_custom:
        cmd.append("--allow-custom")
    t0 = time.time()
    proc = subprocess.run(cmd, capture_output=not verbose, text=True)
    pngs = sorted(f for f in os.listdir(frames) if f.endswith(".png")) if os.path.isdir(frames) else []
    if proc.returncode != 0 or not pngs:
        tail = "" if verbose else "\n".join((proc.stdout + proc.stderr).splitlines()[-25:])
        sys.exit(f"Render of shot {sid} failed.\n{tail}")
    res = spec.PREVIEW if preview else spec.FINAL
    out = os.path.join(shots_dir, f"{sid:02d}.mp4")
    cmd = ["ffmpeg", "-y", "-loglevel", "error", "-framerate", str(res["fps"]),
           "-i", os.path.join(frames, "f_%04d.png")]
    if os.environ.get("REEL_GRADE", "1") == "1":
        cmd += ["-vf", grade_filter(res["width"], shot["scene"].get("lighting", "studio"))]
    subprocess.run(cmd + ["-c:v", "libx264", "-preset", "fast", "-crf", "16", "-pix_fmt", "yuv420p", out],
                   check=True)
    qa = os.path.join(frames, "qa.json")              # kit's framing report, used by the review step
    if os.path.exists(qa):
        shutil.copyfile(qa, os.path.join(shots_dir, f"{sid:02d}.qa.json"))
    shutil.rmtree(frames, ignore_errors=True)
    dt = time.time() - t0
    print(f"  render shot {sid}: {len(pngs)} frames in {dt:.0f}s ({dt / len(pngs):.2f}s/frame)")
    return dt


def asset_credits(reel):
    """Credit lines for licensed assets this Reel shows (e.g. BodyParts3D, CC BY 4.0)."""
    lib = spec.load_library()
    used = {o.get("asset") for s in reel["shots"] for o in s.get("scene", {}).get("objects", []) if o.get("asset")}
    return sorted({lib[a]["credit"] for a in used if a in lib and lib[a].get("credit_required")})


def write_post_notes(reel, job, out_path):
    lines = [f"TITLE: {reel['title']}", f"VIDEO: {out_path}", ""]
    if reel.get("sound"):
        lines += [f"SOUND to pick in Instagram: {reel['sound']}", ""]
    if reel.get("fact_check"):
        lines += ["VERIFY BEFORE POSTING:"] + [f"  [ ] {c}" for c in reel["fact_check"]] + [""]
    lines += ["NARRATION:"] + [f"  {s['id']}. {s['narration']}" for s in reel["shots"]]
    credits = asset_credits(reel)
    if credits:
        lines += ["", "CREDITS (required, put in the caption):"] + [f"  {c}" for c in credits]
    with open(os.path.join(job, "post.txt"), "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    return lines


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("job", help="job folder, e.g. jobs/2026-11-18-swallow-gum")
    ap.add_argument("--preview", action="store_true", help="540x960 @ 12 fps")
    ap.add_argument("--shot", type=int, help="re-render only this shot, then re-assemble")
    ap.add_argument("--force", action="store_true", help="re-voice and re-render everything")
    ap.add_argument("--engine", choices=["kokoro", "chatterbox", "say"], help="override the voice engine")
    ap.add_argument("--music", help="optional licensed music file mixed under the narration")
    ap.add_argument("--allow-custom", action="store_true", help="run custom_python snippets (review them first)")
    ap.add_argument("--verbose", action="store_true", help="show Blender output")
    args = ap.parse_args()
    sys.stdout.reconfigure(line_buffering=True)   # progress shows up live even when piped to a log

    job = os.path.abspath(args.job)
    if not os.path.isdir(job):
        sys.exit(f"No such job folder: {job}")
    check_tools()
    t_start = time.time()

    # 0. merge Claude's fix lines, then expand reel.txt if it is the newer source
    txt, js = os.path.join(job, "reel.txt"), os.path.join(job, "reel.json")
    if os.path.exists(os.path.join(job, "fix.txt")) and os.path.exists(txt):
        apply_fix(job)
    if os.path.exists(txt) and (not os.path.exists(js) or os.path.getmtime(txt) > os.path.getmtime(js)):
        print("[0/4] expand reel.txt")
        if not expand_job(job):
            sys.exit(1)

    # 1. validate
    print("[1/4] validate")
    reel = validate_job(job)
    if not reel:
        print("\nPaste the list above back to Claude as 'Fix these: ...'. Save its reply as")
        print(f"{os.path.join(job, 'fix.txt')} (or edit reel.txt) and run again.")
        sys.exit(1)
    if any(s["scene"].get("custom_python") for s in reel["shots"]) and not args.allow_custom:
        print("  custom_python will be SKIPPED. Review it above, then re-run with --allow-custom to use it.")

    # 2. voice
    print("[2/4] voice")
    durations = synthesize(reel, job, force=args.force, engine=args.engine)

    # 3. render
    print("[3/4] render" + (" (preview)" if args.preview else ""))
    blender = find_blender()
    shots_dir = os.path.join(job, "shots_preview" if args.preview else "shots")
    os.makedirs(shots_dir, exist_ok=True)
    manifest_path = os.path.join(shots_dir, "manifest.json")
    manifest = {}
    if os.path.exists(manifest_path):
        with open(manifest_path) as f:
            manifest = json.load(f)
    if args.shot and args.shot not in [s["id"] for s in reel["shots"]]:
        sys.exit(f"No shot {args.shot} in this Reel")
    render_secs = 0.0
    n = len(reel["shots"])
    for i, shot in enumerate(reel["shots"]):
        sid = shot["id"]
        speak = durations[str(sid)]["duration"]
        length = speak + (spec.FADE if i < n - 1 else 0.0)
        h = render_hash(shot, length, speak, args.preview, args.allow_custom)
        clip = os.path.join(shots_dir, f"{sid:02d}.mp4")
        must = args.force or args.shot == sid or not os.path.exists(clip) or manifest.get(str(sid)) != h
        if args.shot and args.shot != sid and os.path.exists(clip) and manifest.get(str(sid)) == h:
            must = False
        if not must:
            print(f"  shot {sid}: up to date")
            continue
        render_secs += render_shot(blender, job, shot, length, speak, args.preview, args.allow_custom,
                                   shots_dir, args.verbose)
        manifest[str(sid)] = h
        with open(manifest_path, "w") as f:
            json.dump(manifest, f, indent=1)

    # 4. assemble
    print("[4/4] assemble")
    out = assemble(reel, job, durations, preview=args.preview, music=args.music)
    write_post_notes(reel, job, out)

    mins = (time.time() - t_start) / 60
    print(f"\nDone in {mins:.1f} min (render {render_secs / 60:.1f} min): {out}")
    if reel.get("fact_check"):
        print("Verify before posting:")
        for c in reel["fact_check"]:
            print("  -", c)
    print(f"Notes for posting: {os.path.join(job, 'post.txt')}")


if __name__ == "__main__":
    main()
