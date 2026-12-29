"""AK-91 (AK-88 destroyer review): format mix, no realistic-looking AI video, seasons, re-plan.

Run from tests/:  python -m unittest test_ak91_format_mix
"""
import contextlib
import datetime as dt
import io
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools" / "agents"))
sys.path.insert(0, str(ROOT / "tools"))
import g6_content_writer as WR  # noqa: E402
import g6_coordinator as CO  # noqa: E402
import g6_creative_director as D  # noqa: E402
import g6_golive as G  # noqa: E402
import g7_growth_lead as G7  # noqa: E402

CONCEPT = ROOT / "examples" / "concept_cottagecore.json"
ALL = ["tiktok", "instagram_reels", "youtube_shorts", "pinterest"]
PAGE = "004-004-wild-garlic-and-nettles-drying-from-a-ce"
CAP_SLACK = 0.40     # AK-180: 35% cap, kept as a target; posting beats a perfect mix (a few points over, said)
NOW = dt.datetime(2026, 11, 15, 12, 0, tzinfo=dt.timezone.utc)


import brand_palette as BP  # noqa: E402

def asset(kind, template, i, plats=ALL, **kw):
    a = {"path": f"x/{template}_{i}.{'jpg' if kind == 'pinterest_pin' else 'mp4'}", "type": kind,
         "template": template, "platforms": plats, "variant_id": f"ck:{kind}:{template}:{i}",
         "alt_text": "alt", "design_ids": [f"{PAGE}-{template}-{i}"], "dedupe_group": f"ck:{i}", "visual_dhash": "0" * 16}
    if kind.startswith("video_") or kind == "pinterest_pin":
        a.update(BP.look_stamp(kind))   # AK-102/AK-139/AK-140: rendered in the brand look (unstamped are not planned)
    a.update(kw)
    return a


def manifest(blooms=5, ai=5):   # AK-102: 5 bloom pages, since a page now goes in at most 2 posts a week
    m = {"book": {"slug": "ck", "title": "Cottagecore Kitchen", "spelling": "us"}, "assets": []}
    m["assets"] += [asset("video_marker", "marker_closeup", i) for i in range(2)]
    m["assets"] += [asset("pinterest_pin", "search_table", i, ["pinterest"]) for i in range(4)]
    m["assets"] += [asset("video_ai_hands", "ai_hands", i, ai_label_needed=True) for i in range(ai)]
    m["assets"] += [asset("video_bloom", "colour_bloom", i) for i in range(blooms)]
    m["assets"] += [asset("pinterest_pin", "bloom_pin", i, ["pinterest"]) for i in range(blooms)]
    return m


def week2_kept(m):
    """The real week of 20 Nov after the AI-hands drafts go: close-ups everywhere + 4 search pins."""
    kept, day = [], 0
    for a in m["assets"]:
        plats = (["pinterest"] if a["type"] == "pinterest_pin" else ["tiktok", "instagram", "youtube_shorts", "pinterest"])
        if a["template"] in ("marker_closeup", "search_table"):
            for p in plats:
                kept.append({"platform": p, "asset_variant_id": a["variant_id"], "asset_type": a["type"],
                             "date": (dt.date(2026, 11, 20) + dt.timedelta(days=day % 7)).isoformat()})
                day += 1
    return kept


def shares(slots, kept=()):
    fm = {}
    for t in [s["asset_type"] for s in slots] + [k["asset_type"] for k in kept]:
        fm[t] = fm.get(t, 0) + 1
    return fm, sum(fm.values())


class Rules(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def review(self, obj):
        (self.root / "data" / "growth").mkdir(parents=True, exist_ok=True)
        (self.root / "data" / "growth" / "review.json").write_text(
            obj if isinstance(obj, str) else json.dumps(obj), encoding="utf-8")

    def test_rules_come_from_the_growth_lead_review(self):
        self.review({"playbook": {"max_format_share": 0.3, "realistic_ai_formats": ["video_ai_hands", "x"],
                                  "season_lead_days": 60},
                     "seasons": [{"season": "Christmas gifting", "date": "2026-12-25", "start_by": "2026-10-26"}]})
        r = D.mix_rules(str(self.root), NOW)
        self.assertEqual(r["max_format_share"], 0.3)
        self.assertIn("x", r["realistic_ai_formats"])
        self.assertEqual(r["season_lead_days"], 60)
        self.assertEqual([s["season"] for s in r["seasons"]], ["Christmas gifting"])
        self.assertEqual(r["notes"], [])

    def test_broken_review_falls_back_and_says_so(self):
        for bad in ("{not json", "[]", json.dumps({"playbook": "x"}), json.dumps({"playbook": {
                "max_format_share": 5, "realistic_ai_formats": "video_ai_hands", "season_lead_days": True,
                "posts_per_week": {"tiktok": ["a", 3], "nope": [1, 2]}}, "seasons": [None, 3, {"season": 1}]})):
            self.review(bad)
            r = D.mix_rules(str(self.root), NOW)
            self.assertEqual(r["max_format_share"], 0.35, bad)
            self.assertIn("video_ai_hands", r["realistic_ai_formats"], bad)
            self.assertEqual(r["season_lead_days"], 45, bad)
            self.assertEqual(r["posts_per_week"]["tiktok"], [2, 5], bad)
            self.assertTrue(r["notes"], bad)
            self.assertTrue(r["seasons"], bad)       # worked out with the Growth Lead's own code

    def test_owner_rule_cannot_be_switched_off_by_the_file(self):
        self.review({"playbook": {"realistic_ai_formats": []}})
        self.assertIn("video_ai_hands", D.mix_rules(str(self.root), NOW)["realistic_ai_formats"])

    def test_missing_review(self):
        r = D.mix_rules(str(self.root), NOW)
        self.assertIn("no data/growth/review.json yet", r["notes"][0])
        self.assertEqual(r["max_format_share"], 0.35)


class Planner(unittest.TestCase):
    rules = {**D.MIX_DEFAULTS, "seasons": G7.seasons(NOW, {"season_lead_days": 45}), "notes": []}

    def brief(self, m, start=dt.date(2026, 11, 20), kept=None, earliest=None, tag=""):
        concept = json.loads(CONCEPT.read_text(encoding="utf-8"))
        return D.build_brief(m, concept, start, {}, 7, rules=self.rules, kept=kept, tag=tag, earliest=earliest)

    def test_the_real_week_two_replan_meets_the_cap_without_ai(self):
        m = manifest()
        kept = week2_kept(m)
        b = self.brief(m, kept=kept, tag="r1")
        self.assertFalse([s for s in b["slots"] if s["asset_type"] == "video_ai_hands"])
        fm, total = shares(b["slots"], kept)
        self.assertTrue(b["mix"]["ok"], b["mix"])
        self.assertLessEqual(max(fm.values()) / total, 0.35)
        self.assertIn("video_bloom", fm)
        self.assertEqual(len(fm), 3)
        for plat, band in self.rules["posts_per_week"].items():
            n = sum(1 for x in kept if x["platform"] == plat) + sum(1 for s in b["slots"] if s["platform"] == plat)
            self.assertLessEqual(n, band[1], plat)
        self.assertTrue(all(":r1" in s["slot_id"] for s in b["slots"]))
        ai = [x for x in b["skipped_assets"] if x["template"] == "ai_hands"]
        self.assertEqual(len(ai), 5)

    def test_one_format_week_is_capped_but_never_emptied(self):
        m = {"book": {"slug": "ck"}, "assets": [asset("video_bloom", "colour_bloom", i) for i in range(6)]}
        b = self.brief(m)
        self.assertTrue(b["slots"])                     # posting at all beats a perfect mix
        self.assertFalse(b["mix"]["ok"])
        self.assertIn("more formats", b["mix"]["why"])
        for plat in ("tiktok", "instagram", "youtube_shorts"):
            self.assertEqual(sum(1 for s in b["slots"] if s["platform"] == plat), 2, plat)   # band minimum

    def test_cap_holds_on_a_fresh_week_with_many_of_one_format(self):
        m = {"book": {"slug": "ck"}, "assets": [asset("video_bloom", "colour_bloom", i) for i in range(8)]
             + [asset("video_marker", "marker_closeup", i) for i in range(4)]   # AK-102: 2 posts per page
             + [asset("pinterest_pin", "search_table", i, ["pinterest"]) for i in range(8)]}
        b = self.brief(m)
        fm, total = shares(b["slots"])
        self.assertTrue(b["mix"]["ok"], b["mix"])
        self.assertLessEqual(max(fm.values()) / total, 0.35 + 1e-9)

    def test_nothing_new_before_the_from_date(self):
        b = self.brief(manifest(), kept=week2_kept(manifest()), earliest=dt.date(2026, 11, 23))
        self.assertTrue(b["slots"])
        self.assertTrue(all(s["date"] >= "2026-11-23" for s in b["slots"]))
        late = self.brief(manifest(), earliest=dt.date(2026, 12, 9))
        self.assertEqual(late["slots"], [])
        self.assertFalse(late["mix"]["ok"])

    def test_junk_kept_rows_are_ignored(self):
        b = self.brief(manifest(), kept=[None, 3, {"platform": "myspace"}, {"x": 1}])
        self.assertTrue(b["slots"])

    def test_season_window_puts_the_season_in_some_posts(self):
        b = self.brief(manifest())
        self.assertEqual(b["seasons"]["in_window"][0]["season"], "Christmas gifting")
        topics = [s for s in b["slots"] if s["season_topic"]]
        self.assertTrue(topics)
        self.assertTrue(all(s["angle"] in ("gift_idea", "cosy_season") for s in topics))
        self.assertTrue(all(s["scene"].endswith("before Christmas") for s in topics))   # words, not a label
        self.assertTrue(len(topics) <= len(b["slots"]) // 2)          # the season is a share, not the week
        self.assertEqual(b["seasons"]["next"][0]["season"], "Valentine's Day")
        self.assertEqual(b["seasons"]["next"][0]["plan_from"], "2026-12-31")   # 45 days ahead

    def test_no_season_outside_any_window(self):
        b = self.brief(manifest(), start=dt.date(2027, 3, 1))
        self.assertEqual(b["seasons"]["in_window"], [])
        self.assertFalse([s for s in b["slots"] if s["season_topic"]])

    def test_window_opens_exactly_lead_days_before(self):
        seasons = [{"season": "Halloween", "date": "2026-10-31"}]
        before, _ = D.seasons_for_week(seasons, dt.date(2026, 9, 9), 45)    # week ends 15 Sep, window 16 Sep
        on, _ = D.seasons_for_week(seasons, dt.date(2026, 9, 10), 45)
        self.assertEqual(before, [])
        self.assertEqual(on[0]["plan_from"], "2026-09-16")
        rolled, _ = D.seasons_for_week(seasons, dt.date(2027, 9, 12), 45)   # last year's date rolls on
        self.assertEqual(rolled[0]["date"], "2027-10-31")
        self.assertEqual(D.seasons_for_week([None, {"season": "x", "date": "bad"}], dt.date(2026, 9, 10), 45),
                         ([], []))


class Cli(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        (self.d / "m.json").write_text(json.dumps(manifest()), encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def run_main(self, *extra):
        args = ["--manifest", str(self.d / "m.json"), "--concept", str(CONCEPT), "--out", str(self.d / "b.json"),
                "--start", "2026-11-20", "--root", str(self.d / "root"), "--state-dir", str(self.d / "s"),
                "--needs-dir", str(self.d / "n"), "--metrics", str(self.d / "none.jsonl"), *extra]
        with contextlib.redirect_stdout(io.StringIO()):
            return D.main(args)

    def test_bad_inputs_fail_cleanly(self):
        (self.d / "k.json").write_text("{nope", encoding="utf-8")
        (self.d / "k2.json").write_text('{"a": 1}', encoding="utf-8")
        self.assertEqual(self.run_main("--keep", str(self.d / "k.json")), 2)
        self.assertEqual(self.run_main("--keep", str(self.d / "k2.json")), 2)
        self.assertEqual(self.run_main("--keep", str(self.d / "missing.json")), 2)
        self.assertEqual(self.run_main("--tag", "R1;rm"), 2)
        self.assertEqual(self.run_main("--from-date", "soon"), 2)
        self.assertFalse((self.d / "b.json").exists())

    def test_good_replan_run(self):
        (self.d / "k.json").write_text(json.dumps(week2_kept(manifest())), encoding="utf-8")
        self.assertEqual(self.run_main("--keep", str(self.d / "k.json"), "--tag", "r1", "--from-date", "2026-11-21"), 0)
        b = json.loads((self.d / "b.json").read_text(encoding="utf-8"))
        self.assertTrue(b["mix"]["ok"])
        self.assertEqual(b["kept_posts"], 12)


class BloomRenderer(unittest.TestCase):
    """Broken input only: a real render needs ~250 MB and minutes, too heavy for the suite.
    A real render was checked by hand against the feels-human gate (see the AK-91 note)."""

    def setUp(self):
        import g6_bloom_video as B
        self.B = B
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def run_main(self, *args):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            rc = self.B.main(list(args))
        return rc, out.getvalue()

    def test_bad_arguments_and_manifests_fail_cleanly(self):
        good = self.d / "m.json"
        good.write_text(json.dumps({"book": {"slug": "ck"}, "assets": []}), encoding="utf-8")
        self.assertEqual(self.run_main("--manifest", str(good), "--seconds", "3")[0], 2)
        self.assertEqual(self.run_main("--manifest", str(good), "--n", "99")[0], 2)
        self.assertEqual(self.run_main("--manifest", str(self.d / "missing.json"))[0], 2)
        bad = self.d / "bad.json"
        for text in ("{nope", "[]", json.dumps({"assets": "x"})):
            bad.write_text(text, encoding="utf-8")
            self.assertEqual(self.run_main("--manifest", str(bad))[0], 2, text)

    def test_pages_without_art_are_skipped_not_fatal(self):
        m = {"book": {"slug": "ck"}, "assets": [],
             "selection": {"candidates": [{"design_id": "001-no-such-page", "selected": True, "score": 1}]}}
        p = self.d / "m.json"
        p.write_text(json.dumps(m), encoding="utf-8")
        rc, out = self.run_main("--manifest", str(p), "--art-dir", str(self.d), "--n", "1")
        self.assertEqual(rc, 0)
        self.assertIn("no art file", out)
        self.assertIn("0 rendered", out)
        rc, out = self.run_main("--manifest", str(p), "--art-dir", str(self.d), "--design", "001-no-such-page")
        self.assertEqual(rc, 2)                      # asked for one page by name: that is an error

    def test_missing_files_are_dropped_and_picks_avoid_pages_with_video(self):
        m = {"book": {"slug": "ck"}, "assets": [
            {"path": "video/gone.mp4", "type": "video_bloom", "template": "colour_bloom", "design_ids": ["a"],
             "look": "ak102/1", "fill_look": "ak139/1"},
            {"path": "video/c.mp4", "type": "video_closeup", "template": "paper_closeup", "design_ids": ["b"],
             "look": "ak102/1"},
            {"path": "video/old.mp4", "type": "video_bloom", "template": "colour_bloom", "design_ids": ["c"]}],
            "selection": {"candidates": [{"design_id": d, "selected": True, "score": s}
                                         for d, s in (("a", 9), ("b", 8), ("c", 1))]}}
        # "a" has a bloom; "b" a video; "c" only an old pastel bloom (AK-102), so it is made again
        self.assertEqual(self.B.pick_designs(m, 2, None), ["c", "b"])
        p = self.d / "m.json"
        p.write_text(json.dumps(m), encoding="utf-8")
        rc, out = self.run_main("--manifest", str(p), "--art-dir", str(self.d), "--n", "0")
        self.assertEqual(rc, 0)
        self.assertIn("missing on disk", out)
        kept = json.loads(p.read_text(encoding="utf-8"))["assets"]
        self.assertEqual([a["template"] for a in kept], ["paper_closeup"])   # old.mp4 is gone too


class CoordinatorGuard(unittest.TestCase):
    def test_no_platform_accepts_ai_hands_and_all_accept_bloom(self):
        for plat, r in CO.RULES.items():
            self.assertNotIn("video_ai_hands", r["asset_types"], plat)
            self.assertIn("video_bloom", r["asset_types"], plat)

    def test_withdrawn_posts_are_not_scheduled_or_rejected(self):
        m = manifest()
        p = {"schema": CO.COPY_SCHEMA, "post_id": "ck:tiktok:2026-11-21:00", "slot_id": "ck:tiktok:2026-11-21:00",
             "platform": "tiktok", "date": "2026-11-21", "asset_variant_id": m["assets"][0]["variant_id"],
             "status": "withdrawn", "title": "", "text": "x"}
        items, rejected = CO.items_from_copy({"posts": [p]}, m)
        self.assertEqual(items, [])
        self.assertEqual(rejected, [])


class Replan(unittest.TestCase):
    """The golive step on a copy of the real situation: 20 AI-hands drafts in the week of 20 Nov."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.mdir = self.root / "out" / "ck" / "marketing"
        (self.mdir / "posts").mkdir(parents=True)
        shutil.copy(CONCEPT, self.root / "out" / "ck" / "concept.json")
        (self.root / "data" / "g6").mkdir(parents=True)
        self.m = manifest()
        self.write_manifest(self.m)
        posts = []
        for k in week2_kept(self.m):
            posts.append(self.post(k["platform"], k["date"], k["asset_variant_id"], len(posts)))
        for i, a in enumerate(x for x in self.m["assets"] if x["type"] == "video_ai_hands"):
            for j, plat in enumerate(("tiktok", "instagram", "youtube_shorts", "pinterest")):
                posts.append(self.post(plat, f"2026-11-{21 + i}", a["variant_id"], len(posts)))
        posts.append(self.post("tiktok", "2026-11-15", self.m["assets"][6]["variant_id"], 90))   # today: left alone
        posts.append(self.post("instagram", "2026-11-20", self.m["assets"][7]["variant_id"], 91))  # queued at Buffer
        self.n_ai = 21
        (self.mdir / "posts" / "posts.json").write_text(json.dumps({"posts": posts, "weeks": ["2026-11-20"]}),
                                                         encoding="utf-8")
        (self.root / "data" / "g6" / "post_ledger.jsonl").write_text(
            json.dumps({"schema": CO.LEDGER_SCHEMA, "post_id": "ck:instagram:2026-11-20:91", "event": "scheduled",
                        "at": "2026-11-15T10:00:00Z", "platform": "instagram", "remote_id": "buf-0"}) + "\n", encoding="utf-8")
        self.calls = []

    def tearDown(self):
        self.tmp.cleanup()

    def write_manifest(self, m, files=True):
        (self.mdir / "manifest.json").write_text(json.dumps(m), encoding="utf-8")
        for a in m["assets"] if files else []:
            f = self.mdir / a["path"]
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_bytes(b"x")

    @staticmethod
    def post(plat, date, vid, n):
        pid = f"ck:{plat}:{date}:{n:02d}"
        return {"schema": "g6.post_copy/v1", "post_id": pid, "slot_id": pid, "platform": plat, "date": date,
                "asset_variant_id": vid, "status": "draft", "title": "t", "text": "x"}

    def runner(self, cmd, **kw):
        """Runs the real Director and the real Content Writer in-process."""
        self.calls.append(cmd)
        out = io.StringIO()
        script = Path(cmd[1]).name
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            if script == "g6_creative_director.py":
                rc = D.main(cmd[2:])
            elif script == "g6_content_writer.py":
                rc = WR.main(cmd[2:])
            elif script == "g6_bloom_video.py":
                rc = self.render(cmd)
            else:
                rc = 9
        return type("R", (), {"returncode": rc, "stdout": out.getvalue(), "stderr": ""})()

    render = None

    def posts(self):
        return json.loads((self.mdir / "posts" / "posts.json").read_text(encoding="utf-8"))["posts"]

    def test_withdraws_ai_drafts_and_replans_the_week_within_the_rules(self):
        res = G.replan_formats(str(self.root), NOW, runner=self.runner)
        rec = res["books"][0]
        self.assertEqual(rec["withdrawn"], 21)
        self.assertEqual(rec["already_with_coordinator"], ["ck:instagram:2026-11-20:91"])
        posts = self.posts()
        gone = [p for p in posts if p.get("status") == "withdrawn"]
        self.assertEqual(len(gone), 21)
        self.assertTrue(all("never look AI" in p["withdrawn_why"] for p in gone))
        today = next(p for p in posts if p["post_id"] == "ck:tiktok:2026-11-15:90")
        self.assertEqual(today["status"], "withdrawn")      # today's unsent AI draft goes too (it can't be sent)
        new = [p for p in posts if ":r1" in p["post_id"]]
        self.assertTrue(new)
        self.assertTrue(all(p["date"] >= "2026-11-20" and p["date"] <= "2026-11-26" for p in new))
        self.assertFalse([p for p in new if ":video_ai_hands:" in p["asset_variant_id"]])
        wk = {w["start"]: w for w in rec["weeks"]}
        self.assertFalse(wk["2026-11-09"]["replanned"])      # today's draft: its week is over, nothing new
        # AK-180 loop owner (rule post_daily): the cap picks between formats but never empties a requested day, so a
        # week a little over the cap keeps its posts and says why; nothing is dropped from it for the cap
        mix = wk["2026-11-20"]["mix"]
        self.assertTrue(mix["ok"] or (mix["top_share"] <= CAP_SLACK and mix.get("why")), mix)
        self.assertFalse([u for u in wk["2026-11-20"].get("unfilled") or [] if "over" in str(u.get("why"))])
        # what the Growth Lead will see once the daily run rewrites posts.final.json
        live = [p for p in posts if p.get("status") != "withdrawn"]
        final = self.mdir / "posts" / "posts.final.json"
        final.write_text(json.dumps({"posts": live}), encoding="utf-8")
        findings, nums = G7.check_posting(str(self.root), NOW, G7.playbook(str(self.root))[0])
        ids = {f["id"]: f["status"] for f in findings}
        self.assertEqual(nums["realistic_ai_share_pct"], 4)     # only the one already with the Coordinator
        # run it again: nothing more to do, nothing doubled
        before = self.posts()
        again = G.replan_formats(str(self.root), NOW, runner=self.runner)
        self.assertEqual(again["books"][0]["withdrawn"], 0)
        # AK-180 (rule post_daily): a second run may only fill a day the first left empty; it never doubles a
        # platform's day or reuses a file on a platform
        added = [p for p in self.posts() if p["post_id"] not in {q["post_id"] for q in before}]
        first_unfilled = {(u["platform"], u["date"]) for w in rec["weeks"] for u in w.get("unfilled") or []}
        self.assertTrue(all((p["platform"], p["date"]) in first_unfilled for p in added), added)
        live = [p for p in self.posts() if p.get("status") not in ("withdrawn", "blocked")]
        pairs = [(p["platform"], p.get("asset_variant_id")) for p in live]
        self.assertEqual(len(pairs), len(set(pairs)))
        self.assertIn("looks-ai", ids)

    def test_nothing_is_withdrawn_while_bloom_videos_cannot_be_made(self):
        self.write_manifest(manifest(blooms=0))
        self.render = lambda cmd: (print("FAILED: could not render x: MemoryError"), 2)[1]
        rec = G.replan_formats(str(self.root), NOW, runner=self.runner)["books"][0]
        self.assertEqual(rec["withdrawn"], 0)
        self.assertIn("waiting for colour-bloom videos (0 of 3)", rec["why"])
        self.assertIn("MemoryError", rec["why"])
        self.assertFalse([p for p in self.posts() if p.get("status") == "withdrawn"])

    def test_renderer_timeout_is_a_wait_not_a_crash(self):
        import subprocess
        self.write_manifest(manifest(blooms=1))

        def slow(cmd):
            raise subprocess.TimeoutExpired(cmd, 1200)
        self.render = slow
        rec = G.replan_formats(str(self.root), NOW, runner=self.runner)["books"][0]
        self.assertEqual(rec["withdrawn"], 0)
        self.assertIn("(1 of 3)", rec["why"])
        self.assertIn("ran out of time", rec["why"])

    def test_dry_run_changes_nothing(self):
        before = (self.mdir / "posts" / "posts.json").read_text(encoding="utf-8")
        rec = G.replan_formats(str(self.root), NOW, runner=self.runner, dry_run=True)["books"][0]
        self.assertEqual(rec["would_withdraw"], 21)
        self.assertEqual((self.mdir / "posts" / "posts.json").read_text(encoding="utf-8"), before)
        self.assertEqual(self.calls, [])

    def test_planned_but_never_sent_is_withdrawn_and_unplanned_sent_is_not(self):
        lp = self.root / "data" / "g6" / "post_ledger.jsonl"
        sent = {"schema": CO.LEDGER_SCHEMA, "post_id": "ck:instagram:2026-11-20:91", "event": "scheduled",
                "at": "2026-11-15T11:00:00Z", "remote_id": "buf-1", "platform": "instagram"}
        with open(lp, "a", encoding="utf-8") as f:
            f.write(json.dumps(sent) + chr(10))
        ai = next(p for p in self.posts() if ":video_ai_hands:" in p["asset_variant_id"] and p["date"] == "2026-11-22")
        with open(lp, "a", encoding="utf-8") as f:
            f.write(json.dumps({"schema": CO.LEDGER_SCHEMA, "post_id": ai["post_id"], "event": "planned",
                                "at": "2026-11-15T12:30:00Z", "platform": ai["platform"], "route": "buffer"}) + chr(10))
        rec = G.replan_formats(str(self.root), NOW, runner=self.runner)["books"][0]
        self.assertEqual(rec["unplanned"], 1)
        self.assertEqual(rec["already_with_coordinator"], ["ck:instagram:2026-11-20:91"])   # at Buffer: report only
        ledger, bad = CO.read_ledger(str(lp))
        self.assertEqual(bad, [])
        self.assertEqual(ledger[ai["post_id"]]["status"], "expired")
        self.assertEqual(ledger["ck:instagram:2026-11-20:91"]["status"], "scheduled")
        self.assertEqual(next(p for p in self.posts() if p["post_id"] == ai["post_id"])["status"], "withdrawn")

    def test_damaged_ledger_withdraws_nothing(self):
        with open(self.root / "data" / "g6" / "post_ledger.jsonl", "a", encoding="utf-8") as f:
            f.write("{half a line\n")
        res = G.replan_formats(str(self.root), NOW, runner=self.runner)
        self.assertIn("damaged", res["why"])
        self.assertFalse([p for p in self.posts() if p.get("status") == "withdrawn"])

    def test_unreadable_posts_file_is_reported(self):
        (self.mdir / "posts" / "posts.json").write_text("{broken", encoding="utf-8")
        rec = G.replan_formats(str(self.root), NOW, runner=self.runner)["books"][0]
        self.assertEqual(rec["why"], "posts.json unreadable")


class ReplanEverySlot(Replan):
    """AK-91 follow-up (Destroyer, 15 Nov): every withdrawn slot gets a replacement on its own day
    and platform, or a stated reason; the cap holds for the whole week; posts.final.json is true."""

    def final(self):
        return json.loads((self.mdir / "posts" / "posts.final.json").read_text(encoding="utf-8"))["posts"]

    def check_every_slot(self, rec):
        """each withdrawn upcoming slot: a replacement post that day on that platform, or a reason"""
        posts = self.posts()
        gone = [p for p in posts if p.get("status") == "withdrawn"]
        new = [p for p in posts if G.REPLAN_ID_RE.search(p["post_id"]) and p.get("status") != "withdrawn"]
        why = [(u["date"], u["platform"]) for w in rec["weeks"] for u in w["unfilled"]]
        for slot in {(p["date"], p["platform"]) for p in gone}:
            n_gone = sum(1 for p in gone if (p["date"], p["platform"]) == slot)
            n_new = sum(1 for p in new if (p["date"], p["platform"]) == slot)
            self.assertEqual(n_new + why.count(slot), n_gone, slot)
        return new

    def test_every_slot_is_replaced_or_explained_and_the_week_holds_the_cap(self):
        rec = G.replan_formats(str(self.root), NOW, runner=self.runner)["books"][0]
        new = self.check_every_slot(rec)
        self.assertTrue(new)
        self.assertFalse([p for p in new if G._fmt(p) in ("video_ai_hands", "video_ai")])
        # AK-180 (rule post_daily): the cap picks formats but never empties a day, so a week may run a little over
        self.assertTrue(all(m["ok"] or m["top_share"] <= CAP_SLACK for m in rec["upcoming_mix"]), rec["upcoming_mix"])
        # no file twice on one platform (Pinterest's duplicate rule), across all live drafts
        live = [p for p in self.posts() if p.get("status") != "withdrawn"]
        pairs = [(p["platform"], p["asset_variant_id"]) for p in live]
        self.assertEqual(len(pairs), len(set(pairs)))
        # posts.final.json: no withdrawn post, every new one
        fin = {p["post_id"] for p in self.final()}
        self.assertFalse(fin & {p["post_id"] for p in self.posts() if p.get("status") == "withdrawn"})
        self.assertTrue({p["post_id"] for p in new} <= fin)
        # the Coordinator's reason says what stayed open and why
        note = json.loads((self.root / "data" / "g6" / "replan.json").read_text(encoding="utf-8"))["note"]
        self.assertIn("not replaced", note)
        self.assertIn("top of its weekly band", note)

    def test_earlier_partial_replan_is_completed_on_the_missing_days(self):
        """The real 15 Nov state: AI drafts withdrawn, only some slots re-planned (r1)."""
        doc = json.loads((self.mdir / "posts" / "posts.json").read_text(encoding="utf-8"))
        for p in doc["posts"]:
            if (":video_ai_hands:" in p["asset_variant_id"] and p["post_id"] != "ck:instagram:2026-11-20:91"
                    and p["date"] >= "2026-11-20"):
                p.update(status="withdrawn", withdrawn_by="AK-91")
        bloom = [a["variant_id"] for a in self.m["assets"] if a["type"] == "video_bloom"]
        doc["posts"].append(self.post("tiktok", "2026-11-21", bloom[0], 0) | {"post_id": "ck:tiktok:2026-11-21:r100"})
        (self.mdir / "posts" / "posts.json").write_text(json.dumps(doc), encoding="utf-8")
        (self.mdir / "posts" / "posts.final.json").write_text(json.dumps({"posts": doc["posts"]}), encoding="utf-8")
        rec = G.replan_formats(str(self.root), NOW, runner=self.runner)["books"][0]
        self.assertEqual(rec["withdrawn"], 1)            # only today's tiktok draft is new to withdraw
        new = self.check_every_slot(rec)
        r2 = [p for p in new if ":r2" in p["post_id"]]
        self.assertTrue(r2)                              # the second re-plan
        self.assertFalse([p for p in r2 if p["post_id"].startswith("ck:tiktok:2026-11-21:")])   # r100 covers it
        # AK-180 (rule post_daily): the cap picks formats but never empties a day, so a week may run a little over
        self.assertTrue(all(m["ok"] or m["top_share"] <= CAP_SLACK for m in rec["upcoming_mix"]), rec["upcoming_mix"])
        fin = self.final()
        self.assertEqual([p["post_id"] for p in fin if ":video_ai_hands:" in p["asset_variant_id"]],
                         ["ck:instagram:2026-11-20:91"])
        # the Growth Lead now sees only the one AI post that is already at Buffer
        findings, nums = G7.check_posting(str(self.root), NOW, G7.playbook(str(self.root))[0])
        upcoming = [p for p in fin if p["date"] >= NOW.date().isoformat()]
        self.assertEqual(nums["realistic_ai_share_pct"], round(100 / len(upcoming)))

    def test_only_ai_hand_posts(self):
        slots = [(d, pl) for d in range(17, 24) for pl in ("tiktok", "instagram", "youtube_shorts", "pinterest")]
        posts = [self.post(pl, f"2026-11-{d}", f"ck:video_ai_hands:ai_hands:{d % 5}", i)
                 for i, (d, pl) in enumerate(slots)]
        (self.mdir / "posts" / "posts.json").write_text(json.dumps({"posts": posts, "weeks": ["2026-11-16"]}),
                                                         encoding="utf-8")
        (self.root / "data" / "g6" / "post_ledger.jsonl").write_text("", encoding="utf-8")
        rec = G.replan_formats(str(self.root), NOW, runner=self.runner)["books"][0]
        self.assertEqual(rec["withdrawn"], 28)
        new = self.check_every_slot(rec)
        self.assertTrue(new)
        for m in rec["upcoming_mix"]:   # cap holds, or the week says why it can't
            self.assertTrue(m["ok"] or m["why"], m)
        self.assertFalse([p for p in self.final() if ":video_ai_hands:" in p["asset_variant_id"]])

    def test_empty_manifest_withdraws_nothing_and_says_why(self):
        self.write_manifest({"book": self.m["book"], "assets": []})
        self.render = lambda cmd: (print("FAILED: no pages"), 2)[1]
        before = (self.mdir / "posts" / "posts.json").read_text(encoding="utf-8")
        rec = G.replan_formats(str(self.root), NOW, runner=self.runner)["books"][0]
        self.assertEqual(rec["withdrawn"], 0)
        self.assertIn("waiting for colour-bloom videos (0 of 3)", rec["why"])
        self.assertEqual((self.mdir / "posts" / "posts.json").read_text(encoding="utf-8"), before)

    def test_empty_manifest_after_withdrawal_reports_every_open_slot(self):
        G.replan_formats(str(self.root), NOW, runner=self.runner)
        doc = json.loads((self.mdir / "posts" / "posts.json").read_text(encoding="utf-8"))
        doc["posts"] = [p for p in doc["posts"] if not G.REPLAN_ID_RE.search(p["post_id"])]   # replacements lost
        (self.mdir / "posts" / "posts.json").write_text(json.dumps(doc), encoding="utf-8")
        self.write_manifest({"book": self.m["book"], "assets": []})
        rec = G.replan_formats(str(self.root), NOW, runner=self.runner)["books"][0]
        self.check_every_slot(rec)
        self.assertGreater(rec["open_slots_left"], 0)

    def test_missing_asset_file_is_never_planned(self):
        gone = next(a for a in self.m["assets"] if a["type"] == "video_bloom")
        (self.mdir / gone["path"]).unlink()
        rec = G.replan_formats(str(self.root), NOW, runner=self.runner)["books"][0]
        self.check_every_slot(rec)
        self.assertFalse([p for p in self.posts() if G.REPLAN_ID_RE.search(p["post_id"])
                          and p["asset_variant_id"] == gone["variant_id"]])
        brief = json.loads((self.mdir / "posts" / "brief-2026-11-20-r1.json").read_text(encoding="utf-8"))
        self.assertTrue([s for s in brief["skipped_assets"] if "asset file missing" in s["why"]])

    def test_corrupt_posts_file_changes_nothing(self):
        (self.mdir / "posts" / "posts.json").write_text("{broken", encoding="utf-8")
        (self.mdir / "posts" / "posts.final.json").write_text('{"posts": []}', encoding="utf-8")
        rec = G.replan_formats(str(self.root), NOW, runner=self.runner)["books"][0]
        self.assertEqual(rec["why"], "posts.json unreadable")
        self.assertEqual((self.mdir / "posts" / "posts.final.json").read_text(encoding="utf-8"), '{"posts": []}')

    def test_corrupt_final_file_is_rebuilt(self):
        (self.mdir / "posts" / "posts.final.json").write_text("{broken", encoding="utf-8")
        G.replan_formats(str(self.root), NOW, runner=self.runner)
        fin = self.final()
        self.assertTrue(fin)
        self.assertFalse({p["post_id"] for p in fin}
                         & {x["post_id"] for x in self.posts() if x.get("status") == "withdrawn"})

    def test_unsatisfiable_cap_is_stated(self):
        """Only colour-bloom videos left: the cap can't hold; posting at the platform minimum still
        beats an empty week, and the reason says so."""
        self.write_manifest({"book": self.m["book"], "assets": [asset("video_bloom", "colour_bloom", i)
                                                               for i in range(3)]})
        posts = [self.post(pl, f"2026-11-{21 + i}", f"ck:video_ai_hands:ai_hands:{i}", 10 * i + j)
                 for i in range(2) for j, pl in enumerate(("tiktok", "instagram"))]
        (self.mdir / "posts" / "posts.json").write_text(json.dumps({"posts": posts, "weeks": ["2026-11-20"]}),
                                                         encoding="utf-8")
        (self.root / "data" / "g6" / "post_ledger.jsonl").write_text("", encoding="utf-8")
        res = G.replan_formats(str(self.root), NOW, runner=self.runner)
        rec = res["books"][0]
        self.check_every_slot(rec)
        bad = [m for m in rec["upcoming_mix"] if not m["ok"]]
        self.assertTrue(bad)
        self.assertIn("too few to stay under the cap", bad[0]["why"])
        self.assertIn("format cap", res["note"])

    def test_sent_or_scheduled_posts_are_never_touched(self):
        lp = self.root / "data" / "g6" / "post_ledger.jsonl"
        before = lp.read_text(encoding="utf-8")
        G.replan_formats(str(self.root), NOW, runner=self.runner)
        queued = next(p for p in self.posts() if p["post_id"] == "ck:instagram:2026-11-20:91")
        self.assertEqual(queued["status"], "draft")
        self.assertTrue(lp.read_text(encoding="utf-8").startswith(before))

    def test_posts_already_out_are_not_counted_as_plan(self):
        """15 Nov: week-1 posts re-dated to today were already sent; they are not the coming plan."""
        rec = G.replan_formats(str(self.root), NOW, runner=self.runner)["books"][0]
        wk = {m["start"]: m["posts"] for m in rec["upcoming_mix"]}
        lp = self.root / "data" / "g6" / "post_ledger.jsonl"
        with open(lp, "a", encoding="utf-8") as f:
            f.write(json.dumps({"schema": CO.LEDGER_SCHEMA, "post_id": "ck:instagram:2026-11-20:91",
                                "event": "sent", "at": "2026-11-15T11:30:00Z", "platform": "instagram",
                                "remote_id": "buf-0"}) + chr(10))
        ledger, _ = CO.read_ledger(str(lp))
        b = G.find_books(str(self.root))[0]
        after = {m["start"]: m["posts"] for m in G.upcoming_mix(b, NOW.date(), 0.35, ledger=ledger)}
        self.assertEqual(after["2026-11-20"], wk["2026-11-20"] - 1)

    def test_dry_run_reports_slots_and_writes_nothing(self):
        before = {f.name: f.read_bytes() for f in (self.mdir / "posts").iterdir()}
        rec = G.replan_formats(str(self.root), NOW, runner=self.runner, dry_run=True)["books"][0]
        self.assertEqual({f.name: f.read_bytes() for f in (self.mdir / "posts").iterdir()}, before)
        self.assertFalse((self.root / "data" / "g6" / "replan.json").exists())
        self.assertTrue(any(w.get("would_request") for w in rec["weeks"]))


if __name__ == "__main__":
    unittest.main()


class AK102Replan(Replan):
    """AK-102: unsent video posts on clips rendered before the brand look are replaced, but only once
    the book has its brand-look marker close-ups and blooms."""

    def old_marker(self, extra_marker: bool):
        m = json.loads((self.mdir / "manifest.json").read_text(encoding="utf-8"))
        old = next(a for a in m["assets"] if a["template"] == "marker_closeup")
        old.pop("look")
        if extra_marker:
            m["assets"].append(asset("video_marker", "marker_closeup", 7))
        self.write_manifest(m)
        return old["variant_id"]

    def test_waits_for_brand_look_videos_before_withdrawing(self):
        vid = self.old_marker(extra_marker=False)            # only 1 brand-look marker of the 2 needed
        res = G.replan_formats(str(self.root), NOW, runner=self.runner)
        rec = res["books"][0]
        self.assertIn("waiting for brand-look marker videos", rec["why"])
        self.assertIn("ck: waiting for brand-look marker videos", G.replan_note(res))   # reaches the dashboard
        self.assertTrue(any(Path(c[1]).name == "g6_marker_video.py" for c in self.calls))
        self.assertFalse([p for p in self.posts() if p.get("withdrawn_by") == "AK-102"])
        self.assertTrue([p for p in self.posts() if p["asset_variant_id"] == vid and p["status"] == "draft"])

    def test_old_clip_posts_are_withdrawn_and_their_days_replanned(self):
        vid = self.old_marker(extra_marker=True)
        G.replan_formats(str(self.root), NOW, runner=self.runner)
        posts = self.posts()
        gone = [p for p in posts if p.get("withdrawn_by") == "AK-102"]
        self.assertTrue(gone)
        self.assertTrue(all(p["asset_variant_id"] == vid for p in gone))
        self.assertTrue(all("brand look" in p["withdrawn_why"] for p in gone))
        new = [p for p in posts if ":r1" in p["post_id"]]
        self.assertTrue(new)
        self.assertFalse([p for p in new if p["asset_variant_id"] == vid])
        days = {(p["platform"], p["date"]) for p in new}
        self.assertTrue({(p["platform"], p["date"]) for p in gone if p["date"] >= "2026-11-16"} & days)

    def test_a_failed_cut_is_replanned_like_a_withdrawn_format(self):
        doc = json.loads((self.mdir / "posts" / "posts.json").read_text(encoding="utf-8"))
        p = next(x for x in doc["posts"] if x["date"] >= "2026-11-21" and ":video_bloom:" in x["asset_variant_id"]
                 ) if any(":video_bloom:" in x["asset_variant_id"] for x in doc["posts"]) else doc["posts"][0]
        p.update(status="withdrawn", withdrawn_by="AK-102", withdrawn_why="video cut failed: test")
        (self.mdir / "posts" / "posts.json").write_text(json.dumps(doc), encoding="utf-8")
        res = G.replan_formats(str(self.root), NOW, runner=self.runner)
        wk = [w for w in res["books"][0]["weeks"] if w["start"] <= p["date"]]
        self.assertTrue(wk and wk[-1]["requested"] >= 1, res["books"][0])


class AK102RenderBudget(unittest.TestCase):
    def test_only_one_render_per_run_across_books(self):
        with tempfile.TemporaryDirectory() as d:
            calls = []

            def runner(cmd, **kw):
                calls.append(Path(cmd[1]).name)
                return type("R", (), {"returncode": 0, "stdout": "made", "stderr": ""})()
            budget, recs = {"renders": 0}, []
            for slug in ("a", "b"):
                man = Path(d) / f"{slug}.json"
                man.write_text(json.dumps({"assets": []}), encoding="utf-8")
                rec = {}
                self.assertFalse(G._ensure_look_videos(d, {"manifest": str(man), "slug": slug}, runner, rec, budget))
                recs.append(rec)
            self.assertEqual(calls, ["g6_marker_video.py"])                 # book b waits for the next run
            self.assertIn("already rendered for another book", recs[1]["why"])
