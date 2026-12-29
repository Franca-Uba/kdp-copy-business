"""AK-138: held drafts are re-drafted under the current rules on the next run, never parked for the owner,
and every live book's plan keeps going. Broken input on purpose: a draft with no text, a draft the AI
fails on twice, a book with no plan, a plan that has ended. The claude CLI is always a fake (no usage)."""
import datetime as dt
import json
import os
from pathlib import Path

import g6_fixtures as F  # noqa: F401  (sets sys.path)
import g6_content_reviewer as R
import g6_content_writer as CW
import g6_content_writer_ai as W
import g6_golive as G
import g6_publishers as P
from test_ai_runtime import GOOD_AI, NOW, envelope  # noqa: F401
import test_g6_content_writer_ai as TW   # module imports: only this file's classes are collected
import test_g6_golive as TG

PID, REVISE, V1, Router = TW.PID, TW.REVISE, TW.V1, TW.Router
GNOW, SLUG = TG.NOW, TG.SLUG

CONCEPT = {"title": "Cozy Cottage", "theme": "cottage kitchens", "aesthetic": "cottagecore",
           "subjects": ["Teacup hutch", "Bread on a board"], "niche_keyword": "cottagecore coloring book"}


class Redraft(TW.Loop):
    """The AI stage's loop, with a real book on disk (concept, manifest, posts.json), so the template
    writer can draft and a post can be withdrawn."""

    def setUp(self):
        super().setUp()
        with open(os.path.join(self.root, "out", "b", "concept.json"), "w", encoding="utf-8") as f:
            json.dump(CONCEPT, f)
        m = {"book": {"title": "Cozy Cottage", "slug": "b", "spelling": "us"},
             "assets": [{"variant_id": "b:pinterest_pin:t0", "type": "pinterest_pin", "path": "pins/p1.png",
                         "platforms": ["pinterest"], "alt_text": "Line art of a teacup hutch and a cat."}]}
        with open(os.path.join(self.base, "manifest.json"), "w", encoding="utf-8") as f:
            json.dump(m, f)
        self.posts_file = os.path.join(self.base, "posts", "posts.json")

    def save(self, posts):
        with open(self.posts_file, "w", encoding="utf-8") as f:
            json.dump({"posts": posts}, f)

    def books(self, posts):
        bs = super().books(posts)
        bs[0]["manifest"] = os.path.join(self.base, "manifest.json")
        return bs

    def cfg_off(self):
        self.cfg({"enabled": False})

    def block(self, pid, why, at="2026-11-10T16:00:00Z"):
        with open(os.path.join(self.base, "posts", "scores.json"), "w", encoding="utf-8") as f:
            json.dump({"generated_at": at, "posts": [{"post_id": pid, "verdict": "BLOCKED", "blocked": [why]}]}, f)

    # -------------------------------------------------- the AI fails twice ----
    def test_ai_fails_twice_then_template_redraft_then_withdrawn_never_escalated(self):
        p = self.post(angle="cosy_season")
        self.save([p])
        v2 = V1 | {"hook": "November teacups and a curious cat", "text": V1["text"].replace("A hutch", "November: a hutch")}
        r = Router([envelope(V1), envelope(v2)], [envelope(REVISE)] * 3)
        for _ in range(3):        # day 1 the AI editor sends the template words back (AK-131: the writer acts on that next run)
            self.day([p], r)
        self.assertEqual(len(self.rd()[PID]["versions"]), 2)        # two AI versions, both sent back
        w, _ = self.day([p], Router([], [envelope(REVISE)]))      # round 3: no AI call, template words
        self.assertEqual(w["stats"]["template"], 1)
        h = self.rd()[PID]
        self.assertEqual((h["status"] != "escalated", h["versions"][-1]["by"]), (True, W.TEMPLATE_VERSION))
        rev = W._read(self.revs, {})[PID]
        self.assertEqual(W.problems(p, {**rev, "hashtags": rev["hashtags"]}), [])   # passes every current text gate
        self.assertNotIn("the owner", json.dumps(W._read(os.path.join(self.root, "data", "needs",
                                                                  "g6_content_writer.json"), []) or []))
        self.day([p], Router([], [envelope(REVISE)]))              # template try 2
        w, _ = self.day([p], Router([], [envelope(REVISE)]))       # still sent back: withdrawn, slot re-planned
        self.assertEqual(w["results"][0]["status"], "withdrawn")
        with open(self.posts_file, encoding="utf-8") as f:
            doc = json.load(f)
        self.assertEqual((doc["posts"][0]["status"], doc["posts"][0]["withdrawn_by"]), ("withdrawn", "AK-138"))
        self.assertEqual(W.plan(self.root, self.books([doc["posts"][0]]), [], now=NOW), [])   # never rewritten again

    # -------------------------------------------------- a draft with no text ----
    def test_draft_with_no_text_held_by_the_quality_check_gets_template_words_with_ai_off(self):
        self.cfg_off()
        p = self.post(text="", title="", hashtags=[], angle="screen_free_evening")
        self.save([p])
        self.block(PID, "duplicate-looking post: text 0.91 similar to b:pinterest:2026-11-01:00")
        jobs = W.plan(self.root, self.books([p]), [], now=NOW)
        self.assertEqual([j["why"] for j in jobs], ["quality_blocked"])
        w = W.run(self.root, self.books([p]), [], NOW)
        self.assertEqual((w["stats"]["off"], w["stats"]["template"]), (1, 1))
        rev = W._read(self.revs, {})[PID]
        self.assertTrue(rev["text"].strip() and rev["title"])
        self.assertEqual(rev["by"], W.TEMPLATE_VERSION)
        # the rewrite is newer than the block: the next plan leaves it for the reviewer
        self.assertEqual(W.plan(self.root, self.books([p]), [], now=NOW), [])

    def test_rules_only_revise_of_an_ai_version_is_rewritten_not_left_waiting(self):
        p = self.post()
        r = Router([envelope(V1 | {"hashtags": ["a", "b", "c", "d", "e"],
                                   "text": V1["text"].split("\n\n")[0] + "\n\n#a #b #c #d #e"})], [])
        # the AI version itself would be refused by the guardrail now (AK-131), so store one by hand
        job = {"book": self.books([p])[0], "post": p, "notes": [], "why": "page_aware_first", "round": 1}
        W.store(self.root, job, V1 | {"hashtags": ["a", "b", "c", "d", "e"],
                                      "text": V1["text"].split("\n\n")[0] + "\n\n#a #b #c #d #e"}, NOW, rd := {})
        W._write(W.redrafts_path(self.root), rd)
        bs = self.books([p])
        bs[0]["scores"] = {"posts": [{"post_id": PID, "score": 80, "verdict": "strong",
                                      "components": {"hook": 0.8, "legibility": 0.8}}]}
        R.review(self.root, bs, [], NOW, write=True, ai_runner=Router([], [envelope(GOOD_AI)]))
        jobs = W.plan(self.root, self.books([p]), [], now=NOW)
        self.assertEqual([j["why"] for j in jobs], ["reviewer_revise"])
        self.assertTrue(any("hashtag" in n for n in jobs[0]["notes"]))
        del r

    def test_a_reject_on_repeated_words_is_rewritten_a_health_reject_is_not(self):
        self.assertTrue(W.wording_reject({"reasons": ["quality check: duplicate-looking post: same hook as x; "
                                                      "text overlaps 0.64 with an earlier post"]}))
        for bad in ({"reasons": []}, {"reasons": ["health claim: 'reduces anxiety'"]},
                    {"reasons": ["quality check: duplicate-looking post: same hook as x", "health claim: 'calm'"]},
                    {"reasons": ["quality check: asset missing: pins/x.png"]}):
            self.assertFalse(W.wording_reject(bad), bad)

    def test_reviewer_ignores_an_old_block_on_rewritten_words_only(self):
        blk = {"verdict": "BLOCKED", "blocked": ["duplicate-looking post: same hook as x"], "score": 70}
        new = {"revised_at": "2026-11-10T17:00:00Z"}
        self.assertEqual(R.fresh_score(blk, new, "2026-11-10T11:00:00Z")["blocked"], [])
        self.assertEqual(R.fresh_score(blk, {"revised_at": "2026-11-09T00:00:00Z"}, "2026-11-10T11:00:00Z"), blk)
        self.assertEqual(R.fresh_score(blk, {}, "2026-11-10T11:00:00Z"), blk)            # never rewritten
        asset = dict(blk, blocked=["duplicate-looking post: same asset already used on tiktok by y"])
        self.assertEqual(R.fresh_score(asset, new, "2026-11-10T11:00:00Z"), asset)       # the picture: stands
        self.assertEqual(R.fresh_score(blk, new, None), blk)                    # undated scores: the block stands
        self.assertIsNone(R.fresh_score(None, new, None))

    def test_a_day_that_has_passed_is_never_rewritten(self):
        p = self.post(post_id="b:pinterest:2026-11-01:00", date="2026-11-01")
        self.block(p["post_id"], "duplicate-looking post: same hook as b:pinterest:2026-10-30:00")
        self.assertEqual(W.plan(self.root, self.books([p]), [], now=NOW), [])

    def test_a_block_on_the_picture_is_not_rewritten(self):
        p = self.post()
        self.block(PID, "duplicate-looking post: same asset already used on pinterest by b:pinterest:2026-11-02:00")
        self.assertEqual([j["why"] for j in W.plan(self.root, self.books([p]), [], now=NOW)], ["page_aware_first"])

    def test_template_writer_with_a_broken_book_says_why(self):
        p = self.post()
        os.remove(os.path.join(self.base, "manifest.json"))
        ans, probs = CW.fresh_words(self.books([p])[0], p, [])
        self.assertIsNone(ans)
        self.assertTrue(probs)
        ans, probs = CW.fresh_words(self.books([dict(p, asset_variant_id="b:gone")])[0], dict(p, asset_variant_id="b:gone"), [])
        self.assertIsNone(ans)


class Gates(TG.PerformanceReader):
    """The coordinator side: no 'fresh approval', stale blocks, and the weekly plan for every live book."""

    def test_no_fresh_approval_with_the_gate_off_and_kept_with_it_on(self):
        p = {"post_id": "x:pinterest:2026-11-20:00", "date": "2026-11-20", "revised_at": "2026-11-15T00:00:00Z",
             "text": "t"}
        rows = [{"need_id": G.WEEK_NEED, "at": "2026-11-12T09:00:00Z", "done": True, "text": "Approved"}]
        off = G.approvals(str(self.root), "x", [dict(p)], rows, GNOW, {}, gate_off=True)
        on = G.approvals(str(self.root), "x", [dict(p)], rows, GNOW, {}, gate_off=False)
        self.assertEqual(off[p["post_id"]]["verdict"], "revised")
        self.assertNotIn("fresh approval", off[p["post_id"]]["why"])
        self.assertIn("fresh approval", on[p["post_id"]]["why"])
        self.assertNotIn("fresh approval", Path(G.__file__).read_text(encoding="utf-8").split("def daily")[1]
                         .split("def write_final_posts")[0].replace("# fresh approval", ""))

    def test_wording_only(self):
        self.assertTrue(G.wording_only(["duplicate-looking post: text 0.81 similar to a; same hook as b"]))
        for bad in ([], None, ["duplicate-looking post: same asset already used on pinterest by a"],
                    ["asset missing: pins/x.png"], ["duplicate-looking post: "], ["a still pin can't be posted as tiktok video"]):
            self.assertFalse(G.wording_only(bad), bad)

    def test_book_with_no_plan_and_a_plan_that_has_ended(self):
        self.posted()
        pubs = P.Publishers({}, mock=True, channels={})
        # a plan that ended long ago: the next week starts tomorrow, never on a day that has passed
        later = GNOW + dt.timedelta(days=30)
        res = G.perf_daily(str(self.root), pubs, later, runner=self.writer(self.new_posts()))
        start = (later.astimezone(G.C.TZ).date() + dt.timedelta(days=1)).isoformat()
        self.assertEqual([b["start"] for b in res["briefs"]], [start])
        # a book whose plan is empty (posts.json with no posts), with only the factory's first brief
        (self.mdir / "posts" / "brief.json").unlink()
        (self.root / "out" / SLUG / "g6-brief.json").write_text(json.dumps({"schema": "g6.creative_brief/v1"}))
        (self.mdir / "posts" / "posts.json").write_text(json.dumps({"posts": []}), encoding="utf-8")
        res = G.perf_daily(str(self.root), pubs, GNOW, runner=self.writer(self.new_posts()))
        self.assertEqual([b["start"] for b in res["briefs"]], [(GNOW.astimezone(G.C.TZ).date() + dt.timedelta(days=1)).isoformat()])
        self.assertTrue(res["briefs"][0]["ok"])
        # no brief at all: said, not silently skipped
        (self.root / "out" / SLUG / "g6-brief.json").unlink()
        res = G.perf_daily(str(self.root), pubs, GNOW, runner=self.writer(self.new_posts()))
        self.assertEqual(res["briefs"], [{"book": SLUG, "ok": False, "why": "no first brief to plan the next week from"}])
        # posts.json that is a list, not an object: no crash
        (self.root / "out" / SLUG / "g6-brief.json").write_text("{\"x\": 1}")
        (self.mdir / "posts" / "posts.json").write_text("[]", encoding="utf-8")
        G.perf_daily(str(self.root), pubs, GNOW, runner=self.writer(self.new_posts()))

    def test_factory_brief_lets_the_next_week_be_planned(self):
        self.posted()
        (self.mdir / "posts" / "brief.json").unlink()                 # Toadstool Hollow: only g6-brief.json
        (self.root / "out" / SLUG / "g6-brief.json").write_text(json.dumps({"schema": "g6.creative_brief/v1"}))
        res = G.perf_daily(str(self.root), P.Publishers({}, mock=True, channels={}), GNOW,
                           runner=self.writer(self.new_posts()))
        self.assertEqual([b["start"] for b in res["briefs"]], ["2026-11-18"])
        self.assertEqual(res["briefs"][0]["drafts"]["added"], 3)

    def test_a_block_on_rewritten_words_no_longer_holds_the_post(self):
        self.go_live()
        self.approve_week()
        pid = [p["post_id"] for p in self.posts if p["platform"] == "pinterest"][0]
        (self.mdir / "posts" / "scores.json").write_text(json.dumps(
            {"generated_at": "2026-11-15T00:00:00Z",
             "posts": [{"post_id": pid, "verdict": "BLOCKED", "blocked": ["duplicate-looking post: same hook as y"]}]}))
        _, summ, *_ = self.daily()
        self.assertEqual(summ["books"][SLUG]["blocked_by_quality"], 1)
        # the writer rewrote it after the block: the old block no longer applies
        (self.mdir / "posts" / "revisions.json").write_text(json.dumps(
            {pid: {"text": "A new page for a slow evening. Bold lines.", "revised_at": "2026-11-16T12:00:00Z"}}))
        _, summ, *_ = self.daily(now=GNOW + dt.timedelta(hours=1))
        self.assertEqual(summ["books"][SLUG]["blocked_by_quality"], 0)


# the fixtures are borrowed, their tests are not: run each borrowed test once, in its own file
for _cls in (Redraft, Gates):
    for _name in dir(_cls):
        if _name.startswith("test_") and _name not in _cls.__dict__:
            setattr(_cls, _name, None)
