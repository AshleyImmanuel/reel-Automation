"""Scene kit: builds and renders ONE shot of reel.json inside Blender.

Run by run.py, headless:
    blender -b --factory-startup -noaudio -P kit.py -- \
        --job jobs/<name> --shot 3 --duration 4.5 --speak 4.2 --out <frames dir> [--preview]

--duration  rendered length in seconds (narration length + cross-fade tail)
--speak     narration length; animation times are scaled to it
Writes PNG frames f_0001.png ... into --out. run.py encodes them to MP4.

Conventions
  * Every object's "scale" is its size in scene units (largest side), because
    every primitive and asset is normalised to 1 unit and centred on its
    bounding box. "text" scale is the letter height instead.
  * The camera looks along +Y from the -Y side; +Z is up.
  * All motion is evaluated here in Python and baked to one keyframe per
    frame, so easing, overlapping animations and camera moves are exact and
    do not depend on Blender's animation API version.
"""

import argparse
import json
import math
import os
import random
import sys

import bpy
import mathutils
from mathutils import Euler, Quaternion, Vector

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import spec  # noqa: E402

# Bump when a change alters how shots LOOK. run.render_hash uses this (not the file's mtime), so
# non-visual edits (resume, logging, device selection) no longer re-render finished Cycles shots.
KIT_VERSION = 1


# =============================================================================
# small utilities
# =============================================================================

def hex_lin(h, alpha=1.0):
    """'#RRGGBB' (sRGB) -> linear RGBA tuple for Blender."""
    h = (h or "#CCCCCC").lstrip("#")
    out = []
    for i in (0, 2, 4):
        c = int(h[i:i + 2], 16) / 255
        out.append(c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4)
    return (*out, alpha)


def mix(a, b, t):
    return tuple(x + (y - x) * t for x, y in zip(a, b))


def lerp(a, b, t):
    return a + (b - a) * t


def lerpv(a, b, t):
    return Vector([lerp(x, y, t) for x, y in zip(a, b)])


def clamp01(x):
    return max(0.0, min(1.0, x))


def back_out(p, s=1.70158):
    p -= 1
    return p * p * ((s + 1) * p + s) + 1


def back_in_out(p, s=1.2):
    s *= 1.525
    if p < 0.5:
        return ((2 * p) ** 2 * ((s + 1) * 2 * p - s)) / 2
    return ((2 * p - 2) ** 2 * ((s + 1) * (p * 2 - 2) + s) + 2) / 2


def bounce_out(p):
    n1, d1 = 7.5625, 2.75
    if p < 1 / d1:
        return n1 * p * p
    if p < 2 / d1:
        p -= 1.5 / d1
        return n1 * p * p + 0.75
    if p < 2.5 / d1:
        p -= 2.25 / d1
        return n1 * p * p + 0.9375
    p -= 2.625 / d1
    return n1 * p * p + 0.984375


EASE = {
    "linear": lambda p: p,
    "ease_in": lambda p: p ** 3,
    "ease_out": lambda p: 1 - (1 - p) ** 3,
    "ease_in_out": lambda p: 4 * p ** 3 if p < 0.5 else 1 - (-2 * p + 2) ** 3 / 2,
    "bounce": bounce_out,
    # anticipation: small wind-up against the move, small overshoot on arrival (animation principles)
    "anticipate": lambda p: back_in_out(p),
}


def smooth_noise(t, seed):
    """Cheap smooth pseudo-noise in [-1, 1]."""
    return (math.sin(t * 13.7 + seed) * 0.5 + math.sin(t * 23.3 + seed * 2.1) * 0.3
            + math.sin(t * 41.9 + seed * 3.7) * 0.2)


def catmull_rom(points, samples_per_seg=24):
    """Smooth polyline through points (list of 3-lists)."""
    pts = [Vector(p) for p in points]
    if len(pts) < 2:
        return pts
    pts = [pts[0] + (pts[0] - pts[1])] + pts + [pts[-1] + (pts[-1] - pts[-2])]
    out = []
    for i in range(1, len(pts) - 2):
        p0, p1, p2, p3 = pts[i - 1], pts[i], pts[i + 1], pts[i + 2]
        for s in range(samples_per_seg):
            t = s / samples_per_seg
            t2, t3 = t * t, t * t * t
            out.append(0.5 * ((2 * p1) + (-p0 + p2) * t + (2 * p0 - 5 * p1 + 4 * p2 - p3) * t2
                              + (-p0 + 3 * p1 - 3 * p2 + p3) * t3))
    out.append(pts[-2])
    return out


class Path:
    """Arc-length parameterised smooth path."""

    def __init__(self, points):
        self.pts = catmull_rom(points)
        self.cum = [0.0]
        for a, b in zip(self.pts, self.pts[1:]):
            self.cum.append(self.cum[-1] + (b - a).length)

    def at(self, p):
        total = self.cum[-1]
        if total <= 0:
            return self.pts[0].copy()
        d = clamp01(p) * total
        lo, hi = 0, len(self.cum) - 1
        while hi - lo > 1:
            mid = (lo + hi) // 2
            if self.cum[mid] < d:
                lo = mid
            else:
                hi = mid
        seg = self.cum[hi] - self.cum[lo]
        f = (d - self.cum[lo]) / seg if seg > 0 else 0
        return self.pts[lo].lerp(self.pts[hi], f)


# =============================================================================
# materials
# =============================================================================

def set_in(node, names, value):
    for n in names if isinstance(names, (list, tuple)) else [names]:
        if n in node.inputs:
            try:
                node.inputs[n].default_value = value
                return True
            except (TypeError, ValueError):
                pass
    return False


def blended(mat):
    if hasattr(mat, "surface_render_method"):
        mat.surface_render_method = "BLENDED"
    elif hasattr(mat, "blend_method"):
        mat.blend_method = "BLEND"
    if hasattr(mat, "use_backface_culling"):
        mat.use_backface_culling = False
    if hasattr(mat, "show_transparent_back"):
        mat.show_transparent_back = False


_mat_cache = {}
TEX_DIR = os.path.join(spec.ROOT, "assets", "textures")


def _noise(nt, scale, detail=4.0, coord="Object"):
    tc = nt.nodes.new("ShaderNodeTexCoord")
    nz = nt.nodes.new("ShaderNodeTexNoise")
    nz.inputs["Scale"].default_value = scale
    nz.inputs["Detail"].default_value = detail
    nt.links.new(tc.outputs[coord], nz.inputs["Vector"])
    return nz


def _bump(nt, bsdf, height_socket, strength):
    bp = nt.nodes.new("ShaderNodeBump")
    bp.inputs["Strength"].default_value = strength
    nt.links.new(height_socket, bp.inputs["Height"])
    nt.links.new(bp.outputs["Normal"], bsdf.inputs["Normal"])


def _color_var(nt, bsdf, col, amount, scale):
    """Subtle colour variation so surfaces don't look like flat plastic."""
    nz = _noise(nt, scale, 3.0)
    ramp = nt.nodes.new("ShaderNodeValToRGB")
    ramp.color_ramp.elements[0].color = mix(col, (0, 0, 0, 1), amount)
    ramp.color_ramp.elements[1].color = mix(col, (1, 1, 1, 1), amount * 0.6)
    ramp.color_ramp.elements[0].position = 0.3
    ramp.color_ramp.elements[1].position = 0.7
    nt.links.new(nz.outputs["Fac"], ramp.inputs["Fac"])
    nt.links.new(ramp.outputs["Color"], bsdf.inputs["Base Color"])
    return nz


def _fresnel_glow(nt, out, col, strength, blend, fill=0.0):
    """Transparent surface whose edges glow: x-ray bodies, atmospheres."""
    lw = nt.nodes.new("ShaderNodeLayerWeight")
    lw.inputs["Blend"].default_value = blend
    ramp = nt.nodes.new("ShaderNodeValToRGB")
    ramp.color_ramp.elements[0].position = 0.0
    ramp.color_ramp.elements[0].color = (fill, fill, fill, 1)
    ramp.color_ramp.elements[1].position = 0.9
    em = nt.nodes.new("ShaderNodeEmission")
    em.inputs["Color"].default_value = col
    em.inputs["Strength"].default_value = strength
    tr = nt.nodes.new("ShaderNodeBsdfTransparent")
    mx = nt.nodes.new("ShaderNodeMixShader")
    nt.links.new(lw.outputs["Facing"], ramp.inputs["Fac"])
    nt.links.new(ramp.outputs["Color"], mx.inputs[0])
    nt.links.new(tr.outputs[0], mx.inputs[1])
    nt.links.new(em.outputs[0], mx.inputs[2])
    nt.links.new(mx.outputs[0], out.inputs["Surface"])


def make_material(hexcol, kind="matte"):
    """kinds: matte glossy metal skin glow glass xray (Claude can use these) and
    organic floor atmo (used by built-in assets and the kit)."""
    key = (hexcol, kind)
    if key in _mat_cache:
        return _mat_cache[key]
    mat = bpy.data.materials.new(f"{kind}_{hexcol}")
    mat.use_nodes = True
    nt = mat.node_tree
    bsdf = next((n for n in nt.nodes if n.type == "BSDF_PRINCIPLED"), None)
    out = next(n for n in nt.nodes if n.type == "OUTPUT_MATERIAL")
    col = hex_lin(hexcol)
    mat.diffuse_color = col

    if kind in ("xray", "atmo"):
        for n in list(nt.nodes):
            if n.name != out.name:
                nt.nodes.remove(n)
        if kind == "xray":
            _fresnel_glow(nt, out, col, 4.0, 0.4, fill=0.04)
        else:
            _fresnel_glow(nt, out, col, 2.5, 0.25)
        blended(mat)
        _mat_cache[key] = mat
        return mat

    set_in(bsdf, "Base Color", col)
    set_in(bsdf, ["Specular IOR Level", "Specular"], 0.5)
    if kind == "matte":
        set_in(bsdf, "Roughness", 0.62)
        n = _color_var(nt, bsdf, col, 0.06, 4.0)
        _bump(nt, bsdf, _noise(nt, 70.0).outputs["Fac"], 0.025)
    elif kind == "floor":
        # studio backdrop: mostly self-lit so it keeps the palette colour under any light rig,
        # with a little diffuse so contact shadows and soft gradients still read
        set_in(bsdf, "Base Color", mix(col, (0, 0, 0, 1), 0.86))
        set_in(bsdf, "Roughness", 0.5)
        set_in(bsdf, ["Specular IOR Level", "Specular"], 0.2)
        set_in(bsdf, ["Emission Color", "Emission"], col)
        set_in(bsdf, "Emission Strength", 0.66)
    elif kind == "glossy":
        set_in(bsdf, "Roughness", 0.16)
        set_in(bsdf, ["Coat Weight", "Clearcoat"], 0.6)
        set_in(bsdf, "Coat Roughness", 0.05)
        _bump(nt, bsdf, _noise(nt, 90.0).outputs["Fac"], 0.008)
    elif kind == "metal":
        set_in(bsdf, "Metallic", 1.0)
        rough = _noise(nt, 12.0, 6.0)
        mr = nt.nodes.new("ShaderNodeMapRange")
        mr.inputs["To Min"].default_value = 0.12
        mr.inputs["To Max"].default_value = 0.38
        nt.links.new(rough.outputs["Fac"], mr.inputs["Value"])
        nt.links.new(mr.outputs["Result"], bsdf.inputs["Roughness"])
        _bump(nt, bsdf, _noise(nt, 120.0).outputs["Fac"], 0.015)
    elif kind in ("skin", "organic"):
        organic = kind == "organic"
        set_in(bsdf, "Roughness", 0.38 if organic else 0.5)
        set_in(bsdf, ["Subsurface Weight", "Subsurface"], 0.55 if organic else 0.35)
        set_in(bsdf, "Subsurface Radius", (1.0, 0.35, 0.2))
        set_in(bsdf, "Subsurface Scale", 0.06)
        set_in(bsdf, ["Coat Weight", "Clearcoat"], 0.35 if organic else 0.0)
        set_in(bsdf, "Coat Roughness", 0.18)
        set_in(bsdf, "Sheen Weight", 0.15)
        _color_var(nt, bsdf, col, 0.18 if organic else 0.08, 7.0)
        _bump(nt, bsdf, _noise(nt, 30.0 if organic else 60.0, 6.0).outputs["Fac"], 0.12 if organic else 0.03)
    elif kind == "beacon":
        # story object that must read at a glance: its own colour, lit from within, never washed to white
        set_in(bsdf, "Roughness", 0.25)
        set_in(bsdf, ["Coat Weight", "Clearcoat"], 0.5)
        set_in(bsdf, ["Emission Color", "Emission"], col)
        set_in(bsdf, "Emission Strength", 1.1)
    elif kind == "organ_glow":
        # see-through glowing organ: whatever travels inside it stays visible
        set_in(bsdf, "Roughness", 0.3)
        set_in(bsdf, ["Emission Color", "Emission"], col)
        set_in(bsdf, "Emission Strength", 1.4)
        set_in(bsdf, "Alpha", 0.32)
        set_in(bsdf, ["Coat Weight", "Clearcoat"], 0.4)
        blended(mat)
    elif kind == "dust":
        set_in(bsdf, "Base Color", (0, 0, 0, 1))
        set_in(bsdf, ["Emission Color", "Emission"], col)
        set_in(bsdf, "Emission Strength", 0.9)
    elif kind == "glow":
        set_in(bsdf, "Roughness", 0.3)
        set_in(bsdf, ["Emission Color", "Emission"], col)
        set_in(bsdf, "Emission Strength", 3.0)    # hot enough to bloom, low enough to keep its colour
    elif kind == "glass":
        set_in(bsdf, "Roughness", 0.03)
        set_in(bsdf, "IOR", 1.45)
        set_in(bsdf, ["Transmission Weight", "Transmission"], 1.0)
        set_in(bsdf, ["Coat Weight", "Clearcoat"], 0.3)
        set_in(bsdf, "Alpha", 0.55)
        blended(mat)
        if hasattr(mat, "use_raytrace_refraction"):
            mat.use_raytrace_refraction = True
    _mat_cache[key] = mat
    return mat


def image_material(path, roughness=0.5, bump=0.0, name=None):
    """Principled material driven by an image (equirectangular on a UV sphere)."""
    key = ("img", path, roughness, bump)
    if key in _mat_cache:
        return _mat_cache[key]
    mat = bpy.data.materials.new(name or os.path.basename(path))
    mat.use_nodes = True
    nt = mat.node_tree
    bsdf = next(n for n in nt.nodes if n.type == "BSDF_PRINCIPLED")
    tex = nt.nodes.new("ShaderNodeTexImage")
    tex.image = bpy.data.images.load(path, check_existing=True)
    nt.links.new(tex.outputs["Color"], bsdf.inputs["Base Color"])
    set_in(bsdf, "Roughness", roughness)
    if bump:
        _bump(nt, bsdf, tex.outputs["Color"], bump)
    _mat_cache[key] = mat
    return mat


def assign(obj, mat):
    if obj.type in ("MESH", "CURVE", "FONT", "SURFACE", "META"):
        obj.data.materials.clear()
        obj.data.materials.append(mat)


# =============================================================================
# geometry builders (all create objects linked to the scene collection)
# =============================================================================

def link(obj):
    bpy.context.scene.collection.objects.link(obj)
    return obj


def empty(name):
    e = bpy.data.objects.new(name, None)
    e.empty_display_size = 0.2
    return link(e)


def smooth(obj):
    if obj.type == "MESH":
        for p in obj.data.polygons:
            p.use_smooth = True


def _op_new(op, **kw):
    """Run a primitive_add operator and return the object it created."""
    op(**kw)
    obj = bpy.context.active_object
    return obj


def mesh_prim(kind, name, size=(1, 1, 1), loc=(0, 0, 0), rot=(0, 0, 0), color="#CCCCCC",
              mat="matte", parent=None, segments=48):
    """Primitive with the given bounding-box size (units)."""
    m = bpy.ops.mesh
    if kind == "sphere":
        obj = _op_new(m.primitive_uv_sphere_add, segments=segments, ring_count=segments // 2, radius=0.5)
    elif kind == "ico":
        obj = _op_new(m.primitive_ico_sphere_add, subdivisions=1, radius=0.5)
    elif kind == "cube":
        obj = _op_new(m.primitive_cube_add, size=1)
    elif kind == "cylinder":
        obj = _op_new(m.primitive_cylinder_add, vertices=segments, radius=0.5, depth=1)
    elif kind == "cone":
        obj = _op_new(m.primitive_cone_add, vertices=segments, radius1=0.5, radius2=0, depth=1)
    elif kind == "torus":
        obj = _op_new(m.primitive_torus_add, major_radius=0.38, minor_radius=0.12,
                      major_segments=segments, minor_segments=segments // 3)
    elif kind == "plane":
        obj = _op_new(m.primitive_plane_add, size=1)
    elif kind == "capsule":
        # real capsule geometry for the requested size: round ends stay round
        r = min(size[0], size[1]) / 2
        half = max(0.0, size[2] / 2 - r)
        obj = _op_new(m.primitive_uv_sphere_add, segments=segments, ring_count=segments // 2, radius=r)
        for v in obj.data.vertices:
            if v.co.z > 1e-6:
                v.co.z += half
            elif v.co.z < -1e-6:
                v.co.z -= half
        size = (size[0] / (2 * r), size[1] / (2 * r), 1)
    else:
        raise ValueError(kind)
    obj.name = name
    obj.location = loc
    obj.rotation_euler = Euler([math.radians(a) for a in rot])
    obj.scale = size
    if kind == "plane":
        obj.scale = (size[0], size[1], 1)
    if kind in ("sphere", "cylinder", "cone", "torus", "capsule"):
        smooth(obj)
    if kind in ("cube", "cylinder"):
        bev = obj.modifiers.new("bevel", "BEVEL")
        bev.width = 0.04
        bev.segments = 3
        bev.limit_method = "ANGLE"
    assign(obj, make_material(color, mat))
    if parent:
        obj.parent = parent
    return obj


def tube_curve(name, points, radius, color, mat, parent=None):
    cu = bpy.data.curves.new(name, "CURVE")
    cu.dimensions = "3D"
    cu.bevel_depth = radius
    cu.bevel_resolution = 6
    cu.use_fill_caps = False
    sp = cu.splines.new("POLY")
    pts = catmull_rom(points, 16)
    sp.points.add(len(pts) - 1)
    for p, v in zip(sp.points, pts):
        p.co = (v.x, v.y, v.z, 1)
    obj = link(bpy.data.objects.new(name, cu))
    assign(obj, make_material(color, mat))
    if parent:
        obj.parent = parent
    return obj


def text_obj(name, body, color, mat, parent=None):
    cu = bpy.data.curves.new(name, "FONT")
    cu.body = body
    cu.align_x = "CENTER"
    cu.align_y = "CENTER"
    cu.size = 1.0
    cu.extrude = 0.06
    cu.bevel_depth = 0.012
    obj = link(bpy.data.objects.new(name, cu))
    obj.rotation_euler = (math.radians(90), 0, 0)
    assign(obj, make_material(color, mat))
    if parent:
        obj.parent = parent
    return obj


# --- builtin assets: design in any units; normalise() rescales to 1 unit --------

# --- organic modelling: metaballs blend simple shapes into one smooth surface -------

_mb_count = [0]
MB_RADIUS = 1.65
_tex_cache = {}


def _proc_texture(kind, scale, **kw):
    key = (kind, scale, tuple(sorted(kw.items())))
    if key not in _tex_cache:
        t = bpy.data.textures.new(f"{kind.lower()}_{len(_tex_cache)}", kind)
        t.noise_scale = scale
        for k, v in kw.items():
            setattr(t, k, v)
        _tex_cache[key] = t
    return _tex_cache[key]


def meta_mesh(name, elems, color, mat, parent=None, res=0.025, displace=None, subdiv=0, rscale=1.0):
    """elems: dicts with type BALL|ELLIPSOID|CAPSULE, co, r, optional size, rot (deg),
    a/b (capsule end points), neg (subtract). Returns a smooth mesh object."""
    _mb_count[0] += 1
    fam = f"mball{_mb_count[0]}x"          # unique family name: metaballs only merge within a family
    mb = bpy.data.metaballs.new(fam)
    mb.resolution = res
    mb.render_resolution = res
    mb.threshold = 0.6
    for e in elems:
        t = e.get("type", "BALL")
        el = mb.elements.new(type=t)
        el.radius = e.get("r", 0.2) * MB_RADIUS * rscale   # metaball surface sits well inside its radius
        el.stiffness = e.get("stiff", 2.0)
        el.use_negative = e.get("neg", False)
        if t == "CAPSULE" and "a" in e:
            a, b = Vector(e["a"]), Vector(e["b"])
            el.co = (a + b) / 2
            el.size_x = (b - a).length / 2
            el.rotation = Vector((1, 0, 0)).rotation_difference((b - a).normalized())
        else:
            el.co = e["co"]
            if "size" in e:
                el.size_x, el.size_y, el.size_z = e["size"]
            if "rot" in e:
                el.rotation = Euler([math.radians(v) for v in e["rot"]]).to_quaternion()
    ob = link(bpy.data.objects.new(fam, mb))
    bpy.context.view_layer.update()
    me = bpy.data.meshes.new_from_object(ob.evaluated_get(bpy.context.evaluated_depsgraph_get()))
    bpy.data.objects.remove(ob, do_unlink=True)
    bpy.data.metaballs.remove(mb)
    mo = link(bpy.data.objects.new(name, me))
    smooth(mo)
    if subdiv:
        sd = mo.modifiers.new("subdiv", "SUBSURF")
        sd.levels = sd.render_levels = subdiv
    if displace:
        kind, scale, strength, kw = displace
        dm = mo.modifiers.new("detail", "DISPLACE")
        dm.texture = _proc_texture(kind, scale, **kw)
        dm.texture_coords = "LOCAL"
        dm.strength = strength
        dm.mid_level = 0.5
    assign(mo, make_material(color, mat))
    if parent:
        mo.parent = parent
    return mo


def _mat(c, default):
    return c.get("material", default)


def b_human_body(p, c):
    E = []
    E += [dict(type="ELLIPSOID", co=(0, 0, 0.86), r=0.16, size=(0.85, 0.95, 1.1)),
          dict(type="CAPSULE", a=(0, 0, 0.64), b=(0, 0, 0.76), r=0.075),
          dict(type="ELLIPSOID", co=(0, 0, 0.46), r=0.27, size=(1.15, 0.62, 0.95)),
          dict(type="ELLIPSOID", co=(0, 0, 0.18), r=0.23, size=(0.95, 0.66, 1.0)),
          dict(type="ELLIPSOID", co=(0, 0, -0.03), r=0.22, size=(1.12, 0.72, 0.72))]
    for s in (-1, 1):
        E += [dict(type="CAPSULE", a=(s * 0.1, 0, -0.08), b=(s * 0.11, 0, -0.5), r=0.11),
              dict(type="CAPSULE", a=(s * 0.11, 0, -0.5), b=(s * 0.11, 0.01, -0.92), r=0.085),
              dict(type="ELLIPSOID", co=(s * 0.11, -0.05, -0.96), r=0.075, size=(0.85, 1.7, 0.55)),
              dict(type="ELLIPSOID", co=(s * 0.25, 0, 0.6), r=0.1, size=(1.0, 0.9, 0.8)),
              dict(type="CAPSULE", a=(s * 0.28, 0, 0.58), b=(s * 0.33, 0, 0.28), r=0.07),
              dict(type="CAPSULE", a=(s * 0.33, 0, 0.28), b=(s * 0.37, -0.02, -0.02), r=0.058),
              dict(type="ELLIPSOID", co=(s * 0.375, -0.02, -0.1), r=0.065, size=(0.55, 0.45, 1.15))]
    meta_mesh("body", E, c.get("color", "#E8B49A"), _mat(c, "skin"), p, res=0.015, rscale=0.78)


def b_human_head(p, c):
    E = [dict(type="ELLIPSOID", co=(0, 0, 0.32), r=0.5, size=(0.82, 0.92, 1.05)),
         dict(type="ELLIPSOID", co=(0, -0.12, 0.05), r=0.36, size=(0.75, 0.8, 0.9)),      # jaw
         dict(type="CAPSULE", a=(0, 0.05, -0.1), b=(0, 0.05, -0.55), r=0.24),              # neck
         dict(type="ELLIPSOID", co=(0, -0.42, 0.24), r=0.1, size=(0.55, 0.9, 1.2)),        # nose
         dict(type="ELLIPSOID", co=(0, -0.38, 0.42), r=0.18, size=(1.6, 0.5, 0.45))]       # brow
    for s in (-1, 1):
        E += [dict(type="ELLIPSOID", co=(s * 0.4, 0.04, 0.28), r=0.12, size=(0.45, 0.9, 1.3)),
              dict(type="BALL", co=(s * 0.15, -0.42, 0.33), r=0.07, neg=True)]           # eye sockets
    meta_mesh("head", E, c.get("color", "#E8B49A"), _mat(c, "skin"), p, res=0.03)


def b_brain(p, c):
    col = c.get("color", "#F2A0B0")
    E = [dict(type="ELLIPSOID", co=(-0.17, 0, 0.05), r=0.42, size=(0.6, 1.0, 0.72)),
         dict(type="ELLIPSOID", co=(0.17, 0, 0.05), r=0.42, size=(0.6, 1.0, 0.72)),
         dict(type="ELLIPSOID", co=(0, 0.05, -0.12), r=0.3, size=(1.1, 1.2, 0.5)),         # temporal lobes
         dict(type="CAPSULE", a=(0, -0.38, 0.33), b=(0, 0.38, 0.33), r=0.05, neg=True, stiff=1.0)]  # fissure
    meta_mesh("cerebrum", E, col, _mat(c, "organic"), p, res=0.018, subdiv=1,
              displace=("VORONOI", 0.075, -0.09, dict(weight_1=-1.0, weight_2=1.0, noise_intensity=1.0,
                                                     distance_metric="DISTANCE_SQUARED")))
    meta_mesh("cerebellum", [dict(type="ELLIPSOID", co=(0, 0.33, -0.3), r=0.28, size=(1.3, 0.75, 0.6))],
              col, _mat(c, "organic"), p, res=0.02, subdiv=1,
              displace=("WOOD", 0.03, 0.025, dict(wood_type="RINGNOISE", turbulence=4.0)))
    meta_mesh("stem", [dict(type="CAPSULE", a=(0, 0.12, -0.25), b=(0, 0.2, -0.6), r=0.11)],
              "#E89AA8", _mat(c, "organic"), p, res=0.03)


def b_heart(p, c):
    col = c.get("color", "#B3202A")
    E = [dict(type="ELLIPSOID", co=(0.02, 0, -0.08), r=0.42, size=(0.95, 0.8, 1.05), rot=(0, -20, 0)),
         dict(type="BALL", co=(-0.2, 0, 0.25), r=0.25), dict(type="BALL", co=(0.22, 0.04, 0.22), r=0.22),
         dict(type="BALL", co=(0.12, 0, -0.48), r=0.16)]
    meta_mesh("heart", E, col, _mat(c, "organic"), p, res=0.025, subdiv=1,
              displace=("CLOUDS", 0.25, 0.03, {}))
    meta_mesh("aorta", [dict(type="CAPSULE", a=(0.0, 0.0, 0.25), b=(0.0, 0.0, 0.62), r=0.1),
                        dict(type="CAPSULE", a=(0.0, 0.0, 0.62), b=(0.28, 0.05, 0.58), r=0.09),
                        dict(type="CAPSULE", a=(0.28, 0.05, 0.58), b=(0.36, 0.08, 0.3), r=0.085)],
              "#C8414B", _mat(c, "organic"), p, res=0.025)
    meta_mesh("vessels", [dict(type="CAPSULE", a=(-0.12, -0.05, 0.3), b=(-0.25, -0.05, 0.6), r=0.07)],
              "#3E5BA9", _mat(c, "organic"), p, res=0.025)


def b_lungs(p, c):
    col = c.get("color", "#E58C9A")
    for s in (-1, 1):
        meta_mesh("lung", [dict(type="ELLIPSOID", co=(s * 0.24, 0, -0.05), r=0.4, size=(0.58, 0.55, 1.15)),
                           dict(type="BALL", co=(s * 0.07, -0.05, -0.1), r=0.14, neg=True)],
                  col, _mat(c, "organic"), p, res=0.025, subdiv=1, displace=("CLOUDS", 0.08, 0.025, {}))
    meta_mesh("airway", [dict(type="CAPSULE", a=(0, 0, 0.7), b=(0, 0, 0.3), r=0.06),
                         dict(type="CAPSULE", a=(0, 0, 0.3), b=(-0.15, 0, 0.12), r=0.045),
                         dict(type="CAPSULE", a=(0, 0, 0.3), b=(0.15, 0, 0.12), r=0.045)],
              "#EBD3D6", _mat(c, "organic"), p, res=0.02)


def b_stomach(p, c):
    # J-shaped stomach: short oesophagus entry top-left, large fundus, body curving down,
    # pylorus turning up to the right
    E = [dict(type="CAPSULE", a=(-0.2, 0, 0.5), b=(-0.16, 0, 0.3), r=0.07),
         dict(type="ELLIPSOID", co=(-0.12, 0, 0.18), r=0.28, size=(0.95, 0.75, 0.85)),       # fundus
         dict(type="ELLIPSOID", co=(0.0, 0, -0.08), r=0.27, size=(0.85, 0.7, 0.95), rot=(0, -20, 0)),  # body
         dict(type="CAPSULE", a=(0.08, 0, -0.26), b=(0.3, 0, -0.2), r=0.12),               # antrum
         dict(type="CAPSULE", a=(0.3, 0, -0.2), b=(0.42, 0, -0.04), r=0.07)]               # pylorus up
    meta_mesh("stomach", E, c.get("color", "#E07A7A"), _mat(c, "organic"), p, res=0.02, subdiv=1, rscale=0.85,
              displace=("CLOUDS", 0.2, 0.012, {}))


def b_intestine(p, c):
    col = c.get("color", "#F0A58F")
    pts = []
    for i in range(7):
        y = 0.4 - i * 0.13
        pts += [[-0.4, 0, y], [0.4, 0, y - 0.065]]
    tube_curve("gut", pts, 0.07, col, _mat(c, "organic"), parent=p)


def b_liver(p, c):
    E = [dict(type="ELLIPSOID", co=(-0.05, 0, 0.02), r=0.5, size=(1.25, 0.6, 0.55), rot=(0, 10, 0)),
         dict(type="ELLIPSOID", co=(0.38, 0, -0.06), r=0.28, size=(1.0, 0.7, 0.6)),
         dict(type="BALL", co=(0.0, -0.1, -0.3), r=0.2, neg=True)]
    meta_mesh("liver", E, c.get("color", "#7E2E22"), _mat(c, "organic"), p, res=0.025, subdiv=1,
              displace=("CLOUDS", 0.3, 0.02, {}))


def b_kidneys(p, c):
    for s in (-1, 1):
        meta_mesh("kidney", [dict(type="ELLIPSOID", co=(s * 0.38, 0, 0), r=0.26, size=(0.6, 0.5, 1.0)),
                             dict(type="BALL", co=(s * 0.27, 0, 0), r=0.1, neg=True)],
                  c.get("color", "#9C3A30"), _mat(c, "organic"), p, res=0.02, subdiv=1)


def b_esophagus(p, c):
    tube_curve("pipe", [[0, 0, 0.5], [0.03, 0, 0.15], [-0.03, 0, -0.2], [0, 0, -0.5]], 0.07,
               c.get("color", "#E8A598"), _mat(c, "organic"), parent=p)


def b_bladder(p, c):
    meta_mesh("bladder", [dict(type="ELLIPSOID", co=(0, 0, 0), r=0.45, size=(1.0, 0.85, 0.8)),
                          dict(type="CAPSULE", a=(0, 0, -0.3), b=(0, 0, -0.55), r=0.08)],
              c.get("color", "#E8B94A"), _mat(c, "organic"), p, res=0.025, subdiv=1)


def b_bone(p, c):
    E = [dict(type="CAPSULE", a=(-0.38, 0, 0), b=(0.38, 0, 0), r=0.1)]
    for s in (-1, 1):
        for t in (-1, 1):
            E.append(dict(type="BALL", co=(s * 0.44, 0, t * 0.07), r=0.13))
    meta_mesh("bone", E, c.get("color", "#EFE6D2"), _mat(c, "matte"), p, res=0.02, subdiv=1,
              displace=("CLOUDS", 0.15, 0.01, {}))


def _uv_sphere(name, p, segments=96):
    bpy.ops.mesh.primitive_uv_sphere_add(segments=segments, ring_count=segments // 2, radius=0.5)
    o = bpy.context.active_object
    o.name = name
    smooth(o)
    o.parent = p
    return o


def b_earth(p, c):
    tex = os.path.join(TEX_DIR, "earth.jpg")
    if os.path.exists(tex):
        globe = _uv_sphere("earth", p)
        assign(globe, image_material(tex, roughness=0.45, bump=0.02))
        globe.rotation_euler = (math.radians(23.4), 0, math.radians(-100))
    else:
        mesh_prim("sphere", "ocean", size=(1, 1, 1), color="#2E6FD8", mat="glossy", parent=p)
        rnd = random.Random(7)
        for i in range(16):
            th, ph = rnd.uniform(0, 2 * math.pi), rnd.uniform(-1.0, 1.0)
            d = Vector((math.cos(ph) * math.cos(th), math.cos(ph) * math.sin(th), math.sin(ph)))
            s = rnd.uniform(0.25, 0.42)
            land = mesh_prim("sphere", "land", size=(s, s * 0.8, 0.08), loc=d * 0.485, color="#4CAF50",
                             mat="matte", segments=24, parent=p)
            land.rotation_euler = d.to_track_quat("Z", "Y").to_euler()
    atmo = _uv_sphere("atmosphere", p, 64)
    atmo.scale = (1.035, 1.035, 1.035)
    assign(atmo, make_material("#6FB7FF", "atmo"))


def b_moon(p, c):
    tex = os.path.join(TEX_DIR, "moon.jpg")
    if os.path.exists(tex):
        m = _uv_sphere("moon", p)
        assign(m, image_material(tex, roughness=0.9, bump=0.15))
        return
    m = meta_mesh("moon", [dict(type="BALL", co=(0, 0, 0), r=0.75)], c.get("color", "#B5B5B5"), "matte", p,
                  res=0.03, subdiv=1, displace=("STUCCI", 0.25, 0.04, {}))


def b_sun(p, c):
    s = meta_mesh("sun", [dict(type="BALL", co=(0, 0, 0), r=0.75)], c.get("color", "#FFB300"), "glow", p,
                  res=0.03, subdiv=1, displace=("CLOUDS", 0.12, 0.02, {}))
    halo = _uv_sphere("corona", p, 48)
    halo.scale = (1.15, 1.15, 1.15)
    assign(halo, make_material("#FFC24A", "atmo"))


def b_tree(p, c):
    mesh_prim("cylinder", "trunk", size=(0.12, 0.12, 0.45), loc=(0, 0, 0.22), color="#6B4426", mat="matte", parent=p)
    meta_mesh("crown", [dict(type="BALL", co=(0, 0, 0.62), r=0.42), dict(type="BALL", co=(0.18, 0.05, 0.82), r=0.3),
                        dict(type="BALL", co=(-0.16, -0.05, 0.85), r=0.3), dict(type="BALL", co=(0, 0, 1.0), r=0.26)],
              c.get("color", "#3E8E41"), "matte", p, res=0.03, displace=("CLOUDS", 0.1, 0.05, {}))


def b_rock(p, c):
    meta_mesh("rock", [dict(type="ELLIPSOID", co=(0, 0, 0), r=0.6, size=(1.0, 0.85, 0.7)),
                       dict(type="BALL", co=(0.25, 0.1, 0.15), r=0.35)],
              c.get("color", "#8D8478"), "matte", p, res=0.04, subdiv=1, displace=("STUCCI", 0.3, 0.12, {}))


def b_building(p, c):
    col = c.get("color", "#5C6B7A")
    mesh_prim("cube", "tower", size=(0.3, 0.3, 1.0), loc=(0, 0, 0.5), color=col, mat="glossy", parent=p)
    for i in range(9):
        z = 0.08 + i * 0.1
        for s in (-1, 1):
            mesh_prim("cube", "win", size=(0.08, 0.31, 0.045), loc=(s * 0.07, 0, z), color="#FFE9A8",
                      mat="glow", parent=p)


def b_car(p, c):
    col = c.get("color", "#E4572E")
    meta_mesh("body", [dict(type="ELLIPSOID", co=(0, 0, 0.22), r=0.5, size=(1.0, 0.45, 0.25)),
                       dict(type="ELLIPSOID", co=(-0.05, 0, 0.4), r=0.3, size=(0.95, 0.65, 0.42))],
              col, "glossy", p, res=0.025)
    meta_mesh("glass", [dict(type="ELLIPSOID", co=(-0.05, 0, 0.43), r=0.28, size=(0.92, 0.7, 0.38))],
              "#1C2B3A", "glossy", p, res=0.025)
    for x in (-0.32, 0.32):
        for y in (-0.23, 0.23):
            mesh_prim("cylinder", "wheel", size=(0.24, 0.24, 0.1), loc=(x, y, 0.1), rot=(90, 0, 0),
                      color="#1E1E1E", mat="matte", parent=p)


def b_coin(p, c):
    mesh_prim("cylinder", "coin", size=(1, 1, 0.12), rot=(90, 0, 0), color=c.get("color", "#E8B931"), mat="metal", parent=p)


def b_smartphone(p, c):
    mesh_prim("cube", "body", size=(0.5, 0.06, 1.0), color=c.get("color", "#222831"), mat="glossy", parent=p)
    mesh_prim("cube", "screen", size=(0.44, 0.01, 0.9), loc=(0, -0.031, 0), color="#4FC3F7", mat="glow", parent=p)


def b_water_drop(p, c):
    meta_mesh("drop", [dict(type="BALL", co=(0, 0, -0.12), r=0.45),
                       dict(type="BALL", co=(0, 0, 0.18), r=0.25), dict(type="BALL", co=(0, 0, 0.38), r=0.1)],
              c.get("color", "#4FC3F7"), "glass", p, res=0.02, subdiv=1)


def b_apple(p, c):
    meta_mesh("apple", [dict(type="BALL", co=(0, 0, 0), r=0.62), dict(type="BALL", co=(0, 0, 0.42), r=0.18, neg=True),
                        dict(type="BALL", co=(0, 0, -0.45), r=0.12, neg=True)],
              c.get("color", "#C62828"), "glossy", p, res=0.025, subdiv=1)
    mesh_prim("cylinder", "stem", size=(0.04, 0.04, 0.22), loc=(0, 0, 0.42), color="#5D4037", mat="matte", parent=p)


BUILTINS = {
    "human_body_stylized": b_human_body, "human_head_stylized": b_human_head, "brain": b_brain,
    "heart": b_heart, "lungs": b_lungs, "stomach": b_stomach, "intestine": b_intestine,
    "liver": b_liver, "kidneys": b_kidneys, "esophagus": b_esophagus, "bladder": b_bladder,
    "bone": b_bone, "earth": b_earth, "moon": b_moon, "sun": b_sun, "tree": b_tree, "rock": b_rock,
    "building": b_building, "car": b_car, "coin": b_coin, "smartphone": b_smartphone,
    "water_drop": b_water_drop, "apple": b_apple,
}


def import_file(path):
    """Import a model file; return the new top-level objects."""
    before = set(bpy.data.objects)
    ext = os.path.splitext(path)[1].lower()
    if ext in (".glb", ".gltf"):
        bpy.ops.import_scene.gltf(filepath=path)
    elif ext == ".fbx":
        bpy.ops.import_scene.fbx(filepath=path)
    elif ext == ".obj":
        if hasattr(bpy.ops.wm, "obj_import"):
            bpy.ops.wm.obj_import(filepath=path)
        else:
            bpy.ops.import_scene.obj(filepath=path)
    elif ext == ".blend":
        with bpy.data.libraries.load(path, link=False) as (src, dst):
            dst.objects = list(src.objects)
        for o in dst.objects:
            if o is not None:
                link(o)
    else:
        raise ValueError(f"unsupported asset type: {path}")
    new = [o for o in bpy.data.objects if o not in before]
    for o in new:
        if o.name not in bpy.context.scene.collection.all_objects:
            try:
                link(o)
            except RuntimeError:
                pass
    return [o for o in new if o.parent is None or o.parent not in new]


def world_bbox(objs):
    bpy.context.view_layer.update()
    lo = Vector((1e9, 1e9, 1e9))
    hi = Vector((-1e9, -1e9, -1e9))
    found = False

    def walk(o):
        nonlocal found
        if o.type in ("MESH", "CURVE", "FONT", "SURFACE"):
            for c in o.bound_box:
                w = o.matrix_world @ Vector(c)
                for i in range(3):
                    lo[i] = min(lo[i], w[i])
                    hi[i] = max(hi[i], w[i])
            found = True
        for ch in o.children:
            walk(ch)

    for o in objs:
        walk(o)
    if not found:
        return Vector((0, 0, 0)), Vector((0, 0, 0))
    return lo, hi


# =============================================================================
# scene objects
# =============================================================================

class SceneObject:
    """root (animated) -> norm (static normalisation) -> parts."""

    def __init__(self, spec_o, library, assets_dir):
        self.spec = spec_o
        self.id = spec_o.get("id") or spec_o.get("name") or f"obj_{id(spec_o) % 10000}"
        self.root = empty(self.id)
        self.norm = empty(self.id + "_norm")
        self.norm.parent = self.root
        self.parts = []
        self.armature = None
        self.library_entry = None
        col = spec_o.get("color")
        mat = spec_o.get("material")
        normalise = True
        if "asset" in spec_o:
            entry = library.get(spec_o["asset"], {})
            self.library_entry = entry
            f = entry.get("file", "builtin")
            if f != "builtin" and not os.path.exists(os.path.join(assets_dir, f)) \
                    and entry.get("fallback") == "builtin" and spec_o["asset"] in BUILTINS:
                print(f"[kit] {f} missing; using the built-in {spec_o['asset']}")
                f = "builtin"
            ctx = {}
            if col:
                ctx["color"] = col
            if mat:
                ctx["material"] = mat
            if f == "builtin" or f.startswith("builtin"):
                BUILTINS[spec_o["asset"]](self.norm, ctx)
                self.parts = list(self.norm.children)
                if mat in ("xray", "glow", "glass", "metal", "organ_glow") or (mat and col):
                    m = make_material(col or "#4FC3F7", mat)
                    for o in self.parts:
                        assign(o, m)
            else:
                tops = import_file(os.path.join(assets_dir, f))
                for o in tops:
                    o.parent = self.norm
                self.parts = tops
                # textured models keep their own look unless a special material is asked for;
                # untextured ones (e.g. the Blender Studio human meshes) get the library "look" or skin
                look = entry.get("look", {})
                for o in self._all_meshes():
                    if o.type == "MESH" and len(o.data.polygons) < 30000 \
                            and not any(m.type in ("SUBSURF", "MULTIRES") for m in o.modifiers):
                        for poly in o.data.polygons:
                            poly.use_smooth = True
                        sd = o.modifiers.new("smooth", "SUBSURF")
                        sd.levels, sd.render_levels = 1, 2
                bare = [o for o in self._all_meshes() if not any(o.data.materials)]
                if mat in ("xray", "glow", "glass", "metal", "organ_glow"):
                    m = make_material(col or look.get("color", "#CCCCCC"), mat)
                    for o in self._all_meshes():
                        assign(o, m)
                    if mat == "xray":                 # eyeballs inside the head read as rings through x-ray
                        for o in self._all_meshes():
                            if "eye" in o.name.lower():
                                o.hide_render = True
                elif bare or col:
                    m = make_material(col or look.get("color", "#E8B49A"), mat or look.get("material", "skin"))
                    for o in (self._all_meshes() if col else bare):
                        assign(o, m)
                for o in self._all(self.norm):
                    if o.type == "ARMATURE":
                        self.armature = o
                        break
        else:
            kind = spec_o.get("primitive", "sphere")
            c = col or "#CCCCCC"
            m = mat or "matte"
            if kind == "text":
                o = text_obj(self.id + "_text", spec_o.get("text", self.id), c, m, parent=self.norm)
                normalise = False
            elif kind == "tube":
                o = tube_curve(self.id + "_tube", spec_o["points"], spec_o.get("radius", 0.3), c, m, parent=self.norm)
                normalise = False
            elif kind == "plane":
                o = mesh_prim("plane", self.id + "_mesh", parent=self.norm, color=c, mat=m)
                normalise = False
            else:
                size = (0.5, 0.5, 1) if kind == "capsule" else (1, 1, 1)
                o = mesh_prim(kind, self.id + "_mesh", size=size, parent=self.norm, color=c, mat=m)
            self.parts = [o]
        if normalise:
            self._normalise()
        # base transform
        sc = spec_o.get("scale", 1.0)
        self.base_scale = Vector(sc) if isinstance(sc, list) else Vector((sc, sc, sc))
        if spec_o.get("primitive") == "tube":
            self.base_scale = Vector((1, 1, 1)) * (sc if not isinstance(sc, list) else 1)
        self.base_loc = Vector(spec_o.get("location", [0, 0, 0]))
        self.base_rot = Vector(spec_o.get("rotation", [0, 0, 0]))
        self.root.location = self.base_loc
        self.root.rotation_euler = Euler([math.radians(a) for a in self.base_rot])
        self.root.scale = self.base_scale

    def _all(self, o):
        yield o
        for ch in o.children:
            yield from self._all(ch)

    def _all_meshes(self):
        return [o for o in self._all(self.norm) if o.type in ("MESH", "CURVE", "FONT")]

    def _normalise(self):
        lo, hi = world_bbox([self.norm])
        size = max(hi - lo)
        if size <= 1e-9:
            return
        center = (lo + hi) / 2
        k = 1.0 / size
        self.norm.scale = (k, k, k)
        self.norm.location = -center * k


# =============================================================================
# animation evaluation
# =============================================================================

class Track:
    """Sequential 'set' animations on one channel; later starts override earlier ones."""

    def __init__(self, base, anims, apply):
        self.base = base
        self.anims = sorted(anims, key=lambda a: a["start"])
        self.apply = apply          # apply(frm, anim, p) -> value
        self._froms = {}

    def _from(self, k):
        if k not in self._froms:
            self._froms[k] = self.value(self.anims[k]["start"], upto=k)
        return self._froms[k]

    def value(self, t, upto=None):
        cur = self.base
        for k, a in enumerate(self.anims[:upto] if upto is not None else self.anims):
            if t <= a["start"] and not (a["type"] == "appear" and k == 0):
                continue
            p = clamp01((t - a["start"]) / max(1e-6, a["end"] - a["start"]))
            ease = a.get("ease", "ease_in_out")
            if a["type"] == "appear" and ease != "linear":
                ep = back_out(p, 1.4)
            else:
                ep = EASE.get(ease, EASE["ease_in_out"])(p)
            cur = self.apply(self._from(k), a, ep)
        return cur


class Animator:
    def __init__(self, obj, anims, hero=False):
        self.o = obj
        self.loc = Track(obj.base_loc.copy(), [a for a in anims if a["type"] in ("move", "follow_path")],
                         self._apply_loc)
        self.rot = Track(obj.base_rot.copy(), [a for a in anims if a["type"] == "rotate"], self._apply_rot)
        self.scl = Track(obj.base_scale.copy(), [a for a in anims if a["type"] == "scale"], self._apply_scale)
        vis = [a for a in anims if a["type"] in ("appear", "vanish")]
        vis_base = 0.0 if vis and sorted(vis, key=lambda a: a["start"])[0]["type"] == "appear" else 1.0
        self.vis = Track(vis_base, vis, lambda f, a, p: lerp(f, 1.0 if a["type"] == "appear" else 0.0, p))
        self.spins = [a for a in anims if a["type"] == "spin"]
        self.shakes = [a for a in anims if a["type"] == "shake"]
        self.explodes = [a for a in anims if a["type"] == "explode"]
        self.paths = {id(a): Path(a["points"]) for a in anims if a["type"] == "follow_path"}
        # idle float for subjects that never move: subtle, never distracting
        self.idle = hero and not any(a["type"] in ("move", "follow_path", "shake") for a in anims) \
            and obj.spec.get("primitive") not in ("plane", "tube", "text") and obj.spec.get("idle", True)
        self.idle_amp = 0.015 * max(obj.base_scale)
        self.animated = bool(anims) or self.idle

    def _apply_loc(self, frm, a, p):
        if a["type"] == "follow_path":
            return self.paths[id(a)].at(p)
        return lerpv(frm, a["to"], p)

    def _apply_rot(self, frm, a, p):
        if "to" in a:
            return lerpv(frm, a["to"], p)
        return frm + Vector((0, 0, a.get("degrees", 90) * p))

    def _apply_scale(self, frm, a, p):
        to = a["to"]
        to = Vector(to) if isinstance(to, list) else Vector((to, to, to))
        return lerpv(frm, to, p)

    def at(self, t):
        loc = self.loc.value(t).copy()
        if self.idle:
            loc.z += math.sin(t * 2 * math.pi / 3.2) * self.idle_amp
        for i, a in enumerate(self.shakes):
            if a["start"] <= t <= a["end"]:
                env = min(1.0, (t - a["start"]) / 0.12, (a["end"] - t) / 0.12)
                amt = a.get("amount", 0.05) * env
                loc += Vector((smooth_noise(t * 2, i * 3 + 1), smooth_noise(t * 2, i * 3 + 2) * 0.5,
                               smooth_noise(t * 2, i * 3 + 3))) * amt
        rot = self.rot.value(t).copy()
        for a in self.spins:
            p = clamp01((t - a["start"]) / max(1e-6, a["end"] - a["start"]))
            rot.z += a.get("degrees", 360) * EASE.get(a.get("ease", "linear"), EASE["linear"])(p)
        scl = self.scl.value(t) * max(1e-4, self.vis.value(t))
        return loc, rot, scl

    def explode_at(self, t):
        total = 0.0
        for a in self.explodes:
            p = clamp01((t - a["start"]) / max(1e-6, a["end"] - a["start"]))
            total += a.get("amount", 1.0) * EASE.get(a.get("ease", "ease_out"), EASE["ease_out"])(p)
        return total


def bake_object(obj, anim, n_frames, fps):
    if not anim.animated:
        return
    r = obj.root
    for f in range(1, n_frames + 1):
        t = (f - 1) / fps
        loc, rot, scl = anim.at(t)
        r.location = loc
        r.rotation_euler = Euler([math.radians(a) for a in rot])
        r.scale = scl
        r.keyframe_insert("location", frame=f)
        r.keyframe_insert("rotation_euler", frame=f)
        r.keyframe_insert("scale", frame=f)
    if anim.explodes and len(obj.parts) > 1:
        lo, hi = world_bbox([obj.norm])
        center_world = (lo + hi) / 2
        inv = obj.norm.matrix_world.inverted()
        c_local = inv @ center_world
        design_size = max(hi - lo) / max(1e-9, obj.norm.matrix_world.to_scale()[0])
        rnd = random.Random(11)
        for part in obj.parts:
            plo, phi = world_bbox([part])
            pc = inv @ ((plo + phi) / 2)
            d = pc - c_local
            if d.length < 0.05 * design_size:      # the core part stays put
                continue
            d.normalize()
            base = part.location.copy()
            base_rot = part.rotation_euler.copy()
            spin = Vector((rnd.uniform(-1, 1), rnd.uniform(-1, 1), rnd.uniform(-1, 1))) * 0.6
            for f in range(1, n_frames + 1):
                e = anim.explode_at((f - 1) / fps)
                part.location = base + d * e * design_size * 0.6
                part.rotation_euler = Euler((base_rot.x + spin.x * e, base_rot.y + spin.y * e, base_rot.z + spin.z * e))
                part.keyframe_insert("location", frame=f)
                part.keyframe_insert("rotation_euler", frame=f)


def play_actions(obj, anims, fps, assets_dir):
    """Mixamo clips: import the clip FBX, put its action on the character's armature."""
    for a in anims:
        if a["type"] != "play_action":
            continue
        entry = obj.library_entry or {}
        clip = (entry.get("actions") or {}).get(a["action"])
        if not obj.armature or not clip:
            print(f"[kit] play_action '{a['action']}' skipped: no armature or clip in library.json for {obj.id}")
            continue
        before = set(bpy.data.actions)
        tops = import_file(os.path.join(assets_dir, clip))
        new_actions = [x for x in bpy.data.actions if x not in before]
        for o in tops:
            for ch in list(obj._all(o)):
                bpy.data.objects.remove(ch, do_unlink=True)
        if not new_actions:
            print(f"[kit] play_action: no action found in {clip}")
            continue
        act = new_actions[0]
        ad = obj.armature.animation_data or obj.armature.animation_data_create()
        track = ad.nla_tracks.new()
        strip = track.strips.new(a["action"], int(1 + a["start"] * fps), act)
        length = max(1, (a["end"] - a["start"]) * fps)
        strip.scale = max(0.1, length / max(1, act.frame_range[1] - act.frame_range[0]))
        if hasattr(strip, "action_slot") and getattr(act, "slots", None):
            try:
                strip.action_slot = act.slots[0]
            except Exception:
                pass


# =============================================================================
# camera
# =============================================================================

def camera_path(cam_spec, target_at, total, fps, slow, min_z=None):
    """Return per-frame list of (position, aim, lens)."""
    preset = cam_spec.get("preset", "dolly_in")
    d = float(cam_spec.get("distance", 4.0))
    lens = float(cam_spec.get("lens", 40))
    n = max(1, round(total * fps))
    rng = 0.6 if slow else 1.0          # slow_motion: gentler moves
    out = []
    for f in range(1, n + 1):
        t = (f - 1) / fps
        u_lin = clamp01(t / max(1e-6, total))
        u = EASE["ease_in_out"](u_lin)
        T = Vector(target_at(t))
        az, el, dist, L = 0.0, 10.0, d, lens
        off, aim_off = Vector((0, 0, 0)), Vector((0, 0, 0))
        shake = 0.0

        def R(a, b):
            return lerp(a, lerp(a, b, rng), u)

        if preset == "static":
            dist = R(d, d * 0.96)
        elif preset == "dolly_in":
            dist = R(d * 1.35, d * 0.8)
        elif preset == "dolly_out":
            dist = R(d * 0.8, d * 1.35)
        elif preset == "orbit":
            az, el = R(-35, 45), 14
        elif preset == "crane_up":
            el, dist = R(-4, 38), R(d, d * 1.1)
        elif preset == "crane_down":
            el, dist = R(35, 5), R(d * 1.15, d)
        elif preset in ("pan_left", "pan_right"):
            s = 1 if preset == "pan_left" else -1
            off = Vector((R(s * 0.35 * d, -s * 0.35 * d), 0, 0))
            aim_off = Vector((R(s * 0.15 * d, -s * 0.15 * d), 0, 0))
        elif preset == "push_shake":
            dist = R(d * 1.2, d * 0.85)
            shake = 0.012 * d
        elif preset == "follow":
            az, el, dist = R(-12, 12), 18, d
        elif preset == "top_down":
            el, az, dist = R(70, 84), R(0, 30), R(d * 1.2, d * 0.95)
        elif preset == "crash_zoom":
            zt = min(0.6, max(0.3, total * 0.18))
            if t < zt:
                q = EASE["ease_out"](t / zt)
                dist, L = lerp(d * 3.0, d * 0.95, q), lerp(lens * 0.6, lens, q)
            else:
                q = EASE["ease_out"](clamp01((t - zt) / max(1e-6, total - zt)))
                dist = lerp(d * 0.95, d * 0.85, q)
            el = 8
        a, e = math.radians(az), math.radians(el)
        pos = T + off + Vector((math.sin(a) * math.cos(e), -math.cos(a) * math.cos(e), math.sin(e))) * dist
        aim = T + aim_off
        hand = 0.004 * d                         # subtle handheld drift: the camera never feels locked off
        pos += Vector((smooth_noise(t * 0.7, 11), smooth_noise(t * 0.7, 12) * 0.5, smooth_noise(t * 0.7, 13))) * hand
        aim += Vector((smooth_noise(t * 0.6, 14), 0, smooth_noise(t * 0.6, 15))) * hand * 0.5
        if shake:
            pos += Vector((smooth_noise(t * 3, 1), smooth_noise(t * 3, 2), smooth_noise(t * 3, 3))) * shake
            aim += Vector((smooth_noise(t * 3, 4), 0, smooth_noise(t * 3, 5))) * shake * 0.5
        if min_z is not None and pos.z < min_z:
            pos.z = min_z                      # never dip under the studio floor
        out.append((pos, aim, L))
    return out


SCENERY_IDS = ("surface", "ground", "pedestal", "table_top", "floor", "tube")
ENTRY_TEMPLATES = ("object_fall",)                  # subject starts outside the frame by design


def framing_subjects(objs, cam_spec):
    """Objects that must stay fully in frame: the camera target, or all non-scenery objects."""
    if cam_spec.get("frame"):                         # explicit framing set (e.g. the organs of a body journey)
        chosen = [objs[i] for i in cam_spec["frame"] if i in objs]
        if chosen:
            return chosen
    tgt = cam_spec.get("target")
    if isinstance(tgt, str) and tgt in objs:
        return [objs[tgt]]
    keep = []
    for oid, o in objs.items():
        prim = o.spec.get("primitive")
        if prim in ("plane", "tube") or oid in SCENERY_IDS or oid.startswith(("bldg", "star", "person")):
            continue
        keep.append(o)
    return keep


def frame_extent(cam, subjects, n_frames, samples=24):
    """Largest distance of any subject bbox corner from frame centre, in half-frames (1.0 = touching the
    edge), per sampled frame. Uses the real projection, so lens, aspect, moves and animation all count."""
    from bpy_extras.object_utils import world_to_camera_view
    sc = bpy.context.scene
    out = []
    for i in range(samples):
        f = 1 + round(i * (n_frames - 1) / max(1, samples - 1))
        sc.frame_set(f)
        worst = 0.0
        for o in subjects:
            if max(o.root.scale) < 1e-3:              # not yet appeared
                continue
            lo, hi = world_bbox([o.root])
            if hi.x < lo.x:
                continue
            for x in (lo.x, hi.x):
                for y in (lo.y, hi.y):
                    for z in (lo.z, hi.z):
                        v = world_to_camera_view(sc, cam, Vector((x, y, z)))
                        if v.z <= 0.05:               # at or behind the lens: counts as a hard crop
                            worst = max(worst, 2.0)
                            continue
                        worst = max(worst, min(3.0, abs(v.x - 0.5) * 2), min(3.0, abs(v.y - 0.5) * 2))
        out.append((f, round(worst, 3)))
    sc.frame_set(1)
    return out


def build_camera(cam_spec, target_at, total, fps, effects, min_z=None):
    cdata = bpy.data.cameras.new("cam")
    cdata.sensor_fit = "AUTO"
    cdata.sensor_width = 36
    cdata.clip_start = 0.05
    cdata.clip_end = 500
    cam = link(bpy.data.objects.new("cam", cdata))
    cam.rotation_mode = "QUATERNION"
    bpy.context.scene.camera = cam
    dof = True                                   # cinematic default; the effect makes it stronger
    cdata.dof.use_dof = True
    cdata.dof.aperture_fstop = 1.6 if "depth_of_field" in effects else 3.2
    cdata.dof.aperture_blades = 7
    prev_q = None
    for f, (pos, aim, lens) in enumerate(camera_path(cam_spec, target_at, total, fps, "slow_motion" in effects,
                                                     min_z), 1):
        q = (aim - pos).to_track_quat("-Z", "Y")
        if prev_q is not None and prev_q.dot(q) < 0:
            q.negate()
        prev_q = q
        cam.location = pos
        cam.rotation_quaternion = q
        cdata.lens = lens
        cam.keyframe_insert("location", frame=f)
        cam.keyframe_insert("rotation_quaternion", frame=f)
        cdata.keyframe_insert("lens", frame=f)
        if dof:
            cdata.dof.focus_distance = (aim - pos).length
            cdata.dof.keyframe_insert("focus_distance", frame=f)
    return cam


# =============================================================================
# world and lights
# =============================================================================

def build_world(env, palette, assets_dir):
    world = bpy.data.worlds.new("world")
    bpy.context.scene.world = world
    world.use_nodes = True
    nt = world.node_tree
    for n in list(nt.nodes):
        nt.nodes.remove(n)
    out = nt.nodes.new("ShaderNodeOutputWorld")
    kind, _, arg = env.partition(":")

    if kind == "hdri":
        hdri_dir = os.path.join(assets_dir, "hdri")
        files = sorted(f for f in os.listdir(hdri_dir) if f.lower().startswith(arg.lower())) if os.path.isdir(hdri_dir) else []
        if files:
            tex = nt.nodes.new("ShaderNodeTexEnvironment")
            tex.image = bpy.data.images.load(os.path.join(hdri_dir, files[0]))
            bg = nt.nodes.new("ShaderNodeBackground")
            bg.inputs["Strength"].default_value = 1.0
            nt.links.new(tex.outputs["Color"], bg.inputs["Color"])
            nt.links.new(bg.outputs[0], out.inputs["Surface"])
            return False
        print(f"[kit] HDRI '{arg}' not found; using gradient")
        kind, arg = "gradient", palette[0]

    if kind == "studio":
        top, bottom, light_col, light_str = palette[0], palette[0], (0.8, 0.8, 0.8, 1), 0.35
    elif kind == "void":
        top, bottom, light_col, light_str = "#0A0A0F", "#000000", (0.2, 0.22, 0.3, 1), 0.08
    elif kind == "xray":
        top, bottom, light_col, light_str = "#0B1A33", "#02050C", (0.1, 0.2, 0.35, 1), 0.1
    else:   # gradient
        top, bottom, light_col, light_str = arg or palette[0], None, (0.8, 0.8, 0.8, 1), 0.4

    top_c = hex_lin(top)
    bot_c = hex_lin(bottom) if bottom else mix(top_c, (0, 0, 0, 1), 0.35)
    tc = nt.nodes.new("ShaderNodeTexCoord")
    sep = nt.nodes.new("ShaderNodeSeparateXYZ")
    ramp = nt.nodes.new("ShaderNodeValToRGB")
    ramp.color_ramp.elements[0].color = bot_c
    ramp.color_ramp.elements[1].color = top_c
    ramp.color_ramp.elements[0].position = 0.0
    ramp.color_ramp.elements[1].position = 0.85
    bg_cam = nt.nodes.new("ShaderNodeBackground")
    bg_light = nt.nodes.new("ShaderNodeBackground")
    bg_light.inputs["Color"].default_value = light_col
    bg_light.inputs["Strength"].default_value = light_str
    studio_hdri = os.path.join(assets_dir, "hdri", "studio_small_09.hdr")
    if os.path.exists(studio_hdri):
        # image-based lighting: real studio reflections on glossy/metal/glass surfaces
        env = nt.nodes.new("ShaderNodeTexEnvironment")
        env.image = bpy.data.images.load(studio_hdri, check_existing=True)
        mapping = nt.nodes.new("ShaderNodeMapping")
        mapping.inputs["Rotation"].default_value = (0, 0, math.radians(120))
        tco = nt.nodes.new("ShaderNodeTexCoord")
        nt.links.new(tco.outputs["Generated"], mapping.inputs["Vector"])
        nt.links.new(mapping.outputs["Vector"], env.inputs["Vector"])
        tint = nt.nodes.new("ShaderNodeMix")
        tint.data_type = "RGBA"
        tint.blend_type = "MULTIPLY"
        tint.inputs[0].default_value = 1.0
        nt.links.new(env.outputs["Color"], tint.inputs[6])
        tint.inputs[7].default_value = mix(light_col, (1, 1, 1, 1), 0.5)
        nt.links.new(tint.outputs[2], bg_light.inputs["Color"])
        bg_light.inputs["Strength"].default_value = light_str * 2.2
    lp = nt.nodes.new("ShaderNodeLightPath")
    mx = nt.nodes.new("ShaderNodeMixShader")
    nt.links.new(tc.outputs["Window"], sep.inputs[0])
    nt.links.new(sep.outputs["Y"], ramp.inputs["Fac"])
    nt.links.new(ramp.outputs["Color"], bg_cam.inputs["Color"])
    nt.links.new(lp.outputs["Is Camera Ray"], mx.inputs[0])
    nt.links.new(bg_light.outputs[0], mx.inputs[1])
    nt.links.new(bg_cam.outputs[0], mx.inputs[2])
    nt.links.new(mx.outputs[0], out.inputs["Surface"])
    return kind == "studio"


def cyclorama(z, wall_y, hexcol, radius=3.0):
    """Seamless studio sweep: floor at height z that curves up into a back wall at wall_y."""
    cy, cz = wall_y - radius, z + radius            # centre of the quarter-circle bend
    prof = [(-60.0, z)]
    for i in range(17):
        th = math.radians(-90 + 90 * i / 16)
        prof.append((cy + radius * math.cos(th), cz + radius * math.sin(th)))
    prof.append((wall_y, z + 60.0))
    verts, faces = [], []
    for x in (-60.0, 60.0):
        for y, zz in prof:
            verts.append((x, y, zz))
    n = len(prof)
    for i in range(n - 1):
        faces.append((i, n + i, n + i + 1, i + 1))   # normals face up / towards the camera
    me = bpy.data.meshes.new("cyclorama")
    me.from_pydata(verts, [], faces)
    me.update()
    ob = link(bpy.data.objects.new("cyclorama", me))
    smooth(ob)
    assign(ob, make_material(hexcol, "floor"))
    return ob


def dust(env, palette, T, d, n_frames, fps, seed=3):
    """Out-of-focus particles drifting behind the subject: depth and scale for free."""
    if env.startswith("studio") or env.startswith("hdri"):
        return
    col = {"xray": "#7FD8FF", "void": "#FFFFFF"}.get(env.split(":")[0], palette[1])
    rnd = random.Random(seed)
    s = max(0.6, d / 4.0)
    total = n_frames / fps
    mat = make_material(col, "dust")
    cam_side = Vector(T) + Vector((0, -0.6 * d, 0))
    for i in range(22):
        r = rnd.uniform(0.006, 0.02) * s
        bpy.ops.mesh.primitive_ico_sphere_add(subdivisions=2, radius=r)
        o = bpy.context.active_object
        o.name = f"dust{i}"
        assign(o, mat)
        start = Vector(T) + Vector((rnd.uniform(-1.6, 1.6) * s, rnd.uniform(0.8, 5.0) * s, rnd.uniform(-2.2, 2.4) * s))
        drift = Vector((rnd.uniform(-0.15, 0.15), rnd.uniform(-0.05, 0.05), rnd.uniform(0.05, 0.25))) * s * total / 4
        o.location = start
        o.keyframe_insert("location", frame=1)
        o.location = start + drift
        o.keyframe_insert("location", frame=n_frames)


def add_light(kind, name, pos, aim, energy, color=(1, 1, 1), size=2.0, spot_deg=45):
    ld = bpy.data.lights.new(name, kind)
    ld.energy = energy
    ld.color = color
    if kind == "AREA":
        ld.shape = "DISK"
        ld.size = size
    elif kind == "SPOT":
        ld.spot_size = math.radians(spot_deg)
        ld.spot_blend = 0.4
        ld.shadow_soft_size = 0.3
    elif kind == "SUN":
        ld.angle = math.radians(8)
    lo = link(bpy.data.objects.new(name, ld))
    lo.location = pos
    lo.rotation_euler = (Vector(aim) - Vector(pos)).to_track_quat("-Z", "Y").to_euler()
    return lo


def haze(world, density=0.01, anisotropy=0.5):
    """Thin volumetric atmosphere: light shafts and depth for mood lighting."""
    nt = world.node_tree
    out = next(n for n in nt.nodes if n.type == "OUTPUT_WORLD")
    vol = nt.nodes.new("ShaderNodeVolumePrincipled")
    vol.inputs["Density"].default_value = density
    vol.inputs["Anisotropy"].default_value = anisotropy
    nt.links.new(vol.outputs[0], out.inputs["Volume"])
    ee = bpy.context.scene.eevee
    for attr, val in (("volumetric_tile_size", "8"), ("volumetric_samples", 32), ("volumetric_end", 40.0),
                      ("use_volumetric_shadows", True)):
        try:
            setattr(ee, attr, val)
        except Exception:
            pass


def build_lights(preset, T, d):
    """At most 3 lights, placed around the camera target T, scaled with camera distance d."""
    s = max(0.6, d / 4.0)
    T = Vector(T)
    P = lambda x, y, z: T + Vector((x, y, z)) * s * 1.6
    E = s * s
    if preset == "studio":
        add_light("AREA", "key", P(-2.0, -2.4, 2.8), T, 240 * E, (1, 0.93, 0.84), 3.5 * s)      # warm soft key
        add_light("AREA", "fill", P(2.4, -1.8, 1.0), T, 50 * E, (0.85, 0.92, 1), 4 * s)       # HDRI does most fill
        add_light("AREA", "rim_l", P(-1.6, 2.4, 1.8), T, 380 * E, (0.75, 0.88, 1), 1.2 * s)   # twin back rims:
        add_light("AREA", "rim_r", P(1.7, 2.3, 2.0), T, 420 * E, (1, 0.82, 0.62), 1.2 * s)    # edge definition both sides
    elif preset == "dramatic":
        add_light("SPOT", "key", P(-2.2, -1.8, 3.0), T, 1600 * E, (1, 0.93, 0.85), spot_deg=38)
        add_light("AREA", "rim", P(1.8, 2.4, 1.8), T, 650 * E, (0.85, 0.9, 1), 1.5 * s)
        add_light("AREA", "rim_warm", P(-1.9, 2.2, 1.2), T, 300 * E, (1, 0.78, 0.55), 1.2 * s)
    elif preset == "sunset":
        add_light("SUN", "sun", P(-3, 2, 0.8), T, 4.0, (1.0, 0.55, 0.3))
        add_light("AREA", "sky", P(2, -2, 2.5), T, 160 * E, (0.55, 0.65, 1.0), 4 * s)
    elif preset == "night":
        add_light("SUN", "moon", P(2, -1, 3), T, 1.6, (0.6, 0.7, 1.0))
        add_light("AREA", "rim", P(-1.5, 2.5, 1.5), T, 450 * E, (0.45, 0.6, 1.0), 2 * s)
        add_light("AREA", "fill", P(1.5, -2.5, 1.0), T, 140 * E, (0.75, 0.8, 1.0), 3 * s)
    elif preset == "clinical":
        add_light("AREA", "top", P(0, -0.5, 3.0), T, 700 * E, (0.95, 0.98, 1.0), 5 * s)
        add_light("AREA", "front", P(0, -3.0, 1.0), T, 250 * E, (1, 1, 1), 4 * s)
    elif preset == "xray":
        add_light("AREA", "rim", P(0, 2.5, 2.0), T, 300 * E, (0.4, 0.8, 1.0), 2 * s)
        add_light("AREA", "fill", P(0, -3, 1), T, 60 * E, (0.6, 0.8, 1.0), 3 * s)


# =============================================================================
# render settings
# =============================================================================

def setup_cycles(sc, res):
    """Path-traced final renders: Metal GPU, adaptive sampling + OpenImageDenoise, production light paths."""
    sc.render.engine = "CYCLES"
    try:                                            # use every Metal GPU device
        prefs = bpy.context.preferences.addons["cycles"].preferences
        prefs.compute_device_type = "METAL"
        prefs.get_devices()
        use_cpu = os.environ.get("REEL_CYCLES_CPU", "0") == "1"    # hybrid CPU+GPU is usually slower on Apple Silicon
        for d in prefs.devices:
            d.use = (d.type != "CPU") or use_cpu
        for attr, val in json.loads(os.environ.get("REEL_CYCLES_PREFS", "{}")).items():
            try:
                setattr(prefs, attr, val)
            except Exception as e:
                print(f"[kit] pref {attr} failed: {e}")
        print("[kit] Cycles devices:", [(d.name, d.type, d.use) for d in prefs.devices],
              "metalrt:", getattr(prefs, "metalrt", "?"), "kernel opt:", getattr(prefs, "kernel_optimization_level", "?"))
        sc.cycles.device = "GPU"
    except Exception as e:
        print(f"[kit] Metal GPU not available ({e}); Cycles on CPU")
    cy = sc.cycles
    for attr, val in (("samples", res.get("cycles_samples", 256)), ("use_adaptive_sampling", True),
                      ("adaptive_threshold", 0.01), ("adaptive_min_samples", 32),
                      ("use_denoising", True), ("denoiser", "OPENIMAGEDENOISE"),
                      ("denoising_input_passes", "RGB_ALBEDO_NORMAL"), ("denoising_prefilter", "ACCURATE"),
                      ("max_bounces", 12), ("diffuse_bounces", 4), ("glossy_bounces", 4),
                      ("transmission_bounces", 12), ("transparent_max_bounces", 24), ("volume_bounces", 1),
                      ("caustics_reflective", False), ("caustics_refractive", False),
                      ("sample_clamp_indirect", 10.0), ("volume_step_rate", 4.0), ("volume_max_steps", 256),
                      ("use_animated_seed", True)):
        try:
            setattr(cy, attr, val)
        except Exception:
            pass
    try:
        sc.cycles.denoising_use_gpu = True
    except Exception:
        pass
    bench = os.environ.get("REEL_BENCH")                 # benchmarking only: {"attr": value} overrides
    if bench:
        for attr, val in json.loads(bench).items():
            try:
                setattr(cy, attr, val)
            except Exception as e:
                print(f"[kit] bench override {attr} failed: {e}")
    sc.render.use_persistent_data = True           # keeps BVH/textures between frames of the shot
    sc.render.film_transparent = False


def setup_render(res, n_frames, out_dir, effects):
    sc = bpy.context.scene
    if res.get("engine") == "CYCLES":
        setup_cycles(sc, res)
    else:
        for eng in ("BLENDER_EEVEE_NEXT", "BLENDER_EEVEE"):
            try:
                sc.render.engine = eng
                break
            except TypeError:
                continue
    sc.render.resolution_x = res["width"]
    sc.render.resolution_y = res["height"]
    sc.render.resolution_percentage = 100
    sc.render.fps = res["fps"]
    sc.frame_start = 1
    sc.frame_end = n_frames
    sc.render.film_transparent = False
    sc.render.image_settings.file_format = "PNG"
    sc.render.image_settings.color_mode = "RGB"
    sc.render.image_settings.compression = 15
    sc.render.filepath = os.path.join(out_dir, "f_")
    # resume: frames already on disk are skipped. Cycles' animated seed is a function of the frame number,
    # so a resumed frame is identical to one rendered in a single pass (no seam, same quality).
    sc.render.use_overwrite = False
    sc.render.use_placeholder = False
    ee = sc.eevee
    for attr, val in (("taa_render_samples", res["samples"]), ("use_raytracing", True),
                      ("ray_tracing_method", "SCREEN"), ("use_fast_gi", True),
                      ("fast_gi_method", "GLOBAL_ILLUMINATION"), ("use_shadows", True),
                      ("shadow_ray_count", 2), ("shadow_step_count", 8), ("clamp_surface_indirect", 10.0),
                      ("use_gtao", True), ("use_soft_shadows", True)):
        if hasattr(ee, attr):
            try:
                setattr(ee, attr, val)
            except Exception:
                pass
    try:
        ee.ray_tracing_options.resolution_scale = res.get("rt_scale", "1")   # "1" = full resolution
        ee.ray_tracing_options.use_denoise = True
    except Exception:
        pass
    sc.render.use_motion_blur = True             # moving things smear like a real camera
    sc.render.motion_blur_shutter = 0.5 if "motion_blur" not in effects else 1.0
    # "Standard" keeps the palette's hex colours exact (AgX/Filmic wash them out)
    # "Standard" keeps palette backgrounds exact (AgX turns bright palettes grey);
    # the ffmpeg grade adds bloom so clipped highlights still glow instead of looking flat.
    try:
        sc.view_settings.view_transform = "Standard"
        sc.view_settings.look = "None"
        sc.eevee.shadow_resolution_scale = 1.0          # full-resolution shadow maps (rendering skill: 2048+)
    except TypeError:
        pass


# =============================================================================
# main
# =============================================================================

def build_shot(reel, shot, duration, speak, res, out_dir, allow_custom, assets_dir):
    library = spec.load_library(os.path.join(assets_dir, "library.json"))
    palette = reel.get("style", {}).get("palette", ["#F2E8DC", "#E4572E", "#29335C"])
    scene_spec = shot["scene"]
    fps = res["fps"]
    n_frames = max(1, round(duration * fps))
    effects = scene_spec.get("effects", [])

    # time scaling: Claude's / expand's times are written for duration_est
    k = speak / shot["duration_est"] if shot.get("duration_est") else 1.0
    if "slow_motion" in effects:
        k *= 1.4
    anims = []
    for a in scene_spec.get("animations", []):
        a = dict(a)
        a["start"] = min(a["start"] * k, speak - 0.05)
        a["end"] = min(max(a["end"] * k, a["start"] + 0.05), speak)
        anims.append(a)

    objs = {}
    for o in scene_spec.get("objects", []):
        objs[o["id"]] = SceneObject(o, library, assets_dir)
    animators = {}
    hero_id = scene_spec.get("camera", {}).get("target")
    for oid, obj in objs.items():
        mine = [a for a in anims if a["target"] == oid]
        animators[oid] = Animator(obj, mine, hero=(oid == hero_id and scene_spec.get("environment") not in ("xray",)))
        bake_object(obj, animators[oid], n_frames, fps)
        play_actions(obj, mine, fps, assets_dir)

    floor_cam_z = None
    is_studio = build_world(scene_spec.get("environment", "studio"), palette, assets_dir)
    if is_studio:
        bpy.context.view_layer.update()
        lows = []
        for oid, obj in objs.items():
            if obj.spec.get("primitive") in ("plane", "text"):
                continue
            lo, hi = world_bbox([obj.root])
            if hi.z > lo.z:
                lows.append(lo.z)
        floor_z = min([0.0] + lows)
        floor_cam_z = floor_z + 0.18
        backs = [o.base_loc.y for o in objs.values() if o.spec.get("primitive") != "plane"]
        cyclorama(floor_z - 0.001, max([0.0] + backs) + 3.0, palette[0])

    cam_spec = scene_spec.get("camera", {})
    tgt = cam_spec.get("target")
    if isinstance(tgt, str) and tgt in animators:
        target_at = lambda t, an=animators[tgt]: an.at(t)[0]
    elif isinstance(tgt, list):
        target_at = lambda t, v=Vector(tgt): v
    else:
        target_at = lambda t: Vector((0, 0, 0.5))
    # rendering intelligence: build the move, measure the real framing, correct the distance, rebuild.
    # Never crop a subject; never leave the hero tiny. Distance set by hand (cam "lock": true) is respected
    # except to stop a crop.
    subjects = framing_subjects(objs, cam_spec)
    qa = {"shot": shot["id"], "preset": cam_spec.get("preset"), "distance_in": cam_spec.get("distance"),
          "adjustments": []}
    cam = build_camera(cam_spec, target_at, duration, fps, effects, floor_cam_z)
    if subjects:
        for attempt in range(5):
            ext = frame_extent(cam, subjects, n_frames)
            # judge the shot once its action has landed (last 60%): entries, falls and the opening of a
            # crash zoom are allowed to start outside or far away
            settled = [e for f, e in ext if f >= n_frames * 0.4] or [e for _, e in ext]
            fill = max(settled)
            # crops count on every frame, except templates whose subject enters from outside on purpose
            peak = fill if shot.get("template") in ENTRY_TEMPLATES else max(e for _, e in ext)
            if peak > 0.92:                     # some corner leaves the safe frame: pull back
                k = min(1.8, peak / 0.85)
            elif fill < 0.45 and not cam_spec.get("lock"):   # hero too small for a vertical Reel: push in
                k = max(0.35, fill / 0.7)
            else:
                break
            new_d = round(float(cam_spec.get("distance", 4)) * k, 3)
            qa["adjustments"].append({"from": cam_spec.get("distance", 4), "to": new_d, "peak": peak, "fill": fill})
            cam_spec = dict(cam_spec, distance=new_d)
            bpy.data.objects.remove(cam, do_unlink=True)
            cam = build_camera(cam_spec, target_at, duration, fps, effects, floor_cam_z)
        ext = frame_extent(cam, subjects, n_frames)
        settled = [e for f, e in ext if f >= n_frames * 0.4] or [e for _, e in ext]
        peak_all = max(settled) if shot.get("template") in ENTRY_TEMPLATES else max(e for _, e in ext)
        qa.update(peak=peak_all, fill=max(settled), distance_out=cam_spec.get("distance"), samples=ext,
                  framed=0.45 <= max(settled) <= 0.92)
    with open(os.path.join(out_dir, "qa.json"), "w") as f:
        json.dump(qa, f)
    dust(scene_spec.get("environment", "studio"), palette, target_at(0), float(cam_spec.get("distance", 4)),
         n_frames, fps)
    lighting = scene_spec.get("lighting", "studio")
    build_lights(lighting, target_at(0), float(cam_spec.get("distance", 4)))
    if lighting in ("dramatic", "sunset", "night") and bpy.context.scene.world:
        haze(bpy.context.scene.world, 0.012 if lighting == "dramatic" else 0.008)

    code = scene_spec.get("custom_python")
    if code:
        if allow_custom:
            print("[kit] running custom_python")
            exec(code, {"bpy": bpy, "mathutils": mathutils, "Vector": Vector,
                        "objects": {k_: v.root for k_, v in objs.items()}, "fps": fps,
                        "frames": n_frames, "scene": bpy.context.scene, "palette": palette})
        else:
            print("[kit] custom_python skipped (run with --allow-custom after reviewing it)")

    setup_render(res, n_frames, out_dir, effects)


def main():
    argv = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else []
    ap = argparse.ArgumentParser()
    ap.add_argument("--job", required=True)
    ap.add_argument("--shot", type=int, required=True)
    ap.add_argument("--duration", type=float, required=True)
    ap.add_argument("--speak", type=float)
    ap.add_argument("--out", required=True)
    ap.add_argument("--preview", action="store_true")
    ap.add_argument("--allow-custom", action="store_true")
    ap.add_argument("--save-blend", action="store_true", help="also save shot.blend for inspection")
    ap.add_argument("--no-render", action="store_true")
    ap.add_argument("--still", type=float, nargs="*", help="render only stills at these fractions of the shot (e.g. 0 0.5 1)")
    args = ap.parse_args(argv)

    with open(os.path.join(args.job, "reel.json"), encoding="utf-8") as f:
        reel = json.load(f)
    shot = next(s for s in reel["shots"] if s["id"] == args.shot)
    res = spec.PREVIEW if args.preview else spec.FINAL
    if os.environ.get("REEL_RES_OVERRIDE"):              # benchmarking / per-shot engine choice
        res = dict(res, **json.loads(os.environ["REEL_RES_OVERRIDE"]))
    os.makedirs(args.out, exist_ok=True)

    bpy.ops.wm.read_factory_settings(use_empty=True)
    assets_dir = os.path.join(spec.ROOT, "assets")
    build_shot(reel, shot, args.duration, args.speak or args.duration, res, args.out,
               args.allow_custom, assets_dir)
    if args.save_blend:
        bpy.ops.wm.save_as_mainfile(filepath=os.path.join(args.out, f"shot{args.shot:02d}.blend"))
    sc = bpy.context.scene
    if args.still is not None:
        for frac in args.still or [0.5]:
            f = max(1, min(sc.frame_end, 1 + round(frac * (sc.frame_end - 1))))
            sc.frame_set(f)
            sc.render.filepath = os.path.join(args.out, f"still_{args.shot:02d}_{f:04d}.png")
            bpy.ops.render.render(write_still=True)
    elif not args.no_render:
        bpy.ops.render.render(animation=True)
    print(f"[kit] shot {args.shot} done: {bpy.context.scene.frame_end} frames")


if __name__ == "__main__":
    main()
