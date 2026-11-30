"""Turn Claude's compact reel.txt into the full reel.json.

    python expand.py jobs/<name>            # reads reel.txt, writes reel.json

reel.txt format (one line per item, blank lines and # comments ignored):

    TITLE What happens if you swallow gum
    VOICE am_michael 1.0                  # [engine] voice speed; engine = kokoro|chatterbox|say
    STYLE grad:F2E8DC accent:E4572E dark:29335C
    SOUND eerie ambient build-up          # optional: type of trending sound to pick
    1 | Narration sentence. | template key=value key="two words" | SHOW: what the viewer must see
    FACT A claim worth double-checking

Every template also accepts: cam= env= light= fx=a,b dist= lens= color=
The custom template takes the full scene as one-line JSON:
    6 | Narration. | custom {"objects": [...], "animations": [...], "camera": {...}}
"""

import json
import math
import os
import re
import shlex
import shutil
import sys

import spec

DEFAULT_PALETTE = ["#F2E8DC", "#E4572E", "#29335C"]   # background, accent, dark

NAMED_COLORS = {
    "red": "#E4572E", "orange": "#F29E4C", "yellow": "#F1C453", "gold": "#E8B931",
    "green": "#4CAF50", "teal": "#16A39A", "cyan": "#4FC3F7", "blue": "#2E86DE",
    "navy": "#29335C", "purple": "#8E5CC4", "pink": "#F48FB1", "brown": "#8B5A2B",
    "white": "#F5F5F5", "black": "#151515", "grey": "#9E9E9E", "gray": "#9E9E9E",
    "skin": "#E8B49A", "flesh": "#E8A598", "silver": "#C0C6CC",
}

ORGAN_SCALE = {   # sized to fit human_body_stylized at scale 2
    "brain": 0.18, "esophagus": 0.25, "lungs": 0.36, "heart": 0.14, "liver": 0.22,
    "stomach": 0.22, "kidneys": 0.2, "intestine": 0.3, "bladder": 0.11,
}

PATHS = {
    "esophagus": [[0, 0, 2.2], [0.12, 0, 1.1], [-0.12, 0, 0], [0.12, 0, -1.1], [0, 0, -2.2]],
    "intestine": [[-0.9, 0, 1.5], [0.9, 0, 1.0], [-0.9, 0, 0.5], [0.9, 0, 0.0],
                  [-0.9, 0, -0.5], [0.9, 0, -1.0], [-0.9, 0, -1.5]],
    "vein":      [[-3, 0, 0], [-1.5, 0, 0.45], [0, 0, -0.35], [1.5, 0, 0.35], [3, 0, 0]],
    "default":   [[0, -3, 0], [1, -1.5, 0.3], [-1, 0, 0], [1, 1.5, -0.3], [0, 3, 0]],
}
PATH_ALIASES = {"throat": "esophagus", "gut": "intestine", "intestines": "intestine",
                "colon": "intestine", "artery": "vein", "blood": "vein", "bloodstream": "vein"}
TUBE_COLOR = {"esophagus": "#E8A598", "intestine": "#E8A598", "vein": "#B5303F"}

SURFACES = {"floor": "#D9CFC1", "table": "#8B5A2B", "water": "#1E5FA8",
            "ground": "#5A8F3E", "grass": "#5A8F3E", "ice": "#CFEFFF", "concrete": "#9E9E9E"}


# --- helpers -------------------------------------------------------------------

def color(value, fallback):
    """Accept '#hex', 'hex' or a colour name; return '#RRGGBB'."""
    if not value:
        return fallback
    v = str(value).strip()
    if v.lower() in NAMED_COLORS:
        return NAMED_COLORS[v.lower()]
    v = v.lstrip("#")
    if re.fullmatch(r"[0-9a-fA-F]{6}", v):
        return "#" + v.upper()
    if re.fullmatch(r"[0-9a-fA-F]{3}", v):
        return "#" + "".join(c * 2 for c in v).upper()
    return fallback


def num(value, fallback):
    try:
        return float(value)
    except (TypeError, ValueError):
        return fallback


def caption_groups(text):
    """Split narration into 2-4 word groups for burned-in captions.

    Breaks at punctuation first, folds one-word phrases into a neighbour,
    then splits long phrases into even chunks of at most 4 words.
    """
    words = text.split()
    phrases, cur = [], []
    for w in words:
        cur.append(w)
        if w[-1:] in ".,?!;:":
            phrases.append(cur); cur = []
    if cur:
        phrases.append(cur)
    merged = []
    for ph in phrases:
        if merged and len(merged[-1]) == 1:
            merged[-1] = merged[-1] + ph
        else:
            merged.append(ph)
    if len(merged) > 1 and len(merged[-1]) == 1:
        last = merged.pop()                 # pop first: assigning merged[-2] after pop() hit the wrong item
        merged[-1] = merged[-1] + last
    groups = []
    for ph in merged:
        n = len(ph)
        k = 1 if n <= 4 else max(math.ceil(n / 4), round(n / 3))
        base, extra = divmod(n, k)
        i = 0
        for j in range(k):
            size = base + (1 if j < extra else 0)
            groups.append(" ".join(ph[i:i + size]))
            i += size
    return groups


def est_duration(text):
    words = len(text.split())
    return round(max(spec.MIN_SHOT, words / spec.WORDS_PER_SEC + spec.BREATH), 2)


class Ctx:
    def __init__(self, palette, library, duration, params):
        self.bg, self.accent, self.dark = palette
        self.lib = library
        self.D = duration
        self.p = params
        self.notes = []

    def t(self, frac):
        """Time at a fraction of the narration length."""
        return round(self.D * frac, 2)

    def subject(self, name_key="obj", default="sphere", col=None, scale=1.0, material="glossy",
                location=(0, 0, 0), oid=None):
        """Build an object from obj=/shape=/asset=/color= parameters."""
        name = str(self.p.get(name_key, default))
        shape = self.p.get("shape") if name_key == "obj" else None
        asset = self.p.get("asset") if name_key == "obj" else None
        o = {"id": oid or re.sub(r"\W+", "_", name.lower()) or "subject",
             "location": list(location), "scale": scale}
        if asset and asset in self.lib:
            o["asset"] = asset
        elif name in self.lib and not shape:
            o["asset"] = name
        elif shape:
            o["primitive"] = shape if shape in spec.PRIMITIVES else "sphere"
            if shape in self.lib:
                o.pop("primitive"); o["asset"] = shape
        elif name in spec.PRIMITIVES:
            o["primitive"] = name
        else:
            o["primitive"] = "sphere"
            self.notes.append(f"'{name}' is not in library.json; drawn as a sphere (add shape= or an asset)")
        if "primitive" in o:
            o["color"] = color(self.p.get("color") if name_key == "obj" else None, col or self.accent)
            o["material"] = material
        return o


# --- templates -----------------------------------------------------------------
# Each returns a scene dict. Times are seconds within the narration (ctx.D).

def t_hook_closeup(c):
    subj = c.subject(scale=1.0)
    return {
        "environment": f"gradient:{c.bg}", "lighting": "studio",
        "objects": [subj],
        "animations": [
            {"target": subj["id"], "type": "appear", "start": 0.0, "end": c.t(0.25), "ease": "ease_out"},
            {"target": subj["id"], "type": "spin", "degrees": 60, "start": 0.0, "end": c.D, "ease": "linear"},
        ],
        "camera": {"preset": "crash_zoom", "target": subj["id"], "distance": 5.4, "lens": 85},   # hero lens: compression
        "effects": ["depth_of_field"],
    }


def t_object_fall(c):
    h = max(1.0, min(8.0, num(c.p.get("height"), 3.0)))
    surface = str(c.p.get("surface", "floor")).lower()
    subj = c.subject(scale=0.8, location=(0, 0, h))
    fall = max(0.5, min(1.4, math.sqrt(2 * h / 9.8) * 1.4))
    start = c.t(0.15)
    objs = [subj]
    rest_z = 0.4
    if surface not in ("floor", "ground"):
        top = 0.08 if surface == "table" else 0.03
        objs.append({"id": "surface", "primitive": "cylinder", "location": [0, 0, top / 2],
                     "scale": [3.2, 3.2, top], "color": SURFACES.get(surface, c.dark),
                     "material": "glossy" if surface in ("water", "ice") else "matte"})
        rest_z += top
    return {
        "environment": "studio", "lighting": "studio",
        "objects": objs,
        "animations": [
            {"target": subj["id"], "type": "move", "to": [0, 0, rest_z], "start": start, "end": round(start + fall, 2), "ease": "bounce"},
            {"target": subj["id"], "type": "rotate", "to": [35, 20, 90], "start": start, "end": round(start + fall, 2), "ease": "ease_out"},
        ],
        "camera": {"preset": "crane_down", "target": [0, 0, 0.6], "distance": 4.2, "lens": 40},
        "effects": ["motion_blur"],
    }


def _hue(hexcol):
    import colorsys
    r, g, b = (int(hexcol.lstrip("#")[i:i + 2], 16) / 255 for i in (0, 2, 4))
    h, l, sat = colorsys.rgb_to_hls(r, g, b)
    return h * 360, sat, l


def contrast_glow(accent, xray="#4FC3F7"):
    """Organ glow that stands out against the cyan x-ray body: keep the accent unless it is
    close to the body's hue or too pale, then use a warm coral."""
    h, sat, light = _hue(accent)
    xh = _hue(xray)[0]
    dist = min(abs(h - xh), 360 - abs(h - xh))
    return accent if dist > 50 and sat > 0.35 and 0.25 < light < 0.85 else "#FF6B57"


def t_xray_body(c):
    organ = str(c.p.get("organ", "stomach")).lower()
    if organ not in spec.ORGANS:
        import difflib
        near = difflib.get_close_matches(organ, list(spec.ORGANS), n=1, cutoff=0.4)
        c.notes.append(f"organ '{organ}' unknown; using '{near[0] if near else 'stomach'}'")
        organ = near[0] if near else "stomach"
    loc = list(spec.ORGANS[organ])
    s = spec.ORGAN_SIZE.get(organ, ORGAN_SCALE[organ])      # real scanned size when BodyParts3D is installed
    objs = [
        {"id": "body", "asset": "human_body_stylized", "location": [0, 0, 0], "scale": 2.0,
         "material": "xray", "color": "#4FC3F7"},
        {"id": organ, "asset": organ, "location": loc, "scale": s,
         "material": "organ_glow" if c.p.get("highlight") else "glow", "color": contrast_glow(c.accent)},
    ]
    anims = [
        {"target": organ, "type": "appear", "start": c.t(0.1), "end": c.t(0.4), "ease": "ease_out"},
        {"target": organ, "type": "scale", "to": round(s * 1.15, 3), "start": c.t(0.55), "end": c.D, "ease": "ease_in_out"},
    ]
    hl = c.p.get("highlight")
    if hl and str(hl).lower() != organ:
        # just in front of the organ's centre, still inside the body
        h = {"id": "highlight", "scale": round(max(0.08, s * 0.35), 3),
             "location": [round(loc[0] + 0.03, 3), round(loc[1] - 0.03, 3), round(loc[2] + 0.02, 3)]}
        if hl in c.lib:
            h["asset"] = hl
        else:
            h.update(primitive="sphere", color=color(c.p.get("color"), "#FFE24A"), material="glow")
        objs.append(h)
        anims += [
            {"target": "highlight", "type": "appear", "start": c.t(0.3), "end": c.t(0.5), "ease": "ease_out"},
            {"target": "highlight", "type": "shake", "amount": 0.015, "start": c.t(0.5), "end": c.D},
        ]
    return {
        "environment": "xray", "lighting": "xray", "objects": objs, "animations": anims,
        "camera": {"preset": "dolly_in", "target": organ, "distance": 2.4, "lens": 50},
        "effects": [],
    }


ROUTES = {   # route -> (organs shown, waypoints built from organ anchors in the x-ray body)
    "throat": ("esophagus", "stomach"),
    "stomach": ("esophagus", "stomach"),
    "intestine": ("stomach", "intestine"),
    "brain": ("heart", "brain"),
    "lungs": ("lungs",),
    "heart": ("heart",),
    "kidneys": ("kidneys", "bladder"),
}


def _route_points(route):
    O = spec.ORGANS
    if route in ("throat", "stomach"):
        e, st = O["esophagus"], O["stomach"]
        return [[0, 0.0, 0.73], [0, 0.01, 0.66], [e[0], e[1], e[2] + 0.08], [e[0], e[1], e[2] - 0.08],
                [st[0] * 0.6, st[1], st[2] + 0.06], list(st)]
    if route == "intestine":
        st, it = O["stomach"], O["intestine"]
        w, h = 0.11, 0.11
        pts = [list(st), [it[0] + w, it[1] - 0.02, it[2] + h]]
        for k in range(4):                                     # winding loops through the gut
            z = it[2] + h - (k + 1) * (2 * h / 4)
            pts.append([it[0] + (-w if k % 2 == 0 else w), it[1] - 0.02, z])
        return pts
    if route == "brain":
        hr, br = O["heart"], O["brain"]
        return [list(hr), [hr[0] * 0.5, 0.0, 0.55], [0.02, 0.02, 0.68], [0.0, 0.02, 0.76], list(br)]
    if route == "kidneys":
        k, b = O["kidneys"], O["bladder"]
        return [[k[0] + 0.08, k[1], k[2]], [k[0] + 0.05, k[1] - 0.02, (k[2] + b[2]) / 2], list(b)]
    a = O.get(route, O["heart"])
    return [[a[0] - 0.08, a[1] - 0.05, a[2] + 0.06], list(a), [a[0] + 0.08, a[1] - 0.05, a[2] - 0.06]]


def t_body_journey(c):
    """An object travelling a real anatomical route inside the x-ray body, past glowing see-through organs,
    camera following it: 'the gum slides down your throat into the stomach'."""
    route = str(c.p.get("route", "throat")).lower()
    route = {"esophagus": "throat", "gut": "intestine", "intestines": "intestine", "blood": "brain"}.get(route, route)
    if route not in ROUTES:
        c.notes.append(f"route '{route}' unknown; using throat")
        route = "throat"
    pts = [[round(v, 3) for v in p] for p in _route_points(route)]
    trav = c.subject(scale=0.11, location=pts[0], material="beacon", col="#FFE24A")   # readable, keeps its colour
    objs = [{"id": "body", "asset": "human_body_stylized", "location": [0, 0, 0], "scale": 2.0,
             "material": "xray", "color": "#4FC3F7"}]
    glow = contrast_glow(c.accent)
    for organ in ROUTES[route]:
        objs.append({"id": organ, "asset": organ, "location": list(spec.ORGANS[organ]),
                     "scale": spec.ORGAN_SIZE.get(organ, ORGAN_SCALE.get(organ, 0.2)),
                     "material": "organ_glow", "color": glow})
    objs.append(trav)
    c.p.pop("dist", None)                            # framing owns the distance in a body journey
    return {
        "environment": "xray", "lighting": "xray", "objects": objs,
        "animations": [
            {"target": trav["id"], "type": "follow_path", "points": pts, "start": c.t(0.05), "end": c.t(0.95), "ease": "ease_in_out"},
            {"target": trav["id"], "type": "spin", "degrees": 360, "start": 0, "end": c.D, "ease": "linear"},
        ],
        # close follow keeps the organs around the traveller in view; lock = no push-in past the context
        # follow the traveller, but frame the route organs so the path and its body context fill the frame
        "camera": {"preset": "follow", "target": trav["id"], "distance": 0.9, "lens": 40,
                   "frame": list(ROUTES[route])},
        "effects": ["motion_blur"],
    }


def t_journey_path(c):
    path = str(c.p.get("path", "default")).lower()
    path = PATH_ALIASES.get(path, path)
    points = PATHS.get(path, PATHS["default"])
    subj = c.subject(scale=0.36 if path == "intestine" else 0.4, location=points[0])
    tube = {"id": "tube", "primitive": "tube", "points": points, "radius": 0.2 if path == "intestine" else 0.36,
            "color": TUBE_COLOR.get(path, c.dark), "material": "glass"}
    return {
        "environment": f"gradient:{c.bg}", "lighting": "studio",
        "objects": [tube, subj],
        "animations": [
            {"target": subj["id"], "type": "follow_path", "points": points,
             "start": c.t(0.03), "end": c.t(0.97), "ease": "ease_in_out"},
            {"target": subj["id"], "type": "spin", "degrees": 360, "start": 0, "end": c.D, "ease": "linear"},
        ],
        # winding paths read better as a wide shot; straight ones with a follow cam
        "camera": ({"preset": "dolly_in", "target": [0, 0, 0], "distance": 6.0, "lens": 35}
                   if path == "intestine" else
                   {"preset": "follow", "target": subj["id"], "distance": 2.6, "lens": 40}),
        "effects": ["motion_blur"],
    }


def t_compare_split(c):
    a_name, b_name = str(c.p.get("a", "a")), str(c.p.get("b", "b"))

    def size(name, key):
        if key in c.p:
            return num(c.p[key], None)
        entry = c.lib.get(name)
        return float(entry["size_m"]) if entry and entry.get("size_m") else None

    sa, sb = size(a_name, "size_a"), size(b_name, "size_b")
    # an object without a known size (e.g. "gum" drawn as a sphere) is shown at its partner's size
    sa, sb = (sa or sb or 1.0), (sb or sa or 1.0)
    big = max(sa, sb, 1e-9)
    ua, ub = max(0.05, 1.0 * sa / big), max(0.05, 1.0 * sb / big)
    if min(sa, sb) / big < 0.04:
        c.notes.append(f"{a_name} vs {b_name}: size ratio is extreme; the smaller one is shown at the minimum visible size")
    def side(name, suffix):
        q = {k: v for k, v in c.p.items() if k not in ("shape", "color", "asset")}
        q["obj"] = name
        for key in ("shape", "color", "asset"):
            if key + suffix in c.p:
                q[key] = c.p[key + suffix]
        return q

    pa, pb = side(a_name, "_a"), side(b_name, "_b")
    ca = Ctx((c.bg, c.accent, c.dark), c.lib, c.D, pa)
    cb = Ctx((c.bg, c.accent, c.dark), c.lib, c.D, pb)
    oa = ca.subject(col=c.accent, scale=round(ua, 3), location=(-0.6, 0, round(ua / 2, 3)), oid="a")
    ob = cb.subject(col=c.dark, scale=round(ub, 3), location=(0.6, 0, round(ub / 2, 3)), oid="b")
    c.notes += ca.notes + cb.notes
    la = str(c.p.get("label_a", a_name.replace("_", " ")))
    lb = str(c.p.get("label_b", b_name.replace("_", " ")))
    objs = [oa, ob,
            {"id": "label_a", "primitive": "text", "text": la, "location": [-0.6, -0.65, 0.16],
             "scale": 0.3, "color": c.dark, "material": "matte"},
            {"id": "label_b", "primitive": "text", "text": lb, "location": [0.6, -0.65, 0.16],
             "scale": 0.3, "color": c.dark, "material": "matte"}]
    half = c.t(0.45)
    return {
        "environment": "studio", "lighting": "studio", "objects": objs,
        "animations": [
            {"target": "a", "type": "appear", "start": 0.0, "end": c.t(0.2), "ease": "ease_out"},
            {"target": "label_a", "type": "appear", "start": c.t(0.1), "end": c.t(0.3), "ease": "ease_out"},
            {"target": "b", "type": "appear", "start": half, "end": round(half + c.t(0.2), 2), "ease": "ease_out"},
            {"target": "label_b", "type": "appear", "start": round(half + c.t(0.1), 2), "end": round(half + c.t(0.3), 2), "ease": "ease_out"},
        ],
        "camera": {"preset": "dolly_out", "target": [0, 0, 0.4], "distance": 2.9, "lens": 30},
        "effects": [],
    }


def t_explode_parts(c):
    p = dict(c.p); p.setdefault("obj", p.get("asset", "human_body_stylized"))
    cc = Ctx((c.bg, c.accent, c.dark), c.lib, c.D, p)
    subj = cc.subject(scale=1.5, location=(0, 0, 0))
    c.notes += cc.notes
    return {
        "environment": f"gradient:{c.bg}", "lighting": "dramatic", "objects": [subj],
        "animations": [
            {"target": subj["id"], "type": "explode", "amount": 0.9, "start": c.t(0.3), "end": c.t(0.85), "ease": "anticipate"},
            {"target": subj["id"], "type": "spin", "degrees": 40, "start": 0, "end": c.D, "ease": "linear"},
        ],
        "camera": {"preset": "orbit", "target": subj["id"], "distance": 4.2, "lens": 45},
        "effects": ["depth_of_field"],
    }


def t_scale_up(c):
    s0 = max(0.05, num(c.p.get("from"), 0.3))
    s1 = max(s0, min(30.0, num(c.p.get("to"), 4.0)))
    env = str(c.p.get("env", "studio")).lower()
    subj = c.subject(scale=s0, location=(0, 0, s0 / 2))
    objs = [subj]
    environment, lighting = "studio", "studio"
    if env == "city":
        environment = f"gradient:{c.bg}"
        objs.append({"id": "ground", "primitive": "plane", "location": [0, 0, 0], "scale": 80,
                     "color": "#8A8F98", "material": "matte"})
        for i, (x, y, h) in enumerate([(-2.2, 3, 3.5), (2.4, 3.5, 4.5), (-3.5, 6, 6), (3.8, 7, 5),
                                       (0.5, 9, 7), (-1.2, 5.5, 2.5)]):
            objs.append({"id": f"bldg{i}", "asset": "building", "location": [x, y, h / 2], "scale": h})
    elif env == "space":
        environment, lighting = "void", "night"
        for i in range(10):
            ang = i * 2.4
            objs.append({"id": f"star{i}", "primitive": "sphere", "color": "#FFFFFF", "material": "glow",
                         "location": [round(6 * math.cos(ang), 2), round(8 + 3 * math.sin(ang * 1.7), 2), round(4 * math.sin(ang), 2)],
                         "scale": 0.06})
    else:
        objs.append({"id": "person", "asset": "human_body_stylized", "location": [0.9, 0.3, 0.25], "scale": 0.5,
                     "material": "matte", "color": c.dark})
    return {
        "environment": environment, "lighting": lighting, "objects": objs,
        "animations": [
            {"target": subj["id"], "type": "scale", "to": s1, "start": c.t(0.15), "end": c.t(0.95), "ease": "anticipate"},
            {"target": subj["id"], "type": "move", "to": [0, 0, round(s1 / 2, 3)], "start": c.t(0.15), "end": c.t(0.95), "ease": "ease_in_out"},
        ],
        "camera": {"preset": "dolly_out", "target": subj["id"], "distance": round(max(3.5, s1 * 1.5), 2), "lens": 35},
        "effects": [],
    }


def t_orbit_reveal(c):
    subj = c.subject(scale=1.1, location=(0, 0, 0.75))
    return {
        "environment": f"gradient:{c.bg}", "lighting": "dramatic",
        "objects": [subj, {"id": "pedestal", "primitive": "cylinder", "location": [0, 0, 0.1],
                           "scale": [1.0, 1.0, 0.2], "color": c.dark, "material": "glossy"}],
        "animations": [
            {"target": subj["id"], "type": "move", "to": [0, 0, 0.85], "start": 0, "end": c.D, "ease": "ease_in_out"},
        ],
        "camera": {"preset": "orbit", "target": subj["id"], "distance": 6.4, "lens": 85},
        "effects": ["depth_of_field"],
    }


def t_custom(c):
    scene = c.p.get("_json") or {}
    if "anim" in scene and "animations" not in scene:
        scene["animations"] = scene.pop("anim")
    if "cam" in scene and "camera" not in scene:
        scene["camera"] = scene.pop("cam")
    if isinstance(scene.get("camera"), str):
        scene["camera"] = {"preset": scene["camera"]}
    scene.setdefault("environment", f"gradient:{c.bg}")
    scene.setdefault("lighting", "studio")
    scene.setdefault("objects", [])
    scene.setdefault("animations", [])
    scene.setdefault("camera", {"preset": "dolly_in"})
    scene.setdefault("effects", [])
    return scene


TEMPLATES = {
    "hook_closeup": t_hook_closeup, "object_fall": t_object_fall, "xray_body": t_xray_body,
    "journey_path": t_journey_path, "compare_split": t_compare_split,
    "explode_parts": t_explode_parts, "scale_up": t_scale_up, "orbit_reveal": t_orbit_reveal,
    "body_journey": t_body_journey,
    "custom": t_custom,
}


def apply_overrides(scene, p, prev_preset):
    cam = scene.setdefault("camera", {})
    if "cam" in p:
        cam["preset"] = p["cam"]
    elif cam.get("preset") == prev_preset:
        cam["preset"] = spec.CAMERA_ALTERNATE.get(prev_preset, "dolly_in")
    if "dist" in p:
        cam["distance"] = num(p["dist"], cam.get("distance", 4))
    if "lens" in p:
        cam["lens"] = num(p["lens"], cam.get("lens", 40))
    if "env" in p and p.get("_template") != "scale_up":
        e = str(p["env"])
        scene["environment"] = ("gradient:" + color(e[5:], "#F2E8DC")) if e.startswith("grad:") else e
    if "light" in p:
        scene["lighting"] = p["light"]
    if "fx" in p:
        scene["effects"] = [f.strip() for f in str(p["fx"]).split(",") if f.strip()]


# --- parsing -------------------------------------------------------------------

def parse_params(text):
    text = text.strip()
    if not text:
        return "", {}
    head, _, rest = text.partition(" ")
    template = head.strip().lower()
    params = {"_template": template}
    rest = rest.strip()
    if template == "custom":
        try:
            params["_json"] = json.loads(rest) if rest else {}
        except json.JSONDecodeError as e:
            params["_error"] = f"custom JSON does not parse: {e.msg} at column {e.colno}"
        return template, params
    try:
        tokens = shlex.split(rest)
    except ValueError:
        tokens = rest.split()
    for tok in tokens:
        if "=" in tok:
            k, v = tok.split("=", 1)
            params[k.strip().lower()] = v.strip()
    return template, params


def parse_reel_txt(text, library=None):
    library = library if library is not None else spec.load_library()
    reel = {"title": "", "voice": {"engine": "kokoro", "voice": "am_michael", "speed": 1.0},
            "style": {"palette": list(DEFAULT_PALETTE), "look": "clean stylised 3D, soft studio light"},
            "shots": [], "fact_check": []}
    notes, errors = [], []
    prev_preset = None
    for lineno, raw in enumerate(text.splitlines(), 1):
        line = raw.strip().strip("`")
        if not line or line.startswith("#"):
            continue
        key, _, rest = line.partition(" ")
        ukey = key.upper()
        if ukey == "TITLE":
            reel["title"] = rest.strip()
        elif ukey == "VOICE":
            toks = rest.split()
            if toks and toks[0].lower() in ("kokoro", "chatterbox", "say"):
                reel["voice"]["engine"] = toks.pop(0).lower()
            if toks:
                reel["voice"]["voice"] = toks[0]
            if len(toks) > 1:
                reel["voice"]["speed"] = num(toks[1], 1.0)
        elif ukey == "STYLE":
            pal = reel["style"]["palette"]
            for tok in rest.split():
                k, _, v = tok.partition(":")
                k = k.lower()
                if k in ("grad", "bg", "background"):
                    pal[0] = color(v, pal[0])
                elif k == "accent":
                    pal[1] = color(v, pal[1])
                elif k == "dark":
                    pal[2] = color(v, pal[2])
        elif ukey == "SOUND":
            reel["sound"] = rest.strip()
        elif ukey == "FACT":
            reel["fact_check"].append(rest.strip())
        elif re.match(r"^\d+\s*\|", line):
            parts = [p.strip() for p in line.split("|", 2)]
            if len(parts) < 3:
                errors.append(f"line {lineno}: shot needs 'N | narration | template ...'")
                continue
            sid, narration, tpl = int(parts[0]), parts[1], parts[2]
            intent = ""
            m_show = re.search(r"\|\s*SHOW:\s*(.+)$", tpl)          # optional 4th field: what the viewer must see
            if m_show:
                intent = m_show.group(1).strip()
                tpl = tpl[:m_show.start()].strip()
            template, params = parse_params(tpl)
            if "_error" in params:
                errors.append(f"shot {sid}: {params['_error']}")
                continue
            if template not in TEMPLATES:
                import difflib
                near = difflib.get_close_matches(template, list(TEMPLATES), n=1, cutoff=0.5)
                if near:
                    notes.append(f"shot {sid}: template '{template}' -> '{near[0]}'")
                    template = near[0]
                else:
                    errors.append(f"shot {sid}: unknown template '{template}' (have: {', '.join(TEMPLATES)})")
                    continue
            D = est_duration(narration)
            ctx = Ctx(reel["style"]["palette"], library, D, params)
            scene = TEMPLATES[template](ctx)
            apply_overrides(scene, params, prev_preset)
            prev_preset = scene["camera"].get("preset")
            notes += [f"shot {sid}: {n}" for n in ctx.notes]
            reel["shots"].append({
                "id": sid, "narration": narration, "template": template, "intent": intent,
                "captions": caption_groups(narration), "duration_est": D, "scene": scene,
            })
        else:
            notes.append(f"line {lineno} ignored: {line[:60]}")
    if not reel["title"]:
        reel["title"] = reel["shots"][0]["narration"] if reel["shots"] else "Untitled"
    return reel, notes, errors


def _shot_no(line):
    m = re.match(r"^(\d+)\s*\|", line.strip())
    return int(m.group(1)) if m else None


def merge_lines(lines, fix):
    """Merge changed lines into reel.txt lines. Returns (new_lines, number_changed).

    Shot lines replace the shot with the same number (or are added);
    TITLE/VOICE/STYLE/SOUND replace those lines; FACT lines are added if new.
    """
    lines = list(lines)
    changed = 0
    for new in fix:
        new = new.strip().strip("`")
        if not new or new.startswith("#"):
            continue
        n = _shot_no(new)
        key = new.split(" ", 1)[0].upper()
        if n is not None:
            idx = [i for i, ln in enumerate(lines) if _shot_no(ln) == n]
            if idx:
                lines[idx[0]] = new
            else:
                after = [i for i, ln in enumerate(lines) if _shot_no(ln) is not None and _shot_no(ln) < n]
                lines.insert(after[-1] + 1 if after else len(lines), new)
            changed += 1
        elif key in ("TITLE", "VOICE", "STYLE", "SOUND"):
            idx = [i for i, ln in enumerate(lines) if ln.split(" ", 1)[0].upper() == key]
            if idx:
                lines[idx[0]] = new
            else:
                lines.insert(0, new)
            changed += 1
        elif key == "FACT" and new not in lines:
            lines.append(new)
            changed += 1
    return lines, changed


def apply_fix(job_dir, quiet=False):
    """Merge Claude's changed lines (jobs/<name>/fix.txt) into reel.txt.

    The previous reel.txt is kept as reel.txt.bak and fix.txt is renamed fix.applied.txt.
    """
    fix_path = os.path.join(job_dir, "fix.txt")
    src = os.path.join(job_dir, "reel.txt")
    if not os.path.exists(fix_path):
        return False
    with open(fix_path, encoding="utf-8") as f:
        fix = [ln for ln in f if not ln.strip().startswith("```")]
    with open(src, encoding="utf-8") as f:
        lines = [ln.rstrip("\n") for ln in f]
    lines, changed = merge_lines(lines, fix)
    shutil.copyfile(src, src + ".bak")
    with open(src, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    os.replace(fix_path, os.path.join(job_dir, "fix.applied.txt"))
    if not quiet:
        print(f"  merged {changed} line(s) from fix.txt into reel.txt")
    return True


def expand_job(job_dir, quiet=False):
    src = os.path.join(job_dir, "reel.txt")
    with open(src, encoding="utf-8") as f:
        reel, notes, errors = parse_reel_txt(f.read())
    if not quiet:
        for n in notes:
            print("  note:", n)
    if errors:
        print("Fix these:")
        for e in errors:
            print("-", e)
        return None
    # every reel.json goes through the validator (aliases, ids, ranges): kit never sees an unchecked scene
    from validate import validate
    reel, fixes, _warn, verr = validate(reel)
    if verr:
        print("Fix these:")
        for e in verr:
            print("-", e)
        return None
    out = os.path.join(job_dir, "reel.json")
    with open(out, "w", encoding="utf-8") as f:
        json.dump(reel, f, indent=2)
    if not quiet:
        print(f"  expanded {len(reel['shots'])} shots -> {out}")
    return reel


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print(__doc__)
        sys.exit(2)
    sys.exit(0 if expand_job(sys.argv[1]) else 1)
