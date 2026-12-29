"""AK-208: two new angles from the Copilot review: spot_the_detail (mini-challenge) and marker_test (trust).
Run: python -m unittest tests/test_ak205_new_angles.py
Everything is mocked: no network, no renders, no posting."""
import copy
import datetime as dt
import json
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "tools" / "agents"))
sys.path.insert(0, str(REPO / "tools"))
sys.path.insert(0, str(REPO / "tests"))
import g2_common as GC  # noqa: E402
import g0_devils_advocate as DA  # noqa: E402
import marketing_assets as MA  # noqa: E402
import brand_rules as BR  # noqa: E402
import g6_creative_director as D  # noqa: E402
import g6_content_writer as W  # noqa: E402
import g6_content_reviewer as R  # noqa: E402
import g6_copy_common as C  # noqa: E402
import g6_performance_reader as PR  # noqa: E402
import g6_video_finish as VF  # noqa: E402
import brand_palette as BP  # noqa: E402

NEW = ("spot_the_detail", "marker_test")
START = dt.date(2026, 12, 14)
ALL = ["tiktok", "instagram_reels", "youtube_shorts", "pinterest"]

# a real book's spec (The Hedgewitch's Cottage, out/the-hedgewitch-s-cottage/concept.json), trimmed
CONCEPT = {
    "concept_id": "hw", "title": "The Hedgewitch's Cottage", "niche_keyword": "cottagecore coloring book",
    "design_count": 3, "front_matter_pages": 2, "page_count": 8,
    "angle": ["bold_easy", "single_sided", "narrative_thread"],
    "style": {"line_weight": "thick uniform outlines, about 4-5 pt at print size",
              "layout": "one framed scene per page, printed single-sided"},
    "page_plan": [
        {"n": 1, "subject": "A round wooden front door with an iron knocker, flanked by climbing roses and a sleeping cat"},
        {"n": 2, "subject": "The broom cupboard with three straw brooms, a dustpan and an owl perched on the top shelf"},
        {"n": 3, "subject": "Wild garlic and nettles drying from a ceiling rack"},     # no findable detail
    ],
}
PAGES = {1: "001-a-round-wooden-front-door-with-an-iron-knock",
         2: "002-the-broom-cupboard-with-three-straw-brooms-a",
         3: "003-wild-garlic-and-nettles-drying-from-a-ceiling"}


def asset(kind, template, i, page, plats=ALL):
    a = {"path": f"x/{template}_{i}.{'jpg' if kind == 'pinterest_pin' else 'mp4'}", "type": kind,
         "template": template, "platforms": plats, "variant_id": f"hw:{kind}:{template}:{i}",
         "alt_text": "alt", "design_ids": [f"{PAGES[page]}-{template}-{i}"], "dedupe_group": f"hw:{i}",
         "visual_dhash": "0" * 16}
    a.update(BP.look_stamp(kind))
    return a


def manifest(pages=(1, 2, 3)):
    m = {"book": {"slug": "hw", "title": CONCEPT["title"], "spelling": "us"}, "assets": []}
    for j, p in enumerate(pages):
        m["assets"] += [asset("video_marker", "marker_closeup", 10 * j + 0, p),
                        asset("video_bloom", "colour_bloom", 10 * j + 1, p),
                        asset("pinterest_pin", "bloom_pin", 10 * j + 2, p, ["pinterest"]),
                        asset("pinterest_pin", "minimal_frame", 10 * j + 3, p, ["pinterest"])]
    return m


def brief(concept=CONCEPT, m=None, stats=None, kept=None, seed=7):
    return D.build_brief(m or manifest(), concept, START, stats or {}, seed, rules=D.MIX_DEFAULTS, kept=kept)


class Library(unittest.TestCase):
    def test_entries_follow_the_library_shape(self):
        for k in NEW:
            ang = D.ANGLES[k]
            self.assertIn(k, D.V3_ANGLES)                 # never in the week the owner approved before v3
            self.assertIn(k, D.ANGLE_WEEKLY_CAP)
            self.assertTrue(ang["hypothesis"] and ang["fits"] and ang["bodies"] and ang["board"])
            ids = [h[0] for h in ang["hooks"]]
            self.assertEqual(len(ids), len(set(ids)))
            self.assertTrue(all(len(h) == 3 for h in ang["hooks"]))
        every = [h[0] for a in D.ANGLES.values() for h in a["hooks"]]
        self.assertEqual(len(every), len(set(every)), "hook ids are unique across the library")

    def test_no_health_or_sales_wording(self):
        for k in NEW:
            ang = D.ANGLES[k]
            texts = ([h[2] for h in ang["hooks"]] + ang["bodies"] + ang["pin_keywords"]
                     + [ang["board"], ang["hypothesis"]] + ang["hashtags"])
            for t in texts:
                self.assertEqual(GC.banned_wording(t, sales=True, brands=True), [], t)
                self.assertIsNone(DA.MEDICAL_RE.search(t), t)
                self.assertEqual(MA.medical_claims(t), [], t)
                self.assertEqual(C.medical_claims(t), [], t)
                self.assertNotRegex(t.lower(), r"stress|anxiety|relief|therap")
            for h in ang["hooks"]:
                filled = D.niche_fill(h[2], {**D.niche_values({}, 0), "detail": "the sleeping cat"})
                self.assertLessEqual(len(filled.replace("{colouring}", "colouring")), VF.HOOK_MAX, h)

    def test_brand_rules_file_catches_the_banned_words(self):
        # deliberately broken copy: the brand rules must refuse it (so the angles can't drift into it)
        for bad in ("Markers for stress relief", "A page that eases anxiety"):
            self.assertTrue(C.medical_claims(bad) or DA.MEDICAL_RE.search(bad), bad)

    def test_marker_copy_never_says_markers_wont_bleed(self):
        # marker ink does seep through; the true claim is that the next design is safe
        for t in [h[2] for h in D.ANGLES["marker_test"]["hooks"]] + D.ANGLES["marker_test"]["bodies"]:
            self.assertNotRegex(t.lower(), r"(won't|never|don't|no) bleed")


class Detail(unittest.TestCase):
    def a(self, page):
        return asset("video_marker", "marker_closeup", 0, page)

    def test_detail_comes_from_the_page_plan(self):
        self.assertEqual(D.page_detail(self.a(1), CONCEPT), "the sleeping cat")
        self.assertEqual(D.page_detail(self.a(2), CONCEPT), "the owl")

    def test_explicit_details_win(self):
        c = copy.deepcopy(CONCEPT)
        c["page_plan"][0]["details"] = ["a tiny snail"]
        self.assertEqual(D.page_detail(self.a(1), c), "the tiny snail")

    def test_a_surface_is_not_a_detail(self):
        # real page from the live re-plan (r37): "the board" was offered as the thing to find
        c = copy.deepcopy(CONCEPT)
        c["page_plan"][2]["subject"] = "Braided festive loaf with almonds on a board"
        loaf = {"design_ids": ["003-003-braided-festive-loaf-with-almonds-on"]}
        self.assertIsNotNone(D.page_entry(loaf, c))                  # the page is found...
        self.assertIsNone(D.page_detail(loaf, c))                    # ...but "a board" is a surface, not a detail
        c["page_plan"][2]["subject"] = "Wild garlic and nettles drying from a ceiling rack, with a tiny mouse on the rack"
        self.assertEqual(D.page_detail(self.a(3), c), "the tiny mouse")

    def test_caption_never_gives_the_answer_away(self):
        for body in D.ANGLES["spot_the_detail"]["bodies"]:
            self.assertNotIn("{Subject}", body)
            self.assertNotIn("{subject}", body)

    def test_no_detail_no_angle(self):
        self.assertIsNone(D.page_detail(self.a(3), CONCEPT))

    def test_broken_input(self):
        for c in (None, {}, {"page_plan": None}, {"page_plan": "x"}, {"page_plan": [None, 3, {"subject": None}]},
                  {"page_plan": [{"n": 1, "subject": "A door", "details": "not a list"}]}):
            self.assertIsNone(D.page_detail(self.a(1), c))
        for a in ({}, {"design_ids": []}, {"design_ids": ["x", "y"]}, {"design_ids": [None]}, None):
            self.assertIsNone(D.page_detail(a, CONCEPT))

    def test_page_with_no_detail_never_gets_the_angle(self):
        b = brief(m=manifest(pages=(3,)))
        self.assertTrue(b["slots"])
        self.assertNotIn("spot_the_detail", {s["angle"] for s in b["slots"]})

    def test_detail_hook_names_the_detail_on_that_page(self):
        b = brief()
        spots = [s for s in b["slots"] if s["angle"] == "spot_the_detail"]
        self.assertTrue(spots, [s["angle"] for s in b["slots"]])
        man = {a["variant_id"]: a for a in manifest()["assets"]}
        for s in spots:
            self.assertEqual(s["page_detail"], D.page_detail(man[s["asset_variant_id"]], CONCEPT))
            self.assertIn(s["page_detail"], s["hook_template"])
            self.assertNotIn("{detail}", s["hook_template"])

    def test_missing_detail_stays_visible_so_checks_block_it(self):
        self.assertEqual(D.niche_fill("Can you find {detail}?", D.niche_values({}, 0)), "Can you find {detail}?")


class Marker(unittest.TestCase):
    def test_real_spec_passes(self):
        self.assertTrue(D.marker_safe(CONCEPT)[0])

    def test_no_single_sided_spec_no_angle(self):
        for c in ({**CONCEPT, "angle": ["bold_easy"], "style": {"line_weight": "thick"}},
                  {**CONCEPT, "page_count": 5},                                   # count says double-sided
                  {**CONCEPT, "angle": ["single_sided"], "style": {"line_weight": "fine, detailed"}},
                  {}, None, {"angle": "single_sided", "style": "single-sided"}):
            ok, why = D.marker_safe(c)
            self.assertFalse(ok, c)
            self.assertTrue(why)
            b = brief(concept=c or {})
            self.assertNotIn("marker_test", {s["angle"] for s in b["slots"]}, c)
            self.assertFalse(b["marker_test"]["allowed"])

    def test_example_concept_without_spec(self):
        c = json.loads((REPO / "examples" / "concept_cottagecore.json").read_text(encoding="utf-8"))
        self.assertFalse(D.marker_safe(c)[0])

    def test_spec_book_gets_marker_test(self):
        b = brief()
        self.assertTrue(b["marker_test"]["allowed"])
        self.assertIn("marker_test", {s["angle"] for s in b["slots"]})


class Planner(unittest.TestCase):
    def test_weekly_cap_per_platform(self):
        for seed in range(6):
            b = brief(m=manifest(pages=(1, 2, 1, 2, 1, 2)), seed=seed)
            n = {}
            for s in b["slots"]:
                n[(s["platform"], s["angle"])] = n.get((s["platform"], s["angle"]), 0) + 1
            for (plat, ang), k in n.items():
                if ang in D.ANGLE_WEEKLY_CAP:
                    self.assertLessEqual(k, D.ANGLE_WEEKLY_CAP[ang], (seed, plat, ang))

    def test_cap_counts_kept_posts(self):
        b0 = brief()
        plats = {s["platform"] for s in b0["slots"] if s["angle"] == "spot_the_detail"}
        kept = [{"platform": p, "angle": "spot_the_detail", "asset_type": "video_marker", "week": True}
                for p in plats]
        b = brief(kept=kept)
        for s in b["slots"]:
            if s["platform"] in plats:
                self.assertNotEqual(s["angle"], "spot_the_detail")

    def test_existing_angles_not_starved(self):
        b = brief(m=manifest(pages=(1, 2, 1, 2, 1, 2)))
        angs = [s["angle"] for s in b["slots"]]
        new = sum(a in NEW for a in angs)
        self.assertGreater(len(angs) - new, new)
        self.assertGreaterEqual(len(set(angs) - set(NEW)), 3)

    def test_a_winning_new_angle_still_obeys_cap_and_a_loser_drops(self):
        stats = {(p, a): (5000, 10) for p in C.PLATFORMS for a in D.ANGLES}
        for p in C.PLATFORMS:
            stats[(p, "spot_the_detail")] = (5000, 900)
            stats[(p, "marker_test")] = (5000, 0)
        b = brief(m=manifest(pages=(1, 2, 1, 2)), stats=stats)
        angs = [s["angle"] for s in b["slots"]]
        self.assertIn("spot_the_detail", angs)
        self.assertNotIn("marker_test", angs)        # results decide: a measured loser loses its draws

    def test_trial_rotates_between_the_new_angles(self):
        # deliberately one-sided history: spot_the_detail went out last week on every platform
        recent = {p: {"sd_q1"} for p in C.PLATFORMS}
        b = D.build_brief(manifest(), CONCEPT, START, {}, 7, rules=D.MIX_DEFAULTS, recent=recent)
        trials = [s["angle"] for s in b["slots"] if s["why"].startswith("trial turn")]
        self.assertTrue(trials)
        self.assertEqual(trials[0], "marker_test")
        stats = {(p, "spot_the_detail"): (200, 5) for p in C.PLATFORMS}     # measured a little, still on trial
        b = brief(stats=stats)
        trials = [s["angle"] for s in b["slots"] if s["why"].startswith("trial turn")]
        self.assertEqual(trials[0], "marker_test")

    def test_pre_v3_week_never_uses_them(self):
        b = D.build_brief(manifest(), CONCEPT, dt.date(2026, 11, 9), {}, 7)
        self.assertFalse({s["angle"] for s in b["slots"]} & set(NEW))


class WriterReviewerReader(unittest.TestCase):
    def test_writer_and_reviewer_accept_the_new_angles(self):
        b = brief(m=manifest(pages=(1, 2, 1, 2)))
        man = {a["variant_id"]: a for a in manifest(pages=(1, 2, 1, 2))["assets"]}
        cfg, _ = R.config("nonexistent-config.json")
        seen = 0
        for s in b["slots"]:
            if s["angle"] not in NEW:
                continue
            p = W.write_post(s, man[s["asset_variant_id"]], CONCEPT, "us", 0)
            probs, _ = W.check_post(p)
            self.assertEqual(probs, [], (s["angle"], p["copy"]))
            post = {**s, "post_id": s["slot_id"], "title": p["copy"].get("title"),
                    "text": p["copy"].get("text") or "", "hashtags": p["copy"].get("hashtags")}
            j = R.judge(post, None, [], {"seen": {s["platform"]: {"angles": {s["angle"]}, "formats": {R.fmt(post)}}}},
                        cfg)
            self.assertNotEqual(j["verdict"], "reject", (s["angle"], j["reasons"], post["text"]))
            seen += 1
        self.assertGreaterEqual(seen, 2)

    def test_writer_redraft_without_detail_is_blocked_not_invented(self):
        s = next(x for x in brief()["slots"] if x["angle"] == "spot_the_detail")
        s = {**s, "hook_template": "Can you find {detail}?", "page_detail": None}
        a = next(x for x in manifest()["assets"] if x["variant_id"] == s["asset_variant_id"])
        probs, _ = W.check_post(W.write_post(s, a, CONCEPT, "us", 0))
        self.assertIn("unfilled placeholder", probs)

    def test_performance_reader_rows_count_like_any_angle(self):
        import os
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "m.jsonl")
            rows = [{"schema": C.METRICS_SCHEMA, "post_id": f"p{i}", "platform": "tiktok", "angle": a,
                     "impressions": 400, "engagements": 40, "measured_at": "2026-12-10T00:00:00Z"}
                    for i, a in enumerate(NEW)]
            with open(path, "w", encoding="utf-8") as f:
                f.write("\n".join(json.dumps(r) for r in rows) + "\n")
            stats, warns = D.load_metrics(path)
        for a in NEW:
            self.assertIn(("tiktok", a), stats, warns)
            self.assertIn(a, D.scoreboard(stats)["tiktok"])
        self.assertTrue(callable(PR.main))

if __name__ == "__main__":
    unittest.main()
