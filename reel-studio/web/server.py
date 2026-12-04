"""Reel Studio dashboard: internal web tool over the pipeline.

    .venv/bin/python web/server.py          # http://localhost:5700  (web/start.sh runs it in the background)

No external dependencies (stdlib server, plain HTML/JS, works offline).
Job states use the same rules as pipeline.py / render_queue.py, and per-shot
freshness uses the same render hash, so what the page shows is what n8n will do.

Safety: listens on 127.0.0.1 only, refuses cross-origin POSTs, accepts only job
names that exist under jobs/, runs fixed commands with argument lists (no shell),
and refuses to touch a job while it is being rendered.
"""

import datetime as dt
import json
import mimetypes
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlparse

WEB = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(WEB)
sys.path.insert(0, ROOT)

import spec  # noqa: E402
import run as runmod  # noqa: E402
from expand import parse_reel_txt  # noqa: E402
from render_queue import pending_jobs, priority  # noqa: E402
from validate import validate  # noqa: E402

JOBS = os.path.join(ROOT, "jobs")
ARCHIVE = os.path.join(ROOT, "archive")
STATIC = os.path.join(WEB, "static")
PY = os.path.join(ROOT, ".venv", "bin", "python")
N8N_DB = os.path.join(ROOT, "n8n", ".n8n", "database.sqlite")
PORT = int(os.environ.get("REEL_WEB_PORT", "5700"))
CLAIM_TTL = 12 * 3600          # Cycles Reels can render for hours
NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")
PREVIEW = os.environ.get("REEL_QUEUE_PREVIEW") == "1"
mimetypes.add_type("text/javascript", ".js")


# --- small helpers -----------------------------------------------------------------

def read_json(path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def read_text(path, default=""):
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except Exception:
        return default


def mtime(path):
    try:
        return os.path.getmtime(path)
    except OSError:
        return 0.0


def iso(ts):
    return dt.datetime.fromtimestamp(ts).isoformat(timespec="seconds") if ts else None


def job_dir(name):
    if not name or not NAME_RE.match(str(name)):
        return None
    d = os.path.join(JOBS, name)
    return d if os.path.isdir(d) else None


def is_rendering(job):
    p = os.path.join(job, ".claim")
    return os.path.exists(p) and time.time() - mtime(p) < CLAIM_TTL


def inputs_mtime(job):
    return max(mtime(os.path.join(job, f)) for f in ("reel.txt", "reel.json", "fix.txt"))


# --- job model ----------------------------------------------------------------------

def shot_status(job, reel, durations):
    """Per shot: rendered with the current scene/kit/length? Same hash pipeline.py checks."""
    shots_dir = os.path.join(job, "shots_preview" if PREVIEW else "shots")
    manifest = read_json(os.path.join(shots_dir, "manifest.json"), {})
    out, n = [], len(reel["shots"])
    for i, s in enumerate(reel["shots"]):
        sid = s["id"]
        d = (durations.get(str(sid)) or {}).get("duration")
        clip = os.path.join(shots_dir, f"{sid:02d}.mp4")
        if d is None:
            fresh = None                                   # not voiced yet: length unknown
        else:
            length = round(d + (spec.FADE if i < n - 1 else 0.0), 4)
            fresh = os.path.exists(clip) and manifest.get(str(sid)) == runmod.render_hash(s, length, d, PREVIEW,
                                                                                          allow_custom())
        sc = s.get("scene", {})
        out.append({"id": sid, "narration": s.get("narration", ""), "template": s.get("template", "custom"),
                    "intent": s.get("intent", ""),
                    "camera": sc.get("camera", {}).get("preset"), "lighting": sc.get("lighting"),
                    "environment": sc.get("environment"), "seconds": d, "fresh": fresh,
                    "clip": f"/media/{os.path.basename(job)}/{os.path.basename(shots_dir)}/{sid:02d}.mp4"
                    if os.path.exists(clip) else None})
    return out


DEFAULT_SPF = {"CYCLES": 12.5, "EEVEE": 1.2}        # seconds per frame before any measurement exists
STAGE_OVERHEAD = 90                                 # review + assemble per job, seconds


def render_rate():
    """Measured seconds per frame: median of the last 12 shots on the current final engine."""
    engine = (spec.PREVIEW if PREVIEW else spec.FINAL).get("engine", "EEVEE")
    vals = []
    try:
        with open(os.path.join(ROOT, "logs", "render_stats.jsonl")) as f:
            for ln in f:
                d = json.loads(ln)
                if d.get("engine") == engine and d.get("spf"):
                    vals.append(d["spf"])
    except (FileNotFoundError, json.JSONDecodeError):
        pass
    vals = vals[-12:]
    if not vals:
        return DEFAULT_SPF.get(engine, 5.0), False
    vals.sort()
    return vals[len(vals) // 2], True


def remaining_frames(job):
    """Frames still to render for a claimed job (shots not yet re-rendered since the claim)."""
    durations = read_json(os.path.join(job, "audio", "durations.json"), {})
    reel = read_json(os.path.join(job, "reel.json"))
    if not reel:
        return 0, 0
    res = spec.PREVIEW if PREVIEW else spec.FINAL
    shots_dir = os.path.join(job, "shots_preview" if PREVIEW else "shots")
    t0 = claim_start(job) if is_rendering(job) else 0
    n, left, total = len(reel["shots"]), 0, 0
    for i, s in enumerate(reel["shots"]):
        d = (durations.get(str(s["id"])) or {}).get("duration") or s.get("duration_est", 4)
        fr = round((d + (spec.FADE if i < n - 1 else 0)) * res["fps"])
        total += fr
        if mtime(os.path.join(shots_dir, f"{s['id']:02d}.mp4")) <= t0:
            left += fr
    return left, total


def queue_eta():
    """ETA for everything being rendered. Shots of all claimed jobs share one Blender, so the queue
    finishes when the sum of remaining frames is done."""
    spf, measured = render_rate()
    per_job, total_left = {}, 0
    for n in (os.listdir(JOBS) if os.path.isdir(JOBS) else []):
        job = os.path.join(JOBS, n)
        if os.path.isdir(job) and is_rendering(job):
            left, total = remaining_frames(job)
            per_job[n] = {"frames_left": left, "frames_total": total, "work_s": round(left * spf + STAGE_OVERHEAD)}
            total_left += left * spf + STAGE_OVERHEAD
    end = time.time() + total_left
    return {"spf": spf, "measured": measured, "queue_s": round(total_left),
            "queue_end": dt.datetime.fromtimestamp(end).strftime("%H:%M") if per_job else None, "jobs": per_job}


def claim_start(job):
    """When the current run started (written into .claim; its mtime is refreshed every shot)."""
    try:
        return dt.datetime.fromisoformat(read_text(os.path.join(job, ".claim")).strip()).timestamp()
    except ValueError:
        return mtime(os.path.join(job, ".claim"))


def live_stage(job, n_shots):
    t0 = claim_start(job)
    if not os.path.exists(os.path.join(job, "audio", "durations.json")):
        return {"stage": "voice", "done": 0, "total": n_shots}
    if mtime(os.path.join(job, "review.json")) < t0 and os.environ.get("REEL_REVIEW", "fix") != "off" \
            and not any(mtime(os.path.join(job, "shots", f"{i:02d}.mp4")) > t0 for i in range(1, n_shots + 1)):
        return {"stage": "storyboard", "done": 0, "total": n_shots}
    shots_dir = os.path.join(job, "shots_preview" if PREVIEW else "shots")
    done = sum(1 for i in range(1, n_shots + 1) if mtime(os.path.join(shots_dir, f"{i:02d}.mp4")) > t0)
    if done < n_shots:
        return {"stage": "render", "done": done, "total": n_shots}
    return {"stage": "assemble", "done": n_shots, "total": n_shots}


def job_state(job, pending):
    """One state per job, in priority order, matching what the pipeline will do next."""
    name = os.path.basename(job)
    if is_rendering(job):
        return "rendering"
    if os.path.exists(os.path.join(job, "PAUSED")):
        return "paused"
    if os.path.exists(os.path.join(job, "HOLD")):
        return "hold"
    has_src = any(os.path.exists(os.path.join(job, f)) for f in ("reel.txt", "reel.json"))
    if not has_src:
        return "invalid" if os.path.exists(os.path.join(job, "draft.txt")) else "empty"
    src = inputs_mtime(job)
    err = os.path.join(job, "errors.txt")
    if os.path.exists(err) and mtime(err) >= src and not os.path.exists(os.path.join(job, "fix.txt")):
        return "failed"                                    # validator rejected exactly this input
    st = read_json(os.path.join(job, "status.json"), {})
    if st.get("state") == "error" and mtime(os.path.join(job, "status.json")) >= src:
        return "error"
    final = os.path.join(job, "final_preview.mp4" if PREVIEW else "final.mp4")
    if os.path.exists(final) and mtime(final) >= src:
        return "done"
    return "queued"            # newer input than final.mp4: the watcher or the 15-min sweep renders it


def live_frame(job):
    """The shot Blender is rendering right now and its newest finished frame."""
    shots_dir = os.path.join(job, "shots_preview" if PREVIEW else "shots")
    best = None
    if os.path.isdir(shots_dir):
        for d in os.listdir(shots_dir):
            fd = os.path.join(shots_dir, d)
            if d.endswith("_frames") and os.path.isdir(fd):
                pngs = [f for f in os.listdir(fd) if f.startswith("f_") and f.endswith(".png")]
                if pngs:
                    newest = max(pngs)
                    t = mtime(os.path.join(fd, newest))
                    if not best or t > best[2]:
                        best = (d, newest, t, len(pngs))
    if not best:
        return None
    d, newest, t, count = best
    sid = int(d.split("_")[0])
    durations = read_json(os.path.join(job, "audio", "durations.json"), {})
    reel = read_json(os.path.join(job, "reel.json"), {"shots": []})
    n = len(reel["shots"])
    idx = next((i for i, s_ in enumerate(reel["shots"]) if s_["id"] == sid), 0)
    res = spec.PREVIEW if PREVIEW else spec.FINAL
    dur = (durations.get(str(sid)) or {}).get("duration", 0)
    total = round((dur + (spec.FADE if idx < n - 1 else 0)) * res["fps"])
    return {"shot": sid, "frame": int(newest[2:6]), "frames_done": count, "frames_total": total,
            "age_s": round(time.time() - t), "src": os.path.join(shots_dir, d, newest),
            "url": f"/media/{os.path.basename(job)}/live.jpg?v={int(t)}"}


def live_jpeg(job):
    """Small JPEG of the newest rendered frame (frames are multi-MB PNGs)."""
    lf = live_frame(job)
    if not lf:
        return None
    out = os.path.join(job, "review", "live.jpg")
    if mtime(out) < mtime(lf["src"]):
        os.makedirs(os.path.dirname(out), exist_ok=True)
        try:
            from PIL import Image
            with Image.open(lf["src"]) as im:
                im = im.convert("RGB")
                im.thumbnail((540, 960))
                im.save(out, "JPEG", quality=82)
        except Exception:
            return None
    return out


def job_summary(job, pending):
    name = os.path.basename(job)
    reel = read_json(os.path.join(job, "reel.json"))
    durations = read_json(os.path.join(job, "audio", "durations.json"), {})
    state = job_state(job, pending)
    n = len(reel["shots"]) if reel else 0
    final = os.path.join(job, "final.mp4")
    m = re.match(r"(\d{4}-\d{2}-\d{2})-", name)
    return {
        "name": name, "date": m.group(1) if m else "", "title": (reel or {}).get("title") or name,
        "state": state, "live": live_stage(job, n) if state == "rendering" else None, "shots": n,
        "frame": {k: v for k, v in (live_frame(job) or {}).items() if k != "src"} if state == "rendering" else None,
        "duration": round(sum(v.get("duration", 0) for v in durations.values()), 1) if durations else None,
        "final": f"/media/{name}/final.mp4?v={int(mtime(final))}" if os.path.exists(final) else None,
        "auto": os.path.exists(os.path.join(job, "auto.json")), "priority": priority(job),
        "updated": iso(max(mtime(final), mtime(os.path.join(job, "status.json")), inputs_mtime(job))),
    }


def job_detail(job, pending):
    d = job_summary(job, pending)
    reel = read_json(os.path.join(job, "reel.json"))
    durations = read_json(os.path.join(job, "audio", "durations.json"), {})
    d.update({
        "script": read_text(os.path.join(job, "reel.txt")) or read_text(os.path.join(job, "draft.txt")),
        "script_file": "reel.txt" if os.path.exists(os.path.join(job, "reel.txt")) else
                       ("draft.txt" if os.path.exists(os.path.join(job, "draft.txt")) else None),
        "has_json_only": not os.path.exists(os.path.join(job, "reel.txt")) and os.path.exists(os.path.join(job, "reel.json")),
        "shot_list": shot_status(job, reel, durations) if reel else [],
        "facts": (reel or {}).get("fact_check", []), "sound": (reel or {}).get("sound"),
        "errors": [ln[2:] for ln in read_text(os.path.join(job, "errors.txt")).splitlines() if ln.startswith("- ")],
        "status": read_json(os.path.join(job, "status.json"), {}),
        "auto": read_json(os.path.join(job, "auto.json")),
        "post": read_text(os.path.join(job, "post.txt")),
        "hold": os.path.exists(os.path.join(job, "HOLD")),
    })
    rv = read_json(os.path.join(job, "review.json"), {})
    rev_dir = os.path.join(job, "review")
    def img(name):
        return f"/media/{d['name']}/review/{name}?v={int(mtime(os.path.join(rev_dir, name)))}" \
            if os.path.exists(os.path.join(rev_dir, name)) else None
    d["review"] = {}
    for stage in ("storyboard", "final"):
        st = rv.get(stage)
        if not st:
            continue
        d["review"][stage] = {"round": st.get("round"), "note": st.get("note"),
                              "usage": [u for u in st.get("usage", []) if u]}
    for sh in d["shot_list"]:
        sid = sh["id"]
        sh["review"] = {}
        for stage, prefix in (("storyboard", "sb"), ("final", "final")):
            v = (rv.get(stage) or {}).get("shots", {}).get(str(sid))
            if v:
                sh["review"][stage] = {"ok": v.get("ok"), "scores": v.get("scores", {}), "seen": v.get("seen", ""),
                                       "problems": v.get("problems", []), "fix": v.get("fix", ""),
                                       "history": v.get("history", []),
                                       "frames": [u for u in (img(f"{prefix}_{sid:02d}_{k}.jpg") for k in range(3)) if u]}
    return d


def list_jobs():
    if not os.path.isdir(JOBS):
        return []
    eta = queue_eta()
    pending = {os.path.basename(j) for j in pending_jobs(PREVIEW)}
    jobs = [job_summary(os.path.join(JOBS, n), pending) for n in os.listdir(JOBS)
            if os.path.isdir(os.path.join(JOBS, n)) and NAME_RE.match(n)]
    order = {"rendering": 0, "queued": 1, "paused": 1, "failed": 2, "error": 2, "invalid": 2, "hold": 3, "done": 4, "empty": 5}
    queue = [os.path.basename(j) for j in pending_jobs(PREVIEW)]   # exact order the pipeline will use
    for j in jobs:
        j["queue_pos"] = queue.index(j["name"]) + 1 if j["name"] in queue and j["state"] == "queued" else None
    jobs.sort(key=lambda j: (order.get(j["state"], 9), j["queue_pos"] or 0, -j["priority"],
                             -(dt.datetime.fromisoformat(j["updated"]).timestamp() if j["updated"] else 0)))
    for j in jobs:
        if j["live"] and j["name"] in eta["jobs"]:
            j["live"].update(eta["jobs"][j["name"]])
    return jobs, eta


# --- system health ------------------------------------------------------------------

_cache = {}


def cached(key, ttl, fn):
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    val = fn()
    _cache[key] = (time.time(), val)
    return val


def n8n_up():
    try:
        with urllib.request.urlopen("http://127.0.0.1:5690/healthz", timeout=1) as r:
            return r.status == 200
    except Exception:
        return False


def claude_auth():
    try:
        p = subprocess.run(["claude", "auth", "status"], capture_output=True, text=True, timeout=20)
        d = json.loads(p.stdout)
        return {"logged_in": d.get("loggedIn"), "method": d.get("authMethod"), "expires": d.get("loginExpiresAt")}
    except Exception as e:
        return {"logged_in": None, "error": e.__class__.__name__}


def disk_usage():
    total = 0
    for base, _, files in os.walk(JOBS):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(base, f))
            except OSError:
                pass
    free = shutil.disk_usage(ROOT).free
    return {"jobs_mb": round(total / 1e6), "free_gb": round(free / 1e9, 1)}


def n8n_executions():
    """Recent runs of the full pipeline that did real work (watcher no-ops are skipped)."""
    if not os.path.exists(N8N_DB):
        return []
    try:
        con = sqlite3.connect(f"file:{N8N_DB}?mode=ro", uri=True, timeout=1)
        rows = con.execute(
            "select id, status, mode, startedAt, stoppedAt from execution_entity "
            "where workflowId='RsFullPipeline01' order by id desc limit 200").fetchall()
        con.close()
    except Exception:
        return []
    out = []
    for i, status, mode, start, stop in rows:
        secs = None
        try:
            a = dt.datetime.fromisoformat(start.replace(" ", "T"))
            b = dt.datetime.fromisoformat(stop.replace(" ", "T")) if stop else \
                dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)      # n8n stores UTC
            secs = round((b - a).total_seconds())
        except Exception:
            pass
        if status == "success" and secs is not None and secs < 3:
            continue
        out.append({"id": i, "status": status if stop else "running", "mode": mode, "started": start, "seconds": secs})
        if len(out) >= 12:
            break
    return out


def env_settings():
    """REEL_* settings from n8n/env.sh, the environment the pipeline stages run with."""
    env = {}
    for ln in read_text(os.path.join(ROOT, "n8n", "env.sh")).splitlines():
        m = re.match(r"export (REEL_(?!ROOT)[A-Z_]+)=([^\s\"'$]+)", ln)
        if m:
            env[m.group(1)] = m.group(2)
    return env


def allow_custom():
    """Same flag pipeline.cmd_render puts in the render hash. The dashboard does not source env.sh,
    so read it from there as well as from its own environment."""
    return (os.environ.get("REEL_ALLOW_CUSTOM") or env_settings().get("REEL_ALLOW_CUSTOM")) == "1"


def system():
    blender = subprocess.run(["pgrep", "-f", "Blender -b"], capture_output=True, text=True).stdout.split()
    env = env_settings()
    return {
        "n8n": cached("n8n", 3, n8n_up), "blender_running": len(blender),
        "claude": cached("claude", 600, claude_auth), "disk": cached("disk", 60, disk_usage),
        "executions": cached("execs", 5, n8n_executions), "settings": env,
        "library": len(spec.load_library()), "now": dt.datetime.now().isoformat(timespec="seconds"),
    }


def trends():
    d = os.path.join(ROOT, "trends")
    files = sorted(f for f in os.listdir(d) if f.endswith(".txt")) if os.path.isdir(d) else []
    text = read_text(os.path.join(d, files[-1])) if files else ""
    items = []
    for ln in text.splitlines():
        m = re.match(r"- \[([^\]]+)\] (.+?)(?: \(([^)]*)\))?$", ln)
        if m:
            items.append({"sources": m.group(1), "title": m.group(2), "meta": m.group(3) or ""})
    return {"file": f"trends/{files[-1]}" if files else None, "items": items,
            "history": read_json(os.path.join(ROOT, ".auto_history.json"), [])[-15:][::-1]}


def library():
    out = []
    for name, a in spec.load_library().items():
        f = a.get("file", "builtin")
        ok = f == "builtin" or os.path.exists(os.path.join(ROOT, "assets", f))
        out.append({"name": name, "file": f, "desc": a.get("desc", ""), "size_m": a.get("size_m"),
                    "license": a.get("license", ""), "credit": a.get("credit", ""), "ok": ok,
                    "fallback": a.get("fallback")})
    return out


# --- background actions -----------------------------------------------------------------

_actions = []
_alock = threading.Lock()


def start_action(key, label, args, timeout=3600):
    """Run a fixed command in the background; one action per key at a time."""
    with _alock:
        if any(a["key"] == key and a["state"] == "running" for a in _actions):
            return None
        a = {"id": uuid.uuid4().hex[:8], "key": key, "label": label, "state": "running",
             "started": dt.datetime.now().strftime("%H:%M:%S"), "output": ""}
        _actions.append(a)
        del _actions[:-30]

    def work():
        try:
            p = subprocess.run(args, cwd=ROOT, capture_output=True, text=True, timeout=timeout)
            out = (p.stdout + ("\n" + p.stderr if p.stderr.strip() else "")).strip()
            a.update(state="ok" if p.returncode == 0 else "failed", output=out[-6000:])
        except subprocess.TimeoutExpired:
            a.update(state="failed", output=f"timed out after {timeout}s")
        except Exception as e:
            a.update(state="failed", output=f"{e.__class__.__name__}: {e}")
        a["finished"] = dt.datetime.now().strftime("%H:%M:%S")
    threading.Thread(target=work, daemon=True).start()
    return a


def check_script(text):
    reel, notes, errors = parse_reel_txt(text)
    fixes, warnings = [], []
    if not errors:
        reel, fixes, warnings, errors = validate(reel)
    return {"ok": not errors, "errors": errors, "notes": notes, "fixes": fixes, "warnings": warnings,
            "title": reel.get("title") if isinstance(reel, dict) else None,
            "shots": len(reel.get("shots", [])) if isinstance(reel, dict) else 0,
            "words": sum(len(s.get("narration", "").split()) for s in reel.get("shots", [])) if isinstance(reel, dict) else 0}


def slugify(text, n=6):
    words = re.findall(r"[a-z0-9]+", text.lower())
    stop = {"what", "happens", "if", "you", "a", "an", "the", "would", "to", "of", "your", "is", "when", "why", "how"}
    keep = [w for w in words if w not in stop][:n] or words[:n]
    return "-".join(keep) or "reel"


def any_rendering():
    return any(is_rendering(os.path.join(JOBS, n)) for n in os.listdir(JOBS) if os.path.isdir(os.path.join(JOBS, n)))


def touch_for_rerender(job):
    src = os.path.join(job, "reel.txt")
    if not os.path.exists(src):
        src = os.path.join(job, "reel.json")
    os.utime(src, None)          # newer input -> pending: the n8n watcher/sweep renders it


def act(path, body):
    # ---- actions that don't need a job ----
    if path == "/api/validate":
        return check_script(str(body.get("text", "")))
    if path == "/api/new":
        text = str(body.get("text", ""))
        chk = check_script(text)
        if not chk["ok"]:
            return {"ok": False, "message": "Script has errors; nothing saved.", "check": chk}
        base = os.path.join(JOBS, f"{dt.date.today().isoformat()}-{slugify(chk['title'] or 'reel')}")
        job, k = base, 2
        while os.path.exists(job):
            job, k = f"{base}-{k}", k + 1
        os.makedirs(job)
        with open(os.path.join(job, "reel.txt"), "w", encoding="utf-8") as f:
            f.write(text.strip() + "\n")
        return {"ok": True, "message": f"Created {os.path.basename(job)}. n8n renders it within seconds.",
                "job": os.path.basename(job), "check": chk}
    if path == "/api/write":
        topic = str(body.get("topic", "")).strip()
        if not 6 <= len(topic) <= 160:
            return {"ok": False, "message": "Topic must be 6-160 characters."}
        a = start_action("claude-write", f"Claude writes: {topic}", [PY, "auto_reel.py", "--topic", topic], 1200)
        return {"ok": bool(a), "message": "Claude is writing; the job appears when the script is valid." if a
                else "Claude is already writing a script; wait for it to finish."}
    if path == "/api/pick":
        a = start_action("claude-pick", "Claude rates today's trends (dry run)", [PY, "auto_reel.py", "--dry-run"], 900)
        return {"ok": bool(a), "message": "Rating trends; result appears under Actions." if a else "Already running."}
    if path == "/api/trends":
        a = start_action("trends", "Collect trends", ["bash", os.path.join(ROOT, "n8n", "daily_trends.sh")], 300)
        return {"ok": bool(a), "message": "Collecting trends." if a else "Already collecting."}
    if path == "/api/run":
        a = start_action("full-run", "Full pipeline via n8n (trends, Claude, render)",
                         ["bash", os.path.join(ROOT, "n8n", "run_now.sh"), "full"], 7200)
        return {"ok": bool(a), "message": "n8n is running the full pipeline." if a else "A full run is already in progress."}

    if path == "/api/start_queue":
        if any_rendering():
            return {"ok": True, "message": "A Reel is already rendering; the queue continues after it."}
        import pipeline
        nxt = pipeline.kick_next()
        return {"ok": bool(nxt), "message": f"Starting {nxt}." if nxt else "Nothing waiting in the queue."}

    # ---- job actions ----
    job = job_dir(body.get("job"))
    if not job:
        return {"ok": False, "message": "Unknown job."}
    name = os.path.basename(job)
    busy = is_rendering(job)
    if path == "/api/post":
        return {"ok": True, "text": read_text(os.path.join(job, "post.txt"))}
    if busy and path in ("/api/save", "/api/rerender", "/api/archive"):
        return {"ok": False, "message": "This job is rendering right now. Wait until it finishes."}
    if path == "/api/save":
        text = str(body.get("text", ""))
        chk = check_script(text)
        if not chk["ok"]:
            return {"ok": False, "message": "Script has errors; nothing saved.", "check": chk}
        src = os.path.join(job, "reel.txt")
        if os.path.exists(src):
            shutil.copyfile(src, src + ".bak")
        with open(src, "w", encoding="utf-8") as f:
            f.write(text.strip() + "\n")
        for stale in ("draft.txt", "errors.txt"):
            if os.path.exists(os.path.join(job, stale)):
                os.remove(os.path.join(job, stale))
        return {"ok": True, "message": "Saved. Only shots whose scene or narration changed will re-render.", "check": chk}
    if path == "/api/rerender":
        shot = body.get("shot")
        mf = os.path.join(job, "shots_preview" if PREVIEW else "shots", "manifest.json")
        m = read_json(mf, {})
        if shot is not None:
            m.pop(str(int(shot)), None)
        elif body.get("all"):
            m = {}
        if os.path.exists(mf) or m:
            os.makedirs(os.path.dirname(mf), exist_ok=True)
            with open(mf, "w") as f:
                json.dump(m, f, indent=1)
        err = os.path.join(job, "errors.txt")
        if os.path.exists(err):
            os.remove(err)
        touch_for_rerender(job)
        what = f"shot {shot}" if shot is not None else ("all shots" if body.get("all") else "changed shots")
        return {"ok": True, "message": f"Queued {name}: {what}."}
    if path == "/api/stop":
        if not busy:
            return {"ok": False, "message": "This job is not rendering."}
        open(os.path.join(job, "PAUSED"), "w").close()        # every stage of the running n8n run now exits quietly
        for pat in (f"pipeline.py .*{job}", f"Blender -b .*--job {job}"):
            subprocess.run(["pkill", "-f", pat], capture_output=True)
        time.sleep(1.5)
        subprocess.run(["pkill", "-9", "-f", f"Blender -b .*--job {job}"], capture_output=True)
        try:
            os.remove(os.path.join(job, ".claim"))
        except FileNotFoundError:
            pass
        st = read_json(os.path.join(job, "status.json"), {})
        st.update(state="paused", at=dt.datetime.now().isoformat(timespec="seconds"))
        with open(os.path.join(job, "status.json"), "w") as f:
            json.dump(st, f, indent=1)
        return {"ok": True, "message": "Stopped. Finished shots and every rendered frame are kept; Resume continues "
                                       "from the next frame with identical quality."}
    if path == "/api/resume":
        p = os.path.join(job, "PAUSED")
        if os.path.exists(p):
            os.remove(p)
        touch_for_rerender(job)
        return {"ok": True, "message": "Resuming from where it stopped." if not any_rendering()
                else "Queued to resume after the Reel that is rendering now."}
    if path == "/api/start":
        for f in ("PAUSED", "HOLD"):
            if os.path.exists(os.path.join(job, f)):
                os.remove(os.path.join(job, f))
        top = max([priority(os.path.join(JOBS, n)) for n in os.listdir(JOBS) if os.path.isdir(os.path.join(JOBS, n))] + [0])
        with open(os.path.join(job, "priority.txt"), "w") as f:
            f.write(str(min(9, top + 1)))
        touch_for_rerender(job)
        return {"ok": True, "message": "Starting now." if not any_rendering()
                else "Next in line: starts as soon as the current Reel finishes."}
    if path == "/api/priority":
        try:
            val = max(-9, min(9, int(body.get("value", 0))))
        except (TypeError, ValueError):
            return {"ok": False, "message": "Priority must be a number."}
        with open(os.path.join(job, "priority.txt"), "w") as f:
            f.write(str(val))
        return {"ok": True, "message": f"Priority {val}. The queue re-orders now; a render in progress is not interrupted."}
    if path == "/api/hold":
        hold = os.path.join(job, "HOLD")
        if body.get("on"):
            open(hold, "w").close()
            msg = "On hold: n8n skips it." + (" The render in progress still finishes." if busy else "")
        else:
            if os.path.exists(hold):
                os.remove(hold)
            msg = "Released."
        return {"ok": True, "message": msg}
    if path == "/api/archive":
        os.makedirs(ARCHIVE, exist_ok=True)
        dest = os.path.join(ARCHIVE, name)
        if os.path.exists(dest):
            dest += f"-{int(time.time())}"
        shutil.move(job, dest)
        return {"ok": True, "message": f"Moved to archive/{os.path.basename(dest)} (move it back to restore)."}
    return {"ok": False, "message": "Unknown action."}


# --- HTTP -------------------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    server_version = "ReelStudio/2"

    def log_message(self, fmt, *args):
        pass

    def send_json(self, obj, code=200):
        data = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def send_file(self, path):
        if not path or not os.path.isfile(path):
            return self.send_error(404)
        size = os.path.getsize(path)
        rng = self.headers.get("Range")
        start, end = 0, size - 1
        if rng and rng.startswith("bytes="):
            a, _, b = rng[6:].partition("-")
            try:
                start = int(a) if a else max(0, size - int(b))
                end = min(int(b), size - 1) if a and b else size - 1
            except ValueError:
                return self.send_error(416)
            if start >= size or start > end:             # e.g. "bytes=5-2" or past the end of the file
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        else:
            self.send_response(200)
        self.send_header("Content-Type", mimetypes.guess_type(path)[0] or "application/octet-stream")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        with open(path, "rb") as f:
            f.seek(start)
            left = end - start + 1
            while left > 0:
                chunk = f.read(min(1 << 20, left))
                if not chunk:
                    break
                try:
                    self.wfile.write(chunk)
                except (BrokenPipeError, ConnectionResetError):
                    return
                left -= len(chunk)

    def do_GET(self):
        p = unquote(urlparse(self.path).path)
        try:
            if p == "/api/jobs":
                jobs, eta = list_jobs()
                return self.send_json({"jobs": jobs, "eta": eta})
            if p.startswith("/api/job/"):
                job = job_dir(p[len("/api/job/"):])
                if not job:
                    return self.send_json({"error": "unknown job"}, 404)
                return self.send_json(job_detail(job, {os.path.basename(j) for j in pending_jobs(PREVIEW)}))
            if p == "/api/system":
                return self.send_json(system())
            if p == "/api/trends":
                return self.send_json(trends())
            if p == "/api/library":
                return self.send_json(library())
            if p == "/api/actions":
                with _alock:
                    return self.send_json(list(reversed(_actions)))
        except Exception as e:
            return self.send_json({"error": f"{e.__class__.__name__}: {e}"}, 500)
        if p.startswith("/media/"):
            parts = p[len("/media/"):].split("/", 1)
            job = job_dir(parts[0])
            if job and len(parts) == 2 and parts[1] == "live.jpg":
                return self.send_file(live_jpeg(job))
            ok = len(parts) == 2 and (parts[1] in ("final.mp4", "final_preview.mp4")
                                      or re.fullmatch(r"shots(_preview)?/\d\d\.mp4", parts[1])
                                      or re.fullmatch(r"review/[A-Za-z0-9_]+\.jpg", parts[1]))
            return self.send_file(os.path.join(job, parts[1]) if job and ok else None)
        rel = "index.html" if p in ("", "/") else p.lstrip("/")
        f = os.path.realpath(os.path.join(STATIC, rel))
        return self.send_file(f if f.startswith(os.path.realpath(STATIC) + os.sep) else None)

    def do_POST(self):
        origin = self.headers.get("Origin")
        if origin not in (None, f"http://localhost:{PORT}", f"http://127.0.0.1:{PORT}"):
            return self.send_json({"ok": False, "message": "Cross-origin request refused."}, 403)
        n = int(self.headers.get("Content-Length") or 0)
        if n > 200_000:
            return self.send_json({"ok": False, "message": "Request too large."}, 413)
        try:
            body = json.loads(self.rfile.read(n) or b"{}")
            if not isinstance(body, dict):
                raise ValueError
        except ValueError:
            return self.send_json({"ok": False, "message": "Bad JSON."}, 400)
        try:
            self.send_json(act(urlparse(self.path).path, body))
        except Exception as e:
            self.send_json({"ok": False, "message": f"{e.__class__.__name__}: {e}"}, 500)


def main():
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    print(f"Reel Studio dashboard: http://localhost:{PORT}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
