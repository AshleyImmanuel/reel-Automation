"""Story-aware review of every shot, with re-design and re-render driven by the review.

Two loops, both scored with the same detailed rubric (Claude vision, one call per round):

  storyboard (before the expensive Cycles render)
      EEVEE preview stills of each shot (seconds) -> Claude judges them against the narration and the
      shot's SHOW intent -> failing shots get a new shot line -> stills rebuilt for those shots only ->
      repeat up to REEL_STORYBOARD_ROUNDS (default 3). Only then does Cycles render.
  final (after Cycles, before assembly)
      frames from the real clips, same rubric -> failing shots get a new line -> the n8n watcher re-renders
      only those shots -> reviewed again, up to REEL_REVIEW_ROUNDS (default 2).

Rubric per shot (1-5): subject (the right thing, recognisable), story (the picture tells the narration
and SHOW), framing, clarity (readable, uncluttered, labels legible), look (light, colour, materials).
Pass = subject >= 4 and story >= 4 and framing, clarity, look >= 3, and no hard automatic flag.
Each verdict also records what Claude actually sees, the problems, the fix and the round history.

Token use: free checks first (exposure, contrast, motion, framing report); one small contact sheet per
round (3 frames per shot, only shots still under review); verdicts cached by scene/render hash.
Fixes never change the narration, on-screen label text or SHOW intent, and must validate.

    python review.py storyboard jobs/<name>
    python review.py final jobs/<name>
"""

import base64
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

import spec
from run import find_blender, render_hash

ROOT = spec.ROOT
MODE = os.environ.get("REEL_REVIEW", "fix")                     # fix | check | off
MODEL = os.environ.get("REEL_REVIEW_MODEL", "sonnet")
SB_ROUNDS = int(os.environ.get("REEL_STORYBOARD_ROUNDS", "3"))
FINAL_ROUNDS = int(os.environ.get("REEL_REVIEW_ROUNDS", "2"))
# Rounds on final-quality stills (3 path-traced frames per shot) after the storyboard, before the full render.
# 0 turns the pass off.
FINAL_STILLS_ROUNDS = int(os.environ.get("REEL_FINAL_STILLS_ROUNDS", "2"))
THUMB = (160, 284)
FRACTIONS = (0.15, 0.5, 0.85)
CRITERIA = ("subject", "story", "framing", "clarity", "look")

SCHEMA = {
    "type": "object",
    "properties": {"shots": {"type": "array", "items": {"type": "object", "properties": {
        "id": {"type": "integer"},
        "seen": {"type": "string", "description": "what is actually visible in the frames, max 25 words"},
        "subject": {"type": "integer", "minimum": 1, "maximum": 5},
        "story": {"type": "integer", "minimum": 1, "maximum": 5},
        "framing": {"type": "integer", "minimum": 1, "maximum": 5},
        "clarity": {"type": "integer", "minimum": 1, "maximum": 5},
        "look": {"type": "integer", "minimum": 1, "maximum": 5},
        "problems": {"type": "array", "items": {"type": "string"}, "description": "concrete, max 3, empty if none"},
        "fix": {"type": "string", "description": "replacement reel.txt shot line for a failing shot, else empty"},
    }, "required": ["id", "seen", "subject", "story", "framing", "clarity", "look", "problems", "fix"]}}},
    "required": ["shots"],
}


# --- small helpers -----------------------------------------------------------------------

def sha(obj):
    return hashlib.sha1(json.dumps(obj, sort_keys=True).encode()).hexdigest()[:12]


def read_json(path, default=None):
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return default


def passed(v):
    s = v.get("scores") or {}
    if not s:
        return False
    return (s.get("subject", 0) >= 4 and s.get("story", 0) >= 4
            and min(s.get(k, 0) for k in ("framing", "clarity", "look")) >= 3 and not v.get("flags"))


def shot_line(script, sid):
    return next((ln for ln in script.splitlines() if re.match(rf"^\s*{sid}\s*\|", ln)), "")


def lock_fix(fix, sid, narration, original_line=""):
    """A fix may change the picture, never what the Reel says or aims for: narration, label text and
    SHOW intent are copied from the original line."""
    m = re.match(rf"^\s*{sid}\s*\|([^|]*)\|(.+)$", fix or "")
    if not m:
        return ""
    params = re.sub(r"\|\s*SHOW:.*$", "", m.group(2)).strip()
    orig_labels = dict(re.findall(r'(label_[ab])=("[^"]*"|\S+)', original_line))
    for key, val in orig_labels.items():
        if re.search(rf"{key}=", params):
            params = re.sub(rf'{key}=("[^"]*"|\S+)', f"{key}={val}", params)
        else:
            params += f" {key}={val}"
    show = re.search(r"\|\s*SHOW:\s*(.+)$", original_line)
    return f"{sid} | {narration} | {params}" + (f" | SHOW: {show.group(1).strip()}" if show else "")


lock_narration = lock_fix          # older name, kept for tests and callers


def free_checks(imgs, qa):
    from PIL import ImageChops, ImageStat
    probs = []
    lum = [ImageStat.Stat(im.convert("L")) for im in imgs]
    mean = sum(s.mean[0] for s in lum) / len(lum) / 255
    std = sum(s.stddev[0] for s in lum) / len(lum) / 255
    motion = ImageStat.Stat(ImageChops.difference(imgs[0], imgs[-1]).convert("L")).mean[0] / 255
    if mean < 0.06:
        probs.append(f"too dark (mean luminance {mean:.2f})")
    if mean > 0.92:
        probs.append(f"blown out (mean luminance {mean:.2f})")
    if std < 0.03:
        probs.append("almost empty frame (no contrast)")
    if motion < 0.004:
        probs.append("nothing moves between start and end")
    if qa:
        if qa.get("peak", 0) > 0.95:
            probs.append("subject cropped by the frame edge")
        elif qa.get("fill") is not None and qa.get("fill") < 0.35:
            probs.append("subject very small in frame")
    return probs


def contact_sheet(rows, save_to=None):
    from PIL import Image
    w, h = THUMB
    sheet = Image.new("RGB", (w * 3 + 8, h * len(rows) + 4 * (len(rows) - 1)), (255, 255, 255))
    for r, imgs in enumerate(rows):
        for c, im in enumerate(imgs):
            sheet.paste(im.resize(THUMB), (c * (w + 4), r * (h + 4)))
    buf = io.BytesIO()
    sheet.save(buf, "JPEG", quality=72)
    if save_to:
        with open(save_to, "wb") as f:
            f.write(buf.getvalue())
    return buf.getvalue()


def reference():
    """What a fix may use: the template table + the custom scene format + asset names (compact)."""
    text = open(os.path.join(ROOT, "claude", "project_instructions.md"), encoding="utf-8").read()
    parts = []
    for head in ("## Templates", "## Scene kit"):
        m = re.search(re.escape(head) + r"\n(.*?)(?=\n## |\Z)", text, re.S)
        if m:
            parts.append(head + "\n" + m.group(1).strip())
    parts.append("Assets: " + ", ".join(sorted(spec.load_library())))
    return "\n\n".join(parts)


def scene_summary(s):
    sc = s.get("scene", {})
    objs = ", ".join(o.get("asset") or f"{o.get('primitive')}:{o.get('id')}" for o in sc.get("objects", []))[:160]
    return f"{s.get('template', 'custom')}, camera {sc.get('camera', {}).get('preset')}, {sc.get('environment')}; objects: {objs}"


def ask_claude(sheet_jpeg, prompt):
    system = (
        "You review shots of a vertical 3D explainer Reel (Zack D. Films style). For every shot, first say "
        "plainly what is visible, then score it 1-5: subject = the right thing is shown and recognisable; "
        "story = the picture tells the narration and the SHOW intent to a viewer with the sound off; "
        "framing; clarity = readable, uncluttered, labels legible; look = light, colour, materials. "
        "Be strict: a shot that shows the wrong thing or nothing clear gets subject or story <= 2. "
        "A real thing drawn as plain stand-in shapes (a capsule for a cat, spheres for a head) is the wrong "
        "thing: subject <= 2. Judge production basics too: a set that supports the idea, true relative scale, "
        "one idea per shot, motion that explains, a motivated camera. "
        "For any shot below subject 4, story 4 or another score below 3, write a fix: one complete reel.txt "
        "shot line 'N | narration | template key=value ...' that would make the picture tell the story "
        "(another template, other assets, other camera, or a custom scene). Keep the narration word for word. "
        "Quote values with spaces or colons, e.g. label_a=\"skin: weeks\". Use only this vocabulary:\n\n"
        + reference())
    msg = {"type": "user", "message": {"role": "user", "content": [
        {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                     "data": base64.b64encode(sheet_jpeg).decode()}},
        {"type": "text", "text": prompt}]}}
    cmd = ["claude", "-p", "--model", MODEL, "--tools", "", "--setting-sources", "", "--strict-mcp-config",
           "--no-session-persistence", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
           "--system-prompt", system, "--json-schema", json.dumps(SCHEMA)]
    with tempfile.TemporaryDirectory() as cwd:
        p = subprocess.run(cmd, input=json.dumps(msg) + "\n", capture_output=True, text=True, cwd=cwd, timeout=900)
    result = None
    for ln in p.stdout.splitlines():
        try:
            d = json.loads(ln)
        except json.JSONDecodeError:
            continue
        if d.get("type") == "result":
            result = d
    if not result or result.get("is_error"):
        raise RuntimeError(f"claude review failed: {(p.stderr or p.stdout)[-300:]}")
    out = result.get("structured_output") or json.loads(result.get("result") or "{}")
    if isinstance(out.get("shots"), str):
        out = json.loads(out["shots"])
    u = result.get("usage", {})
    return out.get("shots", []), {"output_tokens": u.get("output_tokens"), "cache_read": u.get("cache_read_input_tokens"),
                                  "cost_estimate": result.get("total_cost_usd")}


def review_round(reel, items, sheet_path, label):
    """items: list of (shot, [3 PIL images], flags). Returns {sid: verdict}, usage."""
    lines = [f"Reel: {reel.get('title')}. {label}. One row per shot in this order; each row = frames at 15%, 50%, 85%."]
    for k, (s, _, flags) in enumerate(items, 1):
        lines.append(f"Row {k} = shot {s['id']}: narration \"{s['narration']}\" | SHOW: "
                     f"{s.get('intent') or '(not given: infer from the narration)'} | planned: {scene_summary(s)}"
                     + (f" | automatic checks: {'; '.join(flags)}" if flags else ""))
    answers, usage = ask_claude(contact_sheet([imgs for _, imgs, _ in items], sheet_path), "\n".join(lines))
    out = {}
    by_id = {s["id"]: (s, flags) for s, _, flags in items}
    for a in answers:
        sid = a.get("id")
        if sid not in by_id:
            continue
        s, flags = by_id[sid]
        out[sid] = {"seen": a.get("seen", ""), "scores": {c: int(a.get(c, 0)) for c in CRITERIA},
                    "problems": flags + [p for p in a.get("problems", []) if p][:3], "flags": flags, "fix": a.get("fix", "")}
    for s, _, flags in items:                    # a shot Claude skipped is not silently passed
        out.setdefault(s["id"], {"seen": "", "scores": {}, "problems": flags + ["not reviewed"], "flags": flags, "fix": ""})
    return out, usage


def apply_fixes(job, verdicts, reel):
    """Merge validated fix lines into reel.txt. Returns (changed shot ids, reason if none)."""
    from expand import merge_lines, parse_reel_txt
    from validate import validate
    path = os.path.join(job, "reel.txt")
    if not os.path.exists(path):
        return [], "no reel.txt (job has only reel.json)"
    script = open(path, encoding="utf-8").read()
    narr = {s["id"]: s["narration"] for s in reel["shots"]}
    fixes = {}
    for sid, v in verdicts.items():
        if not passed(v) and v.get("fix"):
            f = lock_fix(v["fix"], sid, narr[sid], shot_line(script, sid))
            if f:
                fixes[sid] = f
                v["fix"] = f
    if not fixes:
        return [], "no usable fix lines"
    merged, changed = merge_lines(script.splitlines(), list(fixes.values()))
    chk, _, errs = parse_reel_txt("\n".join(merged))
    if not errs:
        errs = validate(chk)[3]
    if errs:
        return [], "fix rejected: " + "; ".join(errs[:3])
    shutil.copyfile(path, path + ".bak-review")
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(merged) + "\n")
    return sorted(fixes), ""


# --- storyboard loop (EEVEE stills before Cycles) --------------------------------------------

def preview_stills(job, shot, length, speak, out_dir, preview=True, prefix="sb"):
    """Three stills of a shot at FRACTIONS. preview=True: fast EEVEE. preview=False: the exact final render
    settings (Cycles), i.e. the same three frames the final review later pulls from the finished clip."""
    from PIL import Image
    tmp = tempfile.mkdtemp()
    subprocess.run([find_blender(), "-b", "--factory-startup", "-noaudio", "-P", os.path.join(ROOT, "kit.py"), "--",
                    "--job", job, "--shot", str(shot["id"]), "--duration", f"{length:.4f}", "--speak", f"{speak:.4f}",
                    "--out", tmp] + (["--preview"] if preview else []) + ["--still"] + [str(f) for f in FRACTIONS],
                   capture_output=True, text=True)
    pngs = sorted(f for f in os.listdir(tmp) if f.startswith("still_"))
    imgs = []
    for i, f in enumerate(pngs[:3]):
        im = Image.open(os.path.join(tmp, f)).convert("RGB")
        im.resize((THUMB[0] * 2, THUMB[1] * 2)).save(os.path.join(out_dir, f"{prefix}_{shot['id']:02d}_{i}.jpg"),
                                                     "JPEG", quality=80)
        imgs.append(im)
    qa = read_json(os.path.join(tmp, "qa.json"))
    shutil.rmtree(tmp, ignore_errors=True)
    return imgs, qa


# Pass name in review.json -> (render with preview settings?, rounds, contact sheet label, still file prefix)
STILL_PASSES = {
    "storyboard": (True, SB_ROUNDS, "Storyboard preview (fast render; the final will be path-traced)", "sb"),
    "final_stills": (False, FINAL_STILLS_ROUNDS,
                     "Final-quality stills (exactly the path-traced settings of the final render)", "fs"),
}


def storyboard(job):
    """Fast EEVEE stills first (cheap re-design rounds), then the same three frames per shot at final quality,
    so a shot that only fails in the real render is fixed before its whole clip is path-traced."""
    if MODE == "off":
        return {"job": job, "ok": True, "skipped": "REEL_REVIEW=off"}
    r = still_rounds(job, "storyboard")
    if FINAL_STILLS_ROUNDS > 0:
        r2 = still_rounds(job, "final_stills")
        r = dict(r2, rounds=r.get("rounds", 0) + r2.get("rounds", 0), storyboard=r, final_stills=r2)
    return r


def still_rounds(job, pass_name):
    import contextlib
    from expand import expand_job
    preview, rounds, label, prefix = STILL_PASSES[pass_name]
    rv_path = os.path.join(job, "review.json")
    rv = read_json(rv_path, {})
    sb = rv.setdefault(pass_name, {"round": 0, "shots": {}, "usage": []})
    out_dir = os.path.join(job, "review")
    os.makedirs(out_dir, exist_ok=True)
    reel0 = read_json(os.path.join(job, "reel.json"))
    keys0 = {str(s["id"]): sha([s["scene"], s.get("intent"), s["narration"]]) for s in reel0["shots"]}
    if sb.get("complete_keys") == keys0:             # same plan already reviewed in this pass (e.g. a resumed job)
        return {"job": job, "ok": True, "rounds": sb["round"], "skipped": "already reviewed",
                "still_failing": [k for k, v in sb["shots"].items() if not v.get("ok")]}
    for rnd in range(1, rounds + 1):
        reel = read_json(os.path.join(job, "reel.json"))
        durations = read_json(os.path.join(job, "audio", "durations.json"), {})
        n = len(reel["shots"])
        items = []
        for i, s in enumerate(reel["shots"]):
            key = sha([s["scene"], s.get("intent"), s["narration"]])
            cached = sb["shots"].get(str(s["id"]))
            if cached and cached.get("scene") == key and cached.get("ok"):
                continue                                    # unchanged shot that already passed
            d = durations[str(s["id"])]["duration"]
            imgs, qa = preview_stills(job, s, d + (spec.FADE if i < n - 1 else 0), d, out_dir, preview, prefix)
            if len(imgs) < 3:
                continue
            items.append((s, imgs, free_checks(imgs, qa)))
        if not items:
            break
        sheet = os.path.join(out_dir, f"{pass_name}_r{sb['round'] + 1}.jpg")
        try:
            verdicts, usage = review_round(reel, items, sheet, label)
        except Exception as e:
            sb["usage"].append({"error": str(e)[:200]})
            break
        sb["round"] += 1
        sb["usage"].append(usage)
        for s, _, _ in items:
            sid = s["id"]
            v = verdicts[sid]
            prev = sb["shots"].get(str(sid), {})
            hist = prev.get("history", []) + [{"round": sb["round"], "scores": v["scores"], "seen": v["seen"],
                                                "problems": v["problems"], "fix": v["fix"], "sheet": os.path.basename(sheet)}]
            sb["shots"][str(sid)] = dict(v, scene=sha([s["scene"], s.get("intent"), s["narration"]]), history=hist,
                                         ok=passed(v))
        failing = {sid: verdicts[sid] for sid in verdicts if not passed(verdicts[sid])}
        if not failing or MODE != "fix" or rnd == rounds:
            break
        changed, why = apply_fixes(job, failing, reel)
        for sid in failing:
            sb["shots"][str(sid)]["history"][-1]["applied"] = sid in changed
        if not changed:
            sb["note"] = why
            break
        with contextlib.redirect_stdout(sys.stderr):
            expand_job(job, quiet=True)                     # re-plan the changed shots, then look again
    reel1 = read_json(os.path.join(job, "reel.json"))
    sb["complete_keys"] = {str(s["id"]): sha([s["scene"], s.get("intent"), s["narration"]]) for s in reel1["shots"]}
    with open(rv_path, "w") as f:
        json.dump(rv, f, indent=1)
    still_failing = [k for k, v in sb["shots"].items() if not v.get("ok")]
    return {"job": job, "ok": True, "rounds": sb["round"], "still_failing": still_failing}


# --- final loop (real clips after Cycles) -----------------------------------------------------

def clip_frames(clip, tmp, sid):
    from PIL import Image
    dur = float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", clip],
                               capture_output=True, text=True).stdout.strip() or 1)
    out = []
    for i, fr in enumerate(FRACTIONS):
        p = os.path.join(tmp, f"{sid}_{i}.png")
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-ss", f"{dur * fr:.3f}", "-i", clip, "-frames:v", "1",
                        "-vf", f"scale={THUMB[0] * 2}:{THUMB[1] * 2}", p], check=True)
        out.append(Image.open(p).convert("RGB"))
    return out


def final(job, preview=False):
    rv_path = os.path.join(job, "review.json")
    rv = read_json(rv_path, {})
    fn = rv.setdefault("final", {"round": 0, "shots": {}, "usage": []})
    reel = read_json(os.path.join(job, "reel.json"))
    durations = read_json(os.path.join(job, "audio", "durations.json"), {})
    shots_dir = os.path.join(job, "shots_preview" if preview else "shots")
    out_dir = os.path.join(job, "review")
    os.makedirs(out_dir, exist_ok=True)
    txt = os.path.join(job, "reel.txt")
    script = open(txt, encoding="utf-8").read() if os.path.exists(txt) else ""
    if fn.get("script") not in (None, sha(script)) and fn.get("fixed_script") != sha(script):
        fn["round"] = 0                                     # a person edited the script: fresh rounds
    n = len(reel["shots"])
    items = []
    with tempfile.TemporaryDirectory() as tmp:
        for i, s in enumerate(reel["shots"]):
            d = durations[str(s["id"])]["duration"]
            h = render_hash(s, round(d + (spec.FADE if i < n - 1 else 0.0), 4), d, preview, False)
            cached = fn["shots"].get(str(s["id"]))
            if cached and cached.get("hash") == h:
                continue
            imgs = clip_frames(os.path.join(shots_dir, f"{s['id']:02d}.mp4"), tmp, s["id"])
            for k, im in enumerate(imgs):
                im.save(os.path.join(out_dir, f"final_{s['id']:02d}_{k}.jpg"), "JPEG", quality=80)
            items.append((s, imgs, free_checks(imgs, read_json(os.path.join(shots_dir, f"{s['id']:02d}.qa.json"))), h))
        verdicts = {}
        if items and MODE != "off":
            sheet = os.path.join(out_dir, f"final_r{fn['round'] + 1}.jpg")
            try:
                verdicts, usage = review_round(reel, [(s, im, fl) for s, im, fl, _ in items], sheet, "Final path-traced render")
                fn["usage"].append(usage)
            except Exception as e:
                fn["usage"].append({"error": str(e)[:200]})
        for s, _, flags, h in items:
            v = verdicts.get(s["id"], {"seen": "", "scores": {}, "problems": flags, "flags": flags, "fix": ""})
            prev = fn["shots"].get(str(s["id"]), {})
            hist = prev.get("history", []) + [{"round": fn["round"] + 1, "scores": v["scores"], "seen": v["seen"],
                                                "problems": v["problems"], "fix": v["fix"]}]
            ok = passed(v) if v.get("scores") else not flags
            fn["shots"][str(s["id"])] = dict(v, hash=h, history=hist, ok=ok)
    if items:
        fn["round"] += 1
    failing = {int(k): v for k, v in fn["shots"].items() if not v.get("ok")}
    result = {"job": job, "ok": True, "fixed": False, "reviewed": len(items), "round": fn["round"],
              "issues": {str(k): "; ".join(v.get("problems", [])) for k, v in failing.items()}}
    if MODE == "fix" and failing and fn["round"] <= FINAL_ROUNDS:
        changed, why = apply_fixes(job, failing, reel)
        if changed:
            fn["fixed_script"] = sha(open(txt, encoding="utf-8").read())
            result.update(ok=False, fixed=True, applied=changed)
        else:
            fn["note"] = why
    fn["script"] = sha(open(txt, encoding="utf-8").read()) if os.path.exists(txt) else None
    with open(rv_path, "w") as f:
        json.dump(rv, f, indent=1)
    return result


def review(job, preview=False):      # name used by pipeline.py
    return final(job, preview)


if __name__ == "__main__":
    which, job = sys.argv[1], os.path.abspath(sys.argv[2])
    print(json.dumps(storyboard(job) if which == "storyboard" else final(job, os.environ.get("REEL_QUEUE_PREVIEW") == "1")))
