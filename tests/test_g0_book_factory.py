"""AK-46 book factory: the whole pipeline with every outside tool and Cloudflare mocked.

Broken input on purpose: a missing concept, a corrupt factory.json, quota used up mid-stage, a page that
fails preflight on every attempt, a page count that changes the spine, and a book with no cover chosen.
No network, no live image calls. Small books (4 designs) keep memory low.
"""
import glob
import json
import os
import re
import shutil
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "tools"))
sys.path.insert(0, os.path.join(HERE, "..", "tools", "agents"))
import book_factory as bf          # noqa: E402
import g4_art_generator as g4      # noqa: E402
from PIL import Image              # noqa: E402

SCENES = ["a teapot on a table", "a loaf of bread on a board", "a jug of daisies by a window",
          "a basket of apples on a chair", "a kettle on a stove top", "a jar of jam with a spoon"]


def concept(n=4, single=True):
    return {"concept_id": "AK-CT-test-book", "title": "Test Book", "subtitle": "Cozy Scenes - Bold and Easy",
            "description": "A test.", "keywords": ["k"], "categories": ["c"], "author": "Kettle & Crayon",
            "provenance": {"text": "ai", "images": "ai"}, "design_count": n, "front_matter_pages": 2,
            "angle": ["single_sided"] if single else [], "page_count": 100, "trim": "8.5 x 11 in"}


# AK-113: the smallest checklist the publish kit accepts (same shape build_handoff.py writes)
CHECKLIST = """# KDP publishing checklist - Test Book

Before you start: **100 pages**, gutter **0.375in**.

## Screen 1 - Details

| Field | What to enter |
|---|---|
| Book Title | `Test Book` |
| Subtitle | `Cozy Scenes` |

### AI-Generated Content - do not rush this

| Question | Answer |
|---|---|
| Does your book contain AI-generated content? | **Yes** |
| Images | **Yes** - dropdown: **Entire work, with minimal or no editing** |

### Keywords - 7 boxes, in this order

1. `cozy coloring book`
2. `kitchen coloring pages`

### Categories - choose exactly these three (KDP allows 3)

- `Books > Crafts, Hobbies & Home > Crafts & Hobbies > Coloring Books for Grown-Ups`

## Screen 2 - Content
"""


class FakeTools:
    """Stands in for run_tool: each tool writes the file the real one would, nothing heavier."""

    def __init__(self):
        self.calls = []
        self.covers = ["cover-option-A.png", "cover-option-B.png", "cover-final-option-C.png"]

    def __call__(self, args, log):
        name = os.path.basename(args[0])
        self.calls.append(name)
        if name == "g0_devils_advocate.py":
            return 0, '{"verdict": "CAUTION"}'
        if name == "compose_interior.py":
            art, pages = args[1], args[2]
            pdf = args[args.index("--pdf") + 1]
            front = args[args.index("--front") + 1:] if "--front" in args else []
            front = front[:front.index("--back")] if "--back" in front else front
            n = len(os.listdir(art)) * (2 if "--single-sided" in args else 1) + len(front)
            if "--back" in args:                      # AK-134: the review page takes the last blank of a single-sided book
                n += 0 if "--single-sided" in args else 1
            n += n % 2
            os.makedirs(pages, exist_ok=True)
            for i in range(n):
                open(os.path.join(pages, f"page_{i + 1:03d}.png"), "wb").close()
            open(pdf, "wb").write(b"%PDF")
            return 0, f"composed {n} pages"
        if name == "kdp_compliance.py":
            js = args[args.index("--json") + 1]
            json.dump({"passed": True, "verdict": "PASS", "defects": []}, open(js, "w"))
            return 0, "PASS"
        if name == "g3_cover_generator.py":
            out = args[args.index("--out") + 1]
            os.makedirs(out, exist_ok=True)
            for f in self.covers:
                Image.new("RGB", (8, 10)).save(os.path.join(out, f))
            json.dump({"options": [{"file": f} for f in self.covers]}, open(os.path.join(out, "covers.json"), "w"))
            return 0, "made 3"
        if name == "cover_wrap.py":
            if args[1] == "build":
                open(args[args.index("--out") + 1], "wb").write(b"%PDF")
            return 0, "ok"
        if name == "build_handoff.py":
            out = args[args.index("--out") + 1]
            os.makedirs(out, exist_ok=True)
            open(os.path.join(out, "00-CHECKLIST.md"), "w", encoding="utf-8").write(CHECKLIST)
            open(os.path.join(out, "description.txt"), "w").write("A test.")
            shutil.copyfile(args[args.index("--interior") + 1], os.path.join(out, "interior.pdf"))
            shutil.copyfile(args[args.index("--cover") + 1], os.path.join(out, "cover-wrap.pdf"))
            return 0, "Complete."
        if name == "g5_disclosure_checker.py":
            return 0, "PASS"
        if name == "marketing_assets.py":
            os.makedirs(args[2], exist_ok=True)
            json.dump({}, open(os.path.join(args[2], "manifest.json"), "w"))
            return 0, "ok"
        # AK-55: G6 stage = hands video, intel refresh, Director brief, Writer, scores
        if name == "g6_hands_video.py":
            return 0, "hands videos: 0 kept, 1 rendered"
        if name == "g6_creative_intel.py":
            if "refresh" in args:
                json.dump({"schema": "g6.creative_intel/v1"}, open(args[args.index("--out") + 1], "w"))
            return 0, "scores: 2 posts {'ok': 2}"
        if name == "g6_creative_director.py":
            json.dump({"slots": []}, open(args[args.index("--out") + 1], "w"))
            return 0, "brief: 0 slots"
        if name == "g6_content_writer.py":
            out = args[args.index("--out-dir") + 1]
            os.makedirs(out, exist_ok=True)
            json.dump([], open(os.path.join(out, "posts.json"), "w"))
            return 0, "0 drafts"
        return 1, f"unexpected tool {name}"


class FakeCloudflare:
    """generate(): good placeholder line art, a blank page for 'bad' scenes, HTTP 429 after `allow` calls."""

    def __init__(self, allow=10 ** 6, bad=()):
        self.allow, self.bad, self.n = allow, bad, 0

    def __call__(self, route, prompt, seed, w, h, **kw):
        self.n += 1
        if self.n > self.allow:
            raise g4.ib.BackendError("Cloudflare Workers AI failed: HTTP 429 AiError: AiError: you have used up "
                                     "your daily free allocation of 10,000 neurons")
        if any(b in prompt for b in self.bad):
            return Image.new("RGB", (w, h), (128, 128, 128)), {"route": "cloudflare"}
        im, prov = g4.ib._placeholder(prompt, seed, w, h, False)
        return im, {**prov, "route": "cloudflare", "placeholder": False}


class Base(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="bf-")
        self.book = os.path.join(self.root, "out", "test-book")
        os.makedirs(self.book)
        self.tools = FakeTools()
        self._orig = (bf.run_tool, g4.ib.generate, bf.utc_day)
        bf.run_tool = self.tools
        self.day = "2026-11-09"
        bf.utc_day = lambda: self.day
        self.logs = []

    def tearDown(self):
        bf.run_tool, g4.ib.generate, bf.utc_day = self._orig
        shutil.rmtree(self.root, ignore_errors=True)

    def make(self, n=4, spares=2, single=True, front=True):
        json.dump(concept(n, single), open(os.path.join(self.book, "concept.json"), "w"))
        open(os.path.join(self.book, "scenes.txt"), "w").write("\n".join(SCENES[:n + spares]) + "\n")
        if front:                                     # existing front matter: skips the 2550x3300 render
            os.makedirs(os.path.join(self.book, "front"))
            for k in (1, 2):
                Image.new("L", (8, 8), 255).save(os.path.join(self.book, "front", f"front-{k}.png"))

    def settings(self, **kw):
        f = json.load(open(os.path.join(self.book, "factory.json"))) if os.path.exists(
            os.path.join(self.book, "factory.json")) else {"book_id": "test-book"}
        f.setdefault("settings", {}).update(kw)
        json.dump(f, open(os.path.join(self.book, "factory.json"), "w"))

    def run_book(self, cf=None):
        g4.ib.generate = cf or FakeCloudflare()
        return bf.run_book(self.root, "test-book", log=self.logs.append)

    def f(self):
        return json.load(open(os.path.join(self.book, "factory.json")))

    def needs(self):
        p = os.path.join(self.root, "data", "needs", "g0_book_factory.json")
        return json.load(open(p)) if os.path.exists(p) else []

    def reply(self, what, text, done=False):
        p = os.path.join(self.root, "data", "inbox", "replies.jsonl")
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "a") as fh:
            fh.write(json.dumps({"need_id": f"g0_book_factory-test-book-{what}", "at": str(len(self.logs)),
                                 "text": text, "done": done}) + "\n")


class BrokenInput(Base):
    def test_missing_concept_stops_with_a_reason(self):
        st, why = self.run_book()
        self.assertEqual(st, "failed")
        self.assertIn("no concept", why)
        self.assertFalse(self.f()["finished"])
        state = json.load(open(os.path.join(self.root, "data", "state", "g0_book_factory.json")))
        self.assertEqual(state["books"][0]["status"], "failed")

    def test_missing_book_folder_and_bad_id(self):
        self.assertEqual(bf.run_book(self.root, "no-such-book")[0], "failed")
        self.assertEqual(bf.run_book(self.root, "../etc")[0], "failed")

    def test_concept_that_is_not_json(self):
        open(os.path.join(self.book, "concept.json"), "w").write("{not json")
        st, why = self.run_book()
        self.assertEqual(st, "failed")
        self.assertIn("not valid JSON", why)

    def test_corrupt_factory_json_is_kept_and_rebuilt(self):
        self.make()
        open(os.path.join(self.book, "factory.json"), "w").write('{"stages": [1, 2')
        st, why = self.run_book()
        self.assertEqual(st, "waiting")                      # got as far as page review: no crash
        self.assertTrue(glob.glob(os.path.join(self.book, "factory.json.corrupt-*")))
        self.assertIn("unreadable", "\n".join(self.logs))
        self.assertEqual(self.f()["stages"]["art"]["status"], "done")

    def test_quota_exhausted_mid_art_resumes_next_day(self):
        self.make()
        cf = FakeCloudflare(allow=2)
        st, why = self.run_book(cf)
        self.assertEqual(st, "waiting")
        self.assertIn("2 of 4 pages done", why)
        q = json.load(open(os.path.join(self.root, "out", "factory-quota.json")))
        self.assertTrue(q[self.day]["exhausted"])
        # same day again: no call is made at all
        cf2 = FakeCloudflare()
        st, why = self.run_book(cf2)
        self.assertEqual((st, cf2.n), ("waiting", 0))
        # next UTC day: it resumes and keeps the 2 accepted pages
        self.day = "2026-11-10"
        cf3 = FakeCloudflare()
        st, why = self.run_book(cf3)
        self.assertEqual(self.f()["stages"]["art"]["status"], "done")
        self.assertEqual(cf3.n, 2)

    def test_daily_call_cap_stops_before_cloudflare_does(self):
        self.make()
        self.settings(daily_calls=3)
        cf = FakeCloudflare()
        st, why = self.run_book(cf)
        self.assertEqual((st, cf.n), ("waiting", 3))
        self.assertIn("allowance", why)

    def test_page_failing_preflight_every_attempt_gets_a_spare(self):
        self.make()
        self.settings(max_attempts=3)
        cf = FakeCloudflare(bad=[SCENES[1]])
        st, why = self.run_book(cf)
        self.assertEqual(st, "waiting")
        self.assertEqual(self.f()["art"]["fail_runs"]["2"], 1)
        st, why = self.run_book(FakeCloudflare(bad=[SCENES[1]]))          # second run: give up on that scene
        swaps = self.f()["art"]["swaps"]
        self.assertEqual([s["page"] for s in swaps], [2])
        self.assertEqual(swaps[0]["spare"], SCENES[4])
        self.run_book(FakeCloudflare(bad=[SCENES[1]]))
        self.assertEqual(self.f()["stages"]["art"]["status"], "done")
        work = open(os.path.join(self.book, "factory-scenes.txt")).read()
        self.assertNotIn(SCENES[1], work)

    def test_page_failing_with_no_spares_never_stops_the_book(self):
        # AK-132: Love Letters page 48 failed the original and the simpler wording; the factory used to stop.
        self.make(spares=0)
        self.settings(max_attempts=3, give_up_after_runs=1)
        st, why = self.run_book(FakeCloudflare(bad=[SCENES[1]]))
        self.assertNotEqual(st, "failed")                                 # rung 2: one simpler wording
        self.assertIn(bf.SIMPLE, open(os.path.join(self.book, "factory-scenes.txt")).read())
        seen = set()
        for night in range(4):                                            # every wording fails, night after night
            st, why = self.run_book(FakeCloudflare(bad=[SCENES[1], bf.SIMPLE]))
            self.assertNotEqual(st, "failed", why)
            fresh = [s["fresh"] for s in self.f()["art"]["swaps"] if "fresh" in s]
            self.assertEqual(len(fresh), night + 1)                       # a new fresh scene every failing night
            seen.add(fresh[-1])
        self.assertEqual(len(seen), 4)
        st, why = self.run_book(FakeCloudflare())                         # the latest fresh scene draws fine
        self.assertEqual(self.f()["stages"]["art"]["status"], "done")
        work = open(os.path.join(self.book, "factory-scenes.txt")).read()
        self.assertIn(fresh[-1], work)
        self.assertNotIn(SCENES[1], work)

    def test_fresh_scene_from_the_concept_and_broken_concepts(self):
        c = {"theme": "Love Letters at Hearthside Post", "thread": "A small mouse with a heart-shaped satchel",
             "page_plan": [{"n": 1, "subject": "A fox setting a table"}, {"n": 2, "subject": None}, "bad"]}
        s = bf.fresh_scene(c, ["a teapot"], [], 48)
        self.assertTrue(s and bf.SIMPLE in s)
        self.assertTrue("mouse" in s.lower() or "mice" in s.lower() or "fox" in s.lower(), s)
        self.assertNotIn("rose", s.lower())
        self.assertEqual(bf.concept_animals(c, [])[:2], ["mouse", "fox"])
        for broken in ({}, {"thread": None, "page_plan": None}, {"page_plan": [1, 2, None]}):
            s = bf.fresh_scene(broken, [], [], 1)                         # no characters: falls back, never crashes
            self.assertTrue(s)
        used, pool = [], len(bf.FRESH) * 3
        for k in range(pool):
            s = bf.fresh_scene({}, [], used, 5)
            self.assertNotIn(s, used)
            used.append(s)
        self.assertIsNone(bf.fresh_scene({}, [], used, 5))               # only a used-up pool returns None
        self.assertNotIn("rose", bf.simplify_scene("A gate arch with roses and ivy").lower().replace("one big rose", ""))

    def test_busy_scene_is_simplified_when_no_spares_are_left(self):
        self.make(n=2, spares=0)
        open(os.path.join(self.book, "scenes.txt"), "w").write(
            "a garden gate overgrown with honeysuckle\na teapot on a table\n")
        self.settings(max_attempts=3, give_up_after_runs=1)
        st, why = self.run_book(FakeCloudflare(bad=["overgrown"]))      # busy wording keeps failing preflight
        self.assertNotEqual(st, "failed")
        sw = self.f()["art"]["swaps"]
        self.assertEqual(sw[0]["page"], 1)
        self.assertEqual(sw[0]["simplified"], f"a garden gate with honeysuckle, {bf.SIMPLE}")
        self.run_book(FakeCloudflare(bad=["overgrown"]))
        self.assertEqual(self.f()["stages"]["art"]["status"], "done")
        self.assertEqual(bf.simplify_scene("lots of jars, crowded with pots."), f"a few jars, with pots, {bf.SIMPLE}")

    def test_nsfw_false_positive_is_reworded_once(self):
        self.make(n=2, spares=0)
        open(os.path.join(self.book, "scenes.txt"), "w").write("a cat inside a hot pot of soup\na teapot\n")
        real = FakeCloudflare()

        def flaky(route, prompt, *a, **kw):
            if "hot pot" in prompt:
                raise g4.ib.BackendError("Cloudflare Workers AI failed: HTTP 400 AiError: Input prompt contains NSFW content.")
            return real(route, prompt, *a, **kw)
        g4.ib.generate = flaky
        bf.run_book(self.root, "test-book", log=self.logs.append)
        self.assertEqual(self.f()["stages"]["art"]["status"], "done")
        prov = open(os.path.join(self.book, "art", "provenance.jsonl")).read()
        self.assertIn("reworded_from", prov)


class Checkpoints(Base):
    def to_cover(self, **kw):
        self.make(**kw)
        self.settings(page_review="skip")
        return self.run_book()

    def test_page_review_is_a_needs_item_and_a_reply_approves(self):
        self.make()
        st, why = self.run_book()
        self.assertIn("Page review", why)
        ids = [n["id"] for n in self.needs()]
        self.assertIn("g0_book_factory-test-book-pages", ids)
        self.reply("pages", "redo 3")
        self.run_book()
        self.assertEqual(len(os.listdir(os.path.join(self.book, "art", "rejected"))), 1)
        self.assertEqual(self.f()["stages"]["art"]["status"], "done")      # page 3 remade
        self.reply("pages", "", done=True)
        st, why = self.run_book()
        self.assertEqual(self.f()["stages"]["review"]["status"], "done")

    def past_due(self, what):
        p = os.path.join(self.root, "data", "needs", "g0_book_factory.json")
        items = json.load(open(p))
        for it in items:
            if it["id"].endswith("-" + what):
                it["default"]["due_at"] = "2020-01-01T00:00:00Z"
        json.dump(items, open(p, "w"))

    def answer(self, what, text):
        p = os.path.join(self.root, "data", "inbox", "replies.jsonl")
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "a") as fh:
            fh.write(json.dumps({"need_id": f"g0_book_factory-test-book-{what}", "at": "2099-01-01T00:00:00Z",
                                 "text": text, "done": True}) + "\n")

    def test_no_cover_chosen_is_a_default_not_a_question(self):
        # AK-132: the cover is a default with a veto: the best-scoring option, a date, "reply no to stop".
        st, why = self.to_cover()
        self.assertEqual(st, "waiting")
        self.assertIn("goes ahead", why)
        need = [n for n in self.needs() if n["id"].endswith("-cover")]
        self.assertEqual(len(need), 1)
        self.assertIn("We'll use cover option", need[0]["what"])
        self.assertNotIn("None", need[0]["what"])
        self.assertIn("default", need[0])
        st2, _ = self.run_book()                                         # window still open: still waiting
        self.assertEqual(st2, "waiting")
        self.assertEqual(self.tools.calls.count("g3_cover_generator.py"), 1)
        self.past_due("cover")
        self.run_book()
        self.assertIn(self.f()["checkpoints"]["cover"], self.tools.covers)
        self.assertFalse([n for n in self.needs() if n["id"].endswith("-cover")])   # resolved -> gone
        log = open(os.path.join(self.root, "data", "defaults", "log.jsonl")).read()
        self.assertIn('"fired"', log)

    def test_cover_reply_letter_still_wins_over_the_default(self):
        self.to_cover()
        self.reply("cover", "C")
        self.run_book()
        self.assertEqual(self.f()["checkpoints"]["cover"], "cover-final-option-C.png")

    def test_cover_veto_turns_into_a_question(self):
        self.to_cover()
        self.answer("cover", "no")
        self.past_due("cover")
        st, why = self.run_book()
        self.assertEqual(st, "waiting")
        self.assertNotIn("cover", self.f()["checkpoints"])
        need = [n for n in self.needs() if n["id"].endswith("-cover")]
        self.assertIn("Pick the cover for Test Book", need[0]["what"])

    def test_best_cover_scoring_and_broken_scores(self):
        self.to_cover()
        b = bf.Book(self.root, "test-book")
        opts = bf.cover_options(b)
        meta = [{"file": opts[0], "auto_verdict": "WEAK", "auto_flags": ["busy"], "busyness": 0.5, "contrast": 56},
                {"file": opts[1], "auto_verdict": "REVIEW", "auto_flags": [], "busyness": 0.34, "contrast": 38},
                {"file": opts[2], "auto_verdict": "REVIEW", "auto_flags": [], "busyness": 0.30, "contrast": 40}]
        cj = os.path.join(self.book, "cover", "covers.json")
        json.dump({"options": meta}, open(cj, "w"))
        self.assertEqual(bf.best_cover(b, opts)[0], opts[2])
        json.dump({"options": [{"file": opts[1], "busyness": "x", "auto_flags": None}, 7, None]}, open(cj, "w"))
        self.assertIn(bf.best_cover(b, opts)[0], opts)                  # junk scores: still a pick, no crash
        open(cj, "w").write("{broken")
        self.assertEqual(bf.best_cover(b, opts)[1], "no cover scores were found, so the first option")
        self.assertEqual(bf.best_cover(b, [])[0], None)

    def test_page_review_goes_ahead_by_default(self):
        self.make()
        st, why = self.run_book()
        need = [n for n in self.needs() if n["id"].endswith("-pages")]
        self.assertIn("We'll approve the pages", need[0]["what"])
        self.past_due("pages")
        self.run_book()
        self.assertEqual(self.f()["stages"]["review"]["status"], "done")

    def test_full_run_ends_with_publish_need_and_never_logs_the_ledger(self):
        self.to_cover()
        self.reply("cover", "option B")
        st, why = self.run_book()
        self.assertEqual(st, "waiting")
        self.assertIn("publish", why)
        self.assertEqual([n["what"] for n in self.needs()], ["Publish Test Book on KDP"])
        self.assertFalse(os.path.exists(os.path.join(self.root, "data", "slot_ledger.jsonl")))
        draft = json.load(open(os.path.join(self.book, "ledger-draft.json")))
        self.assertFalse(draft["logged"])
        c = json.load(open(os.path.join(self.book, "concept.json")))
        self.assertEqual(c["page_count"], 10)                 # 4 designs single-sided + 2 front
        self.assertEqual(c["cover_file"], "cover/cover-option-B.png")
        # idempotent: a second run rebuilds nothing
        before = list(self.tools.calls)
        self.run_book()
        self.assertEqual(self.tools.calls, before)
        # the owner logs the publish -> the book is finished and the need disappears
        with open(os.path.join(self.root, "data", "slot_ledger.jsonl"), "w") as fh:
            fh.write(json.dumps({"id": 1, "kind": "publish", "title": "Test Book", "format": "paperback",
                                 "at": "2026-11-09T20:00:00Z", "logged_at": "2026-11-09T20:00:00Z"}) + "\n")
        st, why = self.run_book()
        self.assertEqual(st, "finished", why)
        self.assertEqual(self.needs(), [])
        self.assertEqual(bf.books_in(self.root), [])

    def test_page_count_change_rebuilds_the_wrap(self):
        self.to_cover()
        self.reply("cover", "C")
        self.run_book()
        self.assertTrue(os.path.exists(os.path.join(self.book, "cover", "cover-wrap-10p.pdf")))
        c = json.load(open(os.path.join(self.book, "concept.json")))
        c["angle"] = []                                       # now double-sided: 4 + 2 front + 1 review page = 7, rounded to 8
        json.dump(c, open(os.path.join(self.book, "concept.json"), "w"))
        self.run_book()
        self.assertTrue(os.path.exists(os.path.join(self.book, "cover", "cover-wrap-8p.pdf")))
        self.assertFalse(os.path.exists(os.path.join(self.book, "cover", "cover-wrap-10p.pdf")))
        self.assertTrue(os.path.exists(os.path.join(self.book, "cover", "old", "cover-wrap-10p.pdf")))
        self.assertEqual(json.load(open(os.path.join(self.book, "concept.json")))["page_count"], 8)
        self.assertEqual(self.tools.calls.count("build_handoff.py"), 2)   # the handoff was rebuilt too

    def test_failed_gate3_is_never_a_success(self):
        orig = self.tools.__call__

        def bad_gate(args, log):
            if os.path.basename(args[0]) == "kdp_compliance.py":
                js = args[args.index("--json") + 1]
                json.dump({"passed": False, "defects": [["page_003.png", "grey", "too grey"]]}, open(js, "w"))
                return 1, "FAIL"
            return orig(args, log)
        bf.run_tool = bad_gate
        st, why = self.to_cover()
        self.assertEqual(st, "failed")
        self.assertIn("Gate 3 FAILED", why)
        self.assertNotEqual(self.f()["stages"].get("cover", {}).get("status"), "done")

    def test_cover_option_matching(self):
        opts = ["cover-option-A.png", "cover-final-option-C.png", "x.png"]
        self.assertEqual(bf.match_option("C", opts), "cover-final-option-C.png")
        self.assertEqual(bf.match_option("I like option a", opts), "cover-option-A.png")
        self.assertIsNone(bf.match_option("not sure yet", opts))


class FrontMatter(Base):
    def test_title_page_is_full_size(self):
        files = bf.make_front(bf.Book(self.root, "test-book"), concept())
        self.assertEqual(len(files), 2)
        with Image.open(files[0]) as im:
            self.assertEqual(im.size, (2550, 3300))


if __name__ == "__main__":
    unittest.main()
