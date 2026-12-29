"""AK-88 G7 Growth Lead. Temp folders only; no network, no AI. Broken input on purpose: missing files,
corrupt JSON, wrong types, negative and absurd numbers, future-dated posts, a voided slot, a bad playbook."""
import datetime as dt
import json
import os
import shutil
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(REPO, "tools", "agents"))
sys.path.insert(0, os.path.join(REPO, "tools"))
import g7_growth_lead as G  # noqa: E402

NOW = dt.datetime(2026, 11, 15, 14, 0, tzinfo=dt.timezone.utc)


def iso(days_ago=0.0):
    return (NOW - dt.timedelta(days=days_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


class Base(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="growth-")

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def put(self, rel, obj, raw=False):
        p = os.path.join(self.root, *rel.split("/"))
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            f.write(obj if raw else json.dumps(obj))
        return p

    def jsonl(self, rel, rows):
        self.put(rel, "\n".join(r if isinstance(r, str) else json.dumps(r) for r in rows) + "\n", raw=True)

    def healthy(self):
        """A business where nothing is wrong: every check must say ok."""
        self.put("out/book-a/live.json", {"asin": "B000000001", "slug": "book-a"})
        self.jsonl("data/slot_ledger.jsonl", [{"id": i, "kind": "publish", "at": iso(i * 3)} for i in range(1, 5)])
        sent = []
        for p, n in (("pinterest", 6), ("tiktok", 3), ("instagram", 3), ("youtube_shorts", 3)):
            sent += [{"post_id": f"book-a:{p}:2026-11-1{i}:{i:02d}", "event": "sent", "at": iso(i % 6)} for i in range(n)]
        self.jsonl("data/g6/post_ledger.jsonl", sent)
        fmts = ["real_hands", "pinterest_pin", "video_flipthrough", "animated_fill", "carousel"]
        self.put("out/book-a/marketing/posts/posts.final.json",
                 {"posts": [{"post_id": f"p{i}", "date": "2026-11-20", "asset_variant_id": f"book-a:{fmts[i % 5]}:x"}
                            for i in range(20)]})
        self.put("data/state/g6_content_reviewer.json", {"metrics": {"escalated": 2}})
        self.jsonl("data/performance/post_metrics.jsonl",
                   [{"post_id": f"m{i}", "posted_at": iso(3), "impressions": 900 + i, "raw": {"clicks": 4}} for i in range(12)])
        self.put("data/kdp_reports/imported/r.xlsx", "x", raw=True)

    def by_id(self, rev):
        return {f["id"]: f for f in rev["findings"]}


class Healthy(Base):
    def test_a_healthy_business_has_no_bottleneck_and_few_cards(self):
        self.healthy()
        rev = G.review(self.root, NOW)
        st = {k: v["status"] for k, v in self.by_id(rev).items()}
        self.assertEqual({k: v for k, v in st.items() if k != "reviews"},
                         {"slots": "ok", "cadence": "ok", "mix": "ok", "approvals": "ok", "views": "ok",
                          "clicks": "ok", "sales": "ok"})
        self.assertEqual(rev["bottleneck"]["id"], "reviews")       # the one thing we can never see from here
        self.assertEqual([i["id"] for i in G.my_needs(rev["findings"], rev["numbers"])],
                         ["g7_growth_lead-profile-links", "g7_growth_lead-review-copies"])   # profile link: until she says done


class RealProblems(Base):
    def test_finds_what_owner_had_to_spot_herself(self):
        self.healthy()
        self.jsonl("data/slot_ledger.jsonl", [{"id": 1, "kind": "publish", "at": iso(4)}])
        self.jsonl("data/g6/post_ledger.jsonl", [{"post_id": "book-a:pinterest:2026-11-12:01", "event": "sent", "at": iso(1)},
                                                 {"post_id": "book-a:pinterest:2026-11-12:01", "event": "sent", "at": iso(0.5)}])
        self.put("out/book-a/marketing/posts/posts.final.json",
                 {"posts": [{"date": "2026-11-20", "asset_variant_id": "book-a:video_ai_hands:1"}] * 9 +
                           [{"date": "2026-11-20", "asset_variant_id": "book-a:pinterest_pin:1"}] * 3})
        self.put("data/state/g6_content_reviewer.json", {"metrics": {"escalated": 29}})
        self.jsonl("data/ai_usage.jsonl", [{"agent_id": "g6_content_reviewer", "at": iso(1), "status": "low_memory"}] * 6 +
                   [{"agent_id": "g6_content_reviewer", "at": iso(1), "status": "ok"}] * 4)
        self.jsonl("data/performance/post_metrics.jsonl",
                   [{"post_id": f"m{i}", "posted_at": iso(3), "impressions": 40, "raw": {"clicks": 0}} for i in range(12)])
        shutil.rmtree(os.path.join(self.root, "data", "kdp_reports"))
        rev = G.review(self.root, NOW)
        f = self.by_id(rev)
        self.assertEqual(f["slots"]["status"], "bad")
        self.assertIn("3 of the last 4", f["slots"]["headline"])
        self.assertEqual(rev["numbers"]["posts_sent_7d"], 1)               # the same post sent twice counts once
        self.assertEqual(f["cadence"]["status"], "bad")
        self.assertEqual(f["looks-ai"]["status"], "bad")
        self.assertIn("75%", f["looks-ai"]["headline"])
        self.assertEqual(f["approvals"]["status"], "bad")
        self.assertIn("40%", f["approvals"]["evidence"])
        self.assertEqual(f["views"]["status"], "bad")
        self.assertEqual(f["clicks"]["status"], "bad")
        self.assertEqual(f["sales"]["status"], "bad")
        self.assertEqual(rev["bottleneck"]["stage"], "books")               # earliest bad stage on the buyer's path
        self.assertLessEqual(len(rev["next_actions"]), 3)
        ids = [i["id"] for i in G.my_needs(rev["findings"], rev["numbers"])]
        self.assertEqual(ids, ["g7_growth_lead-profile-links", "g7_growth_lead-review-copies"])
        self.assertNotIn("g7_growth_lead-real-footage", ids)      # only money may depend on her (16 Nov)

    def test_a_voided_publish_does_not_count_as_a_used_slot(self):
        self.healthy()
        self.jsonl("data/slot_ledger.jsonl", [{"id": 1, "kind": "publish", "at": iso(2)}, {"id": 2, "kind": "void", "ref": 1, "at": iso(1)},
                                              {"id": 3, "kind": "hold", "at": iso(1)}, {"id": 4, "kind": "publish", "at": iso(40)}])
        self.assertEqual(G.review(self.root, NOW)["numbers"]["slots_used_14d"], 0)

    def test_posts_not_out_yet_are_not_counted_as_zero_view_failures(self):
        self.healthy()
        future = (NOW + dt.timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.jsonl("data/performance/post_metrics.jsonl",
                   [{"post_id": f"m{i}", "posted_at": iso(3), "impressions": 900, "raw": {"clicks": 1}} for i in range(12)] +
                   [{"post_id": f"f{i}", "posted_at": future, "impressions": 0, "raw": {"clicks": 0}} for i in range(30)])
        self.assertEqual(self.by_id(G.review(self.root, NOW))["views"]["status"], "ok")


class Broken(Base):
    def test_empty_folder_is_unknown_never_ok(self):
        rev = G.review(self.root, NOW)
        st = {f["id"]: f["status"] for f in rev["findings"]}
        for k in ("slots", "cadence", "mix", "approvals", "views", "clicks", "sales"):
            self.assertIn(st[k], ("unknown", "bad"), k)
        self.assertNotIn("ok", st.values())
        self.assertEqual(G.my_needs(rev["findings"], rev["numbers"]), [])   # no cards from missing data

    def test_corrupt_and_wrong_typed_files_do_not_crash_or_pass(self):
        self.put("out/book-a/live.json", "{not json", raw=True)
        self.put("out/book-b/live.json", [1, 2, 3])
        self.jsonl("data/slot_ledger.jsonl", ["garbage", "[]", json.dumps({"kind": "publish", "at": "not a date"}), "{\"kind\": 5}"])
        self.jsonl("data/g6/post_ledger.jsonl", ["%%%", json.dumps({"event": "sent"}), json.dumps({"post_id": 7, "event": "sent", "at": None}),
                                                 json.dumps({"post_id": "a:pinterest:x:1", "event": "sent", "at": "yesterday"})])
        self.put("out/book-a/marketing/posts/posts.final.json", "null", raw=True)
        self.put("out/book-c/marketing/posts/posts.final.json", {"posts": ["x", 3, None, {"date": None}, {"date": "2026-12-01", "asset_variant_id": 9}]})
        self.put("data/state/g6_content_reviewer.json", {"metrics": {"escalated": "lots"}})
        self.jsonl("data/ai_usage.jsonl", ["{", json.dumps({"agent_id": "g6_content_reviewer", "at": 12, "status": None})])
        self.jsonl("data/performance/post_metrics.jsonl",
                   [json.dumps({"post_id": "a", "impressions": -50, "raw": "oops"}), json.dumps({"post_id": "b", "impressions": "many"}),
                    json.dumps({"post_id": "c", "impressions": float("1e400") if False else 10 ** 12, "raw": {"clicks": -3}}), "nope"])
        self.put("data/growth/playbook.json", "{{{", raw=True)
        rev = G.review(self.root, NOW)
        self.assertEqual(rev["numbers"]["books_live"], 0)
        self.assertEqual(rev["numbers"]["posts_sent_7d"], 0)
        self.assertEqual(self.by_id(rev)["approvals"]["status"], "unknown")
        self.assertEqual(rev["numbers"]["clicks_total"], 0)                 # a negative click count is not believed
        self.assertTrue(any("playbook" in n for n in rev["notes"]))

    def test_bad_playbook_values_are_ignored_good_ones_apply(self):
        self.healthy()
        self.put("data/growth/playbook.json", {"max_format_share": "half", "min_formats": True, "held_posts_bad": 1, "nonsense": 3})
        rev = G.review(self.root, NOW)
        self.assertEqual(rev["playbook"]["max_format_share"], 0.35)
        self.assertEqual(rev["playbook"]["min_formats"], 4)
        self.assertEqual(self.by_id(rev)["approvals"]["status"], "bad")     # held_posts_bad=1 took effect

    def test_run_always_writes_state_even_when_the_review_blows_up(self):
        orig = G.review
        G.review = lambda *a, **k: 1 / 0
        try:
            s = G.run(self.root, NOW)
        finally:
            G.review = orig
        self.assertEqual((s["last_result"], s["status"]), ("FAILED", "PARTLY BUILT"))
        with open(os.path.join(self.root, "data", "state", "g7_growth_lead.json"), encoding="utf-8") as f:
            self.assertEqual(json.load(f)["last_run"], "2026-11-15T14:00:00Z")
        with open(os.path.join(self.root, "data", "needs", "g7_growth_lead.json"), encoding="utf-8") as f:
            self.assertEqual(json.load(f), [])


class Wiring(Base):
    def test_run_writes_contract_files_and_history_grows(self):
        self.healthy()
        G.run(self.root, NOW)
        s = G.run(self.root, NOW + dt.timedelta(days=1))
        for k in ("agent_id", "name", "group", "kind", "status", "reason", "ticket", "last_run", "last_result",
                  "inputs", "outputs", "metrics", "quality", "honesty"):
            self.assertIn(k, s)
        with open(os.path.join(self.root, "data", "growth", "history.jsonl"), encoding="utf-8") as f:
            self.assertEqual(len(f.read().strip().splitlines()), 2)
        with open(os.path.join(self.root, "data", "growth", "review.json"), encoding="utf-8") as f:
            self.assertEqual(json.load(f)["schema"], "g7.growth_review/v1")

    def test_an_answered_card_does_not_come_back(self):
        self.healthy()
        self.jsonl("data/inbox/replies.jsonl", [{"need_id": i, "at": iso(0.1), "text": "no", "done": True}
                                                for i in ("g7_growth_lead-review-copies", "g7_growth_lead-profile-links")])
        G.run(self.root, NOW)
        with open(os.path.join(self.root, "data", "needs", "g7_growth_lead.json"), encoding="utf-8") as f:
            self.assertEqual(json.load(f), [])

    def test_standing_asks_become_cards_and_bad_ones_are_refused(self):
        self.healthy()
        good = {"id": "g7_growth_lead-proof-check", "what": "Look at the printed proof", "where": "the proof copy",
                "why": "cover promise", "effort": "5 min", "kind": "approval"}
        self.put("data/growth/asks.json", [good, dict(good), "junk", {"id": "g6_other-x", **{k: "x" for k in ("what", "where", "why", "effort")}, "kind": "info"},
                                           {**good, "id": "g7_growth_lead-b", "kind": "spend-now"}, {**good, "id": "g7_growth_lead-c", "why": ""}])
        G.run(self.root, NOW)
        with open(os.path.join(self.root, "data", "needs", "g7_growth_lead.json"), encoding="utf-8") as f:
            cards = {c["id"]: c for c in json.load(f)}
        self.assertIn("g7_growth_lead-proof-check", cards)
        self.assertEqual(cards["g7_growth_lead-proof-check"]["check"], {"manual": True})
        self.assertEqual([i for i in cards if i.startswith("g7_growth_lead-") and i not in
                          ("g7_growth_lead-proof-check", "g7_growth_lead-review-copies", "g7_growth_lead-profile-links")], [])
        with open(os.path.join(self.root, "data", "growth", "review.json"), encoding="utf-8") as f:
            self.assertEqual(sum("refused" in n or "skipped" in n for n in json.load(f)["notes"]), 5)
        for bad in ("{{", "null", '{"id": 1}'):
            self.put("data/growth/asks.json", bad, raw=True)
            G.run(self.root, NOW)                                   # never crashes, never shows a half card

    def test_the_daily_runner_runs_it_last(self):
        import g7_daily
        self.assertEqual(g7_daily.STEPS[-1][0], "g7_growth_lead")
        self.healthy()
        os.makedirs(os.path.join(self.root, "data", "state"), exist_ok=True)
        lines = []
        g7_daily.run(__import__("pathlib").Path(self.root), lines.append)
        self.assertTrue(any(ln.strip().startswith("g7_growth_lead: exit 0") for ln in lines), lines)
        self.assertTrue(os.path.exists(os.path.join(self.root, "data", "state", "g7_growth_lead.json")))

    def test_registry_lists_it_under_the_task_that_runs_it(self):
        with open(os.path.join(REPO, "data", "supervisor", "registry.json"), encoding="utf-8") as f:
            t = json.load(f)["tasks"]["KDP G7 sales daily"]
        self.assertIn("g7_growth_lead", t["agents"])

    def test_cli_bad_date(self):
        self.assertEqual(G.main(["--root", self.root, "--today", "soon"]), 2)


if __name__ == "__main__":
    unittest.main()
