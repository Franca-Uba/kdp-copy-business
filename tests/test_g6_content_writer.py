"""Tests for tools/agents/g6_content_writer.py (AK-36), broken input first.

    python -m unittest tests/test_g6_content_writer.py -v
"""
import contextlib
import copy
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT / "tools" / "agents"))
import g6_copy_common as C  # noqa: E402
import g6_content_writer as W  # noqa: E402
import g6_creative_director as D  # noqa: E402
from test_g6_creative_director import manifest  # noqa: E402

CONCEPT = json.loads((ROOT / "examples" / "concept_cottagecore.json").read_text(encoding="utf-8"))


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        self.man = manifest()
        import datetime as dt
        self.brief = D.build_brief(self.man, CONCEPT, dt.date(2026, 11, 9), {}, 7)

    def tearDown(self):
        self.tmp.cleanup()

    def put(self, name, obj):
        p = self.d / name
        p.write_text(obj if isinstance(obj, str) else json.dumps(obj), encoding="utf-8")
        return str(p)

    def run_main(self, brief=None, man=None, concept=None):
        args = ["--brief", brief or self.put("b.json", self.brief),
                "--manifest", man or self.put("m.json", self.man),
                "--concept", concept or self.put("c.json", CONCEPT),
                "--out-dir", str(self.d / "out"), "--state-dir", str(self.d / "state"),
                "--needs-dir", str(self.d / "needs")]
        with contextlib.redirect_stdout(io.StringIO()):
            rc = W.main(args)
        st = json.loads((self.d / "state" / f"{W.AGENT_ID}.json").read_text(encoding="utf-8"))
        posts = None
        if (self.d / "out" / "posts.json").exists():
            posts = json.loads((self.d / "out" / "posts.json").read_text(encoding="utf-8"))["posts"]
        return rc, st, posts

    def one(self, platform, **slot_over):
        s = next(x for x in self.brief["slots"] if x["platform"] == platform)
        s = {**s, **slot_over}
        a = next(x for x in self.man["assets"] if x["variant_id"] == s["asset_variant_id"])
        p = W.write_post(s, a, CONCEPT, "us", 0)
        return p, W.check_post(p)


class BrokenInput(Base):
    def test_missing_brief(self):
        rc, st, _ = self.run_main(brief=str(self.d / "nope.json"))
        self.assertEqual((rc, st["last_result"], st["honesty"]), (2, "FAILED", "not yet checked"))

    def test_corrupt_and_wrong_schema_brief(self):
        rc, st, _ = self.run_main(brief=self.put("b.json", "[[["))
        self.assertEqual(rc, 2)
        b = dict(self.brief, schema="g6.creative_brief/v0")
        rc, st, _ = self.run_main(brief=self.put("b2.json", b))
        self.assertIn("schema", st["reason"])

    def test_slot_missing_fields_or_unknown_platform(self):
        b = copy.deepcopy(self.brief)
        del b["slots"][0]["angle"]
        rc, st, _ = self.run_main(brief=self.put("b.json", b))
        self.assertEqual(rc, 2)
        b = copy.deepcopy(self.brief)
        b["slots"][0]["platform"] = "myspace"
        rc, st, _ = self.run_main(brief=self.put("b.json", b))
        self.assertIn("unknown platform", st["reason"])

    def test_asset_missing_from_manifest_blocks_that_post_only(self):
        b = copy.deepcopy(self.brief)
        b["slots"][0]["asset_variant_id"] = "ghost"
        rc, st, posts = self.run_main(brief=self.put("b.json", b))
        self.assertEqual(rc, 3)
        blocked = [p for p in posts if p["status"] == "blocked"]
        self.assertEqual(len(blocked), 1)
        self.assertIn("asset not in manifest", blocked[0]["checks"]["problems"])
        self.assertEqual(len(posts), len(b["slots"]))       # nothing dropped

    def test_guard_unavailable_fails_closed(self):
        with mock.patch.object(C, "_ma_medical_claims", None):
            rc, st, posts = self.run_main()
        self.assertEqual(rc, 3)
        self.assertTrue(all(p["status"] == "blocked" for p in posts))
        self.assertEqual(st["last_result"], "FAILED")


class Guardrails(Base):
    def test_medical_claim_blocked(self):
        for bad in ("Reduces anxiety in minutes", "A therapeutic evening", "Clinically proven calm",
                    "The perfect way to de-stress", "stress-free evenings"):
            p, (probs, _) = self.one("pinterest", hook_template=bad)
            self.assertTrue(any("medical" in x for x in probs), bad)

    def test_competitor_and_unprovable_blocked(self):
        for bad, label in (("Better than Coco Wyo", "competitor"), ("Like Bobbie Goods", "competitor"),
                           ("The #1 bestselling cosy book", "unprovable"),
                           ("Every page hand-drawn", "unprovable")):
            p, (probs, _) = self.one("instagram", hook_template=bad)
            self.assertTrue(any(label in x for x in probs), bad)

    def test_tiktok_never_mentions_amazon(self):
        for bad in ("Available on Amazon now", "Find it on amzn", "AMAZON link below"):
            p, (probs, _) = self.one("tiktok", hook_template=bad)
            self.assertTrue(any("Amazon" in x for x in probs), bad)
        p, (probs, _) = self.one("pinterest", hook_template="Available on Amazon now")
        self.assertFalse(any("Amazon" in x for x in probs))   # TikTok-only rule

    def test_tiktok_disclosure_required(self):
        p, _ = self.one("tiktok")
        self.assertEqual(p["commercial_disclosure"], "your_brand")
        p.pop("commercial_disclosure")
        self.assertTrue(any("disclosure" in x for x in W.check_post(p)[0]))

    def test_limits(self):
        p, _ = self.one("youtube_shorts", body_template="word " * 1200)
        lim = W.LIMITS["youtube_shorts"]["text"]                    # AK-107: same as the coordinator's rule
        self.assertTrue(any("text" in x and f"> {lim}" in x for x in W.check_post(p)[0]))
        p, _ = self.one("tiktok")
        p["copy"]["hashtags"] = list("abcdef")
        self.assertTrue(any("hashtags" in x for x in W.check_post(p)[0]))
        p, _ = self.one("tiktok")                       # tags hidden in the caption count too
        p["copy"]["text"] += " #one #two #three #four"
        self.assertTrue(any("hashtags" in x for x in W.check_post(p)[0]))
        p, _ = self.one("pinterest", hook_template="#cosy page")   # Pinterest: no hashtags
        self.assertTrue(any("hashtags" in x for x in W.check_post(p)[0]))
        p, _ = self.one("pinterest", hook_template="x" * 900)
        # AK-107: the writer shortens a pin to fit Buffer's limit instead of drafting one too long...
        self.assertLessEqual(W.text_len(p["copy"]["text"]), W.LIMITS["pinterest"]["text"])
        p["copy"]["text"] = "x " * 300                              # ...and the check still catches one
        probs = W.check_post(p)[0]
        self.assertTrue(any(x.startswith("text") for x in probs))

    def test_unfilled_placeholder_blocked(self):
        p, (probs, _) = self.one("instagram", hook_template="Hello {nonsense}")
        self.assertIn("unfilled placeholder", probs)

    def test_pinterest_never_uses_ungrammatical_kdp_keywords(self):
        for i in range(10):
            s = next(x for x in self.brief["slots"] if x["platform"] == "pinterest")
            a = next(x for x in self.man["assets"] if x["variant_id"] == s["asset_variant_id"])
            text = W.write_post(s, a, CONCEPT, "us", i)["copy"]["text"]
            for bad in ("adults relaxation", "book adults", "seniors easy"):
                self.assertNotIn(bad, text)

    def test_youtube_title_does_not_repeat_book_title(self):
        p, _ = self.one("youtube_shorts", hook_template="Inside {title}")
        self.assertEqual(p["copy"]["title"].lower().count("cottagecore kitchen"), 1)

    def test_us_spelling(self):
        self.assertEqual(W.respell("Colouring a cosy page", "us"), "Coloring a cozy page")
        self.assertEqual(W.respell("Colouring a cosy page", "uk"), "Colouring a cosy page")


class Distinctness(Base):
    def test_duplicate_titles_and_near_identical_pins_blocked(self):
        b = copy.deepcopy(self.brief)
        pins = [s for s in b["slots"] if s["platform"] == "pinterest"]
        for s in pins[1:3]:
            s.update({k: pins[0][k] for k in ("hook_template", "body_template", "pin_keyword",
                                              "angle", "hook_id")})
        rc, st, posts = self.run_main(brief=self.put("b.json", b))
        self.assertEqual(rc, 3)
        dup = [p for p in posts if any("same title" in x or "similar" in x or "same hook" in x   # AK-131: re-worded first, then named
                                       for x in p["checks"]["problems"])]
        self.assertGreaterEqual(len(dup), 2)

    def test_jaccard(self):
        self.assertEqual(W.jaccard("a b c", "a b c"), 1.0)
        self.assertEqual(W.jaccard("a b", "c d"), 0.0)


class HappyPath(Base):
    def test_full_week_passes_and_state_is_contract_shaped(self):
        rc, st, posts = self.run_main()
        self.assertEqual(rc, 0, [p["checks"] for p in posts if p["status"] == "blocked"])
        for k in ("agent_id", "name", "group", "kind", "status", "reason", "ticket", "last_run",
                  "last_result", "inputs", "outputs", "metrics", "quality", "honesty"):
            self.assertIn(k, st)
        self.assertEqual(st["status"], "LIVE")
        for p in posts:
            self.assertEqual(p["schema"], C.POST_COPY_SCHEMA)
            self.assertIn(p["angle"], D.ANGLES)
            self.assertTrue(p["hook_id"])
            # fields the Coordinator (AK-37) reads at top level
            self.assertEqual(p["slot_id"], p["post_id"])
            self.assertEqual(p["text"], p["copy"]["text"])
            if p["platform"] in ("pinterest", "youtube_shorts"):
                self.assertTrue(p["title"])
        self.assertEqual({p["platform"] for p in posts}, set(C.PLATFORMS))


class AiLabel(Base):
    """AK-72 S5: an AI-generated clip says so in its own words on every platform."""

    def setUp(self):
        super().setUp()
        import datetime as dt
        self.man["assets"].append({"path": "video/ai.mp4", "type": "video_ai_hands", "template": "ai_hands",
                                   "platforms": ["instagram_reels", "youtube_shorts", "tiktok", "pinterest"],
                                   "variant_id": "ck:video_ai_hands:1", "alt_text": "alt", "ai_label_needed": True})
        # AK-91: the Director no longer plans AI-hands clips, but the Writer's label is the safety
        # net for any AI clip that is ever drafted, so it is tested with rules that let one through
        # (only code can do that; data/growth/review.json can't switch the owner's rule off)
        allow = {**D.MIX_DEFAULTS, "realistic_ai_formats": [], "max_format_share": 1.0, "seasons": [], "notes": [],
                 "posts_per_week": {p: [0, 99] for p in ("pinterest", "tiktok", "instagram", "youtube_shorts")}}
        self.brief = D.build_brief(self.man, CONCEPT, dt.date(2026, 11, 20), {}, 7, rules=allow)
        self.v3_brief = D.build_brief(self.man, CONCEPT, dt.date(2026, 11, 20), {}, 7)

    def test_every_platform_gets_the_label_once_and_passes_the_gate(self):
        import g6_feels_human as FH
        rc, st, posts = self.run_main()
        self.assertEqual(rc, 0)
        ai = [p for p in posts if p["asset_variant_id"] == "ck:video_ai_hands:1"]
        self.assertEqual({p["platform"] for p in ai}, {"pinterest", "tiktok", "instagram", "youtube_shorts"})
        for p in ai:
            text = p["copy"]["text"]
            self.assertEqual(text.count("AI-animated"), 1, p["platform"])
            self.assertTrue(p.get("ai_generated"), p["platform"])
            self.assertTrue(FH.AI_SAID.search(text), p["platform"])
            self.assertTrue(p["checks"]["passed"], (p["platform"], p["checks"]))
            if p["platform"] != "pinterest":                       # hashtags stay last
                self.assertLess(text.index("AI-animated"), text.index("#"), p["platform"])
        others = [p for p in posts if p["asset_variant_id"] != "ck:video_ai_hands:1"]
        self.assertTrue(others)
        self.assertFalse([p for p in others if "AI-animated" in p["copy"]["text"] or p.get("ai_generated")])

    def test_director_plans_ai_clips_only_with_tool_angles(self):
        angles = {s["angle"] for s in self.brief["slots"] if s["asset_template"] == "ai_hands"}
        self.assertTrue(angles)
        self.assertTrue(all("ai_hands" in D.ANGLES[a]["fits"] for a in angles))

    def test_from_20_nov_ai_clips_are_never_planned(self):
        # AK-91, the owner 14 Nov: realistic content must never look AI
        self.assertFalse([s for s in self.v3_brief["slots"] if s["asset_template"] == "ai_hands"])
        self.assertIn("ai_hands", {x["template"] for x in self.v3_brief["skipped_assets"]})


class BookPhrase(unittest.TestCase):
    """AK-72: a pin must never call the book something a backend keyword says."""

    def test_backend_keywords_are_never_used_to_describe_the_book(self):
        import g6_content_writer as W
        c = {"niche_keyword": "cottagecore coloring book for adults",
             "keywords": ["herb garden coloring book", "canning and preserving coloring book",
                          "vegetable garden coloring", "cottage kitchen coloring book"]}
        self.assertEqual(W.book_phrase(c), "cottagecore coloring book for adults")

    def test_missing_or_odd_niche_line_falls_back_to_a_true_generic(self):
        import g6_content_writer as W
        for c in ({}, None, [], {"niche_keyword": None}, {"niche_keyword": 7}, {"niche_keyword": ""},
                  {"niche_keyword": "coloring book for seniors easy large print 2026!!"},
                  {"niche_keyword": "best seller #1"}, {"keywords": ["herb garden coloring book"]}):
            self.assertEqual(W.book_phrase(c), "coloring book for adults", c)

    def test_article(self):
        import g6_content_writer as W
        self.assertEqual(W.a_or_an("autumn coloring book"), "an")
        self.assertEqual(W.a_or_an("cottagecore coloring book"), "a")


if __name__ == "__main__":
    unittest.main()
