"""Render every job that has new input, one at a time. Called by n8n (v1 automation).

    python render_queue.py                    # sweep jobs/ and render what is pending
    python render_queue.py --trigger <path>   # from the folder watcher: only reel.txt / fix.txt start a sweep
    python render_queue.py --dry-run          # list pending jobs, render nothing

A job is pending when it has reel.txt or reel.json, and either a fix.txt is waiting
or its input is newer than final.mp4. A job that failed is not retried until its
input changes. Put an empty file named HOLD in a job folder to skip it.

Only one queue runs at a time (lock file); a second call exits with "busy".
Writes jobs/<name>/status.json, jobs/<name>/errors.txt (validator list to paste into
Claude) and logs/<name>-<time>.log, and shows a macOS notification per job.
"""

import argparse
import datetime as dt
import fcntl
import json
import os
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.abspath(__file__))
JOBS = os.path.join(ROOT, "jobs")
LOGS = os.path.join(ROOT, "logs")
LOCK = os.path.join(ROOT, ".render_queue.lock")
PY = os.path.join(ROOT, ".venv", "bin", "python")
TRIGGER_FILES = {"reel.txt", "fix.txt"}


def notify(title, message):
    msg = message.replace("\\", "\\\\").replace('"', '\\"')
    ttl = title.replace("\\", "\\\\").replace('"', '\\"')
    subprocess.run(["osascript", "-e", f'display notification "{msg}" with title "{ttl}"'],
                   capture_output=True)


def source_signature(job):
    """Newest mtime of the job's inputs (reel.txt, reel.json, fix.txt)."""
    times = [os.path.getmtime(os.path.join(job, f)) for f in ("reel.txt", "reel.json", "fix.txt")
             if os.path.exists(os.path.join(job, f))]
    return max(times) if times else None


def read_status(job):
    try:
        with open(os.path.join(job, "status.json")) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def write_status(job, **kw):
    kw["at"] = dt.datetime.now().isoformat(timespec="seconds")
    with open(os.path.join(job, "status.json"), "w") as f:
        json.dump(kw, f, indent=1)


def priority(job):
    """jobs/<name>/priority.txt holds an integer; higher renders first. Default 0."""
    try:
        with open(os.path.join(job, "priority.txt")) as f:
            return int(f.read().strip() or 0)
    except (FileNotFoundError, ValueError):
        return 0


def pending_jobs(preview):
    if not os.path.isdir(JOBS):
        return []
    final_name = "final_preview.mp4" if preview else "final.mp4"
    out = []
    for name in sorted(os.listdir(JOBS)):
        job = os.path.join(JOBS, name)
        if not os.path.isdir(job) or os.path.exists(os.path.join(job, "HOLD")) \
                or os.path.exists(os.path.join(job, "PAUSED")):
            continue
        sig = source_signature(job)
        if sig is None:
            continue
        has_fix = os.path.exists(os.path.join(job, "fix.txt"))
        final = os.path.join(job, final_name)
        if not has_fix and os.path.exists(final) and os.path.getmtime(final) >= sig:
            continue
        st = read_status(job)
        if not has_fix and st.get("state") in ("failed", "error") and st.get("source") == sig:
            continue                                  # already failed on exactly this input
        if time.time() - sig < 3:                     # still being written
            continue
        out.append((-priority(job), sig, job))
    return [j for _, _, j in sorted(out)]          # highest priority first, then oldest input


def fix_list(log_text):
    lines = log_text.splitlines()
    if "Fix these:" not in lines:
        return []
    i = lines.index("Fix these:") + 1
    out = []
    while i < len(lines) and lines[i].startswith("-"):
        out.append(lines[i])
        i += 1
    return out


def run_job(job, preview):
    name = os.path.basename(job)
    os.makedirs(LOGS, exist_ok=True)
    log_path = os.path.join(LOGS, f"{name}-{dt.datetime.now():%Y%m%d-%H%M%S}.log")
    cmd = [PY, os.path.join(ROOT, "run.py"), job] + (["--preview"] if preview else [])
    t0 = time.time()
    with open(log_path, "w") as log:
        rc = subprocess.run(cmd, stdout=log, stderr=subprocess.STDOUT, cwd=ROOT).returncode
    minutes = round((time.time() - t0) / 60, 1)
    with open(log_path) as f:
        text = f.read()
    sig = source_signature(job)
    errors_txt = os.path.join(job, "errors.txt")
    if rc == 0:
        if os.path.exists(errors_txt):
            os.remove(errors_txt)
        title = name
        try:
            with open(os.path.join(job, "reel.json")) as f:
                title = json.load(f).get("title", name)
        except Exception:
            pass
        write_status(job, state="done", source=sig, minutes=minutes, log=log_path)
        notify("Reel ready", f"{title} ({minutes} min). Check post.txt before posting.")
        return {"job": name, "state": "done", "minutes": minutes}
    fixes = fix_list(text)
    if fixes:
        with open(errors_txt, "w") as f:
            f.write("Fix these:\n" + "\n".join(fixes) + "\n")
        write_status(job, state="failed", source=sig, minutes=minutes, log=log_path, errors=fixes)
        notify("Reel needs a fix", f"{name}: {len(fixes)} error(s). Paste errors.txt into Claude, save reply as fix.txt.")
        return {"job": name, "state": "failed", "errors": fixes}
    tail = text.strip().splitlines()[-3:]
    write_status(job, state="error", source=sig, minutes=minutes, log=log_path, tail=tail)
    notify("Reel render error", f"{name}: see {os.path.basename(log_path)}")
    return {"job": name, "state": "error", "log": log_path, "tail": tail}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--trigger", default="", help="path of the file that changed (from the folder watcher)")
    ap.add_argument("--preview", action="store_true", default=os.environ.get("REEL_QUEUE_PREVIEW") == "1")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    if args.trigger and os.path.basename(args.trigger) not in TRIGGER_FILES:
        print(json.dumps({"skipped": os.path.basename(args.trigger)}))
        return 0
    if args.trigger:
        time.sleep(3)          # let the editor finish writing

    if args.dry_run:
        print(json.dumps({"pending": [os.path.basename(j) for j in pending_jobs(args.preview)]}))
        return 0

    lock = open(LOCK, "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print(json.dumps({"busy": True}))
        return 0

    results, seen = [], set()
    while True:
        todo = [j for j in pending_jobs(args.preview) if j not in seen]
        if not todo:
            break
        job = todo[0]
        seen.add(job)
        results.append(run_job(job, args.preview))
    print(json.dumps({"rendered": results}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
