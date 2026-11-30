"""Fast tests for the parts that run outside Blender.

    python -m unittest discover tests          # from the reel-studio folder
"""

import copy
import json
import os
import shutil
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import spec  # noqa: E402
from assemble import group_times  # noqa: E402
from expand import apply_fix, caption_groups, expand_job, parse_reel_txt  # noqa: E402
from validate import validate, validate_job  # noqa: E402

SAMPLE = os.path.join(ROOT, "jobs", "2026-11-18-swallow-gum", "reel.txt")
ALL = os.path.join(ROOT, "tests", "fixtures", "all-templates", "reel.txt")


def load_txt(path):
    with open(path, encoding="utf-8") as f:
        reel, notes, errors = parse_reel_txt(f.read())
    return reel, notes, errors


class ExpandTests(unittest.TestCase):
    def test_sample_expands_and_validates(self):
        reel, notes, errors = load_txt(SAMPLE)
        self.assertEqual(errors, [])
        self.assertEqual(len(reel["shots"]), 6)
        self.assertEqual(reel["voice"], {"engine": "kokoro", "voice": "am_michael", "speed": 1.0})
        self.assertEqual(reel["style"]["palette"], ["#F2E8DC", "#E4572E", "#29335C"])
        self.assertEqual(len(reel["fact_check"]), 2)
        reel, fixes, warnings, errs = validate(reel)
        self.assertEqual(errs, [])

    def test_every_template_expands_and_validates(self):
        reel, notes, errors = load_txt(ALL)
        self.assertEqual(errors, [])
        templates = {s["template"] for s in reel["shots"]}
        self.assertEqual(templates, {"hook_closeup", "object_fall", "explode_parts", "scale_up",
                                     "compare_split", "custom", "orbit_reveal"})
        reel, fixes, warnings, errs = validate(reel)
        self.assertEqual(errs, [], errs)

    def test_no_camera_preset_twice_in_a_row(self):
        for path in (SAMPLE, ALL):
            reel, _, _ = load_txt(path)
            reel, *_ = validate(reel)
            presets = [s["scene"]["camera"]["preset"] for s in reel["shots"]]
            for a, b in zip(presets, presets[1:]):
                self.assertNotEqual(a, b, presets)

    def test_unknown_template_close_match_and_error(self):
        txt = "TITLE t\n1 | Hello there friend. | hook_closup obj=apple\n2 | Bye now. | wibble obj=x\n"
        reel, notes, errors = parse_reel_txt(txt)
        self.assertEqual(reel["shots"][0]["template"], "hook_closeup")
        self.assertTrue(any("unknown template 'wibble'" in e for e in errors))

    def test_custom_json_error_reported(self):
        reel, notes, errors = parse_reel_txt("1 | Hi. | custom {not json}\n")
        self.assertTrue(errors and "custom JSON" in errors[0])

    def test_expand_job_writes_json(self):
        tmp = tempfile.mkdtemp()
        try:
            shutil.copy(SAMPLE, os.path.join(tmp, "reel.txt"))
            self.assertIsNotNone(expand_job(tmp, quiet=True))
            with open(os.path.join(tmp, "reel.json")) as f:
                self.assertEqual(len(json.load(f)["shots"]), 6)
        finally:
            shutil.rmtree(tmp)


class FixMergeTests(unittest.TestCase):
    def test_fix_lines_replace_add_and_append(self):
        tmp = tempfile.mkdtemp()
        try:
            shutil.copy(SAMPLE, os.path.join(tmp, "reel.txt"))
            with open(os.path.join(tmp, "fix.txt"), "w") as f:
                f.write("```\n3 | New shot three line. | orbit_reveal obj=apple\n"
                        "7 | A brand new seventh shot. | hook_closeup obj=moon\n"
                        "STYLE grad:000000 accent:FFFFFF dark:333333\nFACT A new fact\n```\n")
            self.assertTrue(apply_fix(tmp, quiet=True))
            with open(os.path.join(tmp, "reel.txt")) as f:
                txt = f.read()
            reel, _, errors = parse_reel_txt(txt)
            self.assertEqual(errors, [])
            self.assertEqual(len(reel["shots"]), 7)
            self.assertEqual(reel["shots"][2]["narration"], "New shot three line.")
            self.assertEqual(reel["shots"][6]["template"], "hook_closeup")
            self.assertEqual(reel["style"]["palette"][0], "#000000")
            self.assertIn("A new fact", reel["fact_check"])
            self.assertTrue(os.path.exists(os.path.join(tmp, "reel.txt.bak")))
            self.assertFalse(os.path.exists(os.path.join(tmp, "fix.txt")))
        finally:
            shutil.rmtree(tmp)


class AutoReelTests(unittest.TestCase):
    def test_helpers(self):
        import auto_reel
        self.assertEqual(auto_reel.slug("What happens if you swallow a magnet?"), "swallow-magnet")
        txt = "Here you go:\n```\nTITLE x\n1 | a | hook_closeup obj=apple\n```\nthanks"
        self.assertEqual(auto_reel.code_block(txt), ["TITLE x", "1 | a | hook_closeup obj=apple"])
        with open(SAMPLE) as f:
            self.assertEqual(auto_reel.check(f.read().splitlines()), [])
        self.assertTrue(auto_reel.check(["TITLE x", "1 | Too short. | hook_closeup obj=apple"]))

    def test_pick_scores_in_code_and_gates_repeats(self):
        import auto_reel
        fake = {"structured_output": {"candidates": [
            {"topic": "A", "angle": "", "M": 5, "O": 5, "F": 5, "sources": 1, "reason": "", "explore": False},
            {"topic": "B", "angle": "", "M": 9, "O": 9, "F": 9, "sources": 3, "reason": "", "explore": False},
            {"topic": "Old", "angle": "", "M": 10, "O": 10, "F": 10, "sources": 3, "reason": "", "explore": False},
            {"topic": "X", "angle": "", "M": 4, "O": 9, "F": 8, "sources": 1, "reason": "", "explore": True},
        ]}}
        orig = auto_reel.claude
        auto_reel.claude = lambda *a, **k: fake
        try:
            import datetime as dt
            hist = [{"date": dt.date.today().isoformat(), "topic": "Old"}]
            chosen, cands = auto_reel.pick("trends", 1, hist, lambda *a: None)
            self.assertEqual(chosen[0]["topic"], "B")
            self.assertEqual(cands[0]["score"], round(0.4 * 9 + 0.27 * 9 + 0.33 * 9 + 0.5, 2))
            self.assertNotIn("Old", [c["topic"] for c in cands])
            hist4 = [{"date": "2020-01-01", "topic": f"t{i}"} for i in range(4)]   # 5th Reel explores
            chosen, _ = auto_reel.pick("trends", 1, hist4, lambda *a: None)
            self.assertEqual(chosen[0]["topic"], "X")
        finally:
            auto_reel.claude = orig


class ReviewAndLookTests(unittest.TestCase):
    def test_fix_keeps_narration_and_labels(self):
        from review import lock_narration
        orig = '4 | x | compare_split a=a b=b label_a="skin: weeks" label_b="heart: decades"'
        out = lock_narration('4 | other words | compare_split a=skin label_a="skin" label_b="heart: years" dist=9', 4,
                             "Your skin replaces its outer cells every few weeks.", orig)
        self.assertTrue(out.startswith("4 | Your skin replaces its outer cells every few weeks. | "))
        self.assertIn('label_a="skin: weeks"', out)
        self.assertIn('label_b="heart: decades"', out)
        self.assertEqual(lock_narration("not a shot line", 4, "n"), "")
        self.assertEqual(lock_narration("5 | n | orbit_reveal obj=moon", 4, "n"), "")   # wrong shot id

    def test_organ_glow_contrasts_with_xray(self):
        from expand import contrast_glow
        self.assertEqual(contrast_glow("#2EE6D6"), "#FF6B57")      # teal accent would vanish in cyan x-ray
        self.assertEqual(contrast_glow("#E4572E"), "#E4572E")      # coral stays
        self.assertEqual(contrast_glow("#F2F4F8"), "#FF6B57")      # too pale

    def test_every_organ_inside_body_height(self):
        for organ, (x, y, z) in spec.ORGANS.items():
            self.assertTrue(-1 < z < 1 and abs(x) < 0.2 and abs(y) < 0.16, organ)


class CaptionTests(unittest.TestCase):
    def test_groups_are_2_to_4_words(self):
        for text in ["What happens if you swallow a piece of gum?",
                     "So it keeps moving, sliding through your intestines with everything else.",
                     "A few days later, it leaves your body, mostly intact. Mystery solved.",
                     "One two three four five six seven eight nine ten eleven twelve thirteen"]:
            groups = caption_groups(text)
            self.assertEqual(" ".join(groups).split(), text.split())
            for g in groups:
                self.assertTrue(2 <= len(g.split()) <= 4, (text, groups))

    def test_trailing_one_word_phrase_keeps_order(self):
        # regression: merging a final one-word phrase used to crash (2 phrases) or reorder captions (3+)
        for text in ["The payoff. Wow.", "Hook. Two. Three words here. End.", "One, two words, three more words. Done."]:
            self.assertEqual(" ".join(caption_groups(text)).split(), text.split(), text)

    def test_timing_with_and_without_word_stamps(self):
        groups = ["What happens if", "you swallow gum?"]
        words = [["What", 0.0, 0.2], ["happens", 0.2, 0.5], ["if", 0.5, 0.6],
                 ["you", 0.6, 0.7], ["swallow", 0.7, 1.0], ["gum", 1.0, 1.4]]
        t = group_times(groups, words, 1.4)
        self.assertEqual(t[0][0], 0.0)
        self.assertEqual(t[1][0], 0.6)
        t2 = group_times(groups, None, 2.0)
        self.assertAlmostEqual(t2[-1][1], 2.0)
        self.assertLess(t2[0][1], t2[1][1])


class ValidateTests(unittest.TestCase):
    def setUp(self):
        reel, _, _ = load_txt(SAMPLE)
        self.reel, *_ = validate(reel)

    def test_auto_repairs(self):
        r = copy.deepcopy(self.reel)
        s1 = r["shots"][0]["scene"]
        s1["camera"]["preset"] = "dolly-in"                     # typo -> nearest preset
        s1["objects"][0]["color"] = "pinkish"                   # bad colour -> palette accent
        s1["objects"][0]["scale"] = 500                         # clamped
        s1["animations"][0]["start"], s1["animations"][0]["end"] = 2.0, 1.0   # swapped
        r["shots"][1]["scene"]["camera"]["preset"] = "dolly_in"  # same as shot 1 -> alternate
        r["shots"][3]["scene"]["objects"][1]["asset"] = "aple"  # typo -> apple
        r["shots"][2]["scene"]["lighting"] = "xrya"
        r["shots"][2]["scene"]["effects"] = ["dof"]             # no close match -> dropped
        r["voice"]["speed"] = 5
        out, fixes, warnings, errors = validate(r)
        self.assertEqual(errors, [], errors)
        self.assertEqual(out["shots"][0]["scene"]["camera"]["preset"], "dolly_in")
        self.assertNotEqual(out["shots"][1]["scene"]["camera"]["preset"], "dolly_in")
        self.assertEqual(out["shots"][0]["scene"]["objects"][0]["color"], "#E4572E")
        self.assertEqual(out["shots"][0]["scene"]["objects"][0]["scale"], 100)
        a = out["shots"][0]["scene"]["animations"][0]
        self.assertLess(a["start"], a["end"])
        self.assertEqual(out["shots"][3]["scene"]["objects"][1]["asset"], "apple")
        self.assertEqual(out["shots"][2]["scene"]["lighting"], "xray")
        self.assertEqual(out["voice"]["speed"], 2.0)
        self.assertGreaterEqual(len(fixes), 8)

    def test_real_errors(self):
        r = copy.deepcopy(self.reel)
        r["shots"] = r["shots"][:3]                                          # too few shots
        r["shots"][0]["scene"]["objects"][0] = {"id": "x", "asset": "unicorn"}  # unknown asset
        r["shots"][1]["scene"]["animations"].append({"target": "nobody", "type": "move", "to": [0, 0, 0]})
        r["shots"][0]["scene"]["custom_python"] = "pass"
        r["shots"][1]["scene"]["custom_python"] = "pass"
        _, fixes, warnings, errors = validate(r)
        text = "\n".join(errors)
        self.assertIn("3 shots", text)
        self.assertIn("unicorn", text)
        self.assertIn("nobody", text)
        self.assertIn("custom_python", text)
        self.assertIn("words", text)
        self.assertEqual(len(warnings), 2)

    def test_hdri_missing_falls_back(self):
        r = copy.deepcopy(self.reel)
        r["shots"][0]["scene"]["environment"] = "hdri:does_not_exist"
        out, fixes, _, errors = validate(r)
        self.assertEqual(errors, [])
        self.assertTrue(out["shots"][0]["scene"]["environment"].startswith("gradient:"))

    def test_validate_job_tolerates_code_fences(self):
        tmp = tempfile.mkdtemp()
        try:
            with open(os.path.join(tmp, "reel.json"), "w") as f:
                f.write("```json\n" + json.dumps(self.reel) + "\n```")
            self.assertIsNotNone(validate_job(tmp))
        finally:
            shutil.rmtree(tmp)


class LibraryTests(unittest.TestCase):
    def test_library_builtins_exist_in_kit(self):
        import ast
        lib = spec.load_library()
        with open(os.path.join(ROOT, "kit.py")) as f:
            tree = ast.parse(f.read())
        builtins = None
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign) and getattr(node.targets[0], "id", "") == "BUILTINS":
                builtins = {k.value for k in node.value.keys}
        for name, entry in lib.items():
            if entry.get("file") == "builtin":
                self.assertIn(name, builtins, name)
        for organ in spec.ORGANS:
            self.assertIn(organ, lib)


if __name__ == "__main__":
    unittest.main()
