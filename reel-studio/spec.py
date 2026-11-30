"""Shared scene-kit vocabulary.

Imported by expand.py, validate.py and kit.py (inside Blender), so it must
stay plain Python with no third-party imports.
"""

import json
import os

ROOT = os.path.dirname(os.path.abspath(__file__))
LIBRARY_PATH = os.path.join(ROOT, "assets", "library.json")

# --- render -----------------------------------------------------------------
# Final quality never drops below Blender's own EEVEE defaults (64 samples, full-res raytracing).
# Final = Cycles path tracing (adaptive up to 256 samples + OpenImageDenoise). EEVEE values are kept for preview.
FINAL = {"width": 1080, "height": 1920, "fps": 24, "engine": "CYCLES", "cycles_samples": 256,
         "samples": 64, "rt_scale": "1"}
PREVIEW = {"width": 540, "height": 960, "fps": 12, "engine": "EEVEE", "samples": 12, "rt_scale": "2"}   # quick check
FADE = 0.3            # seconds of cross-fade between shots
BREATH = 0.25         # seconds of silence added after each narration line
MIN_SHOT = 1.5        # shortest allowed shot, seconds

# --- script rules -------------------------------------------------------------
SHOTS_MIN, SHOTS_MAX = 4, 8
WORDS_MIN, WORDS_MAX = 50, 110
WORDS_PER_SEC = 2.5

# --- scene kit ----------------------------------------------------------------
ENVIRONMENTS = ["studio", "gradient", "hdri", "void", "xray"]
PRIMITIVES = ["sphere", "cube", "cylinder", "cone", "torus", "plane", "text",
              "tube", "capsule"]
MATERIALS = ["matte", "glossy", "glass", "glow", "skin", "metal", "xray", "organ_glow", "beacon"]
ANIMATIONS = ["move", "rotate", "scale", "appear", "vanish", "shake",
              "follow_path", "play_action", "explode", "spin"]
CAMERA_PRESETS = ["static", "dolly_in", "dolly_out", "orbit", "crane_up",
                  "crane_down", "pan_left", "pan_right", "push_shake",
                  "follow", "top_down", "crash_zoom"]
LIGHTING = ["studio", "dramatic", "sunset", "night", "clinical", "xray"]
EFFECTS = ["depth_of_field", "motion_blur", "slow_motion"]
EASES = ["linear", "ease_in", "ease_out", "ease_in_out", "bounce", "anticipate"]

# Preset to use when the same preset would appear twice in a row.
CAMERA_ALTERNATE = {
    "static": "dolly_in", "dolly_in": "orbit", "dolly_out": "crane_up",
    "orbit": "dolly_in", "crane_up": "dolly_out", "crane_down": "orbit",
    "pan_left": "pan_right", "pan_right": "pan_left", "push_shake": "orbit",
    "follow": "dolly_out", "top_down": "crane_down", "crash_zoom": "orbit",
}

# Organ centres inside human_body_stylized (Blender Studio base mesh) placed at the origin with
# scale 2 (2 units tall, z -1..1). Measured from the mesh: neck z 0.67, crotch z -0.23 (torso 0.90),
# chest depth y -0.11..0.16. Positions follow standard anatomical ratios down the torso.
# +x is the viewer's right (the character's left); -y is towards the camera.
ORGANS = {
    "brain":     (0.0, 0.01, 0.885),
    "esophagus": (0.0, 0.04, 0.56),
    "lungs":     (0.0, 0.03, 0.43),
    "heart":     (0.04, -0.02, 0.38),
    "liver":     (-0.07, 0.0, 0.265),
    "stomach":   (0.07, -0.01, 0.25),
    "kidneys":   (0.0, 0.07, 0.175),
    "intestine": (0.0, -0.01, 0.04),
    "bladder":   (0.0, 0.0, -0.16),
}


# Landmarks of human_body_stylized at scale 2 (measured from the mesh): floor, crotch, chin/neck, crown;
# chest half-width and depth centre; head half-width.
BODY = {"floor": -1.0, "crotch": -0.23, "chin": 0.67, "top": 1.0, "chest_half": 0.247, "chest_y": 0.027,
        "head_half": 0.152, "head_y": 0.01}
HEAD_ORGANS = {"brain", "skull"}


def _anatomy_anchors():
    """Map real BodyParts3D organ positions/sizes (mm, one adult male) into the stylised body by landmarks,
    piecewise, so organs land in the right region even though the stylised proportions differ."""
    path = os.path.join(ROOT, "assets", "anatomy.json")
    try:
        with open(path) as f:
            a = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}, {}
    L = a["landmarks"]
    src = [L["floor"], L["crotch"], L["chin"], L["top"]]
    dst = [BODY["floor"], BODY["crotch"], BODY["chin"], BODY["top"]]

    def zmap(z):
        for i in range(3):
            if z <= src[i + 1] or i == 2:
                k = (dst[i + 1] - dst[i]) / (src[i + 1] - src[i])
                return dst[i] + (z - src[i]) * k, k
    anchors, sizes = {}, {}
    for name, o in a["organs"].items():
        cx, cy, cz = o["center"]
        z, kz = zmap(cz)
        if name in HEAD_ORGANS:
            kx = BODY["head_half"] / L["skull_half_width"]
            x, y = cx * kx, (cy - L["skull_y_center"]) * kx + BODY["head_y"]
        else:
            kx = BODY["chest_half"] / L["rib_half_width"]
            x, y = cx * kx, (cy - L["rib_y_center"]) * kx + BODY["chest_y"]
        anchors[name] = (round(x, 3), round(y, 3), round(z, 3))
        # kit scale = largest side. Head organs follow head width only (the stylised head is wide but short)
        k = kx if name in HEAD_ORGANS else (kx + kz) / 2
        size = max(o["size"]) * k
        if name in HEAD_ORGANS:                      # the stylised head is wide but short: stay inside it
            size = min(size, 0.8 * (BODY["top"] - BODY["chin"]))
        sizes[name] = round(size, 3)
    return anchors, sizes


_A, ORGAN_SIZE = _anatomy_anchors()
ORGANS.update({k: v for k, v in _A.items() if k in ORGANS})


def load_library(path=LIBRARY_PATH):
    """Return {name: entry} for every asset in assets/library.json."""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return {}
    items = data.get("assets", data) if isinstance(data, dict) else data
    return {a["name"]: a for a in items if isinstance(a, dict) and "name" in a}
