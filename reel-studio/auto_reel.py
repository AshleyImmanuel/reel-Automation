"""Fully automatic topic choice and script writing with Claude Code in headless mode.

    python auto_reel.py                      # pick today's best topic, write reel.txt
    python auto_reel.py --count 3            # three Reels
    python auto_reel.py --topic "What happens if you swallow a magnet"   # skip the pick step
    python auto_reel.py --dry-run            # show the score table, write nothing

Uses the `claude` CLI logged in with your Claude plan (`claude -p`), so calls count
against your plan's usage limits and cost nothing extra. No API key is used.
The system prompt is claude/project_instructions.md plus the asset list, so the
script follows the same rules as the Claude Project.

Steps per run:
  1. trends: use trends/<today>.txt, or collect it first.
  2. pick (lighter model): Claude rates each candidate (M, O, F, B); the score formula,
     ranking, repeat gate and 1-in-5 exploration pick run here in code.
  3. write (strongest model): one reel.txt per topic.
  4. check: expand + validate locally. Real errors go back to Claude as "Fix these:"
     (at most 2 rounds); only the changed lines come back and are merged.
  5. hand-off: the valid script is saved as jobs/<date>-<slug>/reel.txt. The n8n render
     queue (or `python run.py jobs/<name>`) renders it.
Each job also gets auto.json (topic, scores, reason, models, fix rounds).
"""

import argparse
import datetime as dt
import json
import os
import re
import subprocess
import sys
import tempfile

import spec
from expand import merge_lines, parse_reel_txt
from validate import validate

ROOT = spec.ROOT
INSTRUCTIONS = os.path.join(ROOT, "claude", "project_instructions.md")
HISTORY = os.path.join(ROOT, ".auto_history.json")
PICK_MODEL = os.environ.get("REEL_PICK_MODEL", "sonnet")
WRITE_MODEL = os.environ.get("REEL_WRITE_MODEL", "opus")
MAX_FIX_ROUNDS = 2

PICK_SCHEMA = {
    "type": "object",
    "properties": {
        "candidates": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "topic": {"type": "string", "description": "a 'What happens if...' style Reel title"},
                    "angle": {"type": "string", "description": "one line: the story and the payoff"},
                    "M": {"type": "number"}, "O": {"type": "number"}, "F": {"type": "number"},
                    "sources": {"type": "integer", "description": "number of distinct sources it appeared in"},
                    "reason": {"type": "string"},
                    "explore": {"type": "boolean", "description": "strong topic outside the usual pattern"},
                },
                "required": ["topic", "angle", "M", "O", "F", "sources", "reason", "explore"],
            },
        },
    },
    "required": ["candidates"],
}


# --- claude -p ------------------------------------------------------------------

def system_prompt():
    with open(INSTRUCTIONS, encoding="utf-8") as f:
        text = f.read()
    lib = spec.load_library()
    assets = "\n".join(f"- {n}: {a.get('desc', '')} ({a.get('size_m', '?')} m)" for n, a in lib.items())
    return (text + "\n\n## library.json (assets you may use)\n" + assets +
            "\n\nYou are running unattended inside an automation. Never ask questions; "
            "make the best choice and answer in the requested format only.")


def claude(prompt, model, schema=None):
    """One headless Claude Code call with no tools, hooks, plugins or MCP servers."""
    cmd = ["claude", "-p", "--model", model, "--tools", "", "--setting-sources", "",
           "--strict-mcp-config", "--no-session-persistence", "--output-format", "json",
           "--system-prompt", system_prompt()]
    if schema:
        cmd += ["--json-schema", json.dumps(schema)]
    with tempfile.TemporaryDirectory() as cwd:        # empty folder: no project files get read
        p = subprocess.run(cmd + [prompt], capture_output=True, text=True, cwd=cwd, timeout=900)
    try:
        d = json.loads(p.stdout)
    except json.JSONDecodeError:
        raise RuntimeError(f"claude -p failed (exit {p.returncode}): {(p.stderr or p.stdout)[-500:]}")
    if d.get("is_error"):
        raise RuntimeError(f"claude -p error: {d.get('result') or d.get('api_error_status')}")
    return d


# --- helpers --------------------------------------------------------------------

def notify(title, message):
    msg = message.replace("\\", "\\\\").replace('"', '\\"')
    subprocess.run(["osascript", "-e", f'display notification "{msg}" with title "{title}"'],
                   capture_output=True)


def load_history():
    try:
        with open(HISTORY) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return []


def save_history(h):
    with open(HISTORY, "w") as f:
        json.dump(h[-200:], f, indent=1)


def slug(text, n=5):
    words = re.findall(r"[a-z0-9]+", text.lower())
    stop = {"what", "happens", "if", "you", "a", "an", "the", "would", "to", "of", "your", "is", "when", "why", "how"}
    keep = [w for w in words if w not in stop][:n] or words[:n]
    return "-".join(keep) or "reel"


def todays_trends():
    day = dt.date.today().isoformat()
    path = os.path.join(ROOT, "trends", f"{day}.txt")
    if not os.path.exists(path):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as out:
            subprocess.run([sys.executable, os.path.join(ROOT, "collect_trends.py")], stdout=out,
                           stderr=subprocess.DEVNULL, check=True)
    with open(path, encoding="utf-8") as f:
        return f.read()


def code_block(text):
    m = re.search(r"```[a-zA-Z]*\n(.*?)```", text, re.S)
    body = m.group(1) if m else text
    return [ln.rstrip() for ln in body.strip().splitlines() if ln.strip()]


def check(lines):
    """Expand + validate a reel.txt in memory. Returns list of real errors."""
    reel, notes, errors = parse_reel_txt("\n".join(lines))
    if errors:
        return errors
    _, _, _, errs = validate(reel)
    return errs


# --- steps ----------------------------------------------------------------------

def pick(trends, count, history, log):
    recent = [h["topic"] for h in history
              if (dt.date.today() - dt.date.fromisoformat(h["date"])).days <= 5]
    prompt = ("MODE A. Rate every candidate in this trend list (after grouping and gates). "
              "Return JSON only, 6-12 candidates; scores 0-10.\n"
              + (f"Already made or suggested in the last 5 days (gate them out): {'; '.join(recent)}\n" if recent else "")
              + "\n" + trends)
    d = claude(prompt, PICK_MODEL, PICK_SCHEMA)
    cands = (d.get("structured_output") or json.loads(d["result"]))["candidates"]
    for c in cands:
        b = 0.5 if c.get("sources", 1) >= 3 else (0.25 if c.get("sources", 1) == 2 else 0.0)
        c["B"] = b
        c["score"] = round(0.40 * c["M"] + 0.27 * c["O"] + 0.33 * c["F"] + b, 2)
    cands = [c for c in cands if c["topic"].lower() not in {r.lower() for r in recent}]
    cands.sort(key=lambda c: c["score"], reverse=True)
    log("| Topic | M | O | F | B | Score |")
    for c in cands:
        log(f"| {c['topic']}{' (explore)' if c.get('explore') else ''} | {c['M']:g} | {c['O']:g} | {c['F']:g} | {c['B']:g} | {c['score']:.2f} |")
    chosen = []
    for i in range(count):
        n_made = len(history) + i + 1
        explorers = [c for c in cands if c.get("explore") and c not in chosen]
        if n_made % 5 == 0 and explorers:                     # about 1 in 5: explore
            chosen.append(explorers[0])
        else:
            rest = [c for c in cands if c not in chosen]
            if rest:
                chosen.append(rest[0])
    return chosen, cands


def write(topic, angle, log):
    prompt = (f"write {topic}\nAngle: {angle}\n"
              "MODE B: reply with only the reel.txt in one code block. Every shot line must end with "
              "'| SHOW: <what the viewer must see>'.")
    d = claude(prompt, WRITE_MODEL)
    lines = code_block(d["result"])
    rounds = 0
    errors = check(lines)
    while errors and rounds < MAX_FIX_ROUNDS:
        rounds += 1
        log(f"  fix round {rounds}: {len(errors)} error(s)")
        fix_prompt = ("MODE C. Current reel.txt:\n```\n" + "\n".join(lines) + "\n```\nFix these:\n"
                      + "\n".join(f"- {e}" for e in errors)
                      + "\nReply with only the changed or added lines in one code block.")
        d = claude(fix_prompt, WRITE_MODEL)
        lines, _ = merge_lines(lines, code_block(d["result"]))
        errors = check(lines)
    return lines, errors, rounds


def make_job(lines, topic, info):
    reel, _, _ = parse_reel_txt("\n".join(lines))
    day = dt.date.today().isoformat()
    base = os.path.join(ROOT, "jobs", f"{day}-{slug(reel.get('title') or topic)}")
    job, k = base, 2
    while os.path.exists(job):
        job, k = f"{base}-{k}", k + 1
    os.makedirs(job)
    with open(os.path.join(job, "auto.json"), "w") as f:
        json.dump(info, f, indent=1)
    return job


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--count", type=int, default=int(os.environ.get("REEL_AUTO_COUNT", "1")))
    ap.add_argument("--topic", help="skip the pick step and write this topic")
    ap.add_argument("--dry-run", action="store_true", help="pick only, write nothing")
    args = ap.parse_args()
    sys.stdout.reconfigure(line_buffering=True)
    log = print

    history = load_history()
    if args.topic:
        chosen = [{"topic": args.topic, "angle": "", "reason": "given by you"}]
    else:
        chosen, _ = pick(todays_trends(), args.count, history, log)
        if not chosen:
            notify("Reel Studio", "No topic passed the gates today.")
            print(json.dumps({"made": [], "reason": "no candidates"}))
            return 0
    if args.dry_run:
        print(json.dumps({"would_write": [c["topic"] for c in chosen]}))
        return 0

    made = []
    for c in chosen:
        log(f"writing: {c['topic']}")
        try:
            lines, errors, rounds = write(c["topic"], c.get("angle", ""), log)
        except Exception as e:
            notify("Reel Studio: script failed", f"{c['topic']}: {e}"[:200])
            made.append({"topic": c["topic"], "state": "claude_error", "error": str(e)[:300]})
            continue
        info = {"topic": c["topic"], "angle": c.get("angle"), "scores": {k: c.get(k) for k in ("M", "O", "F", "B", "score")},
                "reason": c.get("reason"), "pick_model": PICK_MODEL, "write_model": WRITE_MODEL,
                "fix_rounds": rounds, "at": dt.datetime.now().isoformat(timespec="seconds")}
        job = make_job(lines, c["topic"], info)
        name = os.path.basename(job)
        text = "\n".join(lines) + "\n"
        history.append({"date": dt.date.today().isoformat(), "topic": c["topic"], "job": name})
        if errors:
            # keep it out of the render queue; you can finish it by hand
            with open(os.path.join(job, "draft.txt"), "w") as f:
                f.write(text)
            with open(os.path.join(job, "errors.txt"), "w") as f:
                f.write("Fix these:\n" + "\n".join(f"- {e}" for e in errors) + "\n")
            notify("Reel needs a fix", f"{name}: still invalid after {rounds} fix rounds. See errors.txt; rename draft.txt to reel.txt when fixed.")
            made.append({"job": name, "state": "invalid", "errors": errors})
        else:
            with open(os.path.join(job, "reel.txt"), "w") as f:   # this write starts the render queue
                f.write(text)
            log(f"  saved {name}/reel.txt (fix rounds: {rounds})")
            notify("Reel Studio: script written", f"{c['topic']}. Rendering now; you get 'Reel ready' when done.")
            made.append({"job": name, "state": "queued", "fix_rounds": rounds})
    save_history(history)
    print(json.dumps({"made": made}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
