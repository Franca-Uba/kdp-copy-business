"""Tests for the G0 Desk Lead (AK-26). Run: python -m unittest tests/test_g0_desk_lead.py"""
import datetime as dt
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "tools" / "agents"))
import g0_desk_lead as dl  # noqa: E402
import g0_verifier as ver  # noqa: E402

UTC = dt.timezone.utc
MIDWEEK = dt.datetime(2026, 11, 10, 13, 0, tzinfo=UTC)   # Tuesday: ~107 h to the Sunday 00:00 UTC reset
FRIDAY = dt.datetime(2026, 11, 13, 22, 0, tzinfo=UTC)    # 26 h to reset


def concept(cid, title, **kw):
    c = {"concept_id": cid, "title": title, "subtitle": "", "description": f"{title} scenes.",
         "keywords": [f"{title.lower()} coloring book"], "angle": ["x"], "text_ai_note": "none",
         "niche_evidence": "Best competitor rank: **9,000**\nTitles at hit rank (<=100,000): **3**\n"
                           "Entrenched incumbents (>=1,000 ratings): **0**\nGate 1 PASS"}
    c.update(kw)
    return c


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "tools").mkdir()
        shutil.copy(REPO / "tools" / "slot_ledger.py", self.root / "tools")
        for d in ("data/state", "data/needs", "examples", "tests"):
            (self.root / d).mkdir(parents=True)
        (self.root / "tests/test_g0_desk_lead.py").write_text("def test_broken():\n    pass\n")

    def tearDown(self):
        self.tmp.cleanup()

    def put(self, rel, obj=None, raw=None):
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(raw if raw is not None else json.dumps(obj), encoding="utf-8")
        return p

    def ledger(self, *lines):
        self.put("data/slot_ledger.jsonl", raw="".join(json.dumps(x) + "\n" for x in lines))

    def run_(self, now=MIDWEEK, dry=False):
        return dl.run(self.root, dry_run=dry, now=now)

    def state(self):
        return json.loads((self.root / "data/state/g0_desk_lead.json").read_text())


class DailyRun(Base):
    def test_empty_project_runs_clean(self):
        res = self.run_()
        self.assertEqual(res["errors"], {})
        self.assertIn("Nothing today.", res["summary"])
        self.assertTrue((self.root / "data/daily/2026-11-10.md").exists())
        st = self.state()
        self.assertEqual((st["status"], st["last_result"], st["kind"]), ("LIVE", "OK", "code"))
        self.assertEqual(json.loads((self.root / "data/needs/g0_desk_lead.json").read_text()), [])

    def test_own_state_passes_verifier(self):
        self.run_()
        r, _, _ = ver.verify_agent(self.root, "g0_desk_lead", MIDWEEK + dt.timedelta(minutes=1))
        self.assertEqual(r.errors, [])
        self.assertEqual(self.state()["quality"]["checked_by"], "g0_verifier")

    def test_picks_best_two_and_respects_wip(self):
        self.put("examples/a/concept.json", concept("C-A", "Moonlit Greenhouse"))
        self.put("examples/b/concept.json", concept("C-B", "Tidal Pools", angle=[]))  # medium objection -> higher p
        self.put("examples/c/concept.json", concept("C-C", "Mountain Huts"))
        res = self.run_()
        picks = [p["concept_id"] for p in res["backlog"]["new_picks"]]
        self.assertEqual(len(picks), 2)
        self.assertNotIn("C-B", picks)  # worse forecast loses
        sel = json.loads((self.root / dl.SELECTION).read_text())
        self.assertEqual(len(sel["picks"]), 2)
        self.assertIn("Picked today", res["summary"])

    def test_second_run_same_day_adds_nothing(self):
        self.put("examples/a/concept.json", concept("C-A", "Moonlit Greenhouse"))
        self.run_()
        rec_before = (self.root / "data/devils_advocate/record.jsonl").read_text()
        res = self.run_(now=MIDWEEK + dt.timedelta(hours=1))
        self.assertEqual(res["backlog"]["new_picks"], [])
        self.assertEqual(res["backlog"]["reviewed_now"], [])
        self.assertEqual(rec_before, (self.root / "data/devils_advocate/record.jsonl").read_text())

    def test_published_title_leaves_backlog_and_frees_wip(self):
        self.put("examples/a/concept.json", concept("C-A", "Moonlit Greenhouse"))
        self.run_()
        self.ledger({"id": 1, "kind": "publish", "format": "paperback", "title": "Moonlit Greenhouse",
                     "at": "2026-11-10T15:00:00Z"})
        res = self.run_(now=MIDWEEK + dt.timedelta(hours=3))
        self.assertEqual(res["backlog"]["in_progress"], [])
        self.assertEqual(res["slots"]["left"], 1)

    def test_no_free_slots_no_picks(self):
        self.put("examples/a/concept.json", concept("C-A", "Moonlit Greenhouse"))
        self.ledger({"id": 1, "kind": "publish", "format": "paperback", "title": "X", "at": "2026-11-09T10:00:00Z"},
                    {"id": 2, "kind": "publish", "format": "paperback", "title": "Y", "at": "2026-11-09T11:00:00Z"})
        res = self.run_()
        self.assertEqual(res["slots"]["left"], 0)
        self.assertEqual(res["backlog"]["new_picks"], [])

    def test_object_and_failed_gates_are_not_eligible(self):
        self.put("examples/a/concept.json", concept("C-A", "Bluey Garden"))  # trademark -> OBJECT
        self.put("examples/b/concept.json", concept("C-B", "Fern Study", differentiation={"verdict": "FAIL"}))
        res = self.run_()
        self.assertEqual(res["backlog"]["eligible"], 0)
        reasons = " ".join(" ".join(r["why_not"]) for r in res["backlog"]["concepts"])
        self.assertIn("OBJECT", reasons)
        self.assertIn("Differentiator", reasons)

    def test_hold_likely_near_reset_with_nothing_eligible(self):
        self.put("examples/a/concept.json", concept("C-A", "Bluey Garden"))
        res = self.run_(now=FRIDAY)
        self.assertIn("HOLD likely", res["summary"])
        self.assertIsNotNone(self.state()["hold_warning"])
        self.assertIsNone(self.run_(now=MIDWEEK)["hold"])  # far from reset: not yet

    def test_tripwire_shown(self):
        self.ledger({"id": 1, "kind": "hold", "format": "paperback", "reason": "nothing passed", "at": "2026-11-09T10:00:00Z"},
                    {"id": 2, "kind": "hold", "format": "paperback", "reason": "nothing passed", "at": "2026-11-09T11:00:00Z"})
        res = self.run_()
        self.assertIn("tripwire has tripped", res["summary"])

    def test_needs_gathered_sorted_and_answered_ones_dropped(self):
        n = lambda i, kind: {"id": i, "what": f"do {i}", "where": "w", "why": "y", "when": "soon", "effort": "1 min",
                             "blocks": [], "ticket": "AK-30", "kind": kind}
        self.put("data/needs/g6_publishers.json", [n("g6_publishers-a", "account"), n("g6_publishers-b", "money")])
        self.put("data/needs/g3_cover.json", [n("g3_cover-c", "decision")])
        self.put("data/inbox/replies.jsonl", raw=json.dumps({"need_id": "g3_cover-c", "done": True}) + "\nnot json\n")
        res = self.run_()
        ids = [x["id"] for x in res["needs"]["items"]]
        self.assertEqual(ids, ["g6_publishers-b", "g6_publishers-a"])  # money first; answered one gone
        self.assertIn("do g6_publishers-b", res["summary"].split("## This KDP week")[0])

    def test_duplicate_needs_merged_with_all_blockers(self):
        a = {"id": "g1_trend_watcher-pinterest-api", "what": "Create the Pinterest business account, then tell Claude so",
             "where": "pinterest.com", "why": "trends", "when": "soon", "effort": "10 min",
             "blocks": ["g1_trend_watcher"], "ticket": "AK-22", "kind": "account"}
        b = {"id": "g6_publishers-pinterest-business", "what": "Create a Pinterest business account",
             "where": "pinterest.com/business/create (desktop)", "why": "pins", "when": "before marketing",
             "effort": "10 min", "blocks": ["g6_publishers", "g6_coordinator"], "ticket": "AK-30", "kind": "account"}
        c = {**b, "id": "g6_publishers-pinterest-claim-site", "what": "Claim the website on Pinterest, then connect RSS"}
        self.put("data/needs/g1_trend_watcher.json", [a])
        self.put("data/needs/g6_publishers.json", [b, c])
        res = self.run_()
        items = res["needs"]["items"]
        self.assertEqual(len(items), 2)  # the two account items became one; the claim-site item stays
        acct = next(i for i in items if len(i["ids"]) == 2)
        self.assertEqual(acct["blocks"], ["g1_trend_watcher", "g6_coordinator", "g6_publishers"])
        self.assertIn("merged duplicates", res["summary"])

    def test_different_platforms_never_merged(self):
        # real items from data/needs/g6_publishers.json that a word-overlap rule once merged wrongly
        base = {"where": "w", "why": "y", "when": "soon", "effort": "10 min", "blocks": [], "ticket": "AK-37",
                "kind": "account"}
        items = [{**base, "id": "g6_publishers-pinterest-business", "what": "Create a Pinterest business account"},
                 {**base, "id": "g6_publishers-tiktok-business",
                  "what": "Create a TikTok account and switch it to a Business account"},
                 {**base, "id": "g6_publishers-instagram-professional",
                  "what": "Create an Instagram professional (creator) account"},
                 {**base, "id": "g6_publishers-buffer-signup",
                  "what": "Sign up for Buffer FREE and connect Pinterest, TikTok and Instagram"}]
        self.put("data/needs/g6_publishers.json", items)
        res = self.run_()
        self.assertEqual(res["needs"]["merged"], [])
        self.assertEqual(len(res["needs"]["items"]), 4)

    def test_items_marked_done_when_answered_or_dropped(self):
        words = {"g6_publishers-a": "Paste the site address into env", "g6_publishers-b": "Create the Buffer API key"}
        n = lambda i: {"id": i, "what": words[i], "where": "w", "why": "y", "when": "soon",
                       "effort": "1 min", "blocks": [], "ticket": "AK-30", "kind": "info"}
        self.put("data/needs/g6_publishers.json", [n("g6_publishers-a"), n("g6_publishers-b")])
        self.run_()
        self.put("data/inbox/replies.jsonl", raw=json.dumps({"need_id": "g6_publishers-a", "done": True,
                                                             "at": "2026-11-10T14:00:00Z"}) + "\n")
        self.put("data/needs/g6_publishers.json", [n("g6_publishers-a")])  # b dropped by its agent
        res = self.run_(now=MIDWEEK + dt.timedelta(hours=2))
        dig = json.loads((self.root / "data/desk_lead/needs.json").read_text())
        self.assertEqual(dig["open"], [])
        self.assertEqual({d["id"]: d["how"] for d in dig["done"]},
                         {"g6_publishers-a": "the owner replied done", "g6_publishers-b": "no longer listed by any agent"})
        self.assertIn("Done since last run", res["summary"])

    def test_publish_need_only_when_handoff_ready(self):
        self.put("examples/a/concept.json", concept("C-A", "Moonlit Greenhouse"))
        self.run_()
        self.assertEqual(json.loads((self.root / "data/needs/g0_desk_lead.json").read_text()), [])
        self.put("out/C-A/handoff/00-CHECKLIST.md", raw="# checklist")
        self.run_(now=MIDWEEK + dt.timedelta(hours=1))
        needs = json.loads((self.root / "data/needs/g0_desk_lead.json").read_text())
        self.assertEqual(needs[0]["kind"], "approval")
        self.assertIn("Moonlit Greenhouse", needs[0]["what"])
        r, _, _ = ver.verify_agent(self.root, "g0_desk_lead", MIDWEEK + dt.timedelta(hours=2))
        self.assertEqual(r.errors, [])

    def test_stale_and_failed_agents_reported(self):
        base = {"name": "x", "group": "G7", "kind": "code", "reason": "r", "ticket": "AK-17", "inputs": [],
                "outputs": [], "metrics": {}, "quality": {}, "honesty": "live", "status": "LIVE"}
        self.put("data/state/g7_sampler.json", {**base, "agent_id": "g7_sampler", "last_run": "2026-10-20T09:00:00Z",
                                                "last_result": "OK"})
        self.put("data/state/g7_other.json", {**base, "agent_id": "g7_other", "last_run": "2026-11-10T09:00:00Z",
                                              "last_result": "FAILED", "reason": "Canopy said no"})
        res = self.run_()
        self.assertIn("g7_sampler has not run in 21 days", res["summary"])
        self.assertIn("g7_other last run FAILED", res["summary"])

    def test_dry_run_writes_nothing(self):
        self.put("examples/a/concept.json", concept("C-A", "Moonlit Greenhouse"))
        res = self.run_(dry=True)
        self.assertEqual(len(res["backlog"]["new_picks"]), 1)
        written = [p for p in self.root.rglob("*") if p.is_file() and ("daily" in p.parts or "state" in p.parts
                                                                       or "devils_advocate" in p.parts or "desk_lead" in p.parts)]
        self.assertEqual(written, [])


class BrokenInput(Base):
    def test_broken_ledger_reported_not_crashed(self):
        self.put("data/slot_ledger.jsonl", raw="{garbage\n")
        res = self.run_()
        self.assertEqual(res["errors"], {})
        self.assertIn("Slot ledger unreadable", res["summary"])
        self.assertEqual(res["backlog"]["new_picks"], [])  # no trusted slot count -> no picks

    def test_missing_slot_ledger_module_reported(self):
        (self.root / "tools/slot_ledger.py").unlink()
        sys.modules.pop("slot_ledger", None)
        orig = sys.path[:]
        sys.path[:] = [p for p in sys.path if not p.rstrip("/\\").endswith("tools")]
        try:
            res = self.run_()
        finally:
            sys.path[:] = orig
            sys.modules.pop("slot_ledger", None)
        self.assertIn("Slot ledger unreadable", res["summary"])

    def test_corrupt_state_needs_and_concepts_reported(self):
        self.put("data/state/g2_bad.json", raw="{nope")
        self.put("data/needs/g2_bad.json", raw="nope")
        self.put("examples/x/concept.json", raw="{broken")
        self.put("examples/y/concept.json", [1, 2])
        res = self.run_()
        self.assertEqual(res["errors"], {})
        self.assertIn("g2_bad state file unreadable", res["summary"])
        self.assertIn("needs file unreadable: g2_bad", res["summary"])
        self.assertIn("g2_bad fails the contract", res["summary"])

    def test_damaged_selection_file_rebuilt(self):
        self.put("examples/a/concept.json", concept("C-A", "Moonlit Greenhouse"))
        self.put(str(dl.SELECTION), raw="{damaged")
        res = self.run_()
        self.assertTrue(res["backlog"]["selection_damaged"])
        self.assertIn("rebuilt", res["summary"])
        self.assertEqual(json.loads((self.root / dl.SELECTION).read_text())["picks"][0]["concept_id"], "C-A")

    def test_crashing_step_is_isolated_and_marks_failed(self):
        orig = dl.step_needs
        dl.step_needs = lambda *a: 1 / 0
        try:
            res = self.run_()
        finally:
            dl.step_needs = orig
        self.assertIn("needs", res["errors"])
        self.assertIsNotNone(res["slots"])          # later/earlier steps still ran
        self.assertTrue((self.root / "data/daily/2026-11-10.md").exists())
        self.assertEqual(self.state()["last_result"], "FAILED")
        self.assertIn("crashed", res["summary"])

    def test_cli_exit_codes(self):
        self.assertEqual(dl.main(["--root", str(self.root), "--dry-run"]), 0)
        self.assertEqual(dl.main(["--root", str(self.root / "nope")]), 2)
        self.assertEqual(dl.main(["--bogus"]), 2)


if __name__ == "__main__":
    unittest.main()
