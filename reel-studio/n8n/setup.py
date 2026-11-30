"""Create the single "Reel Studio - full pipeline" workflow in the local n8n and start it.

    python3 n8n/setup.py            # build, import, publish, start n8n
    python3 n8n/setup.py --no-start

One network, every stage a visible node:

  Every day 08:00 / Run now
      -> 1 Collect trends -> 2 Claude: pick topic + write script -> Jobs from Claude --+
  New script in jobs/ / Every 15 min                                                  |
      -> Find pending jobs -> Jobs to render -----------------------------------------+
      -> 3 Claim job -> Claimed? -> 4 Validate script -> Valid? -> 5 Voice (Kokoro)
      -> One item per shot -> 6 Blender: render shot -> One item per job
      -> 7 Review (checks + Claude vision) -> Review passed? -> 8 Assemble video (ffmpeg) -> 9 Notify: Reel ready
  Review passed? no (it auto-fixed the script) -> Notify: auto-fixing; the watcher re-renders the changed shots.
  Valid? no -> Notify: needs a fix.   Any failing stage -> Notify: step failed.

The older two-workflow setup (daily reel + render queue) is unpublished, not deleted.
"""

import json
import os
import subprocess
import sys
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
PY = os.path.join(ROOT, ".venv", "bin", "python")
PIPE = os.path.join(ROOT, "pipeline.py")
N8N = ["bash", "-c", f'source "{HERE}/env.sh" && exec n8n "$@"', "n8n"]

WF_ID = "RsFullPipeline01"
OLD_IDS = ["RsTrendsDaily001", "RsRenderQueue001"]


def node(name, ntype, version, params, pos, **extra):
    n = {"id": str(uuid.uuid5(uuid.NAMESPACE_URL, "reelstudio-full/" + name)), "name": name, "type": ntype,
         "typeVersion": version, "position": pos, "parameters": params}
    n.update(extra)
    return n


def cmd(name, command, pos, fail=True, per_item=True):
    extra = {"onError": "continueErrorOutput"} if fail else {}
    # Execute Command defaults to running once for the first item only; every job/shot needs its own run
    return node(name, "n8n-nodes-base.executeCommand", 1, {"executeOnce": not per_item, "command": command},
                pos, **extra)


def pipe(stage, *args, awake=False):
    """n8n expression running one pipeline stage (paths quoted: the folder has spaces)."""
    pre = "/usr/bin/caffeinate -i " if awake else ""
    return "=" + pre + f'"{PY}" "{PIPE}" {stage} ' + " ".join(args)


def code(name, js, pos):
    return node(name, "n8n-nodes-base.code", 2, {"jsCode": js}, pos)


def is_true(name, expr, pos):
    return node(name, "n8n-nodes-base.if", 2.2, {
        "conditions": {
            "options": {"caseSensitive": True, "leftValue": "", "typeValidation": "loose", "version": 2},
            "conditions": [{"id": str(uuid.uuid5(uuid.NAMESPACE_URL, "cond/" + name)), "leftValue": expr,
                            "rightValue": "", "operator": {"type": "boolean", "operation": "true",
                                                           "singleValue": True}}],
            "combinator": "and"},
        "options": {}}, pos)


def link(*targets):
    return [{"node": t, "type": "main", "index": 0} for t in targets]


STDOUT = "JSON.parse($json.stdout)"


def workflow():
    root_js = json.dumps(ROOT)
    nodes = [
        # --- automatic daily Reel: trends -> Claude -------------------------------------
        node("Every day 08:00", "n8n-nodes-base.scheduleTrigger", 1.2,
             {"rule": {"interval": [{"field": "cronExpression", "expression": "0 8 * * *"}]}}, [0, 0]),
        node("Run now (full Reel)", "n8n-nodes-base.manualTrigger", 1, {}, [0, 180]),
        cmd("1 · Collect trends", f'"{HERE}/daily_trends.sh"', [260, 90], per_item=False),
        cmd("2 · Claude: pick topic + write script", f'"{HERE}/auto_reel.sh"', [520, 90], per_item=False),
        code("Jobs from Claude", f"""const root = {root_js};
const out = [];
for (const it of $input.all()) {{
  const lines = String(it.json.stdout || '').trim().split('\\n');
  let d = {{}};
  try {{ d = JSON.parse(lines[lines.length - 1]); }} catch (e) {{}}
  for (const m of (d.made || [])) if (m.state === 'queued') out.push({{ json: {{ job: root + '/jobs/' + m.job, name: m.job }} }});
}}
return out;""", [780, 90]),
        # --- scripts you save yourself + catch-up sweep --------------------------------
        node("New script in jobs/", "n8n-nodes-base.localFileTrigger", 1,
             {"triggerOn": "folder", "path": os.path.join(ROOT, "jobs"), "events": ["add", "change"],
              "options": {"awaitWriteFinish": True, "depth": 1}}, [0, 420]),
        node("Every 15 min (catch-up)", "n8n-nodes-base.scheduleTrigger", 1.2,
             {"rule": {"interval": [{"field": "minutes", "minutesInterval": 15}]}}, [0, 600]),
        cmd("Find pending jobs", pipe("pending"), [260, 510], per_item=False),
        code("Jobs to render", """const out = [];
for (const it of $input.all()) {
  let d = {};
  try { d = JSON.parse(it.json.stdout); } catch (e) {}
  for (const j of (d.jobs || [])) out.push({ json: j });
}
return out;""", [520, 510]),
        # --- the render chain ----------------------------------------------------------
        cmd("3 · Claim job", pipe("claim", '"{{ $json.job }}"'), [1040, 300]),
        is_true("Claimed?", "={{ " + STDOUT + ".claimed }}", [1300, 300]),
        cmd("4 · Validate script", pipe("validate", '"{{ ' + STDOUT + '.job }}"'), [1560, 300]),
        is_true("Valid?", "={{ " + STDOUT + ".ok }}", [1820, 300]),
        cmd("4b · Pre-production (breakdown + assets)", pipe("assets", '"{{ ' + STDOUT + '.job }}"', awake=True),
            [1900, 120]),
        is_true("Assets ready?", "={{ " + STDOUT + ".ok }}", [1990, 200]),
        cmd("5 · Voice (Kokoro)", pipe("voice", '"{{ ' + STDOUT + '.job }}"', awake=True), [2080, 200]),
        cmd("5b · Storyboard review (stills + Claude)", pipe("storyboard", '"{{ ' + STDOUT + '.job }}"', awake=True),
            [2210, 60]),
        code("One item per shot", """const out = [];
for (const it of $input.all()) {
  let d = {};
  try { const l = (it.json.stdout || "").trim().split("\\n"); d = JSON.parse(l[l.length - 1]); } catch (e) {}
  if (d.paused) continue;                       // stopped from the dashboard: end quietly
  for (const s of (d.shots || [])) out.push({ json: s });
}
return out;""", [2340, 200]),
        cmd("6 · Blender: render shot",
            pipe("render", '"{{ $json.job }}"', "{{ $json.shot }}", "{{ $json.length }}", "{{ $json.speak }}",
                 awake=True), [2600, 200]),
        code("One item per job", """const jobs = {};
for (const it of $input.all()) {
  let d = {};
  try { const l = (it.json.stdout || "").trim().split("\\n"); d = JSON.parse(l[l.length - 1]); } catch (e) {}
  if (!d.job || d.paused) continue;             // killed by Stop, or job paused: nothing to review
  jobs[d.job] = (jobs[d.job] || 0) + 1;
}
return Object.keys(jobs).map(job => ({ json: { job, shots: jobs[job] } }));""", [2860, 200]),
        cmd("7 · Review (checks + Claude vision)", pipe("review", '"{{ $json.job }}"', awake=True), [3120, 200]),
        is_true("Review passed?", "={{ " + STDOUT + ".ok }}", [3380, 200]),
        cmd("8 · Assemble video (ffmpeg)", pipe("assemble", '"{{ ' + STDOUT + '.job }}"', awake=True), [3640, 120]),
        cmd("9 · Notify: Reel ready", pipe("notify", "ready", '"{{ ' + STDOUT + '.job }}"'), [3900, 120], fail=False),
        cmd("Notify: auto-fixing", pipe("notify", "refix", '"{{ ' + STDOUT + '.job }}"'), [3640, 320], fail=False),
        cmd("Notify: needs a fix", pipe("notify", "fix", '"{{ ' + STDOUT + '.job }}"'), [2080, 460], fail=False),
        cmd("Notify: step failed", pipe("notify", "error", '""'), [2600, 640], fail=False, per_item=False),
    ]
    fail = link("Notify: step failed")
    connections = {
        "Every day 08:00": {"main": [link("1 · Collect trends")]},
        "Run now (full Reel)": {"main": [link("1 · Collect trends")]},
        "1 · Collect trends": {"main": [link("2 · Claude: pick topic + write script"), fail]},
        "2 · Claude: pick topic + write script": {"main": [link("Jobs from Claude"), fail]},
        "Jobs from Claude": {"main": [link("3 · Claim job")]},
        "New script in jobs/": {"main": [link("Find pending jobs")]},
        "Every 15 min (catch-up)": {"main": [link("Find pending jobs")]},
        "Find pending jobs": {"main": [link("Jobs to render"), fail]},
        "Jobs to render": {"main": [link("3 · Claim job")]},
        "3 · Claim job": {"main": [link("Claimed?"), fail]},
        "Claimed?": {"main": [link("4 · Validate script"), []]},
        "4 · Validate script": {"main": [link("Valid?"), fail]},
        "Valid?": {"main": [link("4b · Pre-production (breakdown + assets)"), link("Notify: needs a fix")]},
        "4b · Pre-production (breakdown + assets)": {"main": [link("Assets ready?"), fail]},
        "Assets ready?": {"main": [link("5 · Voice (Kokoro)"), link("Notify: needs a fix")]},
        "5 · Voice (Kokoro)": {"main": [link("5b · Storyboard review (stills + Claude)"), fail]},
        "5b · Storyboard review (stills + Claude)": {"main": [link("One item per shot"), fail]},
        "One item per shot": {"main": [link("6 · Blender: render shot")]},
        "6 · Blender: render shot": {"main": [link("One item per job"), fail]},
        "One item per job": {"main": [link("7 · Review (checks + Claude vision)")]},
        "7 · Review (checks + Claude vision)": {"main": [link("Review passed?"), fail]},
        "Review passed?": {"main": [link("8 · Assemble video (ffmpeg)"), link("Notify: auto-fixing")]},
        "8 · Assemble video (ffmpeg)": {"main": [link("9 · Notify: Reel ready"), fail]},
    }
    return {"id": WF_ID, "name": "Reel Studio - full pipeline", "active": False,
            "settings": {"executionOrder": "v1", "saveDataSuccessExecution": "all",
                         "saveDataErrorExecution": "all"},
            "nodes": nodes, "connections": connections, "pinData": {}}


def n8n(*args, check=True):
    p = subprocess.run(N8N + list(args), capture_output=True, text=True)
    out = (p.stdout + p.stderr).strip()
    if check and p.returncode != 0:
        sys.exit(f"n8n {' '.join(args)} failed:\n{out}")
    return out


def main():
    start = "--no-start" not in sys.argv
    wf_dir = os.path.join(HERE, "workflows")
    os.makedirs(wf_dir, exist_ok=True)
    for sh in ("start.sh", "stop.sh", "daily_trends.sh", "render_queue.sh", "run_now.sh", "auto_reel.sh"):
        p = os.path.join(HERE, sh)
        if os.path.exists(p):
            os.chmod(p, 0o755)

    subprocess.run(["bash", os.path.join(HERE, "stop.sh")], capture_output=True)   # import needs the database

    existing = n8n("list:workflow", check=False)
    for old in OLD_IDS:
        if old in existing:
            print(n8n("unpublish:workflow", f"--id={old}", check=False).splitlines()[-1])
    path = os.path.join(wf_dir, "full_pipeline.json")
    with open(path, "w") as f:
        json.dump(workflow(), f, indent=2)
    print(n8n("import:workflow", f"--input={path}").splitlines()[-1])
    print(n8n("publish:workflow", f"--id={WF_ID}").splitlines()[-1])
    print(n8n("list:workflow"))
    sys.stdout.flush()
    if start:
        sys.exit(subprocess.run(["bash", os.path.join(HERE, "start.sh")]).returncode)


if __name__ == "__main__":
    main()
