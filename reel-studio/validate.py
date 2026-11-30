"""Check and auto-repair reel.json before any render time is spent.

    python validate.py jobs/<name>

Small mistakes are repaired in place (unknown preset -> nearest one, missing
values -> defaults, numbers clamped to safe ranges). Only real errors are
printed as a "Fix these:" list to paste back to Claude. Exit code 1 on errors.
"""

import difflib
import json
import os
import re
import shutil
import sys

import spec


def nearest(value, options, cutoff=0.5):
    m = difflib.get_close_matches(str(value).lower(), options, n=1, cutoff=cutoff)
    return m[0] if m else None


def is_num(x):
    return isinstance(x, (int, float)) and not isinstance(x, bool)


def clamp(x, lo, hi):
    return max(lo, min(hi, x))


OBJ_ALIASES = {"name": "id", "shape": "primitive", "type": "primitive", "pos": "location", "position": "location",
               "loc": "location", "rot": "rotation", "size": "scale", "colour": "color", "mat": "material"}


class Checker:
    def __init__(self, library, assets_dir):
        self.lib = library
        self.assets_dir = assets_dir
        self.fixes, self.errors, self.warnings = [], [], []

    # --- small typed repairs ----------------------------------------------------
    def vec3(self, where, value, default, lo=-50, hi=50):
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            value = [value] * 3
        if not (isinstance(value, list) and len(value) == 3 and all(is_num(v) for v in value)):
            if value is not None:
                self.fixes.append(f"{where}: invalid vector {value!r} -> {default}")
            return list(default)
        out = [round(clamp(float(v), lo, hi), 4) for v in value]
        if any(abs(clamp(float(v), lo, hi) - float(v)) > 1e-9 for v in value):
            self.fixes.append(f"{where}: clamped to {out}")
        return out

    def number(self, where, value, default, lo, hi):
        if not is_num(value):
            if value is not None:
                self.fixes.append(f"{where}: {value!r} is not a number -> {default}")
            return default
        out = clamp(float(value), lo, hi)
        if out != value:
            self.fixes.append(f"{where}: {value} clamped to {out}")
        return out

    def hexcolor(self, where, value, default):
        if isinstance(value, str) and re.fullmatch(r"#?[0-9a-fA-F]{6}", value.strip()):
            return "#" + value.strip().lstrip("#").upper()
        if value is not None:
            self.fixes.append(f"{where}: bad colour {value!r} -> {default}")
        return default

    def choice(self, where, value, options, default):
        if value in options:
            return value
        n = nearest(value, options) if value is not None else None
        out = n or default
        if value is not None:
            self.fixes.append(f"{where}: unknown '{value}' -> '{out}'")
        return out

    # --- sections -------------------------------------------------------------------
    def environment(self, where, env, palette):
        if not isinstance(env, str) or not env:
            self.fixes.append(f"{where}: missing environment -> gradient")
            return f"gradient:{palette[0]}"
        kind, _, arg = env.partition(":")
        kind = kind.lower()
        if kind in ("grad", "gradient"):
            return "gradient:" + self.hexcolor(where + " gradient", arg or None, palette[0])
        if kind == "hdri":
            hdri_dir = os.path.join(self.assets_dir, "hdri")
            found = False
            if os.path.isdir(hdri_dir):
                found = any(f.lower().startswith(arg.lower()) for f in os.listdir(hdri_dir))
            if not found:
                self.fixes.append(f"{where}: HDRI '{arg}' not in assets/hdri -> gradient")
                return f"gradient:{palette[0]}"
            return env
        if kind in ("studio", "void", "xray"):
            return kind
        out = nearest(kind, ["studio", "void", "xray", "gradient"]) or "studio"
        if out == "gradient":
            out = f"gradient:{palette[0]}"
        self.fixes.append(f"{where}: unknown environment '{env}' -> '{out}'")
        return out

    def objects(self, sid, objs, palette):
        where = f"shot {sid}"
        if not isinstance(objs, list):
            self.errors.append(f"{where}: scene.objects must be a list")
            return []
        out, seen = [], set()
        for i, o in enumerate(objs):
            w = f"{where} object {i + 1}"
            if not isinstance(o, dict):
                self.errors.append(f"{w}: must be an object with id and primitive or asset")
                continue
            for alias, key in OBJ_ALIASES.items():        # common shorthand written by models
                if alias in o and key not in o:
                    o[key] = o.pop(alias)
                    self.fixes.append(f"{w}: '{alias}' -> '{key}'")
            if o.pop("glow", False) and "material" not in o:
                o["material"] = "glow"
            oid = str(o.get("id") or f"obj{i + 1}")
            if oid in seen:
                new = f"{oid}_{i + 1}"
                self.fixes.append(f"{w}: duplicate id '{oid}' -> '{new}'")
                oid = new
            seen.add(oid)
            o["id"] = oid
            w = f"{where} object '{oid}'"
            if "asset" in o:
                name = o["asset"]
                if name not in self.lib:
                    n = nearest(name, list(self.lib), cutoff=0.7)
                    if n:
                        self.fixes.append(f"{w}: asset '{name}' -> '{n}'")
                        o["asset"] = n
                    else:
                        close = difflib.get_close_matches(str(name), list(self.lib), n=3, cutoff=0.3)
                        self.errors.append(f"{w}: asset '{name}' is not in library.json"
                                           + (f" (closest: {', '.join(close)})" if close else ""))
            else:
                o["primitive"] = self.choice(w + " primitive", o.get("primitive"), spec.PRIMITIVES, "sphere")
            if "color" in o or "primitive" in o:
                o["color"] = self.hexcolor(w + " color", o.get("color"), palette[1])
            if "material" in o or "primitive" in o:
                o["material"] = self.choice(w + " material", o.get("material", "matte"), spec.MATERIALS, "matte")
            o["location"] = self.vec3(w + " location", o.get("location"), [0, 0, 0])
            o["rotation"] = self.vec3(w + " rotation", o.get("rotation"), [0, 0, 0], -720, 720)
            sc = o.get("scale", 1.0)
            if isinstance(sc, list):
                o["scale"] = self.vec3(w + " scale", sc, [1, 1, 1], 0.01, 100)
            else:
                o["scale"] = self.number(w + " scale", sc, 1.0, 0.01, 100)
            if o.get("primitive") == "text" and not o.get("text"):
                o["text"] = oid.replace("_", " ")
                self.fixes.append(f"{w}: text primitive without text -> '{o['text']}'")
            if o.get("primitive") == "tube":
                pts = o.get("points")
                if not (isinstance(pts, list) and len(pts) >= 2):
                    self.errors.append(f"{w}: tube needs points: [[x,y,z], ...] (at least 2)")
                else:
                    o["points"] = [self.vec3(w + " point", p, [0, 0, 0]) for p in pts]
                o["radius"] = self.number(w + " radius", o.get("radius", 0.3), 0.3, 0.01, 10)
            out.append(o)
        return out

    def animations(self, sid, anims, ids):
        where = f"shot {sid}"
        if not isinstance(anims, list):
            self.fixes.append(f"{where}: animations not a list -> []")
            return []
        out = []
        for i, a in enumerate(anims):
            w = f"{where} animation {i + 1}"
            if not isinstance(a, dict):
                self.errors.append(f"{w}: must be an object")
                continue
            tgt = a.get("target")
            if tgt not in ids:
                n = nearest(tgt, ids, cutoff=0.6) if tgt else None
                if n:
                    self.fixes.append(f"{w}: target '{tgt}' -> '{n}'")
                    a["target"] = n
                else:
                    self.errors.append(f"{w}: target '{tgt}' is not an object in this shot (have: {', '.join(ids) or 'none'})")
                    continue
            typ = a.get("type")
            if typ not in spec.ANIMATIONS:
                n = nearest(typ, spec.ANIMATIONS)
                if n:
                    self.fixes.append(f"{w}: type '{typ}' -> '{n}'")
                    a["type"] = n
                else:
                    self.errors.append(f"{w}: unknown type '{typ}' (have: {', '.join(spec.ANIMATIONS)})")
                    continue
            s = self.number(w + " start", a.get("start", 0.0), 0.0, 0, 120)
            e = self.number(w + " end", a.get("end", s + 1.0), s + 1.0, 0, 120)
            if e < s:
                self.fixes.append(f"{w}: start {s} after end {e} -> swapped")
                s, e = e, s
            if e == s:
                e = s + 0.5
                self.fixes.append(f"{w}: start equals end -> end {e}")
            a["start"], a["end"] = round(s, 3), round(e, 3)
            a["ease"] = self.choice(w + " ease", a.get("ease", "ease_in_out"), spec.EASES, "ease_in_out")
            t = a["type"]
            if t == "move":
                if "to" not in a:
                    self.errors.append(f"{w}: move needs \"to\": [x, y, z]")
                    continue
                a["to"] = self.vec3(w + " to", a["to"], [0, 0, 0])
            elif t == "rotate":
                if "to" not in a and "degrees" not in a:
                    self.fixes.append(f"{w}: rotate without to -> spin 90 degrees")
                    a["degrees"] = 90
                if "to" in a:
                    a["to"] = self.vec3(w + " to", a["to"], [0, 0, 0], -3600, 3600)
            elif t == "scale":
                to = a.get("to", 1.0)
                a["to"] = self.vec3(w + " to", to, [1, 1, 1], 0.0, 100) if isinstance(to, list) \
                    else self.number(w + " to", to, 1.0, 0.0, 100)
            elif t == "follow_path":
                pts = a.get("points")
                if not (isinstance(pts, list) and len(pts) >= 2):
                    self.errors.append(f"{w}: follow_path needs points: [[x,y,z], ...]")
                    continue
                a["points"] = [self.vec3(w + " point", p, [0, 0, 0]) for p in pts]
            elif t == "play_action":
                if not a.get("action"):
                    self.errors.append(f"{w}: play_action needs \"action\" (a Mixamo clip name)")
                    continue
            elif t == "shake":
                a["amount"] = self.number(w + " amount", a.get("amount", 0.05), 0.05, 0, 2)
            elif t in ("spin",):
                a["degrees"] = self.number(w + " degrees", a.get("degrees", 360), 360, -7200, 7200)
            elif t == "explode":
                a["amount"] = self.number(w + " amount", a.get("amount", 1.0), 1.0, 0, 10)
            out.append(a)
        return out

    def camera(self, sid, cam, ids, prev):
        w = f"shot {sid} camera"
        if isinstance(cam, str):
            cam = {"preset": cam}
        if not isinstance(cam, dict):
            self.fixes.append(f"{w}: missing -> dolly_in")
            cam = {}
        cam["preset"] = self.choice(w + " preset", cam.get("preset", "dolly_in"), spec.CAMERA_PRESETS, "dolly_in")
        if cam["preset"] == prev:
            alt = spec.CAMERA_ALTERNATE.get(prev, "dolly_in")
            self.fixes.append(f"{w}: '{prev}' twice in a row -> '{alt}'")
            cam["preset"] = alt
        tgt = cam.get("target")
        if isinstance(tgt, list):
            cam["target"] = self.vec3(w + " target", tgt, [0, 0, 0.5])
        elif tgt not in ids:
            n = nearest(tgt, ids, cutoff=0.6) if tgt else None
            new = n or (ids[0] if ids else [0, 0, 0.5])
            if tgt is not None or not ids:
                self.fixes.append(f"{w}: target '{tgt}' -> {new!r}")
            cam["target"] = new
        if cam["preset"] == "follow" and not isinstance(cam["target"], str):
            self.fixes.append(f"{w}: follow needs an object target -> dolly_in")
            cam["preset"] = "dolly_in" if prev != "dolly_in" else "orbit"
        cam["distance"] = self.number(w + " distance", cam.get("distance", 4.0), 4.0, 0.5, 200)
        cam["lens"] = self.number(w + " lens", cam.get("lens", 40), 40, 12, 200)
        return cam

    # --- whole reel -----------------------------------------------------------------
    def reel(self, r):
        if not isinstance(r, dict):
            self.errors.append("reel.json must be a JSON object")
            return r
        if not r.get("title"):
            r["title"] = "Untitled"
            self.fixes.append("title missing -> 'Untitled'")
        v = r.get("voice") if isinstance(r.get("voice"), dict) else {}
        v["engine"] = self.choice("voice engine", v.get("engine", "kokoro"), ["kokoro", "chatterbox", "say"], "kokoro")
        v.setdefault("voice", "am_michael")
        v["speed"] = self.number("voice speed", v.get("speed", 1.0), 1.0, 0.5, 2.0)
        r["voice"] = v
        st = r.get("style") if isinstance(r.get("style"), dict) else {}
        pal = st.get("palette") if isinstance(st.get("palette"), list) else []
        defaults = ["#F2E8DC", "#E4572E", "#29335C"]
        pal = [self.hexcolor(f"palette[{i}]", pal[i] if i < len(pal) else None, defaults[i]) for i in range(3)]
        st["palette"] = pal
        r["style"] = st
        if not isinstance(r.get("fact_check"), list):
            r["fact_check"] = [r["fact_check"]] if r.get("fact_check") else []

        shots = r.get("shots")
        if not isinstance(shots, list) or not shots:
            self.errors.append("reel has no shots")
            return r
        if not spec.SHOTS_MIN <= len(shots) <= spec.SHOTS_MAX:
            self.errors.append(f"{len(shots)} shots; need {spec.SHOTS_MIN}-{spec.SHOTS_MAX}")

        ids = [s.get("id") if isinstance(s, dict) else None for s in shots]
        if ids != list(range(1, len(shots) + 1)):
            self.fixes.append("shot ids renumbered 1..N")
        words, prev, n_custom = 0, None, 0
        from expand import caption_groups, est_duration  # local import: expand imports spec only
        for i, s in enumerate(shots):
            if not isinstance(s, dict):
                self.errors.append(f"shot {i + 1}: must be an object")
                continue
            s["id"] = i + 1
            sid = s["id"]
            nar = s.get("narration")
            if not isinstance(nar, str) or not nar.strip():
                self.errors.append(f"shot {sid}: narration missing")
                nar = ""
            words += len(nar.split())
            if not isinstance(s.get("captions"), list) or not s["captions"]:
                s["captions"] = caption_groups(nar)
            if not is_num(s.get("duration_est")):
                s["duration_est"] = est_duration(nar)
            sc = s.get("scene")
            if not isinstance(sc, dict):
                self.errors.append(f"shot {sid}: scene missing")
                continue
            sc["environment"] = self.environment(f"shot {sid}", sc.get("environment"), pal)
            sc["lighting"] = self.choice(f"shot {sid} lighting", sc.get("lighting", "studio"), spec.LIGHTING, "studio")
            sc["objects"] = self.objects(sid, sc.get("objects", []), pal)
            oids = [o["id"] for o in sc["objects"]]
            sc["animations"] = self.animations(sid, sc.get("animations", []), oids)
            sc["camera"] = self.camera(sid, sc.get("camera"), oids, prev)
            prev = sc["camera"]["preset"]
            fx = sc.get("effects", [])
            fx = fx if isinstance(fx, list) else [fx]
            kept = []
            for f in fx:
                n = f if f in spec.EFFECTS else nearest(f, spec.EFFECTS)
                if n is None:
                    self.fixes.append(f"shot {sid}: dropped unknown effect '{f}'")
                elif n not in kept:
                    if n != f:
                        self.fixes.append(f"shot {sid}: effect '{f}' -> '{n}'")
                    kept.append(n)
            sc["effects"] = kept
            if sc.get("custom_python"):
                n_custom += 1
                self.warnings.append(f"shot {sid}: custom_python present - review it before rendering:\n"
                                     + "\n".join("      " + ln for ln in str(sc["custom_python"]).splitlines()))
        if not spec.WORDS_MIN <= words <= spec.WORDS_MAX:
            self.errors.append(f"narration is {words} words; need {spec.WORDS_MIN}-{spec.WORDS_MAX}")
        if n_custom > 1:
            self.errors.append(f"{n_custom} shots use custom_python; at most 1 per Reel")
        return r


def validate(reel, library=None, assets_dir=None):
    library = library if library is not None else spec.load_library()
    assets_dir = assets_dir or os.path.join(spec.ROOT, "assets")
    c = Checker(library, assets_dir)
    reel = c.reel(reel)
    return reel, c.fixes, c.warnings, c.errors


def validate_job(job_dir, write=True):
    path = os.path.join(job_dir, "reel.json")
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
    except FileNotFoundError:
        print(f"Fix these:\n- {path} not found")
        return None
    # Tolerate a reply pasted with ``` fences around it.
    text = re.sub(r"^\s*```(?:json)?\s*|\s*```\s*$", "", text)
    try:
        reel = json.loads(text)
    except json.JSONDecodeError as e:
        print(f"Fix these:\n- reel.json is not valid JSON: {e.msg} (line {e.lineno}, column {e.colno})")
        return None
    reel, fixes, warnings, errors = validate(reel)
    for f in fixes:
        print("  auto-fixed:", f)
    for w in warnings:
        print("  REVIEW:", w)
    if errors:
        print("\nFix these:")
        for e in errors:
            print("-", e)
        return None
    if write and fixes:
        backup = os.path.join(job_dir, "reel.orig.json")
        if not os.path.exists(backup):
            shutil.copyfile(path, backup)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(reel, f, indent=2)
    return reel


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print(__doc__)
        sys.exit(2)
    r = validate_job(sys.argv[1])
    if r:
        print(f"  OK: {len(r['shots'])} shots, {sum(len(s['narration'].split()) for s in r['shots'])} words")
    sys.exit(0 if r else 1)
