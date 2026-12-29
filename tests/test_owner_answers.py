"""AK-52: agents act on the owner's answers. Good input and deliberately broken input."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE / "tools" / "agents"))
import owner_answers as fa  # noqa: E402
import g0_desk_lead as dl  # noqa: E402


def item(i, **kw):
    return {"id": i, "what": f"do {i}", "where": "x", "why": "y", "when": "now", "effort": "1 min",
            "blocks": [], "ticket": "AK-1", "kind": "account", **kw}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        for d in ("data/inbox", "data/needs", "data/state"):
            (self.root / d).mkdir(parents=True)

    def tearDown(self):
        self.tmp.cleanup()

    def replies(self, *rows, raw=""):
        p = self.root / "data/inbox/replies.jsonl"
        p.write_text(raw + "".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")

    def needs(self, agent, items):
        (self.root / f"data/needs/{agent}.json").write_text(json.dumps(items), encoding="utf-8")
        (self.root / f"data/state/{agent}.json").write_text(json.dumps(
            {"agent_id": agent, "status": "WAITING", "reason": "waiting", "last_run": None}), encoding="utf-8")

    def read(self, rel):
        return json.loads((self.root / rel).read_text(encoding="utf-8"))


class Verdicts(unittest.TestCase):
    def test_meanings(self):
        V = fa.verdict
        self.assertEqual(V({"done": True, "text": ""}), "done")
        self.assertEqual(V({"done": True, "text": "Pick: option C"}), "done")
        self.assertEqual(V({"done": True, "text": "no need to replace for now"}), "no")
        self.assertEqual(V({"done": True, "text": "Change the title please"}), "change")
        self.assertEqual(V({"done": False, "text": "change: softer colours"}), "change")
        self.assertEqual(V({"done": False, "text": "I'll do it tomorrow"}), "note")
        self.assertIsNone(V({"done": False, "text": "  "}))
        self.assertIsNone(V(None))
        self.assertEqual(V({"done": False, "text": "[p1] Change: shorter hook"}), "change")
        self.assertEqual(V({"done": False, "text": "[p1] Approved"}), "note")   # one post never closes the ask
        # words that merely start like "no" are not a no
        self.assertEqual(V({"done": True, "text": "Notepad has the key now"}), "done")


class Settle(Base):
    def test_done_dropped_change_kept_unknown_ignored(self):
        self.needs("g9_x", [item("g9_x-a"), item("g9_x-b"), item("g9_x-c"), "junk", {"what": "no id"}])
        self.replies({"need_id": "g9_x-a", "at": "2026-11-08T10:00:00Z", "text": "", "done": True},
                     {"need_id": "g9_x-b", "at": "2026-11-08T10:00:00Z", "text": "Change: use the blue one", "done": True},
                     {"need_id": "ghost-item", "at": "2026-11-08T10:00:00Z", "text": "", "done": True})
        rep = fa.deliver_all(self.root, now="2026-11-09T00:00:00Z")
        left = self.read("data/needs/g9_x.json")
        ids = [x.get("id") for x in left if isinstance(x, dict)]
        self.assertNotIn("g9_x-a", ids)                      # acted on: gone -> dashboard "✓ acted on"
        self.assertIn("g9_x-b", ids)                          # change request stays open
        self.assertEqual(next(x for x in left if isinstance(x, dict) and x.get("id") == "g9_x-b")["answer"]["verdict"], "change")
        self.assertIn("g9_x-c", ids)                          # unanswered: untouched
        self.assertIn("junk", left)                           # broken items are never lost
        self.assertEqual(rep["orphans"], ["ghost-item"])      # unknown item: reported, not applied
        self.assertEqual(self.read("data/state/g9_x.json")["answers"]["acted_on"], 2)
        self.assertEqual(self.read("data/state/g9_x.json")["reason"], "waiting")  # agent text left to the agent

    def test_corrupt_lines_and_missing_file(self):
        self.needs("g9_x", [item("g9_x-a")])
        self.assertEqual(fa.load(self.root)["bad"], 0)        # no replies file at all
        self.replies({"need_id": "g9_x-a", "at": "t1", "text": "", "done": True},
                     raw='{not json\n["a list"]\n{"need_id": 5}\n\n')
        a = fa.load(self.root)
        self.assertEqual(a["bad"], 3)
        self.assertIn("g9_x-a", a["latest"])
        rep = fa.deliver_all(self.root)
        self.assertEqual(rep["bad_lines"], 3)
        self.assertEqual(self.read("data/needs/g9_x.json"), [])

    def test_corrupt_needs_and_state_files(self):
        (self.root / "data/needs/g9_bad.json").write_text("{oops", encoding="utf-8")
        (self.root / "data/needs/g9_dict.json").write_text('{"id": "x"}', encoding="utf-8")
        self.needs("g9_x", [item("g9_x-a")])
        (self.root / "data/state/g9_x.json").write_text("garbage", encoding="utf-8")
        self.replies({"need_id": "g9_x-a", "at": "t1", "text": "", "done": True})
        rep = fa.deliver_all(self.root)
        self.assertEqual(set(rep["unreadable"]), {"g9_bad", "g9_dict"})
        self.assertEqual((self.root / "data/needs/g9_bad.json").read_text(encoding="utf-8"), "{oops")  # untouched
        self.assertEqual((self.root / "data/state/g9_x.json").read_text(encoding="utf-8"), "garbage")  # not overwritten
        self.assertEqual(self.read("data/needs/g9_x.json"), [])

    def test_duplicates_latest_wins_and_reruns_are_idempotent(self):
        self.needs("g9_x", [item("g9_x-a"), item("g9_x-b")])
        self.replies(*[{"need_id": "g9_x-a", "at": f"2026-11-08T10:00:0{i}Z", "text": "", "done": True} for i in range(5)],
                     {"need_id": "g9_x-b", "at": "2026-11-08T10:00:00Z", "text": "", "done": True},
                     {"need_id": "g9_x-b", "at": "2026-11-08T11:00:00Z", "text": "actually not yet", "done": False})
        fa.deliver_all(self.root)
        fa.deliver_all(self.root)
        led = self.read("data/answers/acted.json")["acted"]
        self.assertEqual(sorted(k.split("@")[0] for k in led), ["g9_x-a", "g9_x-b"])   # one record each
        b = next(x for x in self.read("data/needs/g9_x.json") if x["id"] == "g9_x-b")
        self.assertEqual(b["answer"]["verdict"], "note")      # her later "not yet" reopened it

    def test_no_answer_resolves_decision(self):
        self.needs("g9_x", [item("g9_x-a", kind="decision")])
        self.replies({"need_id": "g9_x-a", "at": "t1", "text": "No, not now", "done": True})
        rep = fa.deliver_all(self.root)
        self.assertEqual(rep["agents"][0]["acted"][0]["verdict"], "no")
        self.assertEqual(self.read("data/needs/g9_x.json"), [])

    def test_checkable_fact(self):
        self.needs("g9_x", [item("g9_x-key", check={"env": ["SOME_KEY"]}),
                            item("g9_x-claim", check={"env": ["PINTEREST_SITE_VERIFY"]})])
        self.replies({"need_id": "g9_x-key", "at": "t1", "text": "", "done": True},
                     {"need_id": "g9_x-claim", "at": "t1", "text": "", "done": True})
        (self.root / ".env").write_text("SOME_KEY=\nPINTEREST_SITE_VERIFY=\n", encoding="utf-8")  # names, no values
        (self.root / "site").mkdir()
        (self.root / "site/books.json").write_text('{"pinterest_verify": "<paste>"}', encoding="utf-8")
        fa.deliver_all(self.root)
        left = {x["id"]: x for x in self.read("data/needs/g9_x.json")}
        self.assertEqual(left["g9_x-key"]["answer"]["verdict"], "unconfirmed")    # answered, fact not true
        self.assertEqual(left["g9_x-claim"]["answer"]["verdict"], "unconfirmed")  # placeholder is not a tag
        (self.root / ".env").write_text("SOME_KEY=abc\n", encoding="utf-8")
        (self.root / "site/books.json").write_text('{"pinterest_verify": "a285ae08a7cf60dfc6d4e7eae04af0dd"}', encoding="utf-8")
        fa.deliver_all(self.root)
        self.assertEqual(self.read("data/needs/g9_x.json"), [])
        verdicts = {a["need_id"]: a["verdict"] for a in self.read("data/answers/acted.json")["acted"].values()
                    if a["verdict"] != "unconfirmed"}
        self.assertEqual(verdicts, {"g9_x-key": "confirmed", "g9_x-claim": "confirmed"})


class PostReviews(Base):
    def test_gallery_answers(self):
        rows = [{"need_id": "w", "text": "[p1] Approved", "at": "1"},
                {"need_id": "w", "text": "[p2] Change: shorter", "at": "2"},
                {"need_id": "w", "text": "[p2] Approved", "at": "3"},      # she changed her mind: latest wins
                {"need_id": "w", "text": "[p3] Change: no emoji", "at": "4"},
                {"need_id": "other", "text": "[p9] Approved", "at": "5"},  # another ask: ignored
                {"need_id": "w", "text": "[broken Approved", "at": "6"}]
        rv = fa.post_reviews(rows, "w")
        self.assertEqual({k: v["ok"] for k, v in rv.items()}, {"p1": True, "p2": True, "p3": False})
        self.assertEqual(rv["p3"]["text"], "no emoji")
        rv = fa.post_reviews(rows + [{"need_id": "w", "text": "Approved the whole first week of drafts",
                                      "done": True, "at": "7"}], "w")
        self.assertTrue(rv["*"]["ok"])

    def test_content_writer_marks_posts(self):
        import g6_content_writer as cw
        self.replies({"need_id": cw.WEEK_NEED, "text": "[a] Approved", "at": "1"},
                     {"need_id": cw.WEEK_NEED, "text": "[b] Change: warmer", "at": "2"},
                     {"need_id": cw.WEEK_NEED, "text": "[zz] Approved", "at": "3"})  # unknown post: ignored
        posts = [{"post_id": "a"}, {"post_id": "b"}, {"post_id": "c"}]
        rv = cw.reviews(str(self.root), posts)
        self.assertEqual((rv["approved"], rv["changes"]), (1, 1))
        self.assertEqual([(p["review"] or {}).get("verdict") for p in posts], ["approved", "change", None])


class DeskLead(Base):
    def test_step_routes_and_dry_run_writes_nothing(self):
        self.needs("g9_x", [item("g9_x-a")])
        self.replies({"need_id": "g9_x-a", "at": "t1", "text": "", "done": True}, raw="junk\n")
        import datetime as dt
        now = dt.datetime(2026, 11, 9, tzinfo=dt.timezone.utc)
        r = dl.step_answers(self.root, now, True)
        self.assertEqual(r["acted"], 1)
        self.assertEqual(len(self.read("data/needs/g9_x.json")), 1)          # dry: untouched
        self.assertFalse((self.root / "data/answers/acted.json").exists())
        r = dl.step_answers(self.root, now, False)
        self.assertEqual(self.read("data/needs/g9_x.json"), [])
        md, problems = dl.summary_md(now, {"answers": r}, {})
        self.assertIn("handed to their agents: 1", md)
        self.assertTrue(any("unreadable line" in p for p in problems))


if __name__ == "__main__":
    unittest.main()
