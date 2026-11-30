"""Download a curated set of free assets and register them in assets/library.json.

    python fetch_assets.py              # starter set (about 60 MB)
    python fetch_assets.py --res 2k     # sharper textures, bigger files
    python fetch_assets.py --add polyhaven:<asset_id> <library_name>   # any Poly Haven model
    python fetch_assets.py --humans     # Blender Studio Human Base Meshes (CC0): bodies, skeleton, head
    python fetch_assets.py --anatomy    # BodyParts3D 4.0 (CC BY 4.0): scanned organs, skeleton, skull

Sources (all free):
  * Poly Haven (CC0, no credit required): 3D models as glTF and HDRI skies.
  * NASA (public domain): Earth and Moon colour maps for the built-in planets.

Downloaded models replace built-in assets of the same name (e.g. apple, rock, tree);
the built-in version stays as a fallback if the file goes missing.
Re-upload assets/library.json to the Claude Project afterwards (auto_reel.py reads it directly).
"""

import argparse
import json
import os
import ssl
import sys
import urllib.request

ROOT = os.path.dirname(os.path.abspath(__file__))
ASSETS = os.path.join(ROOT, "assets")
LIB = os.path.join(ASSETS, "library.json")
UA = "reel-studio-assets/0.1"
API = "https://api.polyhaven.com"
MAX_MB = 40          # skip film-grade models: they slow every render

# Poly Haven model id -> (library name, one-line description for Claude)
MODELS = {
    "food_apple_01": ("apple", "realistic red apple"),
    "lemon": ("lemon", "realistic lemon"),
    "food_avocado_01": ("avocado", "avocado, halved"),
    "croissant": ("croissant", "croissant pastry"),
    "boulder_01": ("rock", "realistic boulder"),
    "moon_rock_01": ("moon_rock", "grey cratered rock, good as asteroid or meteorite"),
    "lightbulb_01": ("lightbulb", "glass light bulb"),
    "industrial_microscope": ("microscope", "lab microscope"),
    "magnifying_glass_01": ("magnifying_glass", "magnifying glass"),
    "alarm_clock_01": ("alarm_clock", "retro alarm clock, good for time/sleep topics"),
    "bronze_shark_statue": ("shark", "shark (bronze statue look)"),
    "bronze_whale_statue": ("whale", "whale (bronze statue look)"),
    "marble_bust_01": ("bust", "classical marble head bust, a face without acting"),
    "football": ("football", "soccer ball"),
    "baseball_01": ("baseball", "baseball"),
    "chemistry_set": ("chemistry_set", "flasks and test tubes"),
    "bunsen_burner": ("bunsen_burner", "lab bunsen burner"),
    "digital_wrist_watch": ("watch", "digital wrist watch"),
    "classic_laptop": ("laptop", "laptop computer"),
    "medical_box": ("first_aid_kit", "first aid box"),
    "can_rusted": ("can", "rusty tin can"),
}
# Blender Studio "Human Base Meshes" (CC0). collection in the bundle -> (library name, description, real height m)
HBM_URL = "https://mirror.freedif.org/blender/demo/asset-bundles/human-base-meshes/human-base-meshes-bundle-v1.4.1.zip"
HBM_DIR = os.path.join(ASSETS, "vendor", "human-base-meshes")
HUMANS = {
    "Body Male - Stylized": ("human_body_stylized", "stylised male body, neutral pose (great with material=xray)", 1.75),
    "Body Female - Stylized": ("human_body_female_stylized", "stylised female body, neutral pose", 1.65),
    "Body Male - Realistic": ("human_body_realistic", "realistic male body, neutral pose", 1.75),
    "Body Female - Realistic": ("human_body_female_realistic", "realistic female body, neutral pose", 1.65),
    "Skeleton - Realistic": ("skeleton", "full realistic human skeleton", 1.75),
    "Head (Animation) - Realistic": ("human_head_realistic", "realistic human head", 0.25),
}
HBM_EXTRACT = r"""
import bpy, sys, json
src_path, out_dir, mapping = sys.argv[sys.argv.index("--") + 1:][:3]
mapping = json.loads(mapping)
for coll_name, name in mapping.items():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    with bpy.data.libraries.load(src_path, link=False) as (src, dst):
        dst.collections = [coll_name]
    coll = dst.collections[0]
    for o in coll.all_objects:
        bpy.context.scene.collection.objects.link(o)
    for t in list(bpy.data.texts):           # keep the asset files script-free
        bpy.data.texts.remove(t)
    import os
    os.makedirs(os.path.join(out_dir, name), exist_ok=True)
    bpy.ops.wm.save_as_mainfile(filepath=os.path.join(out_dir, name, name + ".blend"), compress=True)
    print("[hbm]", name, len(coll.all_objects))
"""
# BodyParts3D 4.0 (DBCLS), CC BY 4.0: real scanned anatomy of one adult male, one shared coordinate
# system in mm (Z up, -Y = front, +X = body's left). Library name -> FMA concept ids (PART-OF tree).
BP3D_BASE = "https://dbarchive.biosciencedbc.jp/data/bodyparts3d/LATEST"
BP3D_DIR = os.path.join(ASSETS, "vendor", "bodyparts3d")
BP3D_CREDIT = "BodyParts3D, © The Database Center for Life Science licensed under CC Attribution 4.0 International"
LIMBS = ["FMA23130", "FMA23131", "FMA23464", "FMA23465", "FMA23467", "FMA23468", "FMA9713", "FMA9714",
         "FMA24474", "FMA24475", "FMA24486", "FMA24487", "FMA24477", "FMA24478", "FMA24480", "FMA24481",
         "FMA11343", "FMA11344"]
ANATOMY = {   # name: (concepts, description, look colour, look material)
    "brain": (["FMA50801"], "real human brain (scanned)", "#E9A6AE", "organic"),
    "heart": (["FMA7088"], "real human heart with vessels (scanned)", "#A8232E", "organic"),
    "lungs": (["FMA7309", "FMA7310", "FMA7394"], "lungs shaped from the real airway tree, with trachea", "#E3848F", "organic"),
    "stomach": (["FMA7148"], "real human stomach (scanned)", "#D9767A", "organic"),
    "liver": (["FMA7197"], "real human liver (scanned)", "#7E2B21", "organic"),
    "kidneys": (["FMA7204", "FMA7205"], "real pair of kidneys (scanned)", "#8E3329", "organic"),
    "intestine": (["FMA7200", "FMA7201"], "real small and large intestine (scanned)", "#E39A86", "organic"),
    "bladder": (["FMA15900"], "real urinary bladder (scanned)", "#E2B24A", "organic"),
    "esophagus": (["FMA7131"], "real oesophagus (scanned)", "#D98F86", "organic"),
    "pancreas": (["FMA7198"], "real pancreas (scanned)", "#E8B07A", "organic"),
    "skeleton": (["FMA23881"] + LIMBS, "full real human skeleton (scanned)", "#EFE6D2", "matte"),
    "skull": (["FMA46565"], "real human skull (scanned)", "#EFE6D2", "matte"),
    "rib_cage": (["FMA7480"], "real rib cage (scanned)", "#EFE6D2", "matte"),
    "spine": (["FMA13478"], "real vertebral column (scanned)", "#EFE6D2", "matte"),
}
BP3D_SKIP = ("eyeball", "chamber", "lens", "vitreous", "cornea", "iris")     # soft tissue inside "skeletal system"
BP3D_BUILD = r"""
import bpy, sys, json, os
args = sys.argv[sys.argv.index("--") + 1:]
plan = json.load(open(args[0]))
import bmesh


def lung_volume(files, label):
    # BodyParts3D has no lung surface: wrap the real airway/vessel tree of one lung in a hull,
    # then voxel-remesh and smooth it into lung tissue
    before = set(bpy.data.objects)
    for f in files:
        bpy.ops.wm.obj_import(filepath=f, forward_axis="Y", up_axis="Z")
    parts = [o for o in bpy.data.objects if o not in before and o.type == "MESH"]
    bm = bmesh.new()
    for o in parts:
        for v in o.data.vertices:
            bm.verts.new(o.matrix_world @ v.co)
    bmesh.ops.convex_hull(bm, input=bm.verts)
    me = bpy.data.meshes.new(label)
    bm.to_mesh(me)
    bm.free()
    for o in parts:
        bpy.data.objects.remove(o, do_unlink=True)
    hull = bpy.data.objects.new(label, me)
    bpy.context.scene.collection.objects.link(hull)
    rm = hull.modifiers.new("remesh", "REMESH"); rm.mode = "VOXEL"; rm.voxel_size = 6.0      # mm
    sm = hull.modifiers.new("smooth", "SMOOTH"); sm.iterations = 12; sm.factor = 0.8
    bpy.context.view_layer.objects.active = hull
    for m in list(hull.modifiers):
        bpy.ops.object.modifier_apply(modifier=m.name)
    return hull


for name, files in plan["assets"].items():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    objs = []
    if name == "lungs":
        g = plan["groups"]["lungs"]
        objs = [lung_volume(g["right"], "right_lung"), lung_volume(g["left"], "left_lung")]
        files = g["trachea"]
    for f in files:
        before = set(bpy.data.objects)
        bpy.ops.wm.obj_import(filepath=f, forward_axis="Y", up_axis="Z")   # keep BodyParts3D axes
        objs += [o for o in bpy.data.objects if o not in before and o.type == "MESH"]
    if not objs:
        print("[bp3d-fail]", name); continue
    bpy.ops.object.select_all(action="DESELECT")
    for o in objs:
        o.select_set(True)
        o.data.materials.clear()
    bpy.context.view_layer.objects.active = objs[0]
    if len(objs) > 1:
        bpy.ops.object.join()
    o = bpy.context.view_layer.objects.active
    o.name = name
    o.scale = (0.001, 0.001, 0.001)                  # mm -> m
    bpy.ops.object.transform_apply(location=False, rotation=True, scale=True)
    for poly in o.data.polygons:
        poly.use_smooth = True
    if len(o.data.polygons) < 6000:                  # a few BodyParts3D organs are coarse: smooth them
        sd = o.modifiers.new("smooth", "SUBSURF"); sd.levels = sd.render_levels = 2
    out = os.path.join(plan["out"], name)
    os.makedirs(out, exist_ok=True)
    bpy.ops.wm.save_as_mainfile(filepath=os.path.join(out, name + ".blend"), compress=True)
    print("[bp3d]", name, len(o.data.polygons))
"""
HDRIS = ["studio_small_09", "brown_photostudio_02", "kloofendal_48d_partly_cloudy_puresky", "satara_night"]
COMMONS = "https://commons.wikimedia.org/wiki/Special:FilePath/"
TEXTURES = {   # NASA, public domain (Wikimedia Commons mirrors first: NASA servers are often slow)
    "earth.jpg": [COMMONS + "Whole_world_-_land_and_oceans.jpg?width=4096",
                  "https://eoimages.gsfc.nasa.gov/images/imagerecords/57000/57752/land_shallow_topo_2048.jpg"],
    "moon.jpg": [COMMONS + "Moon_texture.jpg?width=4096",
                 "https://svs.gsfc.nasa.gov/vis/a000000/a004700/a004720/lroc_color_poles_1k.jpg"],
}


def _ctx():
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        for p in ("/etc/ssl/cert.pem",):
            if os.path.exists(p):
                return ssl.create_default_context(cafile=p)
        return ssl.create_default_context()


CTX = _ctx()


def get(url, timeout=60):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout, context=CTX) as r:
        return r.read()


def save(url, path):
    if os.path.exists(path) and os.path.getsize(path) > 0:
        return False
    os.makedirs(os.path.dirname(path), exist_ok=True)
    data = get(url)
    tmp = path + ".part"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, path)
    return True


def load_lib():
    with open(LIB, encoding="utf-8") as f:
        return json.load(f)


def save_lib(lib):
    with open(LIB, "w", encoding="utf-8") as f:
        f.write("{\n")
        f.write(f'  "_readme": {json.dumps(lib["_readme"])},\n  "assets": [\n')
        f.write(",\n".join("    " + json.dumps(a) for a in lib["assets"]))
        f.write("\n  ]\n}\n")


def register(lib, entry):
    for i, a in enumerate(lib["assets"]):
        if a["name"] == entry["name"]:
            if a.get("file") == "builtin":
                entry["fallback"] = "builtin"
            elif a.get("fallback"):
                entry["fallback"] = a["fallback"]
            lib["assets"][i] = entry
            return
    lib["assets"].append(entry)


def fetch_model(pid, name, desc, res):
    files = json.loads(get(f"{API}/files/{pid}"))
    info = json.loads(get(f"{API}/info/{pid}"))
    g = files["gltf"].get(res) or files["gltf"]["1k"]
    g = g["gltf"]
    total = g.get("size", 0) + sum(inc.get("size", 0) for inc in g.get("include", {}).values())
    if total > MAX_MB * 1e6:
        raise ValueError(f"{total / 1e6:.0f} MB is over the {MAX_MB} MB limit (too heavy to render fast)")
    folder = os.path.join(ASSETS, "models", name)
    main = os.path.join(folder, os.path.basename(g["url"]))
    save(g["url"], main)
    for rel, inc in g.get("include", {}).items():
        save(inc["url"], os.path.join(folder, rel))
    dims = info.get("dimensions") or [1000]
    return {"name": name, "file": os.path.relpath(main, ASSETS), "desc": desc,
            "size_m": round(max(dims) / 1000, 3), "license": "CC0",
            "credit": "Poly Haven (" + ", ".join(info.get("authors", {})) + ")", "source": f"polyhaven:{pid}"}


def fetch_humans(lib):
    import glob
    import zipfile
    blend = glob.glob(os.path.join(HBM_DIR, "*", "human_base_meshes_bundle.blend"))
    if not blend:
        os.makedirs(HBM_DIR, exist_ok=True)
        z = os.path.join(HBM_DIR, "hbm.zip")
        save(HBM_URL, z)
        with zipfile.ZipFile(z) as zf:
            zf.extractall(HBM_DIR)
        os.remove(z)
        blend = glob.glob(os.path.join(HBM_DIR, "*", "human_base_meshes_bundle.blend"))
    mapping = {coll: name for coll, (name, _, _) in HUMANS.items()}
    blender = "/Applications/Blender.app/Contents/MacOS/Blender"
    import subprocess
    p = subprocess.run([blender, "-b", "--factory-startup", "--disable-autoexec", "-noaudio", "--python-expr",
                        HBM_EXTRACT, "--", blend[0], os.path.join(ASSETS, "models"), json.dumps(mapping)],
                       capture_output=True, text=True)
    done = [ln.split()[1] for ln in p.stdout.splitlines() if ln.startswith("[hbm]")]
    for coll, (name, desc, h) in HUMANS.items():
        if name in done:
            look = {"color": "#EFE6D2", "material": "matte"} if name == "skeleton" else {"color": "#E8B49A", "material": "skin"}
            register(lib, {"name": name, "file": f"models/{name}/{name}.blend", "desc": desc, "size_m": h, "look": look,
                           "license": "CC0", "credit": "Blender Studio, Human Base Meshes", "source": "blender:human-base-meshes"})
            print(f"human  {name}")
        else:
            print(f"human  {name} failed")
    return done


def fetch_anatomy(lib):
    import collections
    import csv
    import subprocess
    import zipfile
    obj_dir = os.path.join(BP3D_DIR, "partof_BP3D_4.0_obj_99")
    if not os.path.isdir(obj_dir):
        os.makedirs(BP3D_DIR, exist_ok=True)
        for f in ("partof_parts_list_e.txt", "partof_element_parts.txt", "README_e.html"):
            save(f"{BP3D_BASE}/{f}", os.path.join(BP3D_DIR, f))
        z = os.path.join(BP3D_DIR, "partof.zip")
        save(f"{BP3D_BASE}/partof_BP3D_4.0_obj_99.zip", z)
        with zipfile.ZipFile(z) as zf:
            zf.extractall(BP3D_DIR)
        os.remove(z)
    names = {r["concept id"]: r["en"] for r in csv.DictReader(open(os.path.join(BP3D_DIR, "partof_parts_list_e.txt")), delimiter="\t")}
    elems = collections.defaultdict(list)
    for r in csv.DictReader(open(os.path.join(BP3D_DIR, "partof_element_parts.txt")), delimiter="\t"):
        elems[r["concept id"]].append(r["element file id"])
    specific = {}                                  # element -> most specific concept name
    for c, es in elems.items():
        for e in es:
            if e not in specific or len(elems[c]) < len(elems[specific[e]]):
                specific[e] = c

    def files(concepts):
        out = []
        for c in concepts:
            for e in elems[c]:
                if any(k in names[specific[e]].lower() for k in BP3D_SKIP):
                    continue
                p = os.path.join(obj_dir, e + ".obj")
                if os.path.exists(p) and p not in out:
                    out.append(p)
        return out

    def bbox(paths):
        lo, hi = [1e9] * 3, [-1e9] * 3
        for p in paths:
            for ln in open(p):
                if ln.startswith("v "):
                    v = [float(x) for x in ln.split()[1:4]]
                    lo = [min(a, b) for a, b in zip(lo, v)]
                    hi = [max(a, b) for a, b in zip(hi, v)]
        return lo, hi

    plan = {"out": os.path.join(ASSETS, "models"), "assets": {},
            "groups": {"lungs": {"right": files(["FMA7309"]), "left": files(["FMA7310"]), "trachea": files(["FMA7394"])}}}
    anatomy = {"credit": BP3D_CREDIT, "units": "mm", "organs": {}, "landmarks": {}}
    for name, (concepts, desc, col, mat) in ANATOMY.items():
        fs = files(concepts)
        plan["assets"][name] = fs
        lo, hi = bbox(fs)
        anatomy["organs"][name] = {"center": [round((a + b) / 2, 1) for a, b in zip(lo, hi)],
                                   "size": [round(b - a, 1) for a, b in zip(lo, hi)]}
    # landmarks used to map this body onto the stylised body in the x-ray template
    all_lo, all_hi = bbox([os.path.join(obj_dir, f) for f in os.listdir(obj_dir) if f.endswith(".obj")])
    jaw_lo, _ = bbox(files(["FMA52748"]))
    hip_lo, _ = bbox(files(["FMA16586", "FMA16587"]))
    rib_lo, rib_hi = bbox(files(["FMA7480"]))
    skull_lo, skull_hi = bbox(files(["FMA46565"]))
    anatomy["landmarks"] = {"floor": all_lo[2], "top": all_hi[2], "chin": jaw_lo[2], "crotch": hip_lo[2],
                            "rib_half_width": (rib_hi[0] - rib_lo[0]) / 2, "rib_y_center": (rib_hi[1] + rib_lo[1]) / 2,
                            "skull_half_width": (skull_hi[0] - skull_lo[0]) / 2, "skull_y_center": (skull_hi[1] + skull_lo[1]) / 2}
    plan_path = os.path.join(BP3D_DIR, "build_plan.json")
    with open(plan_path, "w") as f:
        json.dump(plan, f)
    p = subprocess.run(["/Applications/Blender.app/Contents/MacOS/Blender", "-b", "--factory-startup", "--disable-autoexec",
                        "-noaudio", "--python-expr", BP3D_BUILD, "--", plan_path], capture_output=True, text=True)
    done = [ln.split()[1] for ln in p.stdout.splitlines() if ln.startswith("[bp3d]")]
    for name, (concepts, desc, col, mat) in ANATOMY.items():
        if name not in done:
            print(f"anat   {name} failed")
            continue
        sz = max(anatomy["organs"][name]["size"]) / 1000
        register(lib, {"name": name, "file": f"models/{name}/{name}.blend", "desc": desc, "size_m": round(sz, 3),
                       "look": {"color": col, "material": mat}, "license": "CC BY 4.0", "credit": BP3D_CREDIT,
                       "credit_required": True, "source": "bodyparts3d:" + "+".join(concepts)})
        print(f"anat   {name}  ({len(plan['assets'][name])} parts, {sz:.2f} m)")
    with open(os.path.join(ASSETS, "anatomy.json"), "w") as f:
        json.dump(anatomy, f, indent=1)
    return done


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--res", default="1k", choices=["1k", "2k", "4k"])
    ap.add_argument("--add", nargs=2, metavar=("polyhaven:ID", "NAME"))
    ap.add_argument("--humans", action="store_true", help="only fetch the Blender Studio human meshes")
    ap.add_argument("--anatomy", action="store_true", help="only fetch BodyParts3D organs and bones")
    args = ap.parse_args()
    lib = load_lib()
    if args.anatomy:
        fetch_anatomy(lib)
        save_lib(lib)
        return 0
    if args.humans:
        fetch_humans(lib)
        save_lib(lib)
        return 0

    if args.add:
        pid = args.add[0].split(":", 1)[-1]
        e = fetch_model(pid, args.add[1], args.add[1].replace("_", " "), args.res)
        register(lib, e)
        save_lib(lib)
        print(f"added {e['name']} ({e['size_m']} m)")
        return 0

    for pid, (name, desc) in MODELS.items():
        try:
            e = fetch_model(pid, name, desc, args.res)
            register(lib, e)
            print(f"model  {name:<16} {e['size_m']} m")
        except Exception as ex:
            print(f"model  {name:<16} skipped ({ex.__class__.__name__}: {ex})")
    for hid in HDRIS:
        try:
            files = json.loads(get(f"{API}/files/{hid}"))
            url = files["hdri"]["2k"]["hdr"]["url"]
            save(url, os.path.join(ASSETS, "hdri", f"{hid}.hdr"))
            print(f"hdri   {hid}")
        except Exception as ex:
            print(f"hdri   {hid} skipped ({ex.__class__.__name__}: {ex})")
    for fname, urls in TEXTURES.items():
        for url in urls:
            try:
                save(url, os.path.join(ASSETS, "textures", fname))
                print(f"tex    {fname}")
                break
            except Exception as ex:
                print(f"tex    {fname} from {url.split('/')[2]} failed ({ex.__class__.__name__})")
    save_lib(lib)
    print("library.json updated. Re-upload it to the Claude Project if you use the app by hand.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
