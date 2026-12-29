"""AK-190 (Destroyer row 85): a withdrawn Instagram / TikTok / YouTube slot that is empty only because no unused
clip is left gets a fresh brand-look clip rendered and the slot drafted again in the same re-plan.
Broken input on purpose: the renderer makes nothing, the run's render budget is spent, the Creative Director
fails, a slot that is empty for another reason, a day that has passed. Also: re-plan tags past r9 (AK-190).

Run from tests/:  python -m unittest test_ak190_fresh_clip
"""
import datetime as dt
import json
import os

from pathlib import Path

from test_ak180_autonomy import NOW, R, Fixture
from test_ak180_autonomy import write as _write
import g6_golive as G


def write(p, obj):
    _write(Path(p), obj)

WK = dt.date(2026, 12, 7)
TOMORROW = dt.date(2026, 12, 9)
SHORT = {"platform": "tiktok", "date": "2026-12-10", "why": "no tiktok asset left that isn't already planned or posted there"}


class Clip(Fixture):
    def setUp(self):
        super().setUp()
        self.posts([self.pin(0, "2026-12-10")])
        self.calls = []
        self.render_makes = 1
        self.director_ok = True

    def book(self):
        return [b for b in G.find_books(str(self.root)) if b["slug"] == "bk"][0]

    def runner(self, cmd, **kw):
        """Stand-ins for the bloom renderer, the Creative Director, the writer and the video finisher."""
        name = os.path.basename(cmd[1])
        self.calls.append(name)
        arg = lambda k: cmd[cmd.index(k) + 1]   # noqa: E731
        if name == "g6_bloom_video.py":
            import brand_palette as BP
            man = json.loads(open(arg("--manifest"), encoding="utf-8").read())
            for i in range(self.render_makes):
                man["assets"].append({"variant_id": f"bk:bloom:new{i}", "type": "video_bloom", "template": "bloom",
                                      "look": BP.LOOK, "fill_look": getattr(BP, "FILL_LOOK", None)})
            write(arg("--manifest"), man)
            return R(0, "made")
        if name == "g6_creative_director.py":
            if not self.director_ok:
                return R(2, "", "director broke")
            slots = json.loads(open(arg("--slots"), encoding="utf-8").read())
            tag = arg("--tag")
            write(arg("--out"), {"slots": [dict(s, slot_id=f"{tag}{i:02d}", asset_variant_id="bk:bloom:new0")
                                           for i, s in enumerate(slots)], "unfilled": []})
            return R(0)
        if name == "g6_content_writer.py":
            brief = json.loads(open(arg("--brief"), encoding="utf-8").read())
            posts = [{"post_id": f"bk:{s['platform']}:{s['date']}:{s['slot_id']}", "platform": s["platform"],
                      "date": s["date"], "asset_variant_id": s["asset_variant_id"], "text": "w", "status": "ok"}
                     for s in brief["slots"]]
            write(os.path.join(arg("--out-dir"), "posts.json"), {"posts": posts})
            return R(0)
        return R(0)

    def doc(self):
        return json.loads((self.mdir / "posts" / "posts.json").read_text(encoding="utf-8"))

    def test_short_video_slot_gets_a_clip_and_a_post_now(self):
        wrec = {"unfilled": [dict(SHORT)]}
        out = G.refill_video_slots(str(self.root), self.book(), WK, wrec, set(), TOMORROW, "r1500", self.runner,
                                   {"renders": 0})
        self.assertTrue(out["clip"]["ok"])
        self.assertEqual(self.calls[:3], ["g6_bloom_video.py", "g6_creative_director.py", "g6_content_writer.py"])
        self.assertEqual(wrec["unfilled"], [])
        new = [p for p in self.doc()["posts"] if p["platform"] == "tiktok"]
        self.assertEqual([(p["date"], p["post_id"].split(":")[-1]) for p in new], [("2026-12-10", "r150000")])

    def test_renderer_makes_nothing_slot_stays_with_a_reason(self):
        self.render_makes = 0
        wrec = {"unfilled": [dict(SHORT)]}
        out = G.refill_video_slots(str(self.root), self.book(), WK, wrec, set(), TOMORROW, "r1500", self.runner,
                                   {"renders": 0})
        self.assertFalse(out["clip"]["ok"])
        self.assertEqual(self.calls, ["g6_bloom_video.py"])           # nothing drafted on a clip that isn't there
        self.assertIn("a fresh clip could not be made now", wrec["unfilled"][0]["why"])

    def test_spent_budget_never_renders(self):
        wrec = {"unfilled": [dict(SHORT)]}
        out = G.refill_video_slots(str(self.root), self.book(), WK, wrec, set(), TOMORROW, "r1500", self.runner,
                                   {"renders": 1})
        self.assertEqual(self.calls, [])
        self.assertIn("already rendered", out["clip"]["why"])
        self.assertEqual(len(wrec["unfilled"]), 1)

    def test_director_failure_keeps_the_slot_open_and_says_why(self):
        self.director_ok = False
        wrec = {"unfilled": [dict(SHORT)]}
        G.refill_video_slots(str(self.root), self.book(), WK, wrec, set(), TOMORROW, "r1500", self.runner,
                             {"renders": 0})
        self.assertEqual(len(wrec["unfilled"]), 1)
        self.assertIn("Creative Director failed", wrec["unfilled"][0]["why"])

    def test_other_reasons_past_days_and_pinterest_are_left_alone(self):
        wrec = {"unfilled": [dict(SHORT, why="tiktok is at the top of its weekly band (4)"),
                             dict(SHORT, date="2026-12-08"),
                             dict(SHORT, platform="pinterest"), "junk", {}]}
        self.assertIsNone(G.refill_video_slots(str(self.root), self.book(), WK, wrec, set(), TOMORROW, "r1500",
                                               self.runner, {"renders": 0}))
        self.assertEqual(self.calls, [])

    def test_replan_wires_it_in_for_a_withdrawn_tiktok_slot(self):
        """End to end through replan_formats: the first brief leaves the slot short, the clip is made, the slot
        is drafted again in the same run."""
        posts = [self.pin(0, "2026-12-10"),
                 {"post_id": "bk:tiktok:2026-12-10:01", "platform": "tiktok", "date": "2026-12-10",
                  "asset_variant_id": "bk:old", "text": "w", "status": "withdrawn", "withdrawn_by": "AK-102"}]
        self.posts(posts)
        first = {"n": 0}
        base = self.runner

        def runner(cmd, **kw):
            if os.path.basename(cmd[1]) == "g6_creative_director.py" and first["n"] == 0:
                first["n"] += 1
                write(cmd[cmd.index("--out") + 1], {"slots": [], "unfilled": [dict(SHORT)]})
                return R(0)
            return base(cmd, **kw)
        rp = G.replan_formats(str(self.root), NOW, runner=runner)
        wk = rp["books"][0]["weeks"][0]
        self.assertTrue(wk["fresh_clip"]["clip"]["ok"])
        self.assertEqual(wk["unfilled"], [])
        self.assertTrue(any(p["platform"] == "tiktok" and p.get("status") == "ok" for p in self.doc()["posts"]))
        self.assertEqual(rp["renders"], 1)          # the perf run's calm video waits for the next run


class Tags(Fixture):
    def test_replan_ids_past_r9_are_read(self):
        f = lambda pid: (lambda m: m and m.group(1))(G.REPLAN_ID_RE.search(pid))   # noqa: E731
        self.assertEqual([f("bk:x:2026-12-01:r100"), f("bk:x:2026-12-01:r1000"), f("bk:x:2026-12-01:r1412"),
                          f("bk:x:2026-12-01:03"), f("bk:x:2026-12-01:r10")], ["1", "10", "14", None, None])
