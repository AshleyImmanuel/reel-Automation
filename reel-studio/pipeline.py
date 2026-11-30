"""One pipeline stage per command, for the n8n workflow (each prints one JSON line).

    python pipeline.py pending                       -> {"jobs": [{"job": path, "name": name}]}
    python pipeline.py claim JOB                     -> {"job", "claimed"}
    python pipeline.py validate JOB                  -> {"job", "ok", "title", "shots", "errors"}
    python pipeline.py voice JOB                     -> {"job", "seconds", "shots": [{"job","shot","length","speak"}]}
    python pipeline.py render JOB SHOT LENGTH SPEAK  -> {"job", "shot", "seconds", "skipped"}   (Blender)
    python pipeline.py review JOB                    -> {"job", "ok", "fixed", "issues", "usage"} (checks + Claude vision)
    python pipeline.py assemble JOB                  -> {"job", "final", "duration", "title"}   (ffmpeg)
    python pipeline.py notify ready|fix|error [JOB]  -> macOS notification

A job is claimed (jobs/<name>/.claim) before work starts, so the folder watcher, the
15-minute sweep and the daily Claude run never render the same job twice. The claim is
refreshed at every shot and expires 12 hours after the last refresh (a crashed run frees itself). Heavy stages (voice, render, assemble) take a
global lock, so two jobs never fight over the GPU. REEL_QUEUE_PREVIEW=1 renders previews.
Human-readable logs go to stderr; stdout carries only the JSON result.
"""

import datetime as dt
import fcntl
import json
import os
import subprocess
import sys
import time

import spec

ROOT = spec.ROOT
HEAVY_LOCK = os.path.join(ROOT, ".render.lock")
CLAIM_TTL = 12 * 3600          # Cycles Reels can render for hours
PREVIEW = os.environ.get("REEL_QUEUE_PREVIEW") == "1"


def out(obj):
    sys.__stdout__.write(json.dumps(obj) + "\n")
    sys.__stdout__.flush()


def heavy():
    """Global lock for GPU/CPU-heavy stages: waits for the other job instead of skipping."""
    f = open(HEAVY_LOCK, "w")
    fcntl.flock(f, fcntl.LOCK_EX)
    return f


def claim_path(job):
    return os.path.join(job, ".claim")


def paused(job):
    return os.path.exists(os.path.join(job, "PAUSED"))


def claimed(job):
    p = claim_path(job)
    return os.path.exists(p) and time.time() - os.path.getmtime(p) < CLAIM_TTL


def release(job):
    try:
        os.remove(claim_path(job))
    except FileNotFoundError:
        pass


def read_json(path, default=None):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {} if default is None else default


def status(job, **kw):
    kw["at"] = dt.datetime.now().isoformat(timespec="seconds")
    with open(os.path.join(job, "status.json"), "w") as f:
        json.dump(kw, f, indent=1)


def title_of(job):
    try:
        with open(os.path.join(job, "reel.json")) as f:
            return json.load(f).get("title") or os.path.basename(job)
    except Exception:
        return os.path.basename(job)


def notify(title, message):
    esc = lambda x: x.replace("\\", "\\\\").replace('"', '\\"')
    subprocess.run(["osascript", "-e", f'display notification "{esc(message)}" with title "{esc(title)}"'],
                   capture_output=True)


# --- stages ----------------------------------------------------------------------

def cmd_pending():
    from render_queue import pending_jobs
    # pending_jobs ignores inputs touched in the last 3 s (half-written files); the folder
    # watcher fires immediately, so wait that out instead of missing the job until the sweep
    time.sleep(3.5)
    jobs = [j for j in pending_jobs(PREVIEW) if not claimed(j)]
    out({"jobs": [{"job": j, "name": os.path.basename(j)} for j in jobs]})


def other_active(job):
    """Another job currently being rendered (one Reel at a time: interleaving delays every Reel)."""
    jobs_dir = os.path.dirname(job)
    for n in sorted(os.listdir(jobs_dir)):
        other = os.path.join(jobs_dir, n)
        if other != job and os.path.isdir(other) and claimed(other):
            return n
    return None


def kick_next():
    """Start the next waiting job now instead of at the next 15-minute sweep: touching its script makes
    the n8n folder watcher pick it up."""
    from render_queue import pending_jobs
    for j in pending_jobs(PREVIEW):
        if not claimed(j):
            src = os.path.join(j, "reel.txt") if os.path.exists(os.path.join(j, "reel.txt")) else os.path.join(j, "reel.json")
            os.utime(src, None)
            return os.path.basename(j)
    return None


def cmd_claim(job):
    p = claim_path(job)
    if claimed(job):
        out({"job": job, "claimed": False, "reason": "already claimed"})
        return
    busy = other_active(job)
    if busy:
        out({"job": job, "claimed": False, "reason": f"waiting: {busy} is rendering (one Reel at a time)"})
        return
    if os.path.exists(p):
        os.remove(p)                                    # stale claim from a crashed run
    try:
        fd = os.open(p, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.write(fd, dt.datetime.now().isoformat().encode())
        os.close(fd)
        status(job, state="rendering")
        out({"job": job, "claimed": True})
    except FileExistsError:
        out({"job": job, "claimed": False, "reason": "claimed by another run"})


def cmd_validate(job):
    from expand import apply_fix, expand_job
    from validate import validate_job
    txt, js = os.path.join(job, "reel.txt"), os.path.join(job, "reel.json")
    if os.path.exists(os.path.join(job, "fix.txt")) and os.path.exists(txt):
        apply_fix(job)
    errors = []
    if os.path.exists(txt) and (not os.path.exists(js) or os.path.getmtime(txt) > os.path.getmtime(js)):
        import io
        import contextlib
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            ok = expand_job(job)
        sys.stderr.write(buf.getvalue())
        if not ok:
            errors = [ln[2:] for ln in buf.getvalue().splitlines() if ln.startswith("- ")]
    reel = None
    if not errors:
        import io
        import contextlib
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            reel = validate_job(job)
        sys.stderr.write(buf.getvalue())
        if not reel:
            errors = [ln[2:] for ln in buf.getvalue().splitlines() if ln.startswith("- ")]
    if errors:
        with open(os.path.join(job, "errors.txt"), "w") as f:
            f.write("Fix these:\n" + "\n".join(f"- {e}" for e in errors) + "\n")
        status(job, state="failed", errors=errors)
        release(job)
        kick_next()
        out({"job": job, "ok": False, "errors": errors, "title": os.path.basename(job), "shots": 0})
        return
    err = os.path.join(job, "errors.txt")
    if os.path.exists(err):
        os.remove(err)
    out({"job": job, "ok": True, "errors": [], "title": reel["title"], "shots": len(reel["shots"])})


def shot_items(job):
    """One item per shot for the render node: id, narration length, rendered length."""
    reel = json.load(open(os.path.join(job, "reel.json")))
    d = json.load(open(os.path.join(job, "audio", "durations.json")))
    n = len(reel["shots"])
    shots = []
    for i, s in enumerate(reel["shots"]):
        speak = d[str(s["id"])]["duration"]
        shots.append({"job": job, "shot": s["id"], "speak": speak,
                      "length": round(speak + (spec.FADE if i < n - 1 else 0.0), 4)})
    return shots


def cmd_assets(job):
    """Pre-production: asset breakdown -> gather missing real models -> swap stand-in shapes for them.
    A real subject without an acceptable model stops the job; it is never rendered as a placeholder."""
    import hashlib
    from assets import preproduction
    from validate import validate_job
    rj = os.path.join(job, "reel.json")
    key = hashlib.sha1(open(os.path.join(job, "reel.txt"), "rb").read()).hexdigest() \
        if os.path.exists(os.path.join(job, "reel.txt")) else hashlib.sha1(open(rj, "rb").read()).hexdigest()
    prev = read_json(os.path.join(job, "assets_report.json"))
    if prev.get("ok") and prev.get("script_key") == key:
        out({"job": job, "ok": True, "skipped": "assets already gathered", "missing": []})
        return
    try:
        r = preproduction(job)
    except Exception as e:
        status(job, state="error", error=f"pre-production failed: {e}")
        out({"job": job, "ok": False, "missing": [], "error": str(e)})
        return
    if r.get("repaired"):
        validate_job(job)
    if not r["ok"]:
        msg = "No acceptable free 3D model for: " + ", ".join(r["missing"]) + \
              ". Add one to assets/library.json or rewrite those shots."
        status(job, state="invalid", errors=[msg])
        r["message"] = msg
    else:
        k2 = key
        if os.path.exists(os.path.join(job, "reel.txt")):
            import hashlib as _h
            k2 = _h.sha1(open(os.path.join(job, "reel.txt"), "rb").read()).hexdigest()
        r["script_key"] = k2
        with open(os.path.join(job, "assets_report.json"), "w") as f:
            json.dump(r, f, indent=1)
    out({"job": job, **{k: r.get(k) for k in ("ok", "missing", "repaired", "message")}})


def cmd_voice(job):
    from voice import synthesize
    with open(os.path.join(job, "reel.json")) as f:
        reel = json.load(f)
    with heavy():
        synthesize(reel, job)
    shots = shot_items(job)
    out({"job": job, "seconds": round(sum(x["speak"] for x in shots), 2), "shots": shots})


def cmd_storyboard(job):
    """Fast EEVEE stills -> Claude reviews them against narration + SHOW -> re-design failing shots ->
    look again (up to 3 rounds). Runs before the expensive Cycles render."""
    from review import storyboard
    with heavy():
        r = storyboard(job)
    r["shots"] = shot_items(job)                     # same narration, possibly re-designed scenes
    out(r)


def cmd_render(job, shot_id, length, speak):
    import run
    with open(os.path.join(job, "reel.json")) as f:
        reel = json.load(f)
    shot = next(s for s in reel["shots"] if s["id"] == shot_id)
    shots_dir = os.path.join(job, "shots_preview" if PREVIEW else "shots")
    os.makedirs(shots_dir, exist_ok=True)
    manifest_path = os.path.join(shots_dir, "manifest.json")
    allow_custom = os.environ.get("REEL_ALLOW_CUSTOM") == "1"
    h = run.render_hash(shot, length, speak, PREVIEW, allow_custom)
    clip = os.path.join(shots_dir, f"{shot_id:02d}.mp4")
    with heavy():
        if os.path.exists(claim_path(job)):
            os.utime(claim_path(job), None)          # keep the claim fresh while a long render runs
        manifest = {}
        if os.path.exists(manifest_path):
            with open(manifest_path) as f:
                manifest = json.load(f)
        if os.path.exists(clip) and manifest.get(str(shot_id)) == h:
            out({"job": job, "shot": shot_id, "seconds": 0, "skipped": True})
            return
        secs = run.render_shot(run.find_blender(), job, shot, length, speak, PREVIEW, allow_custom,
                               shots_dir, verbose=False)
        res = spec.PREVIEW if PREVIEW else spec.FINAL
        frames = max(1, round(length * res["fps"]))
        os.makedirs(os.path.join(ROOT, "logs"), exist_ok=True)
        with open(os.path.join(ROOT, "logs", "render_stats.jsonl"), "a") as f:     # feeds the dashboard ETA
            f.write(json.dumps({"at": dt.datetime.now().isoformat(timespec="seconds"), "job": os.path.basename(job),
                                "shot": shot_id, "engine": res.get("engine", "EEVEE"), "frames": frames,
                                "seconds": round(secs, 1), "spf": round(secs / frames, 2)}) + "\n")
        manifest[str(shot_id)] = h
        with open(manifest_path, "w") as f:
            json.dump(manifest, f, indent=1)
    out({"job": job, "shot": shot_id, "seconds": round(secs, 1), "skipped": False})


def cmd_review(job):
    from review import review
    with heavy():                                   # reads clips while no render writes them
        r = review(job, PREVIEW)
    if r.get("fixed"):
        status(job, state="fixing", applied=r.get("applied"))
        release(job)                                # the watcher re-runs the job with the fixed script
    out(r)


def cmd_assemble(job):
    import run
    from assemble import assemble
    with open(os.path.join(job, "reel.json")) as f:
        reel = json.load(f)
    with open(os.path.join(job, "audio", "durations.json")) as f:
        durations = json.load(f)
    # refuse to assemble from stale or missing clips (e.g. a shot whose render failed)
    shots_dir = os.path.join(job, "shots_preview" if PREVIEW else "shots")
    try:
        with open(os.path.join(shots_dir, "manifest.json")) as f:
            manifest = json.load(f)
    except FileNotFoundError:
        manifest = {}
    allow_custom = os.environ.get("REEL_ALLOW_CUSTOM") == "1"
    n, stale = len(reel["shots"]), []
    for i, s in enumerate(reel["shots"]):
        speak = durations[str(s["id"])]["duration"]
        length = round(speak + (spec.FADE if i < n - 1 else 0.0), 4)
        clip = os.path.join(shots_dir, f"{s['id']:02d}.mp4")
        if not os.path.exists(clip) or manifest.get(str(s["id"])) != run.render_hash(s, length, speak, PREVIEW, allow_custom):
            stale.append(s["id"])
    if stale:
        raise SystemExit(f"shots not rendered with the current scene/kit: {stale}")
    with heavy():
        final, composer = None, "hyperframes"
        if os.environ.get("REEL_COMPOSER", "hyperframes") == "hyperframes":
            try:
                from compose import compose
                final = compose(reel, job, durations, preview=PREVIEW)
            except Exception as e:                   # never lose a Reel: fall back to the ffmpeg assembly
                print(f"[compose] HyperFrames failed, using ffmpeg assembly: {e}", file=sys.stderr)
        if not final:
            composer = "ffmpeg"
            final = assemble(reel, job, durations, preview=PREVIEW)
    run.write_post_notes(reel, job, final)
    dur = round(sum(v["duration"] for v in durations.values()), 2)
    status(job, state="done", final=final, duration=dur, composer=composer)
    release(job)
    kick_next()
    out({"job": job, "final": final, "duration": dur, "title": reel["title"]})


def cmd_notify(kind, job=None):
    name = os.path.basename(job) if job else ""
    if job and paused(job):                          # a stopped job says nothing
        out({"notified": None, "job": job, "paused": True})
        return
    if kind == "ready":
        notify("Reel ready", f"{title_of(job)}. Check post.txt before posting.")
    elif kind == "fix":
        notify("Reel needs a fix", f"{name}: paste errors.txt into Claude, save the reply as fix.txt.")
    elif kind == "refix":
        notify("Reel review: auto-fixing", f"{title_of(job)}: re-rendering the shots the review flagged.")
    elif kind == "claude":
        notify("Reel Studio: script written", f"{title_of(job)}. Rendering now.")
    else:
        if job:
            status(job, state="error")
            release(job)
        kick_next()
        notify("Reel Studio: a step failed", f"{name or 'pipeline'}: open n8n executions at localhost:5690.")
    out({"notified": kind, "job": job})


def main():
    sys.stdout = sys.stderr            # anything the stages print goes to the log, not the JSON result
    a = sys.argv[1:]
    if not a:
        sys.stderr.write(__doc__)
        return 2
    cmd = a[0]
    job = os.path.abspath(a[1]) if len(a) > 1 and cmd not in ("notify",) else None
    if job and cmd in ("claim", "validate", "assets", "voice", "storyboard", "render", "review", "assemble") and paused(job):
        out({"job": job, "paused": True, "ok": False, "claimed": False, "shots": []})
        return 0
    if cmd == "pending":
        cmd_pending()
    elif cmd == "claim":
        cmd_claim(job)
    elif cmd == "validate":
        cmd_validate(job)
    elif cmd == "assets":
        cmd_assets(job)
    elif cmd == "voice":
        cmd_voice(job)
    elif cmd == "storyboard":
        cmd_storyboard(job)
    elif cmd == "render":
        cmd_render(job, int(a[2]), float(a[3]), float(a[4]))
    elif cmd == "review":
        cmd_review(job)
    elif cmd == "assemble":
        cmd_assemble(job)
    elif cmd == "notify":
        cmd_notify(a[1], os.path.abspath(a[2]) if len(a) > 2 and a[2] else None)
    else:
        sys.stderr.write(f"unknown command {cmd}\n")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
