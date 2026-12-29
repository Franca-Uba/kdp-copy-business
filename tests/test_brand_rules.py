"""AK-201 one brand rules file: config/brand_rules.yaml, read by every agent's checks.

Run: python -m unittest tests/test_brand_rules.py
"""
import os
import re
import sys
import tempfile
import unittest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(ROOT, "tools"))
sys.path.insert(0, os.path.join(ROOT, "tools", "agents"))
import brand_rules as BR  # noqa: E402


class TheFile(unittest.TestCase):
    def test_file_loads_and_validates(self):
        d = BR.load(fresh=True)
        self.assertEqual(d["_source"], "config/brand_rules.yaml")
        self.assertEqual(BR.validate(d), [])

    def test_builtin_is_a_subset_of_the_file(self):
        """The fallback never knows a rule the file doesn't (so a broken file can only be stricter-or-equal)."""
        d, b = BR.load(fresh=True), BR._builtin()
        for sec in ("claims", "banned_hooks"):
            for name, pats in b[sec].items():
                missing = set(pats) - set(d[sec].get(name) or [])
                self.assertFalse(missing, f"{sec}.{name}: {missing}")
        self.assertEqual(b["look"]["palette"], d["look"]["palette"])
        self.assertEqual(b["platforms"], {k: v for k, v in d["platforms"].items() if k != "rules"})

    def test_settled_contradictions(self):
        # 11 Dec: stress / self-care / mindful are banned in ALL copy, not a near-miss question for the owner
        for w in ("stress-free evenings", "a little self-care", "mindful colouring", "de-stress tonight"):
            self.assertTrue(BR.health_hits(w), w)
        self.assertFalse(set(BR.patterns("health_near_miss")) & set(BR.patterns("health_banned")))
        # her allowed words stay allowed
        for w in ("a relaxing, cosy evening to unwind", "slow Sunday colouring"):
            self.assertEqual(BR.health_hits(w), [], w)
        # the bold marker palette is the look; the AI editor's look notes are advice
        self.assertTrue(BR.look_notes_are_advice())


class Floor(unittest.TestCase):
    """Destroyer row 89: a file that LOADS but has lost rules must not weaken any check."""
    def load(self, mutate):
        import yaml
        d = yaml.safe_load(open(BR.PATH, encoding="utf-8"))
        mutate(d)
        with tempfile.TemporaryDirectory() as t:
            p = os.path.join(t, "r.yaml")
            with open(p, "w", encoding="utf-8") as f:
                yaml.safe_dump(d, f)
            return BR.load(p, fresh=True)

    def hits(self, d, name, text):
        return [m.group(0) for pat in d["claims"].get(name, d["banned_hooks"].get(name, []))
                for m in re.finditer(pat, text, re.I)]

    def test_gutted_health_list_still_blocks(self):
        d = self.load(lambda d: d["claims"].update(health_banned=["zzz"]))
        self.assertFalse(d["_source"].startswith("built-in"))
        self.assertTrue(self.hits(d, "health_banned", "Reduces anxiety and stress"))
        self.assertTrue(d["_floor"])

    def test_dropped_or_emptied_lists_come_back(self):
        def m(d):
            d["claims"].pop("supply_marks"); d["claims"].pop("hand_made"); d["claims"]["ip_marks"] = []
            d["banned_hooks"].pop("ai_filler")
        d = self.load(m)
        self.assertTrue(self.hits(d, "supply_marks", "made with Crayola"))
        self.assertTrue(self.hits(d, "hand_made", "hand-drawn, no AI"))
        self.assertTrue(self.hits(d, "ip_marks", "Disney"))
        self.assertTrue(self.hits(d, "ai_filler", "unleash"))

    def test_misspelt_list_name_is_refused(self):
        d = self.load(lambda d: d["claims"].update(supply_mark=d["claims"].pop("supply_marks")))
        self.assertTrue(d["_source"].startswith("built-in"), d["_source"])
        self.assertIn("supply_mark", d["_source"])

    def test_platform_limits_fall_back_per_key(self):
        d = self.load(lambda d: d.update(platforms={"tiktok": {"text": 2200}}))
        self.assertEqual(d["platforms"]["pinterest"]["text"], 490)
        self.assertEqual(d["platforms"]["tiktok"]["hashtags"], 4)
        d = self.load(lambda d: d["platforms"]["pinterest"].update(text="lots"))
        self.assertEqual(d["platforms"]["pinterest"]["text"], 490)

    def test_the_shipped_file_needs_no_floor(self):
        self.assertEqual(BR.load(fresh=True).get("_floor"), [])

    def test_self_repair_may_not_touch_the_rules(self):
        import g0_self_repair as SRP
        for f in ("config/brand_rules.yaml", "tools/brand_rules.py", "tools/agents/g6_copy_common.py"):
            self.assertTrue(any(re.search(p, f) for p in SRP.PROTECTED_PATHS), f)


class Fallback(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()

    def load(self, text=None):
        p = os.path.join(self.d, "brand_rules.yaml")
        if text is not None:
            with open(p, "w", encoding="utf-8") as fh:
                fh.write(text)
        return BR.load(p, fresh=True)

    def tearDown(self):
        BR.load(fresh=True)        # put the real file back in the cache for other tests

    def test_missing_file_uses_builtin(self):
        d = self.load()
        self.assertTrue(d["_source"].startswith("built-in"))
        self.assertIn(r"\banxiety\b", d["claims"]["health_banned"])

    def test_broken_yaml_uses_builtin(self):
        d = self.load("claims: [unclosed\n  - : :")
        self.assertTrue(d["_source"].startswith("built-in"), d["_source"])

    def test_bad_regex_is_refused(self):
        d = self.load("claims:\n  health_banned: ['(unclosed']\nbanned_hooks:\n  x: ['a']\n"
                      "look:\n  palette: {a: [1, 2, 3]}\nplatforms: {}\n")
        self.assertTrue(d["_source"].startswith("built-in"))
        self.assertIn("bad pattern", d["_source"])

    def test_empty_health_list_is_refused(self):
        d = self.load("claims:\n  health_banned: []\nbanned_hooks:\n  x: ['a']\n"
                      "look:\n  palette: {a: [1, 2, 3]}\nplatforms: {}\n")
        self.assertTrue(d["_source"].startswith("built-in"))

    def test_bad_palette_is_refused(self):
        d = self.load("claims:\n  health_banned: ['x']\nbanned_hooks:\n  x: ['a']\n"
                      "look:\n  palette: {a: [1, 2, 300]}\nplatforms: {}\n")
        self.assertTrue(d["_source"].startswith("built-in"))

    def test_unknown_list_is_empty_not_an_error(self):
        self.assertEqual(BR.patterns("no_such_list"), [])
        self.assertEqual(BR.hits("no_such_list", "anything"), [])


class AgentsReadIt(unittest.TestCase):
    """Every checker that used to keep its own copy now answers from the file."""

    def test_copy_guards(self):
        import marketing_assets
        import g6_copy_common as C
        self.assertTrue(marketing_assets.medical_claims("a stress-free hour"))
        self.assertTrue(C.medical_claims("time for self-care"))
        self.assertEqual(C.COMPETITORS, BR.patterns("competitors"))

    def test_reviewer_lists_and_look_rule(self):
        import g6_content_reviewer as R
        self.assertEqual(R.NEAR_MISS, BR.patterns("health_near_miss"))
        self.assertEqual(R.SUPPLY_MARKS, BR.patterns("supply_marks"))
        self.assertTrue(R.look_only("use a more restrained, muted palette"))

    def test_writer_limits_match_the_file(self):
        import g6_content_writer as W
        for plat, lim in W.LIMITS.items():
            self.assertEqual(lim, BR.platform_limits()[plat])

    def test_hooks_titles_listing_site_email_concepts(self):
        import g6_feels_human as FH
        import g2_common as G2
        import g5_disclosure_checker as G5
        import g6_brand_site as SITE
        import g8_email_agent as EM
        import g0_devils_advocate as DA
        self.assertEqual(FH.HARD_SELL, BR.patterns("hard_sell"))
        for pats in (G2.EXTRA_HEALTH, G5.MEDICAL):
            self.assertTrue(set(BR.patterns("health_banned")) <= set(pats))
        for rx in (SITE.BANNED, EM.MEDICAL_RE, DA.MEDICAL_RE):
            self.assertTrue(rx.search("a mindful self-care book"), rx.pattern[:60])
            self.assertIsNone(rx.search("a relaxing cosy evening"))

    def test_palette_from_file(self):
        import brand_palette
        self.assertEqual(brand_palette.MARKER, BR.palette())
        self.assertEqual(brand_palette.problems(), [])

    def test_line_art_limits_from_file(self):
        import line_art_quality as Q
        self.assertEqual(Q.limits("bold-easy"), BR.get("art.bold-easy"))


if __name__ == "__main__":
    unittest.main()
