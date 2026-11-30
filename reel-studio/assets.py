"""Pre-production for one Reel: breakdown, then asset gathering. Runs before anything is rendered.

    python assets.py jobs/<name>          # prints JSON; pipeline.py assets calls this

1. Breakdown (one cheap Claude text call): every physical subject or prop each shot needs, whether it
   must be a real model (a cat, a skull, a shark) or may be abstract (gum, a cell, an arrow, rings).
2. Gathering, for each subject that needs a model and is not in assets/library.json:
     Poly Haven (CC0)  ->  Objaverse (Sketchfab models, catalogued by LVIS category; CC0 / CC BY / CC BY-SA
     only, never non-commercial) -> Claude looks at the candidates' thumbnails (one contact sheet) and picks
     the one that really is that subject -> download -> a verification still is rendered in our kit ->
     registered in library.json with licence and credit.
3. Script repair: shots that drew the subject with stand-in shapes are rewritten by Claude to use the
   real asset (narration and SHOW stay word for word); the result must validate.
4. Gate: if a needed subject has no acceptable model, the job stops with a clear message. A real thing is
   never rendered as a placeholder shape.
"""

import base64
import gzip
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request

import spec

ROOT = spec.ROOT
OBJ_DIR = os.path.join(ROOT, "assets", "vendor", "objaverse")
HF = "https://huggingface.co/datasets/allenai/objaverse/resolve/main"
LICENSES = {"cc0": "CC0", "by": "CC BY 4.0", "by-sa": "CC BY-SA 4.0"}
MODEL = os.environ.get("REEL_ASSET_MODEL", "sonnet")
UA = "reel-studio-assets/0.1"


def fetch(url, timeout=120):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    import ssl
    try:
        import certifi
        ctx = ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        ctx = ssl.create_default_context(cafile="/etc/ssl/cert.pem") if os.path.exists("/etc/ssl/cert.pem") else None
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
        return r.read()


def fetch_file(url, dest, timeout=900):
    """Large downloads via curl: retries, resumes a stalled transfer, fails on HTTP errors, atomic rename."""
    tmp = dest + ".part"
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    for _ in range(3):
        p = subprocess.run(["curl", "-fL", "--retry", "4", "--retry-delay", "3", "--retry-all-errors",
                            "--connect-timeout", "20", "--speed-limit", "20000", "--speed-time", "45",
                            "--max-time", str(timeout), "-C", "-", "-A", UA, "-o", tmp, url],
                           capture_output=True, text=True)
        if p.returncode == 0 and os.path.getsize(tmp) > 0:
            os.replace(tmp, dest)
            return dest
    try:
        os.remove(tmp)
    except OSError:
        pass
    raise RuntimeError(f"download failed ({p.returncode}): {p.stderr.strip()[-200:]}")


def claude(prompt, schema, system, image_jpeg=None):
    content = []
    if image_jpeg:
        content.append({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                                    "data": base64.b64encode(image_jpeg).decode()}})
    content.append({"type": "text", "text": prompt})
    msg = {"type": "user", "message": {"role": "user", "content": content}}
    cmd = ["claude", "-p", "--model", MODEL, "--tools", "", "--setting-sources", "", "--strict-mcp-config",
           "--no-session-persistence", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
           "--system-prompt", system, "--json-schema", json.dumps(schema)]
    with tempfile.TemporaryDirectory() as cwd:
        p = subprocess.run(cmd, input=json.dumps(msg) + "\n", capture_output=True, text=True, cwd=cwd, timeout=900)
    res = None
    for ln in p.stdout.splitlines():
        try:
            d = json.loads(ln)
        except json.JSONDecodeError:
            continue
        if d.get("type") == "result":
            res = d
    if not res or res.get("is_error"):
        raise RuntimeError("claude call failed: " + (p.stderr or p.stdout)[-300:])
    out = res.get("structured_output") or json.loads(res.get("result") or "{}")
    return out


# --- 1. breakdown ---------------------------------------------------------------------------------

BREAKDOWN_SCHEMA = {"type": "object", "properties": {"subjects": {"type": "array", "items": {"type": "object", "properties": {
    "name": {"type": "string", "description": "snake_case, singular, e.g. cat, human_skull"},
    "needs_model": {"type": "boolean", "description": "true if a viewer must recognise it as a real thing"},
    "search": {"type": "array", "items": {"type": "string"}, "description": "2-5 search words/synonyms, most specific first"},
    "real_size_m": {"type": "number"},
    "desc": {"type": "string", "description": "one line for the asset library"},
    "shots": {"type": "array", "items": {"type": "integer"}},
}, "required": ["name", "needs_model", "search", "real_size_m", "desc", "shots"]}}}, "required": ["subjects"]}


def breakdown(reel, library):
    lines = []
    for s in reel["shots"]:
        objs = [o.get("asset") or f"{o.get('primitive')} '{o.get('id')}'" for o in s.get("scene", {}).get("objects", [])]
        lines.append(f"shot {s['id']}: \"{s['narration']}\" | SHOW: {s.get('intent', '')} | planned objects: {', '.join(objs)}")
    system = ("You are a 3D production coordinator doing the asset breakdown for a short explainer. List each "
              "physical subject or prop the shots must show. needs_model = true for anything a viewer must "
              "recognise as a real thing (animals, body parts, objects, vehicles); false for abstract graphics "
              "(arrows, rings, numbers, generic balls, particles, cells drawn as spheres, gum). Use existing "
              "library names when one fits. List only what will be ON SCREEN according to each SHOW line and the "
              "planned objects, not every noun in the narration (a narration may mention the inner ear while the "
              "SHOW draws abstract rings: then the rings are abstract and no ear model is needed). "
              "Use one name per thing across all shots.")
    prompt = ("Library (already available): " + ", ".join(sorted(library)) + "\n\n" + "\n".join(lines))
    return claude(prompt, BREAKDOWN_SCHEMA, system)["subjects"]


# --- 2. gathering -------------------------------------------------------------------------------------

def lvis():
    path = os.path.join(OBJ_DIR, "lvis-annotations.json.gz")
    if not os.path.exists(path):
        os.makedirs(OBJ_DIR, exist_ok=True)
        open(path, "wb").write(fetch(f"{HF}/lvis-annotations.json.gz"))
    return json.load(gzip.open(path))


def object_paths():
    path = os.path.join(OBJ_DIR, "object-paths.json.gz")
    if not os.path.exists(path):
        open(path, "wb").write(fetch(f"{HF}/object-paths.json.gz", 300))
    return json.load(gzip.open(path))


def load_chunk(chunk):
    p = os.path.join(OBJ_DIR, "meta", chunk + ".json.gz")
    if not os.path.exists(p):
        os.makedirs(os.path.dirname(p), exist_ok=True)
        fetch_file(f"{HF}/metadata/{chunk}.json.gz", p, 180)   # atomic: no half-written chunk in the cache
    return json.load(gzip.open(p))


def metadata_many(uids, paths, max_chunks=24):
    """Metadata for many uids: cached chunks first, then up to max_chunks new ones, fetched in parallel."""
    from concurrent.futures import ThreadPoolExecutor
    by_chunk = {}
    for u in uids:
        by_chunk.setdefault(paths[u].split("/")[1], []).append(u)
    cached = [c for c in by_chunk if os.path.exists(os.path.join(OBJ_DIR, "meta", c + ".json.gz"))]
    fresh = sorted((c for c in by_chunk if c not in cached), key=lambda c: -len(by_chunk[c]))[:max(0, max_chunks - len(cached))]
    out = {}

    def one(c):
        try:
            m = load_chunk(c)
        except Exception:
            return {}
        return {u: m[u] for u in by_chunk[c] if u in m}

    with ThreadPoolExecutor(8) as ex:
        for part in ex.map(one, cached + fresh):
            out.update(part)
    return out


def categories_for(subject, cats):
    import difflib
    words = [subject["name"]] + subject.get("search", [])
    out = []
    for w in words:
        w = w.lower().strip().replace(" ", "_")
        for c in cats:
            base = re.sub(r"_\(.*\)$", "", c)
            if (w == base or w == c) and c not in out:
                out.append(c)
        for c in difflib.get_close_matches(w, cats, n=2, cutoff=0.85):
            if c not in out:
                out.append(c)
    return out


def objaverse_candidates(subject, n=6):
    L, paths = lvis(), object_paths()
    cands = []
    cats = categories_for(subject, list(L))
    uids = [u for c in cats for u in L[c] if u in paths]
    meta = metadata_many(uids, paths)
    for uid in uids:
        m = meta.get(uid)
        if not m or m.get("license") not in LICENSES or m.get("isAgeRestricted"):
            continue
        fc = m.get("faceCount") or 0
        if not 500 <= fc <= 600_000:                  # too crude or too heavy to render fast
            continue
        thumbs = sorted(m.get("thumbnails", {}).get("images", []), key=lambda t: abs((t.get("width") or 0) - 256))
        if not thumbs:
            continue
        cands.append({"uid": uid, "name": m.get("name", ""), "license": m["license"], "faces": fc,
                      "likes": m.get("likeCount", 0), "user": (m.get("user") or {}).get("username", ""),
                      "url": m.get("viewerUrl", ""), "thumb": thumbs[0]["url"], "path": paths[uid],
                      "category": next(c for c in cats if uid in L[c])})
    cands.sort(key=lambda c: (-(c["likes"] or 0), abs(c["faces"] - 60000)))
    return cands[:n]


def contact_sheet(urls_or_images):
    from PIL import Image, ImageDraw
    tiles = []
    for u in urls_or_images:
        try:
            im = u if hasattr(u, "convert") else Image.open(io.BytesIO(fetch(u, 30)))
            im = im.convert("RGB")
        except Exception:
            im = Image.new("RGB", (256, 256), (40, 40, 40))
        im.thumbnail((256, 256))
        tile = Image.new("RGB", (256, 256), (255, 255, 255))
        tile.paste(im, ((256 - im.width) // 2, (256 - im.height) // 2))
        d = ImageDraw.Draw(tile)
        d.rectangle([0, 0, 22, 18], fill=(0, 0, 0))
        d.text((6, 4), str(len(tiles) + 1), fill=(255, 255, 0))
        tiles.append(tile)
    cols = min(4, len(tiles))
    sheet = Image.new("RGB", (256 * cols, 256 * ((len(tiles) + cols - 1) // cols)), (255, 255, 255))
    for i, t in enumerate(tiles):
        sheet.paste(t, ((i % cols) * 256, (i // cols) * 256))
    buf = io.BytesIO()
    sheet.save(buf, "JPEG", quality=75)
    return buf.getvalue()


PICK_RULES = ("It must BE the subject as the story means it: for an animal, a lifelike or stylised-but-anatomical "
              "animal, whole body, natural proportions. Reject statues, figurines, toys, plush, cartoons with odd "
              "proportions, low-detail blobs, scenes with extra objects, partial models, recognisable copyrighted "
              "characters, and anything whose "
              "material reads as stone, metal or plastic when the subject is alive. Prefer models whose pose suits "
              "the actions listed (e.g. a standing or neutral pose for an animal that must fall, twist or spread legs). "
              "Colour is NOT a reason to reject: colours in the script may have been written for a stand-in shape. "
              "Judge identity, anatomy, completeness and quality only.")


def rank_candidates(subject, cands, usage):
    schema = {"type": "object", "properties": {
        "ranking": {"type": "array", "items": {"type": "integer"},
                    "description": "acceptable tile numbers, best first; empty if none is acceptable"},
        "reason": {"type": "string"}}, "required": ["ranking", "reason"]}
    system = "You choose 3D models for a believable 3D explainer. " + PICK_RULES
    prompt = (f"Subject: {subject['name']} ({subject['desc']}). Story use: {usage}. "
              f"Tiles 1-{len(cands)} are candidate models (left to right, top to bottom). Rank the acceptable ones.")
    out = claude(prompt, schema, system, contact_sheet([c["thumb"] for c in cands]))
    order = [cands[k - 1] for k in out.get("ranking", []) if 1 <= k <= len(cands)]
    return order, out.get("reason", "")


def confirm_render(subject, still_png, usage):
    """Second look, at the model as OUR kit renders it (import, scale, materials, orientation)."""
    from PIL import Image
    schema = {"type": "object", "properties": {"ok": {"type": "boolean"}, "problem": {"type": "string"}},
              "required": ["ok", "problem"]}
    system = "You approve 3D assets for a believable 3D explainer. " + PICK_RULES + \
             " Also reject it if it renders broken: missing textures that make it unreadable, inside-out, cut off, or a tiny speck."
    prompt = f"This is our render of the asset for '{subject['name']}' ({subject['desc']}). Story use: {usage}. Approve it?"
    buf = io.BytesIO()
    Image.open(still_png).convert("RGB").save(buf, "JPEG", quality=80)
    out = claude(prompt, schema, system, buf.getvalue())
    return bool(out.get("ok")), out.get("problem", "")


def polyhaven_candidates(subject):
    try:
        idx = json.loads(fetch("https://api.polyhaven.com/assets?t=models", 60))
    except Exception:
        return []
    words = [subject["name"]] + subject.get("search", [])
    out = []
    for pid, a in idx.items():
        text = (pid + " " + a.get("name", "") + " " + " ".join(a.get("tags", [])) + " " +
                " ".join(a.get("categories", []))).lower().replace("_", " ")
        if any(re.search(rf"\b{re.escape(w.lower().replace('_', ' '))}s?\b", text) for w in words[:3]):
            out.append({"source": "polyhaven", "pid": pid, "name": a.get("name", pid), "license": "cc0",
                        "thumb": f"https://cdn.polyhaven.com/asset_img/thumbs/{pid}.png?height=256"})
    return out[:4]


def verify_still(asset_name, out_png):
    """Render the registered asset in our kit (fast EEVEE) to prove it imports, scales and faces correctly."""
    job = tempfile.mkdtemp()
    reel = {"title": "asset check", "voice": {}, "style": {"palette": ["#1B2A49", "#E4572E", "#29335C"]},
            "shots": [{"id": 1, "narration": asset_name, "duration_est": 2, "scene": {
                "environment": "gradient:#1B2A49", "lighting": "studio",
                "objects": [{"id": "o", "asset": asset_name, "location": [0, 0, 0], "scale": 1.2, "rotation": [0, 0, -30]}],
                "animations": [], "camera": {"preset": "static", "target": "o", "distance": 3.2, "lens": 50}, "effects": []}}]}
    json.dump(reel, open(os.path.join(job, "reel.json"), "w"))
    from run import find_blender
    subprocess.run([find_blender(), "-b", "--factory-startup", "-noaudio", "-P", os.path.join(ROOT, "kit.py"), "--",
                    "--job", job, "--shot", "1", "--duration", "1", "--out", job, "--preview", "--still", "0.5"],
                   capture_output=True, text=True)
    pngs = [f for f in os.listdir(job) if f.startswith("still_")]
    if pngs:
        os.replace(os.path.join(job, pngs[0]), out_png)
        return True
    return False


def download(subject, c):
    """Fetch one candidate into assets/models/<name>/ and return its library entry."""
    import fetch_assets
    name = subject["name"]
    folder = os.path.join(ROOT, "assets", "models", name)
    shutil.rmtree(folder, ignore_errors=True)
    if c["source"] == "polyhaven":
        e = fetch_assets.fetch_model(c["pid"], name, subject["desc"], "1k")
        e["size_m"] = subject.get("real_size_m") or e.get("size_m")
        return e
    os.makedirs(folder, exist_ok=True)
    glb = fetch_file(f"{HF}/{c['path']}", os.path.join(folder, name + ".glb"))
    if os.path.getsize(glb) > 80e6:
        raise RuntimeError(f"{os.path.getsize(glb) / 1e6:.0f} MB is too heavy to render fast")
    lic = LICENSES[c["license"]]
    return {"name": name, "file": f"models/{name}/{name}.glb", "desc": subject["desc"],
            "size_m": subject.get("real_size_m") or 1.0, "license": lic,
            "credit": f"\"{c['name']}\" by {c['user']} (Sketchfab, via Objaverse), {lic}",
            "credit_required": c["license"] != "cc0", "source": f"objaverse:{c['uid']}", "source_url": c["url"]}


def gather(subject, usage, library, job):
    """Pool candidates -> Claude ranks thumbnails -> download best -> render in our kit -> Claude confirms the
    render -> register. Falls through to the next candidate on any failure. Returns (entry or None, log, still)."""
    import fetch_assets
    log = []
    cands = polyhaven_candidates(subject)
    for c in objaverse_candidates(subject, n=16 - len(cands)):
        c["source"] = "objaverse"
        cands.append(c)
    log.append(f"{len(cands)} licensed candidates (Poly Haven + Objaverse)")
    if not cands:
        return None, log, None
    order, reason = rank_candidates(subject, cands, usage)
    log.append(f"Claude ranking: {[c['name'] for c in order]} ({reason})")
    prev = next((dict(a) for a in library["assets"] if a["name"] == subject["name"]), None)
    for c in order[:3]:
        try:
            entry = download(subject, c)
        except Exception as ex:
            log.append(f"download failed for {c['name']}: {ex}")
            continue
        fetch_assets.register(library, entry)
        fetch_assets.save_lib(library)
        png = os.path.join(job, "review", f"asset_{subject['name']}.png")
        ok, problem = False, "verification render failed"
        if verify_still(subject["name"], png):
            ok, problem = confirm_render(subject, png, usage)
        log.append(f"{c['name']}: {'approved' if ok else 'rejected: ' + problem}")
        if ok:
            return entry, log, png
        # undo: put the previous library entry back (or drop it)
        library["assets"] = [a for a in library["assets"] if a["name"] != subject["name"]]
        if prev:
            library["assets"].append(prev)
        fetch_assets.save_lib(library)
        shutil.rmtree(os.path.join(ROOT, "assets", "models", subject["name"]), ignore_errors=True)
    return None, log, None


# --- 3. script repair -------------------------------------------------------------------------------------

def repair_script(job, reel, subjects):
    """Rewrite shots that drew a now-available subject with stand-in shapes, using the real asset."""
    from expand import merge_lines, parse_reel_txt
    from validate import validate
    path = os.path.join(job, "reel.txt")
    if not os.path.exists(path):
        return [], "no reel.txt"
    script = open(path, encoding="utf-8").read()
    names = [s["name"] for s in subjects if s.get("needs_model")]
    shots = sorted({sh for s in subjects if s.get("needs_model") for sh in s["shots"]})
    if not shots:
        return [], ""
    ref = open(os.path.join(ROOT, "claude", "project_instructions.md"), encoding="utf-8").read()
    m = re.search(r"## Templates\n(.*?)(?=\n## Example|\Z)", ref, re.S)
    schema = {"type": "object", "properties": {"lines": {"type": "array", "items": {"type": "string"}}}, "required": ["lines"]}
    system = ("You fix shot lines of a reel.txt so each shot shows its real subjects as real assets instead of "
              "stand-in shapes. Keep each narration and SHOW text word for word. Use asset=<name> or obj=<name> "
              "with no shape= for real things. A custom scene must use exactly the documented keys "
              "(objects: id, asset or primitive, color, material, location, rotation, scale; animations: target, "
              "type, start, end, ease, to/degrees/points/amount; camera: preset, target, distance, lens). "
              "Return only the changed shot lines.\n\n" + (m.group(1) if m else ""))
    lines = [ln for ln in script.splitlines() if re.match(r"^\s*\d+\s*\|", ln) and int(ln.split("|")[0]) in shots]
    prompt = ("Assets now available: " + ", ".join(sorted(spec.load_library())) + "\nReal subjects to use: "
              + ", ".join(names) + "\n\nShot lines to fix:\n" + "\n".join(lines))
    out = claude(prompt, schema, system)
    fixes = [ln for ln in out.get("lines", []) if re.match(r"^\s*\d+\s*\|", ln)]
    narr = {s["id"]: s["narration"] for s in reel["shots"]}
    locked = []
    for ln in fixes:                                   # narration and SHOW are content: keep them exactly
        sid = int(ln.split("|")[0])
        orig = next((o for o in script.splitlines() if re.match(rf"^\s*{sid}\s*\|", o)), "")
        parts = [p.strip() for p in ln.split("|")]
        show = re.search(r"\|\s*SHOW:\s*(.+)$", orig)
        body = re.sub(r"\|\s*SHOW:.*$", "", "|".join(ln.split("|")[2:])).strip()
        if sid in narr and len(parts) >= 3:
            locked.append(f"{sid} | {narr[sid]} | {body}" + (f" | SHOW: {show.group(1).strip()}" if show else ""))
    merged, changed = merge_lines(script.splitlines(), locked)
    chk, _, errs = parse_reel_txt("\n".join(merged))
    if not errs:
        errs = validate(chk)[3]
    if errs:
        return [], "repair rejected: " + "; ".join(errs[:3])
    with open(path + ".pre-assets", "w", encoding="utf-8") as f:
        f.write(script)
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(merged) + "\n")
    return [int(ln.split("|")[0]) for ln in locked], ""


# --- orchestration ---------------------------------------------------------------------------------------

def preproduction(job):
    import contextlib
    import fetch_assets
    from expand import expand_job
    reel = json.load(open(os.path.join(job, "reel.json")))
    lib = spec.load_library()
    subjects = breakdown(reel, lib)
    report = {"subjects": [], "missing": [], "repaired": [], "stills": []}
    os.makedirs(os.path.join(job, "review"), exist_ok=True)
    library = fetch_assets.load_lib()
    added = False
    for s in subjects:
        s["name"] = re.sub(r"[^a-z0-9_]", "_", s["name"].lower()).strip("_")
        row = {"name": s["name"], "needs_model": s["needs_model"], "shots": s["shots"], "status": ""}
        if not s["needs_model"]:
            row["status"] = "abstract (shape allowed)"
        elif s["name"] in lib:
            row["status"] = "in library"
        else:
            usage = "; ".join(f"shot {x['id']}: {x.get('intent') or x['narration']}" for x in reel["shots"] if x["id"] in s["shots"])
            entry, log, png = gather(s, usage, library, job)
            row["log"] = log
            if entry:
                added = True
                if png and os.path.exists(png):
                    from PIL import Image
                    jpg = png[:-4] + ".jpg"
                    Image.open(png).convert("RGB").save(jpg, "JPEG", quality=80)
                    os.remove(png)
                    report["stills"].append(os.path.basename(jpg))
                row["status"] = "gathered: " + entry.get("credit", entry["name"])
            else:
                row["status"] = "MISSING: no acceptable free model"
                report["missing"].append(s["name"])
        report["subjects"].append(row)
    if not report["missing"]:
        need = [s for s in subjects if s["needs_model"]]
        if need:
            changed, why = repair_script(job, reel, need)
            report["repaired"] = changed
            if why:
                report["repair_note"] = why
            if changed:
                with contextlib.redirect_stdout(sys.stderr):
                    expand_job(job, quiet=True)
    report["ok"] = not report["missing"]
    report["library_changed"] = added
    with open(os.path.join(job, "assets_report.json"), "w") as f:
        json.dump(report, f, indent=1)
    return report


if __name__ == "__main__":
    print(json.dumps(preproduction(os.path.abspath(sys.argv[1])), indent=1))
