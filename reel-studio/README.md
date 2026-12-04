# Reel Studio (v0 prototype)

One topic in, one narrated, captioned, 20-40 s vertical 3D explainer Reel out, for $0.
Claude (in the Claude app) picks the topic, writes the script and chooses a scene template per shot.
Free tools on the Mac do the rest: Kokoro speaks, Blender (EEVEE) renders, ffmpeg assembles.

```
collect_trends.py -> trends.txt -> Claude app -> jobs/<name>/reel.txt -> run.py -> final.mp4
```

## Setup (once, macOS Apple Silicon)

```bash
brew install python@3.12 ffmpeg espeak-ng
cd reel-studio
python3.12 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

- Blender: download the Apple Silicon build from blender.org and put it in `/Applications`.
  `run.py` finds it there; otherwise set `BLENDER=/path/to/Blender`.
- Claude: create a Project called "Reel Studio". Paste `claude/project_instructions.md` into its
  instructions and upload `assets/library.json` as a Project file. If your plan has no Projects,
  paste both at the start of each chat.
- Optional: a free YouTube Data API key adds Shorts data to the trend list:
  `export YOUTUBE_API_KEY=...` in `~/.zshrc`.

The first voice run downloads the Kokoro model (~330 MB) and a small spaCy English model once.

## Making one Reel (~15 min of your time)

1. `python collect_trends.py > trends.txt`
2. New chat in the Reel Studio Project. Paste `trends.txt`. Read the score table and pick a topic.
3. Say `write <topic>` (or `write 1, 2, 3` for three at once). Save each code block as
   `jobs/<YYYY-MM-DD-short-name>/reel.txt`.
4. `python run.py jobs/<name> --preview` (540x960, 12 fps, about 1-2 min). If it prints
   `Fix these:`, paste that list back to Claude. Save its reply (only the changed lines) as
   `jobs/<name>/fix.txt` and run again: `run.py` merges the lines into `reel.txt` by shot
   number (old file kept as `reel.txt.bak`).
5. `caffeinate -i python run.py jobs/<name>` for the full 1080x1920 render (unattended).
6. Watch `jobs/<name>/final.mp4`. Re-render a weak shot with `--shot N` after editing it.
7. Check every line under "VERIFY BEFORE POSTING" in `jobs/<name>/post.txt`, post on
   Instagram and add a trending sound (the `SOUND` line suggests a type).

Tip: write three Reels in one chat, then render them back to back overnight.

## Automation with n8n (one network, fully automatic)

One n8n workflow, **Reel Studio - full pipeline**, runs everything from trends to the exported
video. Every stage is a visible node, so you can watch a Reel move through it in the n8n editor
(http://localhost:5690). This n8n instance is separate from `~/.n8n`: it keeps its own data in
`n8n/.n8n`, uses port 5690, and listens on localhost only.

```
Every day 08:00 / Run now
  -> 1 Collect trends -> 2 Claude: pick topic + write script -> Jobs from Claude --+
New script in jobs/ / Every 15 min (catch-up)                                     |
  -> Find pending jobs -> Jobs to render -----------------------------------------+
  -> 3 Claim job -> Claimed? -> 4 Validate script -> Valid? -> 5 Voice (Kokoro)
  -> One item per shot -> 6 Blender: render shot -> One item per job
  -> 7 Assemble video (ffmpeg) -> 8 Notify: Reel ready         (final.mp4 + post.txt)
Valid? no -> Notify: needs a fix          any failing stage -> Notify: step failed
```

Each node runs one stage of `pipeline.py` (`pending`, `claim`, `validate`, `voice`, `render`,
`assemble`, `notify`), which prints a JSON result for the next node.
- **No double renders:** a job is claimed before work starts, so the daily run, the folder
  watcher and the 15-minute sweep never render the same job twice. A claim from a crashed run
  expires after 3 hours.
- **One Blender at a time:** the heavy stages share a lock, so Blender never runs twice at once.
- **Your own scripts:** saving a `reel.txt` (or a `fix.txt`) in `jobs/<name>/` starts the same
  chain from step 3.
- **Old workflows:** the earlier two-workflow setup ("daily reel" and "render queue") is still in
  n8n but unpublished.

**Claude without an API key:** `auto_reel.py` calls the Claude Code CLI headless (`claude -p`),
logged in with your Claude plan. Calls count against the plan's usage limits and cost nothing
extra. Sonnet rates the trends and Opus writes the script (change with `REEL_PICK_MODEL` and
`REEL_WRITE_MODEL` in `n8n/env.sh`). The system prompt is `claude/project_instructions.md` plus
the asset list, so it follows the same rules as the Claude Project. The score formula, repeat
gate (last 5 days) and 1-in-5 exploration pick run in code. Each job records its scores and
reason in `auto.json`.

**What you still do:** watch `final.mp4`, check the facts in `post.txt`, post on Instagram and
add a trending sound. Instagram has no API for trending audio, and auto-posting is a v2 item.

**Notifications:** "script written", then "Reel ready". If something fails you get "needs a fix"
or "failed". A script still invalid after 2 fix rounds stays as `draft.txt` with `errors.txt`;
fix it and rename it to `reel.txt`.

Settings in `n8n/env.sh` (restart with `n8n/stop.sh && n8n/start.sh`):
`REEL_AUTO_ENABLED=0` turns off the Claude step (you write scripts yourself, as before),
`REEL_AUTO_COUNT` sets Reels per day, and `REEL_QUEUE_PREVIEW=1` gives preview renders.

You can also run the steps by hand:
`python auto_reel.py` (or `--count 3`, `--topic "..."`, `--dry-run`).

```bash
python3 n8n/setup.py        # (re)create both workflows, publish them, start n8n
n8n/start.sh                # start n8n in the background (http://localhost:5690)
n8n/stop.sh                 # stop it
n8n/run_now.sh full         # run the whole network once now: trends -> Claude -> Blender -> final.mp4
python pipeline.py pending  # jobs the network would render
python render_queue.py --dry-run   # which jobs would render
```

- **Job state:** each job gets `status.json` (done, failed or error). Render logs go to `logs/`.
  A failed job is retried only after its input changes. An empty file named `HOLD` in a job
  folder makes the queue skip it.
- **Claude login:** `claude auth status` shows when the Claude Code login expires. After that
  the Claude step fails with a notification until you run `claude` and log in again.
- **Owner account:** the first time you open http://localhost:5690, n8n asks you to create an
  owner account for this instance. The workflows run without it.
- **Security:** this instance enables the Execute Command and Local File Trigger nodes, which
  n8n 2.x turns off by default. Anyone who can log in can run shell commands, so keep it bound
  to 127.0.0.1 (as set in `env.sh`).
- **Reboots:** n8n does not start by itself after a reboot or logout. Run `n8n/start.sh`.
  The 08:00 run only happens if the Mac is awake.

## Control room (web app)

```bash
web/start.sh            # http://localhost:5700  (local only)
```

A visual, interactive front end for the whole system, built with Three.js and GSAP following
the design skills (layered 3D + motion + accessible HTML; respects reduced-motion):
- **Hero:** real Poly Haven and Blender assets under the same studio HDRI the renders use,
  with live counts.
- **The network:** the n8n pipeline drawn node by node, highlighting the stage each Reel is in,
  with per-shot Blender progress.
- **Reels:** hover to preview, open for the player, shot list (play or re-render a single shot),
  Claude's scores and reasoning, a fact checklist and the post text.
- **Trends:** today's list and Claude's recent picks.
- **Asset library:** every asset in an orbitable 3D viewer. Built-in assets are exported from
  Blender to `assets/web/*.glb` by `web/export_builtins.py` (re-run it after changing
  `kit.py` builtins).
- **Actions:** "Make a Reel now" (runs the n8n network), "Write a topic" (Claude writes it, n8n
  renders it), re-render, hold.

The server listens on 127.0.0.1 only, refuses cross-origin requests, serves only files from
`jobs/`, `assets/` and `web/static/`, and runs fixed commands. The 3D and animation libraries
load from the jsDelivr CDN, so the page needs internet the first time.

### Pre-production (assets before anything renders)

`pipeline.py assets <job>` (n8n node "4b · Pre-production") runs after validation:
breakdown of what each shot shows on screen (Claude, text only), then for every real subject not in
`assets/library.json`: Poly Haven + Objaverse candidates (CC0 / CC BY / CC BY-SA only), Claude ranks the
thumbnails, the best is downloaded, rendered in our kit and checked again by Claude, then registered with
its credit. Shots that drew the subject with stand-in shapes are rewritten to use the real model (narration
and SHOW unchanged). If no acceptable model exists, the job stops as "invalid" with the missing names:
a real thing is never rendered as a placeholder shape. Report: `jobs/<name>/assets_report.json`,
verification stills: `jobs/<name>/review/asset_*.jpg`.

### Queue control and resumable renders (dashboard → Jobs)

- **One Reel at a time, by priority.** Set a Reel's Priority (−9..9) in its detail panel; higher goes
  first, ties go to the oldest. "Start next" makes a waiting Reel the next one (and starts it at once if
  nothing is rendering). **Start queue** starts the top waiting Reel.
- **Stop rendering** pauses the current Reel. Every finished shot and every rendered frame is kept.
  **Resume** continues from the next frame: Blender skips frames already on disk, a frame cut off
  mid-write is re-rendered, and Cycles' per-frame seed makes resumed frames identical to a single pass,
  so there is no seam and no quality change. The storyboard review is not repeated for an unchanged plan.

### Review before the expensive render

Claude reviews every shot on three frames (at 15 %, 50 % and 85 % of the shot) in two passes before
Cycles renders the whole clip:

1. **Storyboard:** fast EEVEE stills, up to `REEL_STORYBOARD_ROUNDS` re-design rounds.
2. **Final-quality stills:** the same three frames with exactly the final render settings, up to
   `REEL_FINAL_STILLS_ROUNDS` rounds (default 2, `0` turns it off). These are the frames the final review
   later takes from the finished clip, so a shot that only fails in the real render is fixed for the cost of
   3 path-traced frames instead of a whole re-rendered shot (often 100+ frames at 10-20 s each).

The review of the finished clips still runs afterwards as a safety net. Render quality does not change.

### Final compose (HyperFrames)

`compose.py` builds the finished video with HyperFrames (pinned in `compose/`, telemetry off): the
shots joined with cross-fades, the narration, word-timed captions (the spoken word lights up in the
accent colour), and a few sound effects, each tied to a real on-screen event (landing, arrival,
explosion, journey start, hook zoom). There are at most 4 per Reel, never closer than 2.5 s, and they
sit well under the voice. Effects are Pixabay-licensed (no credit needed). The mix is normalised to
−15 LUFS. If HyperFrames fails, the ffmpeg assembly is used instead (`REEL_COMPOSER=ffmpeg` forces it).

## Commands

```bash
python run.py jobs/<name>                 # full Reel: expand -> validate -> voice -> render -> assemble
python run.py jobs/<name> --preview       # quick check
python run.py jobs/<name> --shot 3        # re-render one shot, then re-assemble
python run.py jobs/<name> --force         # re-voice and re-render everything
python run.py jobs/<name> --engine say    # macOS voice instead of Kokoro (pipeline test)
python run.py jobs/<name> --music track.mp3   # licensed music under the narration
python run.py jobs/<name> --allow-custom  # run a reviewed custom_python snippet

python expand.py jobs/<name>              # reel.txt -> reel.json only
python validate.py jobs/<name>            # checks and auto-repairs reel.json only
python collect_trends.py > trends.txt
python -m unittest discover tests         # fast tests (no Blender needed)
```

`run.py` expands `reel.txt` whenever it is newer than `reel.json`. You can also hand-edit
`reel.json` (delete `reel.txt` or keep it older) for fine control. Shots whose scene and
length did not change are not rendered again.

## Files

```
run.py               one command: validate -> voice -> render -> assemble
expand.py            reel.txt (Claude's compact format) -> reel.json; holds the scene templates
validate.py          checks and auto-repairs reel.json; prints "Fix these:" for real errors
voice.py             Kokoro / Chatterbox / say: one WAV per shot + durations
kit.py               runs inside Blender: builds and renders one shot from reel.json
assemble.py          ffmpeg: clips + narration + captions -> final.mp4
collect_trends.py    free trend sources -> ~15 one-liners
spec.py              shared vocabulary (presets, templates' organs, render sizes)
trends_config.json   your niche keywords, subreddits, news queries, blocklist
notes.txt            your own trend notes, one per line
claude/project_instructions.md   pasted into the Claude Project
assets/library.json  every asset Claude may use; assets/models, hdri, mixamo hold files
jobs/<name>/         reel.txt, reel.json, audio/, shots/, final.mp4, post.txt
tests/               unit tests + a fixture that uses every template
```

## How timing works

The narration for each shot is generated first. Its length plus 0.25 s sets the shot length
(rounded to whole frames). `kit.py` scales the template's animation times to that length and
renders each shot (except the last) 0.3 s longer; assembly cross-fades that tail into the next
shot, so every shot starts exactly when its sentence starts. Captions are 2-4 word groups
timed with Kokoro's word timestamps.

## Look and assets

Rendering uses: image-based lighting from a studio HDRI (real reflections), EEVEE raytracing
and fast GI, subsurface scattering and micro-bump on organic materials, depth of field and
motion blur on every shot, a subtle handheld camera drift, out-of-focus particles for depth,
and a finishing grade per shot (bloom, contrast, vignette, fine grain; `REEL_GRADE=0` turns it off).
Full-quality renders take about 0.7 s per frame (about 9 min for a 30 s Reel on an M4 Pro).

`python fetch_assets.py` downloads the free starter set (about 65 MB, already done here):
21 CC0 Poly Haven models (apple, lemon, avocado, croissant, rock, moon rock, light bulb,
microscope, magnifying glass, alarm clock, shark, whale, marble bust, football, baseball,
chemistry set, bunsen burner, watch, laptop, first aid kit, can), 4 HDRIs, and public-domain
NASA Earth and Moon maps. Add any Poly Haven model with
`python fetch_assets.py --add polyhaven:<id> <name>`. Models over 40 MB are skipped because
they slow every render.

Built-in assets (no download) are sculpted from blended metaballs with procedural detail:
a smooth mannequin and head, 9 organs, earth, moon, sun, tree, building, car, coin, smartphone,
water drop and bone.

To add a downloaded asset, put the file under `assets/models/` (`.glb`, `.gltf`, `.fbx`, `.obj`,
`.blend`) and add a line to `assets/library.json`:

```json
{"name": "shark", "file": "models/shark.glb", "desc": "low-poly great white", "size_m": 4.5,
 "license": "CC0", "credit": "Poly Haven"}
```

Re-upload `library.json` to the Claude Project afterwards. HDRI skies go in `assets/hdri/`
(`hdri:<file name start>`). Mixamo characters: add `"actions": {"walk": "mixamo/walk.fbx"}` to
the character's entry and use `play_action`.

Every asset is normalised to 1 unit on its longest side and centred, so `scale` is the size in
scene units. Prefer CC0 assets and record each licence in `library.json`.

## Adding a template

Write a `t_<name>(c)` function in `expand.py` that returns a scene (see the existing ones), add
it to `TEMPLATES`, and add one table row to `claude/project_instructions.md`. Every template you
add makes future Reels shorter to write.

## Troubleshooting

- `Fix these:` from the validator: paste the list into the same Claude chat.
- Render failed: run with `--verbose` to see Blender's output. Inspect a shot in the Blender UI:
  `/Applications/Blender.app/Contents/MacOS/Blender -b -P kit.py -- --job jobs/<name> --shot 3 --duration 4 --out /tmp/s3 --save-blend --no-render`
  then open `/tmp/s3/shot03.blend`.
- Quick stills of a shot: add `--still 0 0.5 1` to the command above instead of `--no-render`.
- No narration audio or Kokoro errors: `--engine say` checks the rest of the pipeline.
- Reddit returns 403 for anonymous scripts on some networks; the collector skips it.
- Long renders: preview first, keep the Mac plugged in, use `caffeinate -i`.
