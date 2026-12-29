"""AK-144: new content types the owner named (kids range, relaxation, AI talking videos).
Run: python -m unittest tests/test_ak144_content_types.py
Everything is mocked: temp roots, a fake Gate 1 runner, no Canopy, no renders, no network."""
import datetime as dt
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "tools" / "agents"))
sys.path.insert(0, str(REPO / "tools"))
import g1_backlog as B  # noqa: E402
import g1_seed_writer as SW  # noqa: E402
import book_factory as F  # noqa: E402
import g4_art_generator as G4  # noqa: E402

NOW = dt.datetime(2026, 12, 1, 14, 0, tzinfo=dt.timezone.utc)
TODAY = NOW.date()


# ---------------------------------------------------------------- kids range: audience and niche heads

class KidsHeads(unittest.TestCase):
    def test_real_scout_phrasings_become_one_kids_niche_per_theme(self):
        # the phrasings below are real Keyword Scout output (data/scout/candidates.json, 2026-11-24)
        for kw, want in [("ocean coloring books for kids 3-5", "ocean coloring book for kids"),
                         ("ocean coloring book toddler", "ocean coloring book for kids"),
                         ("ocean coloring book 8 year old", "ocean coloring book for kids"),
                         ("cat coloring books for toddlers 1-3", "cat coloring book for kids"),
                         ("garden coloring book for kids ages 4-8", "garden coloring book for kids"),
                         ("cat coloring book for kids ages 8-12", "cat coloring book for kids"),
                         ("valentine coloring books for kids", "valentine coloring book for kids"),
                         ("bold and easy coloring book for kids", "bold and easy coloring book for kids"),
                         ("unicorn coloring book for girls", "unicorn coloring book for kids")]:
            self.assertEqual(B.audience(kw), "kids", kw)
            self.assertEqual(B.head(kw), want, kw)

    def test_adult_heads_unchanged(self):
        for kw, want in [("mushroom coloring book for adults", "mushroom coloring book"),
                         ("Mushroom Colouring Book for Adults", "mushroom coloring book"),
                         ("cottagecore coloring book bold and easy", "cottagecore coloring book"),
                         ("birds coloring book educational", "birds coloring book educational"),
                         ("secret garden coloring book", "secret garden coloring book"),
                         ("grandkids gift coloring book", "grandkids gift coloring book"),
                         ("teen coloring book", "teen coloring book")]:
            self.assertEqual(B.audience(kw), "adults", kw)
            self.assertEqual(B.head(kw), want, kw)

    def test_broken_input_does_not_crash(self):
        for kw in ("", None, "for kids", "kids", "  ages 4-8  ", "coloring book for kids ages"):
            h = B.head(kw)
            self.assertIsInstance(h, str)
        self.assertEqual(B.head("for kids"), "coloring book for kids")


class Root(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.calls = []
        self.write("data/trends/themes.json", {"themes": []})
        self.write("data/g2/catalogue.jsonl", None, raw="")

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, name, obj, raw=None):
        p = self.root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(raw if raw is not None else json.dumps(obj), encoding="utf-8")
        return p

    def db(self, rows):
        p = self.root / "data" / "archive.db"
        con = sqlite3.connect(p)
        con.execute("create table gate1_results (at text, keyword text, verdict text, requests_used int, "
                    "reasons text, evidence text)")
        con.executemany("insert into gate1_results values (?,?,?,?,?,?)",
                        [(at, kw, v, 9, json.dumps(["r"]), json.dumps({"best_rank": 2000,
                                                                        "titles_at_viable_rank": 6,
                                                                        "titles_at_hit_rank": 5,
                                                                        "entrenched_incumbents": 1}))
                         for at, kw, v in rows])
        con.commit()
        con.close()

    def runner(self, cmd, cwd):
        self.calls.append(cmd)
        return 0


class KidsBacklog(Root):
    def test_kids_phrasings_are_not_hidden_under_the_adult_book(self):
        # before AK-144, "witchy coloring book for kids" was a variant of the adult witchy candidate,
        # and that candidate inherited the adult Gate 1 PASS
        self.write("data/backlog_seeds.json", {"seeds": [{
            "keyword": "witchy coloring book for adults", "title": "Moonlit Herb Cottage", "evergreen": True,
            "summary": "One witch's cottage garden through the year, drawn in bold, easy lines.",
            "differentiation": "One recurring cottage and its cats, unlike the busy gothic books ranking now.",
            "text_ai_note": "none"}]})
        self.write("data/scout/candidates.json", {"candidates": [
            {"keyword": "witchy coloring book for kids", "score": 0.4},
            {"keyword": "ocean coloring books for kids 3-5", "score": 0.3},
            {"keyword": "ocean coloring book toddler", "score": 0.2}]})
        self.db([("2026-11-21T14:16:05Z", "witchy coloring book for adults", "PASS")])
        b = B.run(self.root, today=TODAY, now=NOW)
        by = {c["keyword"]: c for c in b["candidates"] if c.get("keyword")}
        adult = by["witchy coloring book for adults"]
        self.assertEqual(adult["audience"], "adults")
        self.assertNotIn("witchy coloring book for kids", adult["variants"])
        kids = by["witchy coloring book for kids"]
        self.assertEqual(kids["audience"], "kids")
        self.assertEqual(kids["status"], "needs-gate1")          # the adult PASS does not carry over
        ocean = by["ocean coloring book for kids"]                  # Gate 1 checks the broad phrase
        self.assertEqual(sorted(ocean["variants"]), ["ocean coloring book toddler", "ocean coloring books for kids 3-5"])
        self.assertIn('"ocean coloring book for kids"', ocean["gate1_command"])

    def test_gate1_checks_at_most_one_kids_keyword_per_run(self):
        self.write("data/backlog_seeds.json", {"seeds": []})
        self.write("data/scout/candidates.json", {"candidates": [
            {"keyword": "ocean coloring book for kids", "score": 0.9},
            {"keyword": "cat coloring book for kids", "score": 0.9},
            {"keyword": "garden coloring book for kids", "score": 0.9},
            {"keyword": "lighthouse coloring book for adults", "score": 0.1},
            {"keyword": "teapot coloring book for adults", "score": 0.1}]})
        r = B.gate1(self.root, live=True, today=TODAY, now=NOW, remaining=45, runner=self.runner)
        ran = [c[2] for c in self.calls]
        self.assertEqual(len(ran), 3)
        self.assertEqual(sum(B.audience(k) == "kids" for k in ran), 1, ran)
        self.assertEqual(r["planned"], ran)

    def test_only_kids_waiting_still_runs_one(self):
        self.write("data/backlog_seeds.json", {"seeds": []})
        self.write("data/scout/candidates.json", {"candidates": [
            {"keyword": "ocean coloring book for kids", "score": 0.9},
            {"keyword": "cat coloring book for kids", "score": 0.5}]})
        B.gate1(self.root, live=True, today=TODAY, now=NOW, remaining=45, runner=self.runner)
        self.assertEqual([c[2] for c in self.calls], ["ocean coloring book for kids"])


# ---------------------------------------------------------------- kids range: Seed Writer rules

def kseed(**kw):
    s = {"keyword": "ocean coloring book for kids", "theme": "ocean", "evergreen": True,
         "title": "Tide Pool Friends",
         "subtitle": "A Seaside Coloring Book for Kids Ages 4-8 with Big, Simple Pictures",
         "summary": "One sunny rock pool where a crab, a starfish and a little seal meet on every page.",
         "differentiation": "Ranking ocean books for kids are 50 unrelated sea animals; this is one place "
                            "with three recurring friends, in thick lines sized for small hands.",
         "sources": ["scout:1"], "why": "The Scout found three kids ocean phrasings."}
    s.update(kw)
    return s


class KidsSeeds(unittest.TestCase):
    def check(self, s):
        return SW.check_seed(s, {"scout:1"}, [], set())

    def test_good_kids_seed_passes(self):
        self.assertEqual(self.check(kseed()), [])

    def test_age_banded_keyword_rejected(self):
        p = self.check(kseed(keyword="ocean coloring books for kids 3-5"))
        self.assertTrue(any("broad phrase" in x for x in p), p)

    def test_adults_in_kids_subtitle_rejected(self):
        p = self.check(kseed(subtitle="Bold and Easy Coloring Book for Adults and Kids Ages 4-8"))
        self.assertTrue(any("'adults'" in x for x in p), p)

    def test_missing_age_band_rejected(self):
        p = self.check(kseed(subtitle="A Seaside Coloring Book for Kids"))
        self.assertTrue(any("Ages 4-8" in x for x in p), p)

    def test_at_most_two_kids_seeds(self):
        seeds = [kseed(keyword=f"{t} coloring book for kids", theme=t) for t in ("ocean", "farm", "garden")]
        ok, _, dropped = SW.check_answer({"seeds": seeds, "skip": [], "note": "n"}, {"scout:1"}, [], set(), set())
        self.assertEqual(len(ok), 2)
        self.assertTrue(any("kids seeds" in d for d in dropped), dropped)

    def test_adult_seed_unaffected(self):
        s = kseed(keyword="ocean coloring book for adults", title="Harbour Mornings",
                  subtitle="A Seaside Bold and Easy Coloring Book for Adults")
        self.assertEqual(self.check(s), [])


# ---------------------------------------------------------------- kids range: the factory draws kids pages

class KidsArt(unittest.TestCase):
    def test_style_follows_the_audience(self):
        self.assertEqual(F.art_style({"keywords": ["ocean coloring book for kids"]}), "kids-bold")
        self.assertEqual(F.art_style({"keywords": ["ocean coloring book"],
                                      "subtitle": "A Coloring Book for Kids Ages 4-8"}), "kids-bold")
        self.assertEqual(F.art_style({"keywords": ["x"], "audience": ["children 4-8"]}), "kids-bold")
        # the real books' concepts (out/*/concept.json on 2026-11-24): adults, seniors, beginners
        self.assertEqual(F.art_style({"keywords": ["lily pond coloring pages"],
                                      "audience": ["adults", "seniors", "beginners"],
                                      "subtitle": "Tiny Mushroom Houses - Bold and Easy Coloring Book for Adults"}),
                         "bold-easy")
        self.assertEqual(F.art_style({}), "bold-easy")
        self.assertEqual(F.art_style({"keywords": None, "audience": None}), "bold-easy")

    def test_kids_style_exists_and_never_says_adults(self):
        st = G4.STYLES["kids-bold"]
        self.assertNotIn("adult", (st["prefix"] + st["suffix"]).lower())
        self.assertIn("no text", st["prefix"])
        self.assertIn("for adults", G4.STYLES["bold-easy"]["prefix"])


# ---------------------------------------------------------------- relaxation: the calm colour-along format

sys.path.insert(0, str(REPO / "tests"))
import g2_common as GC  # noqa: E402
import g0_devils_advocate as DA  # noqa: E402
import marketing_assets as MA  # noqa: E402
import g6_creative_director as D  # noqa: E402
import g6_coordinator as CO  # noqa: E402
import g6_video_finish as VF  # noqa: E402
import g6_marker_video as MV  # noqa: E402
import g6_golive as GL  # noqa: E402
import video_sound as VS  # noqa: E402
import brand_palette as BP  # noqa: E402
from test_ak91_format_mix import asset, manifest, shares, CONCEPT  # noqa: E402


class CalmWording(unittest.TestCase):
    def test_relaxation_angle_makes_no_health_claim(self):
        ang = D.ANGLES["unwind_colour_along"]
        texts = ([h[2] for h in ang["hooks"]] + ang["bodies"] + ang["pin_keywords"]
                 + [ang["board"], ang["hypothesis"]] + ang["hashtags"])
        for t in texts:
            self.assertEqual(GC.banned_wording(t, sales=True, brands=True), [], t)
            self.assertIsNone(DA.MEDICAL_RE.search(t), t)
            self.assertEqual(MA.medical_claims(t), [], t)
        for h in ang["hooks"]:
            self.assertLessEqual(len(h[2]), VF.HOOK_MAX)
        self.assertIn("unwind_colour_along", D.V3_ANGLES)

    def test_the_checks_would_catch_a_health_claim(self):
        # deliberately broken copy: the same checks must refuse it
        bad = "Relaxing colour with me: stress relief for your anxiety"
        self.assertTrue(MA.medical_claims(bad) or DA.MEDICAL_RE.search(bad))
        with self.assertRaises(VF.FinishError):
            VF.check_hook(bad)

    def test_calm_carries_only_calm_framings(self):
        fits = sorted(k for k, v in D.ANGLES.items() if "calm_colour_along" in v["fits"])
        self.assertEqual(fits, ["analogue_escape", "colour_with_me", "cosy_season", "cottagecore_aesthetic",
                                "screen_free_evening", "unwind_colour_along"])
        for quick in ("colour_curiosity", "palette_choice", "gift_idea"):
            self.assertNotIn("calm_colour_along", D.ANGLES[quick]["fits"], quick)


def calm_manifest(n_calm=1):
    m = manifest(ai=0)
    m["assets"] += [asset("video_calm", "calm_colour_along", i) for i in range(n_calm)]
    return m


class CalmInTheMix(unittest.TestCase):
    rules = D.MIX_DEFAULTS

    def brief(self, m):
        concept = json.loads(CONCEPT.read_text(encoding="utf-8"))
        return D.build_brief(m, concept, dt.date(2026, 12, 4), {}, 7, rules=self.rules)

    def test_calm_is_planned_as_its_own_format(self):
        b = self.brief(calm_manifest(2))
        calm = [s for s in b["slots"] if s["asset_type"] == "video_calm"]
        self.assertTrue(calm)
        self.assertIn("video_calm", b["mix"]["formats"])
        self.assertTrue(b["mix"]["ok"], b["mix"])
        ok = {k for k, v in D.ANGLES.items() if "calm_colour_along" in v["fits"]}
        for s in calm:
            self.assertIn(s["angle"], ok)

    def test_many_calm_videos_stay_under_the_cap(self):
        m = {"book": {"slug": "ck"}, "assets": [asset("video_calm", "calm_colour_along", i) for i in range(8)]
             + [asset("video_bloom", "colour_bloom", i) for i in range(8)]
             + [asset("pinterest_pin", "search_table", i, ["pinterest"]) for i in range(8)]}
        b = self.brief(m)
        fm, total = shares(b["slots"])
        self.assertTrue(b["mix"]["ok"], b["mix"])
        self.assertLessEqual(fm.get("video_calm", 0) / total, 0.35 + 1e-9)

    def test_every_platform_accepts_calm(self):
        for plat, r in CO.RULES.items():
            self.assertIn("video_calm", r["asset_types"], plat)


class CalmPlumbing(unittest.TestCase):
    def test_finish_keeps_the_long_cut_only_for_calm(self):
        for plat in VF.CUTS:
            self.assertEqual(VF.cut_for(plat, "video_marker")["max_len"], VF.CUTS[plat]["max_len"])
            self.assertEqual(VF.cut_for(plat)["max_len"], VF.CUTS[plat]["max_len"])
            self.assertGreaterEqual(VF.cut_for(plat, "video_calm")["max_len"], 45.0)
        self.assertEqual(VF.cut_for("tiktok", "video_calm")["max_len"], 58.0)
        VF.cut_for("tiktok", "video_calm")["max_len"] = 1     # a copy: the table itself never changes
        self.assertEqual(VF.CUTS["tiktok"]["max_len"], 27.0)

    def test_sound_and_look_know_the_calm_type(self):
        plan = VS.plan_for("video_calm")
        self.assertEqual(plan["lead"][0]["own"], "marker")
        self.assertGreater(plan["asmr_share"], VS.plan_for("video_marker")["asmr_share"])
        self.assertEqual(VS.OWN_TOOL["video_calm"], "marker")
        # the proof render's TikTok cut overshot to +0.3 dBTP without extra headroom; other plans are unchanged
        self.assertGreaterEqual(plan["headroom_db"], 3.0)
        self.assertEqual([k for k, p in VS.PLANS.items() if p.get("headroom_db")], ["video_calm"])
        stamp = BP.look_stamp("video_calm")
        self.assertTrue(BP.look_ok({"type": "video_calm", **stamp}))
        self.assertFalse(BP.look_ok({"type": "video_calm", "look": stamp["look"]}))   # untextured: not planned

    def test_renderer_modes_and_bad_lengths(self):
        import contextlib
        import io
        self.assertEqual((MV.MODES["calm"]["kind"], MV.MODES["calm"]["template"]), ("video_calm", "calm_colour_along"))
        self.assertGreaterEqual(MV.MODES["calm"]["min_s"], MV.MODES["marker"]["max_s"])   # really a longer format
        with self.assertRaises(ValueError):
            MV.render(None, "x.mp4", 1, seconds=32.0, mode="calm")    # refused before any work
        with tempfile.TemporaryDirectory() as d:
            m = Path(d) / "m.json"
            m.write_text(json.dumps({"assets": []}), encoding="utf-8")
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(MV.main(["--manifest", str(m), "--calm", "--seconds", "40"]), 2)
            self.assertIn("between 50 and 60", out.getvalue())


class CalmGoLive(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.calls = []
        self.books = []
        for slug, calm in (("a", 0), ("b", 0), ("c", 1)):
            mp = self.root / "out" / slug / "marketing" / "manifest.json"
            mp.parent.mkdir(parents=True)
            assets = [asset("video_calm", "calm_colour_along", i) for i in range(calm)]
            mp.write_text(json.dumps({"book": {"slug": slug}, "assets": assets}), encoding="utf-8")
            self.books.append({"slug": slug, "manifest": str(mp)})

    def tearDown(self):
        self.tmp.cleanup()

    def runner(self, cmd, **kw):
        self.calls.append(cmd)
        mp = Path(cmd[cmd.index("--manifest") + 1])
        m = json.loads(mp.read_text(encoding="utf-8"))
        m["assets"].append(asset("video_calm", "calm_colour_along", 9))
        mp.write_text(json.dumps(m), encoding="utf-8")
        return type("R", (), {"returncode": 0, "stdout": "calm videos: 0 kept, 1 rendered", "stderr": ""})()

    def test_one_render_per_run_and_only_when_nothing_else_rendered(self):
        out = GL.ensure_calm(str(self.root), self.books, self.runner, {"renders": 0})
        self.assertEqual(len(self.calls), 1)
        self.assertIn("--calm", self.calls[0])
        self.assertEqual([r["status"][:7] for r in out], ["rendere", "waiting", "ok"])
        self.calls.clear()
        out = GL.ensure_calm(str(self.root), self.books, self.runner, {"renders": 1})   # replacements rendered
        self.assertEqual(self.calls, [])
        self.assertTrue(out[1]["status"].startswith("waiting"))

    def test_dry_run_renders_nothing(self):
        out = GL.ensure_calm(str(self.root), self.books, self.runner, {"renders": 0}, dry_run=True)
        self.assertEqual(self.calls, [])
        self.assertEqual(out[0]["status"], "would render")

    def test_failed_or_crashing_render_is_reported_not_fatal(self):
        def boom(cmd, **kw):
            raise MemoryError("no memory")
        out = GL.ensure_calm(str(self.root), self.books, boom, {"renders": 0})
        self.assertIn("MemoryError", out[0]["status"])
        self.assertIn("tries again", out[0]["status"])
        broken = [{"slug": "x", "manifest": str(self.root / "missing.json")}]
        out = GL.ensure_calm(str(self.root), broken, lambda c, **k: type("R", (), {"stdout": "", "stderr": ""})(),
                             {"renders": 0})
        self.assertTrue(out[0]["status"].startswith("not made"))

    def test_daily_perf_run_calls_calm_last_with_the_replans_render_count(self):
        import contextlib
        import io
        order, seen = [], {}
        saved = {k: getattr(GL, k) for k in ("replan_formats", "perf_daily", "creative_intel",
                                              "write_content_index", "ensure_calm")}

        def fake_calm(root, books, runner, budget, dry_run=False):
            order.append("calm")
            seen["budget"] = dict(budget)
            return []
        try:
            for renders in (0, 1):
                order.clear()
                GL.replan_formats = lambda root, now, **k: (order.append("replan"), {"renders": renders})[1]
                GL.perf_daily = lambda root, pubs, now, **k: (order.append("reader"), {})[1]
                GL.creative_intel = lambda root: order.append("intel")
                GL.write_content_index = lambda root, now: order.append("index")
                GL.ensure_calm = fake_calm
                with contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(GL.main(["perf", "--root", str(self.root), "--mock"]), 0)
                self.assertEqual(order, ["replan", "reader", "intel", "index", "calm"])
                self.assertEqual(seen["budget"], {"renders": renders})
            GL.replan_formats = lambda root, now, **k: (_ for _ in ()).throw(RuntimeError("x"))
            GL.ensure_calm = lambda *a, **k: (_ for _ in ()).throw(MemoryError("y"))
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(GL.main(["perf", "--root", str(self.root), "--mock"]), 0)   # never fails the run
            self.assertIn("MemoryError", out.getvalue())
        finally:
            for k, v in saved.items():
                setattr(GL, k, v)


if __name__ == "__main__":
    unittest.main()
