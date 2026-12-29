"""AK-131 (Destroyer rows 67, 74, 14, 56, 23): first drafts that pass the checks, a link on every pin,
the Amazon pin link test, the illustrated-hand format retired for every week, and the planned
"analogue escape" angle. Good input AND broken input (damaged files, odd slugs, bad URLs, refusals).

    python -m unittest tests/test_ak131_reach_clicks.py -v
"""
import datetime as dt
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT / "tools" / "agents"))
sys.path.insert(0, str(ROOT / "tools"))
import g6_content_writer as W  # noqa: E402
import g6_content_writer_ai as AIW  # noqa: E402
import g6_creative_director as D  # noqa: E402
import g6_creative_intel as I  # noqa: E402
import g6_golive as G  # noqa: E402
import g6_publishers as P  # noqa: E402
import g7_growth_lead as G7  # noqa: E402
import g6_fixtures as F  # noqa: E402
from test_ak91_format_mix import Replan, asset, manifest as manifest91  # noqa: E402
from test_g6_creative_director import manifest  # noqa: E402

CONCEPT = json.loads((ROOT / "examples" / "concept_cottagecore.json").read_text(encoding="utf-8"))
AMZ = "https://www.amazon.com/dp/B0HRDMV7R6"


def entry(**kw):
    e = {"post_id": "bk:pinterest:2026-11-24:01", "platform": "pinterest", "asset_type": "pinterest_pin",
         "title": "Cozy coloring: a page", "text": "A page.", "due_at": "2026-11-24T14:00:00Z", "book_slug": "bk",
         "route": "buffer", "media_path": "media/bk/pins/p.jpg", "link": None, "hashtags": []}
    e.update(kw)
    return e


def arm_ids(want, n=1):
    out, i = [], 0
    while len(out) < n:
        pid = f"bk:pinterest:2026-11-24:{i:02d}"
        if P.link_arm(pid) == want:
            out.append(pid)
        i += 1
    return out


# ------------------------------------------------------------------ links ----
class PinLink(unittest.TestCase):
    def test_video_pin_goes_straight_to_amazon(self):
        self.assertEqual(P.pin_link(entry(asset_type="video_bloom"), "https://k.com", AMZ), (AMZ, "amazon"))

    def test_video_pin_without_amazon_has_no_link_unless_switched_on(self):
        self.assertEqual(P.pin_link(entry(asset_type="video_bloom"), "https://k.com", None), (None, "none"))
        self.assertEqual(P.pin_link(entry(asset_type="video_bloom"), "https://k.com", None, "on"),
                         ("https://k.com/books/bk/", "site"))

    def test_picture_pins_split_between_site_and_amazon(self):
        s, = arm_ids("site")
        a, = arm_ids("amazon")
        self.assertEqual(P.pin_link(entry(post_id=s), "https://k.com/", AMZ), ("https://k.com/books/bk/", "site"))
        self.assertEqual(P.pin_link(entry(post_id=a), "https://k.com", AMZ), (AMZ, "amazon"))
        # the amazon arm of a book that is not live yet still gets the book page
        self.assertEqual(P.pin_link(entry(post_id=a), "https://k.com", None), ("https://k.com/books/bk/", "site"))

    def test_arm_is_fixed_per_post_and_about_half(self):
        ids = [f"b:pinterest:2026-12-{d:02d}:{n:02d}" for d in range(1, 29) for n in range(10)]
        self.assertEqual([P.link_arm(i) for i in ids], [P.link_arm(i) for i in ids])
        share = sum(P.link_arm(i) == "amazon" for i in ids) / len(ids)
        self.assertTrue(0.4 < share < 0.6, share)

    def test_bad_inputs_never_make_a_bad_link(self):
        for bad in ("javascript:alert(1)", "https://evil.example/dp/B0HRDMV7R6", "https://www.amazon.com/s?k=x",
                    "", None, 42, "https://www.amazon.com/dp/B0HRDMV7R6?tag=x"):
            link, arm = P.pin_link(entry(asset_type="video_bloom"), "https://k.com", bad)
            self.assertEqual((link, arm), (None, "none"), bad)
        link, _ = P.pin_link(entry(book_slug="../../etc"), "https://k.com", None)
        self.assertIsNone(link)
        self.assertEqual(P.pin_link(entry(link="https://given.example/x"), "https://k.com", AMZ),
                         ("https://given.example/x", "given"))
        self.assertEqual(P.pin_link(entry(), None, None), (None, "none"))
        # a video pin never keeps an upstream link to our site (refused on 13 Nov): Amazon instead
        self.assertEqual(P.pin_link(entry(asset_type="video_bloom", link="https://k.com/books/bk/"), "https://k.com", AMZ),
                         (AMZ, "amazon"))
        self.assertEqual(P.pin_link(entry(asset_type="video_bloom", link=AMZ), "https://k.com", None), (AMZ, "given"))


class _OnceFailingBuffer(P.MockBuffer):
    def __init__(self, n=1):
        super().__init__()
        self.n, self.inputs = n, []

    def create_post(self, inp):
        self.inputs.append(inp)
        if self.n > 0:
            self.n -= 1
            raise P.PublishError("rejected", "This site doesn't allow pins to be saved")
        return super().create_post(inp)


class PublishLinks(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.out = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def pubs(self, buf=None, amazon=AMZ, raw=None):
        d = self.out / "bk" / "marketing"
        d.mkdir(parents=True, exist_ok=True)
        (d / "manifest.json").write_text(raw if raw is not None else json.dumps({"book": {"amazon_url": amazon}}),
                                         encoding="utf-8")
        p = P.Publishers({"G6_SITE_BASE_URL": "https://k.com"}, mock=True, channels=F.CHANNELS, buffer=buf)
        p.books_dir = str(self.out)
        return p

    def test_video_pin_carries_the_amazon_link_and_the_ledger_says_so(self):
        p = self.pubs()
        res = p.publish(entry(asset_type="video_bloom", media_path="media/bk/video/v.mp4"))
        self.assertEqual(p.buffer().posts_made[-1]["metadata"]["pinterest"]["url"], AMZ)
        self.assertEqual((res["link"], res["link_variant"]), (AMZ, "amazon"))

    def test_refused_video_pin_goes_again_without_the_link(self):
        buf = _OnceFailingBuffer()
        res = self.pubs(buf).publish(entry(asset_type="video_bloom", media_path="media/bk/video/v.mp4"))
        self.assertEqual(len(buf.inputs), 2)
        self.assertNotIn("url", buf.inputs[1]["metadata"]["pinterest"])
        self.assertEqual(res["link_variant"], "dropped")
        self.assertEqual(res["link_tried"], AMZ)
        self.assertIn("doesn't allow", res["link_refused"])

    def test_refused_amazon_picture_pin_falls_back_to_our_page(self):
        a, = arm_ids("amazon")
        buf = _OnceFailingBuffer()
        res = self.pubs(buf).publish(entry(post_id=a))
        self.assertEqual(buf.inputs[1]["metadata"]["pinterest"]["url"], "https://k.com/books/bk/")
        self.assertEqual(res["link_variant"], "site_after_refusal")

    def test_a_second_refusal_is_reported_not_swallowed(self):
        with self.assertRaises(P.PublishError):
            self.pubs(_OnceFailingBuffer(n=2)).publish(entry(asset_type="video_bloom", media_path="m/v.mp4"))

    def test_other_errors_are_not_retried(self):
        class Auth(P.MockBuffer):
            def create_post(self, inp):
                raise P.PublishError("auth", "token expired")
        with self.assertRaises(P.PublishError):
            self.pubs(Auth()).publish(entry(asset_type="video_bloom", media_path="m/v.mp4"))

    def test_damaged_or_missing_manifest_means_no_amazon_link(self):
        p = self.pubs(raw="{not json")
        res = p.publish(entry(asset_type="video_bloom", media_path="m/v.mp4"))
        self.assertEqual(res["link_variant"], "none")
        self.assertIsNone(p.amazon_url("no-such-book"))
        self.assertIsNone(p.amazon_url("../bk"))
        self.assertIsNone(self.pubs(amazon="https://www.amazon.com/s?k=coloring").amazon_url("bk"))


class LinkTestReport(unittest.TestCase):
    def row(self, pid, arm, imp, clicks, plat="pinterest"):
        return {"post_id": pid, "platform": plat, "link_variant": arm, "impressions": imp, "raw": {"clicks": clicks}}

    def test_too_early_on_todays_numbers(self):
        rows = {f"p{i}": self.row(f"p{i}", None, 0, 0) for i in range(20)}
        rows["p0"]["impressions"] = 2
        t = G7.link_test(rows)
        self.assertEqual(t["arms"]["unknown"]["pins"], 20)
        self.assertTrue(t["verdict"].startswith("too early"))

    def test_reads_a_clear_winner_only_with_volume(self):
        rows = {"a": self.row("a", "site", 2000, 4), "b": self.row("b", "amazon", 2000, 30)}
        self.assertIn("Amazon gets more clicks", G7.link_test(rows)["verdict"])
        rows = {"a": self.row("a", "site", 2000, 10), "b": self.row("b", "amazon", 2000, 11)}
        self.assertEqual(G7.link_test(rows)["verdict"], "no clear difference")

    def test_garbage_rows_do_not_crash_or_count(self):
        rows = {"a": {"platform": "pinterest", "impressions": "lots", "raw": "x", "link_variant": "<script>"},
                "b": "not a row", "c": self.row("c", "amazon", -50, -3), "d": self.row("d", "site", 5, 1, "tiktok")}
        t = G7.link_test(rows)
        self.assertEqual(t["arms"]["unknown"]["impressions"], 0)
        self.assertEqual(t["arms"]["amazon"]["clicks"], 0)
        self.assertNotIn("site", t["arms"])


# --------------------------------------------------------- first drafts ----
def draft(pid, plat, hook, text, status="draft", date="2026-11-24", hook_id="x1"):
    return {"post_id": pid, "platform": plat, "date": date, "hook": hook, "hook_id": hook_id, "status": status,
            "asset_variant_id": pid + ":asset", "copy": {"text": text}, "text": text}


class RepoTmp(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "data" / "g6").mkdir(parents=True)

    def tearDown(self):
        self.tmp.cleanup()

    def book(self, slug, posts, revisions=None, raw=None):
        d = self.root / "out" / slug / "marketing" / "posts"
        d.mkdir(parents=True, exist_ok=True)
        (d / "posts.json").write_text(raw if raw is not None else json.dumps({"posts": posts}), encoding="utf-8")
        if revisions is not None:
            (d / "revisions.json").write_text(revisions if isinstance(revisions, str) else json.dumps(revisions),
                                              encoding="utf-8")


class DirectorRemembersDrafts(RepoTmp):
    NOW = dt.datetime(2026, 11, 22, 12, tzinfo=dt.timezone.utc)

    def test_recent_hooks_count_every_books_drafts_by_words_and_skip_withdrawn(self):
        self.book("ck", [draft("ck:instagram:2026-11-24:00", "instagram", "What if tonight's scroll was a coloring page instead?", "t", hook_id="sfe_q1"),
                         draft("ck:instagram:2026-11-25:01", "instagram", "Gone hook", "t", status="withdrawn", hook_id="zz_1"),
                         draft("ck:instagram:2026-10-01:02", "instagram", "Too old", "t", date="2026-10-01", hook_id="old_1")],
                  revisions={"ck:instagram:2026-11-24:00": {"hook": "A rewritten hook"}})
        self.book("th", [], raw="{damaged")
        r = D.recent_hooks(str(self.root), self.NOW)["instagram"]
        self.assertIn("sfe_q1", r)
        self.assertIn(D.hook_key("What if tonight's SCROLL was a colouring page instead"), r)   # UK/US, case
        self.assertIn(D.hook_key("A rewritten hook"), r)
        self.assertNotIn("zz_1", r)
        self.assertNotIn(D.hook_key("Gone hook"), r)
        self.assertNotIn("old_1", r)

    def test_a_drafted_clip_is_not_planned_again_on_that_platform(self):
        self.book("ck", [dict(draft("ck:tiktok:2026-12-01:00", "tiktok", "h", "t"), asset_variant_id="ck:v:1"),
                         dict(draft("ck:tiktok:2026-12-02:01", "tiktok", "h", "t", status="withdrawn"),
                              asset_variant_id="ck:v:2")])
        self.book("th", [], raw="not json")
        (self.root / "data" / "g6" / "post_ledger.jsonl").write_text("garbage\n", encoding="utf-8")
        used = D.posted_assets(str(self.root))
        self.assertEqual(used, {"tiktok": {"ck:v:1"}})

    def test_missing_out_folder_is_fine(self):
        self.assertEqual(D.recent_hooks(str(self.root / "nowhere"), self.NOW), {})

    def run_brief(self, recent, tag="", start=dt.date(2026, 11, 23)):
        return D.build_brief(manifest(), CONCEPT, start, {}, 7, recent=recent, tag=tag)

    def test_replacement_runs_never_repeat_hook_words_on_a_platform(self):
        """22 Nov: replacement runs restarted at k=0 and planned one Instagram hook 5 times."""
        seen: dict = {}
        words: dict = {}
        for run in range(4):
            b = self.run_brief({k: set(v) for k, v in seen.items()}, tag=f"r{run}")
            for s in b["slots"]:
                w = D.hook_key(D.hook_words(s["hook_template"], s["scene"], CONCEPT))
                key = (s["platform"], w)
                words[key] = words.get(key, 0) + 1
                seen.setdefault(s["platform"], set()).update({s["hook_id"], w})
        repeats = {k: n for k, n in words.items() if n > 1}
        self.assertEqual(repeats, {})

    def test_scene_hook_moves_to_a_new_scene_before_repeating(self):
        b = self.run_brief({})
        cs = [s for s in b["slots"] if "{scene}" in s["hook_template"]]
        if not cs:
            self.skipTest("no scene hook in this brief")
        s = cs[0]
        used = {s["platform"]: {D.hook_key(D.hook_words(s["hook_template"], s["scene"], CONCEPT))}}
        b2 = self.run_brief(used)
        same = [x for x in b2["slots"] if x["slot_id"] == s["slot_id"]][0]
        self.assertNotEqual(D.hook_key(D.hook_words(same["hook_template"], same["scene"], CONCEPT)),
                            next(iter(used[s["platform"]])))

    def test_every_angle_has_five_hooks_and_no_banned_words(self):
        import g6_content_reviewer as R
        import g6_copy_common as CC
        for ang, lib in D.ANGLES.items():
            self.assertGreaterEqual(len(lib["hooks"]), 5, ang)
            self.assertEqual(len({h[0] for h in lib["hooks"]}), len(lib["hooks"]), ang)
            for h in lib["hooks"]:
                self.assertFalse(R._hits(R.HAND_CLAIMS + R.IP_MARKS + R.NEAR_MISS, h[2]), (ang, h))
                self.assertFalse(CC.medical_claims(h[2]), (ang, h))


class AnalogueAngle(unittest.TestCase):
    def test_planned_in_every_v3_week_on_each_busy_platform(self):
        b = D.build_brief(manifest91(), CONCEPT, dt.date(2026, 11, 23), {}, 7)
        by = {}
        for s in b["slots"]:
            by.setdefault(s["platform"], []).append(s)
        hit = [p for p, ss in by.items() if any(s["angle"] == "analogue_escape" for s in ss)]
        busy = [p for p, ss in by.items() if len(ss) >= 2]
        self.assertTrue(hit, by.keys())
        for p in busy:
            if any(s["asset_template"] in D.ANGLES["analogue_escape"]["fits"] for s in by[p][1:2]):
                self.assertIn(p, hit)
        ae = [s for s in b["slots"] if s["angle"] == "analogue_escape"]
        self.assertTrue(all("planned angle (AK-131)" in s["why"] for s in ae if "season" not in s["why"]))

    def test_old_approved_week_keeps_its_library(self):
        b = D.build_brief(manifest(), CONCEPT, dt.date(2026, 11, 9), {}, 7)
        self.assertFalse([s for s in b["slots"] if s["angle"] == "analogue_escape"])

    def test_words_never_claim_real_hands_on_screen(self):
        lib = D.ANGLES["analogue_escape"]
        for t in [h[2] for h in lib["hooks"]] + lib["bodies"]:
            self.assertNotRegex(t.lower(), r"my hands|real hands|filmed|hand[- ]drawn")


class WriterFirstDraftPasses(RepoTmp):
    def slot_asset(self, plat="tiktok"):
        b = D.build_brief(manifest91(), CONCEPT, dt.date(2026, 11, 23), {}, 7)
        s = next(x for x in b["slots"] if x["platform"] == plat)
        a = next(x for x in manifest91()["assets"] if x["variant_id"] == s["asset_variant_id"])
        return s, a

    def test_new_wording_when_the_usual_one_copies_an_earlier_post(self):
        s, a = self.slot_asset()
        usual = W.write_post(s, a, CONCEPT, "us", 0)
        other_hook = "Something else entirely"
        hist = [dict(draft("old:tiktok:1", "tiktok", other_hook, usual["copy"]["text"]), asset_variant_id="other")]
        p, probs = W.distinct_draft(s, a, CONCEPT, "us", 0, hist)
        self.assertEqual(probs, [])
        self.assertLess(W.jaccard(p["copy"]["text"], usual["copy"]["text"]), W.DISTINCT_MAX)
        self.assertEqual((p["hook_id"], p["angle"]), (usual["hook_id"], usual["angle"]))   # scoring keys kept
        self.assertEqual(W.check_post(p)[0], [])

    def test_a_repeated_hook_is_reported_not_hidden(self):
        s, a = self.slot_asset()
        usual = W.write_post(s, a, CONCEPT, "us", 0)
        hist = [dict(draft("old:tiktok:1", "tiktok", usual["hook"], "unrelated words here"), asset_variant_id="o")]
        _, probs = W.distinct_draft(s, a, CONCEPT, "us", 0, hist)
        self.assertTrue(probs and "same hook" in probs[0], probs)

    def test_other_platforms_do_not_count(self):
        s, a = self.slot_asset()
        usual = W.write_post(s, a, CONCEPT, "us", 0)
        hist = [draft("old:pinterest:1", "pinterest", usual["hook"], usual["copy"]["text"])]
        p, probs = W.distinct_draft(s, a, CONCEPT, "us", 0, hist)
        self.assertEqual((probs, p["copy"]["text"]), ([], usual["copy"]["text"]))

    def test_every_wording_still_passes_the_writers_own_rules(self):
        b = D.build_brief(manifest91(), CONCEPT, dt.date(2026, 11, 23), {}, 7)
        assets = {x["variant_id"]: x for x in manifest91()["assets"]}
        for s in b["slots"]:
            for off in range(W.VARIANTS):
                p = W.write_post(s, assets[s["asset_variant_id"]], CONCEPT, "us", 0, off)
                self.assertEqual(W.check_post(p)[0], [], (s["slot_id"], off))

    def test_feed_history_uses_current_words_and_skips_withdrawn_and_damage(self):
        self.book("ck", [draft("ck:tiktok:1", "tiktok", "h1", "old words"),
                         draft("ck:tiktok:2", "tiktok", "h2", "gone", status="withdrawn"),
                         draft("ck:tiktok:3", "tiktok", "h3", "mine")],
                  revisions={"ck:tiktok:1": {"text": "new words", "hook": "h1b"}})
        self.book("th", [], raw="[[[")
        (self.root / "data" / "g6" / "post_ledger.jsonl").write_text("{broken\n", encoding="utf-8")
        h = {x["post_id"]: x for x in W.feed_history(str(self.root), skip_ids={"ck:tiktok:3"})}
        self.assertEqual(set(h), {"ck:tiktok:1"})
        self.assertEqual((h["ck:tiktok:1"]["copy"]["text"], h["ck:tiktok:1"]["hook"]), ("new words", "h1b"))


class ScoreCurrentWords(RepoTmp):
    def test_withdrawn_dropped_revisions_applied_damage_ignored(self):
        posts = {"posts": [draft("a", "tiktok", "h", "t", status="withdrawn"), draft("b", "tiktok", "h", "t")]}
        p = self.root / "rev.json"
        p.write_text(json.dumps({"b": {"text": "new", "hook": "nh", "hashtags": ["x"]}}), encoding="utf-8")
        out = I.current_words(posts, str(p))["posts"]
        self.assertEqual([x["post_id"] for x in out], ["b"])
        self.assertEqual((out[0]["copy"]["text"], out[0]["hook"], out[0]["text"]), ("new", "nh", "new"))
        self.assertEqual(posts["posts"][1]["text"], "t")             # the input is not changed
        p.write_text("{oops", encoding="utf-8")
        self.assertEqual(I.current_words(posts, str(p))["posts"][0]["text"], "t")
        self.assertEqual(I.current_words("nonsense", str(p)), "nonsense")

    def test_a_withdrawn_draft_no_longer_blocks_its_replacement(self):
        old = draft("ck:instagram:2026-11-21:00", "instagram", "Same hook", "words one two", status="withdrawn")
        new = draft("ck:instagram:2026-11-21:r200", "instagram", "Same hook", "words three four")
        cur = I.current_words({"posts": [old, new]}, str(self.root / "none.json"))["posts"]
        _, notes, dup = I.novelty(cur[-1], cur[:-1])
        self.assertFalse(dup, notes)
        _, _, dup_before = I.novelty(new, [old])                     # what happened before AK-131
        self.assertTrue(dup_before)


class AIWriterGuardrail(unittest.TestCase):
    post = {"post_id": "ck:tiktok:2026-11-24:05", "platform": "tiktok", "angle": "screen_free_evening",
            "asset_variant_id": "ck:video_bloom:colour_bloom:0", "hook": "Old hook", "commercial_disclosure": "your_brand"}

    def ans(self, text, tags, hook="A brand new hook"):
        return {"hook": hook, "title": None, "text": text + "\n" + " ".join("#" + t for t in tags), "hashtags": tags}

    def test_five_hashtags_fail_before_storing(self):
        errs = AIW.problems(self.post, self.ans("Cozy coloring: a quiet page.", ["a", "b", "c", "d", "e"]))
        self.assertTrue(any("more than 4 reads as a bot" in e for e in errs), errs)
        self.assertFalse([e for e in AIW.problems(self.post, self.ans("Cozy coloring: a quiet page.", ["a", "b", "c", "d"]))
                          if "hashtag" in e])

    def test_repeated_hook_and_alike_text_fail_against_the_feed(self):
        text = "Cozy coloring: phone in the drawer, kettle on, one page of wild garlic to colour tonight."
        feed = [{"post_id": "ck:tiktok:2026-11-20:01", "platform": "tiktok", "hook": "A brand new hook",
                 "copy": {"text": text + "\n#a #b"}, "asset_variant_id": "other", "status": "sent"}]
        errs = AIW.problems(self.post, self.ans(text, ["a", "b"]), feed)
        self.assertTrue(any(e.startswith("repeats an earlier post: same hook") for e in errs), errs)
        self.assertTrue(any(e.startswith("near-duplicate") for e in errs), errs)
        self.assertFalse(any("same asset" in e for e in errs))       # the asset is the Director's
        other_plat = [dict(feed[0], platform="pinterest")]
        self.assertFalse([e for e in AIW.problems(self.post, self.ans(text, ["a", "b"]), other_plat)
                          if "repeat" in e or "near-duplicate" in e])

    def test_the_writer_is_told_the_real_hashtag_cap_and_the_used_hooks(self):
        job = {"post": dict(self.post, text="x", title=None, hashtags=[], copy={}), "book": {"title": "T"},
               "notes": [], "feed": [{"post_id": "z", "platform": "tiktok", "hook": "Used one"},
                                     {"post_id": "y", "platform": "pinterest", "hook": "Pin one"}]}
        body = json.loads(AIW.task_text(job, ["f.jpg"]).split("\n\n", 1)[1])
        self.assertEqual(body["platform_limits"]["max_hashtags"], 4)
        self.assertEqual(body["hooks_already_used_on_this_platform"], ["Used one"])


class RetiredHands(Replan):
    """Row 56: the illustrated-hand clip went out on 21 Nov from a week planned before the rule."""

    def setUp(self):
        super().setUp()
        self.m["assets"].append(asset("video_hands", "hands_colouring", 0))
        self.write_manifest(self.m)
        posts = self.posts()
        posts.append(self.post("instagram", "2026-11-16", "ck:video_hands:hands_colouring:0", 95))
        doc = json.loads((self.mdir / "posts" / "posts.json").read_text(encoding="utf-8"))
        doc["posts"] = posts
        (self.mdir / "posts" / "posts.json").write_text(json.dumps(doc), encoding="utf-8")

    def test_unsent_hands_post_is_withdrawn_for_any_week(self):
        G.replan_formats(str(self.root), dt.datetime(2026, 11, 15, 12, tzinfo=dt.timezone.utc), runner=self.runner)
        p = next(x for x in self.posts() if x["post_id"] == "ck:instagram:2026-11-16:95")
        self.assertEqual((p["status"], p["withdrawn_by"]), ("withdrawn", "AK-131"))
        self.assertIn("illustrated hand", p["withdrawn_why"])

    def test_already_sent_hands_post_is_left_alone(self):
        lp = self.root / "data" / "g6" / "post_ledger.jsonl"
        with open(lp, "a", encoding="utf-8") as f:
            f.write(json.dumps({"schema": "g6.post_ledger/v1", "post_id": "ck:instagram:2026-11-16:95",
                                "event": "scheduled", "at": "2026-11-15T10:00:00Z", "platform": "instagram",
                                "remote_id": "buf-9"}) + "\n")
        G.replan_formats(str(self.root), dt.datetime(2026, 11, 15, 12, tzinfo=dt.timezone.utc), runner=self.runner)
        p = next(x for x in self.posts() if x["post_id"] == "ck:instagram:2026-11-16:95")
        self.assertEqual(p["status"], "draft")

    # the inherited AK-91 tests are run in their own file
    test_withdraws_ai_drafts_and_replans_the_week_within_the_rules = None
    test_nothing_is_withdrawn_while_bloom_videos_cannot_be_made = None
    test_renderer_timeout_is_a_wait_not_a_crash = None
    test_dry_run_changes_nothing = None
    test_planned_but_never_sent_is_withdrawn_and_unplanned_sent_is_not = None


if __name__ == "__main__":
    unittest.main()
