"""Tests for tools/agents/g6_creative_director.py (AK-36), broken input first.

    python -m unittest tests/test_g6_creative_director.py -v
"""
import contextlib
import io
import json
import random
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools" / "agents"))
import g6_copy_common as C  # noqa: E402
import g6_creative_director as D  # noqa: E402

CONCEPT = str(ROOT / "examples" / "concept_cottagecore.json")
TEMPLATES = ["band_top", "before_after", "minimal_frame", "fanned_pages", "coloured_hero",
             "arch_window"]
SHORT = ["instagram_reels", "youtube_shorts", "tiktok", "pinterest"]


def manifest():
    assets = [{"path": f"pins/p{i}.jpg", "type": "pinterest_pin", "platforms": ["pinterest"],
               "template": t, "variant_id": f"ck:pin:{t}:{i}", "alt_text": "alt",
               "look": "ak102/1", "fill_look": "ak139/1"}      # AK-140: pins in the current look
              for i, t in enumerate(TEMPLATES)]
    for t, kind in (("timelapse", "video_timelapse"), ("page_turn", "video_flipthrough"),
                    ("kenburns", "video_kenburns")):
        assets.append({"path": f"video/{t}.mp4", "type": kind, "platforms": SHORT,
                       "template": t, "variant_id": f"ck:{kind}:{t}", "alt_text": "alt"})
        assets[-1].update(look="ak102/1", **({"fill_look": "ak139/1"} if kind == "video_timelapse" else {}))
        if t == "kenburns":       # AK-102: only a Ken Burns over a coloured page is still planned
            assets[-1]["coloured"] = True
    return {"book": {"slug": "cottagecore-kitchen", "spelling": "us"}, "assets": assets}


def metric(pid, plat, angle, imp, eng, at="2026-11-10T00:00:00Z", **kw):
    r = {"schema": C.METRICS_SCHEMA, "post_id": pid, "platform": plat, "angle": angle,
         "impressions": imp, "engagements": eng, "measured_at": at}
    r.update(kw)
    return json.dumps(r)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        self.state = self.d / "state"
        self.needs = self.d / "needs"

    def tearDown(self):
        self.tmp.cleanup()

    def put(self, name, obj):
        p = self.d / name
        p.write_text(obj if isinstance(obj, str) else json.dumps(obj), encoding="utf-8")
        return str(p)

    def run_main(self, man, metrics=None, start="2026-11-09"):
        args = ["--manifest", man, "--concept", CONCEPT, "--out", str(self.d / "brief.json"),
                "--start", start, "--state-dir", str(self.state), "--needs-dir", str(self.needs),
                "--metrics", metrics or str(self.d / "none.jsonl"),
                # an empty temp root: the real data/inbox/replies.jsonl holds the owner's answers, which
                # drop answered cards and made this suite fail in the live checkout (13 Nov 2026)
                "--root", str(self.d / "root")]
        with contextlib.redirect_stdout(io.StringIO()):
            rc = D.main(args)
        st = json.loads((self.state / f"{D.AGENT_ID}.json").read_text(encoding="utf-8"))
        return rc, st


class BrokenInput(Base):
    def test_missing_manifest_fails_cleanly(self):
        rc, st = self.run_main(str(self.d / "nope.json"))
        self.assertEqual(rc, 2)
        self.assertEqual(st["last_result"], "FAILED")
        self.assertNotEqual(st["status"], "LIVE")
        self.assertEqual(st["honesty"], "not yet checked")

    def test_corrupt_manifest(self):
        rc, st = self.run_main(self.put("m.json", "{not json"))
        self.assertEqual(rc, 2)
        self.assertIn("unreadable", st["reason"])

    def test_manifest_without_assets_or_duplicates(self):
        rc, st = self.run_main(self.put("m.json", {"book": {"slug": "x"}, "assets": []}))
        self.assertEqual(rc, 2)
        m = manifest()
        m["assets"].append(dict(m["assets"][0]))
        rc, st = self.run_main(self.put("m2.json", m))
        self.assertIn("duplicate variant_id", st["reason"])

    def test_manifest_is_a_list(self):
        rc, st = self.run_main(self.put("m.json", [1, 2]))
        self.assertEqual(rc, 2)

    def test_bad_start_date(self):
        rc, st = self.run_main(self.put("m.json", manifest()), start="09/11/2026")
        self.assertEqual(rc, 2)

    def test_broken_metrics_rows_skipped_not_fatal(self):
        lines = ["{garbage", metric("a", "pinterest", "bold_easy", 10, 50),   # eng > imp
                 metric("b", "pinterest", "no_such_angle", 10, 1),
                 metric("c", "myspace", "bold_easy", 10, 1),
                 metric("d", "pinterest", "bold_easy", -5, 0),
                 json.dumps({"schema": "other/v9", "post_id": "e"}),
                 metric("f", "pinterest", "bold_easy", "lots", 1),
                 metric("g", "pinterest", "bold_easy", 100, 7)]
        stats, warns = D.load_metrics(self.put("m.jsonl", "\n".join(lines)))
        self.assertEqual(stats, {("pinterest", "bold_easy"): [100, 7]})
        self.assertEqual(sum("skipped" in w for w in warns), 7)


class Choosing(Base):
    def test_cold_start_covers_angles_before_repeating(self):
        rc, st = self.run_main(self.put("m.json", manifest()))
        self.assertEqual(rc, 0)
        brief = json.loads((self.d / "brief.json").read_text(encoding="utf-8"))
        pin_angles = [s["angle"] for s in brief["slots"] if s["platform"] == "pinterest"]
        self.assertEqual(len(pin_angles), 9)               # 6 pins + 3 video pins
        self.assertGreaterEqual(len(set(pin_angles)), 7)   # spread, not one favourite
        for s in brief["slots"]:
            self.assertIn(s["asset_template"], D.ANGLES[s["angle"]]["fits"])
            self.assertIn("cold start", s["why"])
        self.assertEqual(st["status"], "LIVE")
        self.assertEqual(st["metrics"]["platform_angle_pairs_scored"], 0)

    def test_cold_start_spreads_angles_across_platforms(self):
        self.run_main(self.put("m.json", manifest()))
        brief = json.loads((self.d / "brief.json").read_text(encoding="utf-8"))
        counts = {}
        for s in brief["slots"]:
            counts[s["angle"]] = counts.get(s["angle"], 0) + 1
        templates = {a["template"] for a in manifest()["assets"]}
        fitting = {k for k, v in D.ANGLES.items() if v["fits"] & templates
                   and k not in D.V3_ANGLES}                 # AK-72 angles start 2026-11-20
        self.assertEqual(set(counts), fitting)                # every fitting angle tested in week 1
        self.assertNotIn("colour_with_me", counts)            # AK-55: only fits hands videos
        self.assertLessEqual(max(counts.values()) - min(counts.values()), 2)

    def test_every_asset_once_per_platform(self):
        self.run_main(self.put("m.json", manifest()))
        brief = json.loads((self.d / "brief.json").read_text(encoding="utf-8"))
        for plat in C.PLATFORMS:
            ids = [s["asset_variant_id"] for s in brief["slots"] if s["platform"] == plat]
            self.assertEqual(len(ids), len(set(ids)), plat)

    def test_gift_angle_only_in_gift_season(self):
        self.run_main(self.put("m.json", manifest()), start="2026-06-01")
        brief = json.loads((self.d / "brief.json").read_text(encoding="utf-8"))
        self.assertNotIn("gift_idea", {s["angle"] for s in brief["slots"]})
        self.assertEqual(brief["season"], "summer")

    def test_thompson_prefers_measured_winner(self):
        stats = {("tiktok", "satisfying_reveal"): [5000, 400],
                 ("tiktok", "screen_free_evening"): [5000, 50]}
        rng = random.Random(1)
        wins = sum(D.choose_angle("tiktok", ["satisfying_reveal", "screen_free_evening"],
                                  stats, {}, rng)[0] == "satisfying_reveal" for _ in range(200))
        self.assertGreater(wins, 190)

    def test_untested_angle_still_explored(self):
        stats = {("tiktok", "satisfying_reveal"): [5000, 100]}   # 2% measured
        rng = random.Random(3)
        picks = [D.choose_angle("tiktok", ["satisfying_reveal", "look_inside"], stats, {}, rng)[0]
                 for _ in range(300)]
        self.assertGreater(picks.count("look_inside"), 0)

    def test_platforms_not_pooled(self):
        stats = {("pinterest", "bold_easy"): [50000, 5000]}
        ang, why = D.choose_angle("tiktok", ["bold_easy", "look_inside"], stats, {},
                                  random.Random(0))
        self.assertIn("cold start", why)

    def test_latest_row_per_post_wins(self):
        p = self.put("m.jsonl", "\n".join([
            metric("x", "instagram", "look_inside", 100, 5, at="2026-11-10T00:00:00Z"),
            metric("x", "instagram", "look_inside", 300, 9, at="2026-11-12T00:00:00Z")]))
        stats, _ = D.load_metrics(p)
        self.assertEqual(stats[("instagram", "look_inside")], [300, 9])

    def test_needs_file_written_per_contract(self):
        self.run_main(self.put("m.json", manifest()))
        needs = json.loads((self.needs / f"{D.AGENT_ID}.json").read_text(encoding="utf-8"))
        for n in needs:
            for k in ("id", "what", "where", "why", "when", "effort", "blocks", "ticket", "kind"):
                self.assertIn(k, n)
            self.assertIn("check", n)                     # AK-67: every card says how it closes
            self.assertEqual(n["blocks"], [])             # AK-72: none of them stops posting
        self.assertEqual(len(needs), 6)
        for n in needs:                                   # no swallowed backslashes or control characters
            for k in ("what", "where", "why", "when"):
                self.assertTrue(all(ord(ch) >= 32 for ch in n[k]), (n["id"], k))
        money = [n for n in needs if n["kind"] == "money"]
        self.assertTrue(all("CAD" in n["what"] for n in money))

    def test_answered_card_is_dropped_and_broken_inbox_is_survived(self):
        root = self.d / "root"
        (root / "data" / "inbox").mkdir(parents=True)
        reply = {"need_id": "g6_creative_director-ak72-elevenlabs",
                 "at": "2026-11-13T10:00:00Z", "text": "No", "done": True}
        (root / "data" / "inbox" / "replies.jsonl").write_text(
            "{not json\n" + json.dumps(reply) + "\n", encoding="utf-8")
        args = ["--manifest", self.put("m.json", manifest()), "--concept", CONCEPT,
                "--out", str(self.d / "brief.json"), "--start", "2026-11-20", "--root", str(root),
                "--state-dir", str(self.state), "--needs-dir", str(self.needs),
                "--metrics", str(self.d / "none.jsonl")]
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(D.main(args), 0)
        ids = [n["id"] for n in json.loads(
            (self.needs / f"{D.AGENT_ID}.json").read_text(encoding="utf-8"))]
        self.assertIn("g6_creative_director-ak72-ai-hands-pay", ids)   # unanswered: still asked
        self.assertNotIn("g6_creative_director-ak72-elevenlabs", ids)   # she said no: dropped
        self.assertTrue((root / "data" / "inbox" / "clips").is_dir())   # the drop folder exists

    def test_library_hooks_pass_health_guard(self):
        for ang, lib in D.ANGLES.items():
            for _, _, h in lib["hooks"]:
                self.assertEqual(C.medical_claims(h), [], (ang, h))
            for b in lib["bodies"]:
                self.assertEqual(C.medical_claims(b), [], (ang, b))


def manifest_v3():
    """Like the real manifest: design ids are truncated slugs, the flip-through has several."""
    m = manifest()
    ids = {"band_top": ["002-002-a-page-for-the-band-pin"],     # AK-102: <= 2 posts per page a week
           "before_after": ["099-099-nothing-like-any-page-zzz"],          # matches no page
           "timelapse": ["004-004-wild-garlic-and-nettles-drying-from-a-ce"],
           "page_turn": ["004-004-wild-garlic-and-nettles-drying-from-a-ce", "x", "y"],
           "minimal_frame": "not-a-list", "fanned_pages": [42], "coloured_hero": []}
    for a in m["assets"]:
        if a["template"] in ids:
            a["design_ids"] = ids[a["template"]]
    return m


class FormatRulesV3(Base):
    """AK-72: what changes for briefs starting on or after 2026-11-20."""

    # AK-72's tests are about angles and formats, not the AK-91 weekly mix, so by default they
    # plan with a playbook that has no cap and wide bands (the realistic-AI rule can't be lifted).
    OPEN = {"playbook": {"max_format_share": 1.0, "posts_per_week": {p: [0, 99] for p in
                                                                      ("pinterest", "tiktok", "instagram", "youtube_shorts")}}}

    def brief(self, start, man=None, review="open", extra=()):
        root = self.d / "root"
        if review is not None:
            (root / "data" / "growth").mkdir(parents=True, exist_ok=True)
            rv = self.OPEN if review == "open" else review
            (root / "data" / "growth" / "review.json").write_text(
                rv if isinstance(rv, str) else json.dumps(rv), encoding="utf-8")
        concept = json.loads(Path(CONCEPT).read_text(encoding="utf-8"))
        concept["page_plan"] = [
            {"n": 1, "subject": "Rhubarb stalks bundled on a scrubbed pine table"},
            {"n": 4, "subject": "Wild garlic and nettles drying from a ceiling rack"},
            {"n": 5, "subject": "Lemon curd jars cooling on a marble slab"}]
        args = ["--manifest", self.put("m.json", man or manifest_v3()),
                "--concept", self.put("c.json", concept), "--out", str(self.d / "brief.json"),
                "--start", start, "--state-dir", str(self.state), "--needs-dir", str(self.needs),
                "--metrics", str(self.d / "none.jsonl"), "--root", str(root), *extra]
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(D.main(args), 0)
        return json.loads((self.d / "brief.json").read_text(encoding="utf-8"))

    def test_approved_week_is_planned_exactly_as_before(self):
        b = self.brief("2026-11-13")
        self.assertIn("kenburns", {s["asset_template"] for s in b["slots"]})
        self.assertFalse({s["angle"] for s in b["slots"]} & set(D.V3_ANGLES))
        self.assertEqual(b["skipped_assets"], [])
        self.assertTrue(all(s["page_subject"] is None for s in b["slots"]))

    def test_nothing_is_retired_older_styles_go_to_search_platforms(self):
        # the owner, 13 Nov: "post all of them so no content is wasted"
        b = self.brief("2026-11-20")
        used = {s["asset_template"] for s in b["slots"]}
        self.assertLessEqual({"kenburns", "timelapse", "page_turn"}, used)
        self.assertEqual(b["skipped_assets"], [])
        for t in ("kenburns", "timelapse", "page_turn"):
            plats = {s["platform"] for s in b["slots"] if s["asset_template"] == t}
            self.assertEqual(plats, {"pinterest", "youtube_shorts"}, t)

    def test_page_story_talks_about_the_page_on_screen(self):
        # every asset shows the garlic page, so the round-robin is sure to reach page_story (it
        # used to depend on slot order); 1 Mar: no season window is open (AK-91)
        m = manifest_v3()
        for n, a in enumerate(m["assets"]):      # AK-102: one garlic page per asset (2 posts a page)
            a["design_ids"] = [f"004-004-wild-garlic-and-nettles-drying-from-a-ce-{n}"]
        b = self.brief("2027-03-01", m)
        self.assertEqual(b["seasons"]["in_window"], [])
        stories = [s for s in b["slots"] if s["angle"] == "page_story"]
        self.assertTrue(stories)
        for s in stories:
            self.assertIn("garlic", s["page_subject"].lower())
            self.assertIn("garlic", s["hook_template"].lower())

    def test_no_page_story_without_a_matching_page(self):
        # broken design ids (wrong type, several pages, no match) never crash and never
        # get a hook about some other page
        b = self.brief("2026-11-20")
        for s in b["slots"]:
            if s["asset_template"] in ("before_after", "page_turn", "minimal_frame",
                                       "fanned_pages", "coloured_hero", "arch_window"):
                self.assertIsNone(s["page_subject"], s["asset_template"])
                self.assertNotEqual(s["angle"], "page_story", s["asset_template"])

    def test_page_subject_broken_inputs(self):
        for asset in ({}, {"design_ids": None}, {"design_ids": [None]}, {"design_ids": [""]},
                      {"design_ids": ["004-004-wild-garlic-and-nettles"]}):
            for concept in ({"page_plan": [{"subject": "A garlic press"}]},   # one shared word
                            {}, {"page_plan": None}, {"page_plan": [None, 3, {"x": 1}]}, []):
                self.assertIsNone(D.page_subject(asset, concept))

    def test_new_formats_lead_the_week_and_the_old_ones_still_go_out(self):
        m = manifest_v3()
        for k, page in enumerate(("001-001-rhubarb-stalks-bundled", "005-005-lemon-curd-jars")):   # AK-102:
            m["assets"].insert(0, {"path": f"video/c{k}.mp4", "type": "video_marker", "platforms": SHORT,   # 2 posts
                                   "template": "marker_closeup", "variant_id": f"ck:marker:{k}",            # a page
                                   "look": "ak102/1", "fill_look": "ak139/1",
                                   "alt_text": "alt", "design_ids": [page]})
        m["assets"].append({"path": "video/ai.mp4", "type": "video_ai_hands", "platforms": SHORT,
                            "template": "ai_hands", "variant_id": "ck:ai:1", "alt_text": "alt", "ai_label_needed": True})
        b = self.brief("2026-11-20", m)
        used = {s["asset_template"] for s in b["slots"]}
        self.assertLessEqual({"marker_closeup", "timelapse", "kenburns", "page_turn"}, used)   # nothing wasted
        # AK-91: realistic-looking AI video is never planned, even with an open playbook
        self.assertNotIn("ai_hands", used)
        self.assertEqual([x["template"] for x in b["skipped_assets"]], ["ai_hands"])
        self.assertIn("never look AI", b["skipped_assets"][0]["why"])
        self.assertEqual({s["platform"] for s in b["slots"] if s["asset_template"] == "marker_closeup"},
                         set(C.PLATFORMS))
        for plat in ("tiktok", "instagram"):                 # only the new formats on the people-made feeds
            self.assertLessEqual({s["asset_template"] for s in b["slots"] if s["platform"] == plat},
                                 {"marker_closeup"}, plat)
        for plat in ("youtube_shorts", "pinterest"):         # new formats come first in the week
            vids = sorted((s for s in b["slots"] if s["platform"] == plat and s["asset_type"].startswith("video_")),
                          key=lambda s: s["date"])
            self.assertEqual(vids[0]["asset_template"], "marker_closeup", plat)

    def test_an_asset_already_posted_on_a_platform_is_not_planned_there_again(self):
        m = manifest_v3()
        tl = next(a for a in m["assets"] if a["template"] == "timelapse")["variant_id"]
        pin = next(a for a in m["assets"] if a["template"] == "band_top")["variant_id"]
        root = self.d / "root"
        (root / "data" / "g6").mkdir(parents=True)
        rows = [{"post_id": "p1", "event": "planned", "platform": "youtube_shorts", "variant_id": tl},
                {"post_id": "p1", "event": "sent"},                                  # later rows carry no variant
                {"post_id": "p2", "event": "planned", "platform": "pinterest", "variant_id": pin},
                {"post_id": "p3", "event": "planned", "platform": "pinterest", "variant_id": tl},
                {"post_id": "p3", "event": "failed"}]                                # never went out: may be planned again
        (root / "data" / "g6" / "post_ledger.jsonl").write_text(
            "{broken\n" + "\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
        posted = D.posted_assets(str(root))
        self.assertEqual(posted, {"youtube_shorts": {tl}, "pinterest": {pin}})
        import datetime as dt
        b = D.build_brief(m, {}, dt.date(2026, 11, 20), {}, 7, posted=posted)
        used = {(s["platform"], s["asset_variant_id"]) for s in b["slots"]}
        self.assertNotIn(("youtube_shorts", tl), used)
        self.assertNotIn(("pinterest", pin), used)
        self.assertIn(("pinterest", tl), used)
        self.assertEqual(sorted(x["why"] for x in b["skipped_assets"]),
                         ["already posted or queued on pinterest", "already posted or queued on youtube_shorts"])
        self.assertEqual(D.posted_assets(str(self.d / "nowhere")), {})
        week1 = D.build_brief(m, {}, dt.date(2026, 11, 13), {}, 7, posted=posted)    # the approved week is not re-planned
        self.assertIn(("youtube_shorts", tl), {(s["platform"], s["asset_variant_id"]) for s in week1["slots"]})

    def test_unknown_template_is_skipped_and_reported(self):
        m = manifest_v3()
        m["assets"].append({"path": "video/z.mp4", "type": "video_new", "platforms": SHORT,
                            "template": "something_new", "variant_id": "ck:new:1", "alt_text": "alt"})
        for start in ("2026-11-13", "2026-11-20"):
            b = self.brief(start, m)
            self.assertNotIn("something_new", {s["asset_template"] for s in b["slots"]})
            self.assertIn("something_new", {x["template"] for x in b["skipped_assets"]})

    def test_no_usable_assets_is_an_empty_week_not_a_crash(self):
        m = manifest()
        m["assets"] = [{"path": "x.mp4", "type": "video_new", "platforms": SHORT, "template": "unknown_thing",
                        "variant_id": "ck:x:1", "alt_text": "alt"}]
        b = D.build_brief(m, json.loads(Path(CONCEPT).read_text(encoding="utf-8")), D.V3_FROM, {}, 7)
        self.assertEqual(b["slots"], [])
        self.assertEqual(len(b["skipped_assets"]), 1)
        # AK-180: the CLI writes no slot-less week brief (it failed the writer for every book): exit 4
        args = ["--manifest", self.put("m.json", m), "--concept", CONCEPT, "--out", str(self.d / "brief.json"),
                "--start", "2026-11-20", "--state-dir", str(self.state), "--needs-dir", str(self.needs),
                "--metrics", str(self.d / "none.jsonl"), "--root", str(self.d / "root")]
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(D.main(args), 4)
        self.assertFalse((self.d / "brief.json").exists())


if __name__ == "__main__":
    unittest.main()


class AK102Rules(Base):
    """AK-102: uncoloured Ken Burns retired; no page in more than two posts a week; gift pins are
    picture pins."""

    def test_uncoloured_kenburns_is_retired_and_says_why(self):
        import datetime as dt
        m = manifest()
        for a in m["assets"]:
            a.pop("coloured", None)
        b = D.build_brief(m, {}, dt.date(2026, 11, 20), {}, 7)
        self.assertNotIn("kenburns", {s["asset_template"] for s in b["slots"]})
        self.assertTrue(any(x["template"] == "kenburns" and "AK-102" in x["why"] for x in b["skipped_assets"]))

    def test_no_page_in_more_than_two_posts(self):
        import datetime as dt
        m = {"book": {"slug": "ck", "spelling": "us"}, "assets": [
            {"path": f"video/b{i}.mp4", "type": "video_bloom", "template": "colour_bloom", "platforms": SHORT,
             "variant_id": f"ck:video_bloom:colour_bloom:{'same-page' if i < 3 else f'page-{i}'}:{i}",
             "alt_text": "alt", "design_ids": ["same-page" if i < 3 else f"page-{i}"], "look": "ak102/1", "fill_look": "ak139/1"}
            for i in range(6)]}
        b = D.build_brief(m, {}, dt.date(2026, 11, 20), {}, 7)
        per_page = {}
        for s in b["slots"]:
            p = s["asset_variant_id"].split(":")[3]
            per_page[p] = per_page.get(p, 0) + 1
        self.assertTrue(per_page)
        self.assertLessEqual(max(per_page.values()), D.MAX_POSTS_PER_PAGE, per_page)

    def test_pages_of_reads_kept_posts_and_ignores_flipthroughs(self):
        self.assertEqual(D.pages_of({"asset_variant_id": "ck:video_bloom:colour_bloom:p1:abc"}), ["p1"])
        self.assertEqual(D.pages_of({"design_ids": ["a", "b", "c"]}), [])
        self.assertEqual(D.pages_of({"asset_variant_id": "broken"}), [])
        self.assertEqual(D.pages_of(None), [])

    def test_gift_angle_never_on_a_pinterest_video(self):
        import datetime as dt
        m = manifest()
        b = D.build_brief(m, {}, dt.date(2026, 12, 1), {}, 7)
        for s in b["slots"]:
            if s["platform"] == "pinterest" and s["asset_type"].startswith("video_"):
                self.assertNotEqual(s["angle"], "gift_idea", s)


class AK102Look(Base):
    def test_unstamped_video_and_pencil_closeup_are_not_planned_from_20_nov(self):
        import datetime as dt
        m = manifest()
        m["assets"].append({"path": "video/p.mp4", "type": "video_closeup", "template": "paper_closeup",
                            "platforms": SHORT, "variant_id": "ck:closeup:p", "alt_text": "alt",
                            "look": "ak102/1", "design_ids": ["p1"]})
        for a in m["assets"]:
            if a["template"] == "timelapse":
                a.pop("look")                       # an old pastel clip with a title header
        b = D.build_brief(m, {}, dt.date(2026, 11, 20), {}, 7)
        used = {s["asset_template"] for s in b["slots"]}
        self.assertNotIn("timelapse", used)
        self.assertNotIn("paper_closeup", used)
        why = {x["template"]: x["why"] for x in b["skipped_assets"]}
        self.assertIn("before AK-102", why["timelapse"])
        self.assertIn("pencil close-up", why["paper_closeup"])
        b13 = D.build_brief(m, {}, dt.date(2026, 11, 13), {}, 7)       # an approved week is left as it was
        self.assertIn("timelapse", {s["asset_template"] for s in b13["slots"]})
