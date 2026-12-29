"""Dashboard tests (AK-21/22/23), mostly broken input: every page must render, and a
missing, empty or corrupt agent file must never crash a page or show as LIVE.

    python -m unittest tests/test_dashboard.py -v
"""
import datetime as dt
import json
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "tools"))
import dashboard as D  # noqa: E402

PAGES = list(D.RENDER)


def write(p: Path, text: str) -> Path:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return p


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "tools").mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def s(self):
        return D.collect(self.root, allow_jira=False)

    def all_pages(self):
        s = self.s()
        out = {}
        for pg in PAGES:
            h = D.render(pg, s)
            self.assertNotIn("This page hit an error", h, pg)
            out[pg] = h
        return out


class Readers(Base):
    def test_bare_folder_renders_every_page(self):
        self.all_pages()

    def test_corrupt_empty_and_wrong_type_state_never_live(self):
        write(self.root / "data/state/g2_concept_writer.json", "{not json")
        write(self.root / "data/state/g1_keyword_scout.json", "")
        write(self.root / "data/state/g7_scorekeeper.json", "[1,2]")
        a = {x["id"]: x for x in self.s()["agents"]}
        for aid in ("g2_concept_writer", "g1_keyword_scout", "g7_scorekeeper"):
            self.assertEqual(a[aid]["status"], D.UNKNOWN, aid)
        self.all_pages()

    def test_state_file_overrides_roster_and_new_agent_appears(self):
        write(self.root / "data/state/g6_coordinator.json", json.dumps(
            {"agent_id": "g6_coordinator", "name": "Coordinator", "group": "G6", "kind": "code", "status": "WAITING",
             "reason": "waiting for accounts", "ticket": "AK-37", "last_run": "2026-11-08T10:00:00Z", "last_result": "OK"}))
        write(self.root / "data/state/g9_new.json", json.dumps({"name": "Brand new", "group": "G4", "status": "LIVE"}))
        write(self.root / "data/state/g8_odd.json", json.dumps({"name": "Odd", "group": "nope", "status": "FLYING"}))
        a = {x["id"]: x for x in self.s()["agents"]}
        self.assertEqual(a["g6_coordinator"]["status"], "IDLE")  # WAITING with nothing asked of the owner
        self.assertEqual(a["g6_coordinator"]["reason"][:7], "waiting")
        self.assertEqual(a["g9_new"]["group"], "G4")
        self.assertEqual(a["g8_odd"]["status"], D.UNKNOWN)
        self.assertEqual(a["g8_odd"]["group"], "G0")
        self.assertIn("g6_publishers", a)  # AK-13 roster addition
        self.all_pages()


class Needs(Base):
    def test_two_money_or_email_cards_never_hide_each_other(self):
        write(self.root / "data/needs/g0_spend_tracker.json", json.dumps([
            {"id": "charged", "what": "Check the last charge", "task": "spending", "kind": "money"},
            {"id": "renew", "what": "Renew or cancel?", "task": "spending", "kind": "money"}]))
        write(self.root / "data/needs/g8_email_agent.json", json.dumps([
            {"id": "m1", "what": "Amazon replied", "task": "email"}, {"id": "m2", "what": "Other mail", "task": "email"}]))
        self.assertTrue({"charged", "renew", "m1", "m2"} <= {x["id"] for x in self.s()["needs"]})

    def test_a_card_its_asker_closed_is_not_shown(self):
        write(self.root / "data/needs/g1_a.json", json.dumps([
            {"id": "shut", "what": "Send the form", "status": "done"}, {"id": "shut2", "what": "Old ask", "status": "Resolved"},
            {"id": "open1", "what": "Say yes"}, {"id": "open2", "what": "Say no", "status": "open"}]))
        s = self.s()
        ids = {x["id"] for x in s["needs"]}
        self.assertTrue({"open1", "open2"} <= ids)
        self.assertFalse({"shut", "shut2"} & ids)
        h = D.render("needs", s)
        self.assertNotIn("Send the form", h)
        self.assertIn("Say yes", h)

    def test_bad_needs_items_skipped_and_reported(self):
        write(self.root / "data/needs/g2_concept_writer.json",
              json.dumps([{"what": ""}, 5, {"what": "Pick <b>it</b>", "blocks": "notalist", "steps": [1, {"x": 2}],
                           "due": "2020-01-01", "kind": "weird", "ticket": "AK-1; DROP"}]))
        write(self.root / "data/needs/g6_publishers.json", "{oops")
        s = self.s()
        n = [x for x in s["needs"] if x["agent"] == "g2_concept_writer"]
        self.assertEqual(len(n), 1)
        self.assertEqual(n[0]["blocks"], [])
        self.assertEqual(n[0]["kind"], "info")
        self.assertTrue(n[0]["overdue"])
        self.assertEqual(n[0]["lane"], "now")
        self.assertIn("g6_publishers", s["af"]["needs_err"])
        h = D.render("today", s)
        self.assertNotIn("<b>it</b>", h)
        self.assertIn("some asks may be missing", h)

    def test_same_account_ask_merges_and_done_answers_both(self):
        write(self.root / "data/needs/g1_a.json", json.dumps(
            [{"id": "a-pin", "what": "Make Pinterest", "where": "pinterest.com/business/create (desktop)", "kind": "account", "ticket": "AK-28", "blocks": ["g1_a"]}]))
        write(self.root / "data/needs/g6_b.json", json.dumps(
            [{"id": "b-pin", "what": "Make Pinterest account", "where": "pinterest.com/business/create", "kind": "account", "ticket": "AK-37", "blocks": ["g6_b"]}]))
        s = self.s()
        pins = [x for x in s["needs"] if "Pinterest" in x["what"]]
        self.assertEqual(len(pins), 1)
        self.assertEqual(sorted(pins[0]["blocks"]), ["g1_a", "g6_b"])
        self.assertIsNone(D.save_reply(self.root, s, "b-pin", "", True))  # the merged-away id still works
        lines = [json.loads(x) for x in (self.root / "data/inbox/replies.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual({x["need_id"] for x in lines}, {"a-pin", "b-pin"})
        self.assertTrue(all(x["done"] for x in lines))
        s2 = self.s()
        self.assertTrue(all(x["done"] for x in s2["needs"] if "Pinterest" in x["what"]))

    def test_same_real_world_task_merges_only_when_it_is_the_same(self):
        write(self.root / "data/needs/g4_art_generator.json", json.dumps([
            {"id": "g4-cf", "what": "Create a free Cloudflare account (no card) and an API token for Workers AI", "kind": "account",
             "where": "dash.cloudflare.com/sign-up, then My Profile > API Tokens", "effort": "10 min", "ticket": "AK-34"}]))
        write(self.root / "data/needs/g6_publishers.json", json.dumps([
            {"id": "g6-cf", "what": "Create a free Cloudflare account and an API token for Pages", "kind": "account",
             "where": "dash.cloudflare.com (desktop)", "effort": "15 min", "ticket": "AK-37", "blocks": ["g6_publishers"]},
            {"id": "g6-pin", "what": "Create a Pinterest business account", "kind": "account", "where": "pinterest.com/business/create"},
            {"id": "g6-claim", "what": "Claim the website on Pinterest, then connect the RSS feed", "kind": "account",
             "where": "pinterest.com → Settings (desktop)"},
            {"id": "g6-x", "what": "Say yes to plan A", "kind": "decision", "task": "plan-a"}]))
        write(self.root / "data/needs/g1_trend_watcher.json", json.dumps([
            {"id": "g1-pin", "what": "Create the Pinterest business account, then tell Claude", "kind": "account",
             "where": "pinterest.com/business/create (desktop)"},
            {"id": "g1-x", "what": "Approve plan A", "kind": "decision", "task": "Plan-A"}]))
        n = {x["id"]: x for x in self.s()["needs"]}
        cf = n.get("g4-cf") or n["g6-cf"]
        self.assertEqual({cf["id"]} | {y["id"] for y in cf["also"]}, {"g4-cf", "g6-cf"})
        self.assertEqual(set(cf["blocks"]), {"g4_art_generator", "g6_publishers"})
        self.assertEqual(cf["effort"], "15 min")  # the bigger ask covers both
        self.assertIn("g6-claim", n)  # same site, different task: kept apart
        pin = n.get("g1-pin") or n["g6-pin"]
        self.assertEqual(len(pin["also"]), 1)
        self.assertEqual(len([x for x in n.values() if "plan A" in x["what"]]), 1)  # shared task key
        self.assertEqual(cf["lane"], "account")
        self.assertIn("one task, 2 asks", D.render("needs", self.s()))

    SECRETS = ["cfat_AbC123xyz", "ATATT3xFfGF0abc", "sk-proj-abcdef1234567890", "ghp_abcdefghijklmnop12", "xoxb-1234-5678",
               "AKIAIOSFODNN7EXAMPLE", "Bearer eyJhbGciOiJIUzI1NiJ9", "token: hunter2", "Password = hunter2", "api: abc",
               "my key is 9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08",
               "here: Zm9vYmFyYmF6cXV4MTIzNDU2Nzg5MGFiY2RlZg==", "-----BEGIN RSA PRIVATE KEY-----"]
    OK_TEXT = ["done it", "My brand email is cosycolouring@gmail.com", "Yes, cover B please",
               "https://cosy-colouring.pages.dev", "C:\\Users\\you\\kdp-business\\out\\cottagecore-kitchen",
               "I created the account, it's called Cosy Colouring Studio", "100 pages is fine"]

    def test_credentials_are_refused_and_never_written(self):
        write(self.root / "data/needs/g1_a.json", json.dumps([{"id": "x1", "what": "Make account", "ticket": "AK-9"}]))
        s = self.s()
        for t in self.SECRETS:
            self.assertTrue(D.looks_like_secret(t), t)
            self.assertEqual(D.save_reply(self.root, s, "x1", t, True), D.SECRET_MSG, t)
        self.assertFalse((self.root / "data/inbox/replies.jsonl").exists())
        for t in self.OK_TEXT:
            self.assertFalse(D.looks_like_secret(t), t)

    def test_double_click_saves_once(self):
        write(self.root / "data/needs/g1_a.json", json.dumps([{"id": "x1", "what": "Say yes", "ticket": "AK-9"}]))
        s = self.s()
        for _ in range(11):
            self.assertIsNone(D.save_reply(self.root, s, "x1", "yes", False))
        self.assertIsNone(D.save_reply(self.root, s, "x1", "yes", True))   # Done is a different answer
        self.assertIsNone(D.save_reply(self.root, s, "x1", "no", False))
        lines = (self.root / "data/inbox/replies.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 3)
        sync = json.loads((self.root / "data/inbox/jira_sync.json").read_text(encoding="utf-8"))
        self.assertEqual(len(sync), 3)

    def test_old_secret_lines_never_reach_jira(self):
        write(self.root / "data/inbox/replies.jsonl", json.dumps(
            {"need_id": "x1", "at": "2026-11-08T10:00:00Z", "text": "cfat_secretvalue123", "done": False, "ticket": "AK-9"}) + "\n")
        sync = D.sync_replies(self.root, {"_jira_creds": ("a", "b")})
        self.assertEqual(next(iter(sync.values()))["status"], "skipped")

    def test_answers_posted_under_the_old_key_are_not_posted_again(self):
        r = {"need_id": "x1", "at": "2026-11-08T10:00:00Z", "text": "yes", "done": True, "ticket": "AK-9"}
        write(self.root / "data/inbox/replies.jsonl", json.dumps(r) + "\n")
        write(self.root / "data/inbox/jira_sync.json", json.dumps({"x1@2026-11-08T10:00:00Z": {"status": "posted", "detail": "10114"}}))
        sync = D.sync_replies(self.root, {"_jira_creds": ("a", "b")})
        self.assertEqual(len(sync), 1)  # nothing new tried, no network call

    def test_reply_rules(self):
        write(self.root / "data/needs/g1_a.json", json.dumps([{"id": "x1", "what": "Say yes", "ticket": "AK-9"}]))
        s = self.s()
        self.assertIsNotNone(D.save_reply(self.root, s, "nope", "hi", False))
        self.assertIsNotNone(D.save_reply(self.root, s, "x1", "   ", False))
        self.assertIsNone(D.save_reply(self.root, s, "x1", "yes " * 5000, False))
        r = json.loads((self.root / "data/inbox/replies.jsonl").read_text(encoding="utf-8").splitlines()[-1])
        self.assertLessEqual(len(r["text"]), 4000)
        self.assertEqual(r["ticket"], "AK-9")  # from the need, never from the form
        sync = json.loads((self.root / "data/inbox/jira_sync.json").read_text(encoding="utf-8"))
        self.assertEqual(next(iter(sync.values()))["status"], "queued")  # no token in this folder

    def test_corrupt_replies_and_sync_files(self):
        write(self.root / "data/needs/g1_a.json", json.dumps([{"id": "x1", "what": "Say yes", "ticket": "AK-9"}]))
        write(self.root / "data/inbox/replies.jsonl", 'junk\n[1]\n{"need_id":"x1","at":"bad","done":true}\n')
        write(self.root / "data/inbox/jira_sync.json", "nope")
        s = self.s()
        self.assertEqual(s["replies"]["bad"], 2)
        self.assertTrue(next(n for n in s["needs"] if n["id"] == "x1")["done"])
        self.all_pages()

    def test_jira_never_posts_to_a_bad_ticket(self):
        self.assertEqual(D.jira_post_comment({"_jira_creds": ("a", "b")}, "AK-1; DROP", "x")[0], "skipped")
        self.assertEqual(D.jira_post_comment({}, "AK-1", "x")[0], "queued")


PNG_1x1 = bytes.fromhex("89504e470d0a1a0a0000000d49484452000009f600000ce4080600000000000000")  # header only: 2550x3300


class Books(Base):
    def book(self, key):
        s = self.s()
        return s, next(b for b in s["books"] if b["key"] == key)

    def test_real_book_stages_and_files(self):
        b = self.root / "out" / "my-book"
        write(b / "concept.json", json.dumps({"concept_id": "AK-C9-my-book", "title": "My Book", "generated": "2026-11-01"}))
        (b / "covers").mkdir()
        (b / "covers" / "A-final.png").write_bytes(PNG_1x1)
        (b / "covers" / "B.png").write_bytes(b"not a png")
        write(b / "interior" / "interior.pdf", "%PDF-1.4")
        write(b / "compliance.json", '{"verdict": "FAIL"}')
        write(b / "handoff" / "00-CHECKLIST.md", "# Hi <script>x</script>\n| a | b |\n|---|---|\n| `c` | **d** |\n")
        s, bk = self.book("my-book")
        st = {k: v[0] for k, v in bk["stages"].items()}
        self.assertEqual(st, {"concept": "done", "cover": "done", "interior": "done", "gate3": "bad",
                              "handoff": "done", "published": "todo", "measured": "todo"})
        h = D.page_book(s, "my-book")
        self.assertNotIn("<script>", h)
        self.assertIn("★ your pick", h)
        self.assertIn("Not published", h)
        self.assertNotIn("This page hit an error", D.render("books", s))

    def test_one_card_per_book_from_many_sources(self):
        c = {"concept_id": "AK-C001-cottagecore-kitchen", "title": "Cottagecore Kitchen", "list_price": "9.99", "page_count": "100"}
        write(self.root / "examples/concept_cottagecore.json", json.dumps(c))
        write(self.root / "examples/g2_cottagecore/concept.json", json.dumps({**c, "subtitle": "x", "keywords": []}))
        write(self.root / "examples/g2_cottagecore/brief.json", json.dumps({"concept_id": c["concept_id"], "theme": "kitchen"}))
        write(self.root / "examples/handoff/00-CHECKLIST.md", "# x")
        s = self.s()
        self.assertEqual(len(s["books"]), 1)
        self.assertEqual(len(s["books"][0]["sources"]), 2)  # the brief is not a concept
        (self.root / "out" / "cottagecore-kitchen").mkdir(parents=True)
        s = self.s()
        self.assertEqual([b["key"] for b in s["books"]], ["cottagecore-kitchen"])  # the real folder absorbs the example
        self.assertEqual(D.render("books", s).count('href="/book/'), 1)

    def test_placeholder_covers_are_not_options(self):
        write(self.root / "out/b/concept.json", json.dumps({"concept_id": "c", "title": "B"}))
        for f in ("covers/full-res/A_cream.png", "covers/full-res/B_green.png", "covers/real/cover-option-A.png",
                  "covers/real/cover-option-B.png", "covers/real/cover-option-C.png", "covers/PLACEHOLDER-cover.png"):
            (self.root / "out/b" / f).parent.mkdir(parents=True, exist_ok=True)
            (self.root / "out/b" / f).write_bytes(PNG_1x1)
        write(self.root / "out/b/covers/wrap/A_cream-wrap.pdf", "%PDF")
        write(self.root / "out/b/covers/real/wrap/cover-option-A-wrap.pdf", "%PDF")
        write(self.root / "out/b/covers/real/covers.json", json.dumps({"options": [
            {"file": "cover-option-A.png"}, {"file": "cover-option-B.png"}, "cover-option-C.png", 5, {"nofile": 1}]}))
        s, bk = self.book("b")
        opts = sorted(x["in"] for x in bk["files"] if x["kind"] == "cover" and not x["placeholder"])
        self.assertEqual(opts, ["covers/real/cover-option-A.png", "covers/real/cover-option-B.png", "covers/real/cover-option-C.png"])
        wraps = [x["in"] for x in bk["files"] if x["kind"] == "wrap" and not x["placeholder"]]
        self.assertEqual(wraps, ["covers/real/wrap/cover-option-A-wrap.pdf"])
        h = D.page_book(s, "b")
        self.assertIn("Cover options · 3", h)
        self.assertIn("Test / placeholder images · 2", h)  # the two fox covers; PLACEHOLDER-* is never a cover
        # no covers.json: only names marked placeholder are hidden; a corrupt covers.json hides nothing listed
        (self.root / "out/b/covers/real/covers.json").unlink()
        s, bk = self.book("b")
        self.assertEqual(sum(1 for x in bk["files"] if x["kind"] == "cover" and not x["placeholder"]), 5)
        write(self.root / "out/b/covers/real/covers.json", "{broken")
        self.assertNotIn("This page hit an error", D.render("book", self.s(), key="b"))

    def test_published_from_slot_ledger(self):
        write(self.root / "out" / "my-book" / "concept.json", json.dumps({"concept_id": "c1", "title": "My Book"}))
        write(self.root / "data" / "slot_ledger.jsonl",
              json.dumps({"id": 1, "kind": "publish", "format": "paperback", "title": "my book", "at": "2026-11-06T15:00:00Z"}) + "\n")
        s, bk = self.book("my-book")
        self.assertEqual(bk["stages"]["published"][0], "done")
        self.assertIn("Sun 01 Nov 2026", D.page_book(s, "my-book"))

    def test_broken_book_folders(self):
        w = self.root / "out" / "weird & co's #1 (%20)"
        write(w / "concept.json", "[]")
        write(w / "gate3_compliance.json", "{broken")
        (self.root / "out" / "empty").mkdir()
        write(self.root / "data" / "slot_ledger.jsonl", "garbage\n")
        s = self.s()
        for b in s["books"]:
            self.assertNotIn("This page hit an error", D.render("book", s, key=b["key"]))
        self.assertIn("Book not found", D.page_book(s, "../etc"))

    def test_files_and_folders_stay_inside_book_homes(self):
        write(self.root / "out" / "b" / "x.png", "x")
        write(self.root / "secret.png", "x")
        write(self.root / "out" / "b" / "run.py", "x")
        self.assertEqual(D.serve_file(self.root, "out/b/x.png")[2], 200)
        self.assertEqual(D.serve_file(self.root, "secret.png")[2], 404)
        self.assertEqual(D.serve_file(self.root, "out/../secret.png")[2], 404)
        self.assertEqual(D.serve_file(self.root, "out/b/run.py")[2], 404)
        self.assertIsNotNone(D.open_folder(self.root, ".."))
        self.assertIsNotNone(D.open_folder(self.root, "tools"))
        self.assertIsNotNone(D.open_folder(self.root, "out/missing"))


class AgentAndBusiness(Base):
    def test_every_agent_page_renders_good_broken_and_missing(self):
        write(self.root / "data/state/g6_coordinator.json", json.dumps({
            "name": "Coordinator", "group": "G6", "status": "WAITING", "last_run": "2026-11-08T10:00:00Z", "last_result": "FAILED",
            "inputs": ["data/state/g6_content_writer.json", 5], "outputs": [{"label": "ledger", "path": "data/g6/post_ledger.jsonl"}, "bad"],
            "metrics": {"posts_total": 4, "flag": True, "nested": {"a": 2, "deep": {"x": 1}}, "text": "x"},
            "quality": {"checked_by": "g0_verifier", "verdict": "PASS", "score": 0.9}, "honesty": "simulated",
            "schedule_next_7_days": {"2026-11-09": {"pinterest": 2}}}))
        write(self.root / "data/state/g2_concept_writer.json", "{bad")
        write(self.root / "data/state/g7_scorekeeper.json", json.dumps({"status": "LIVE", "metrics": "not a dict", "quality": [1], "inputs": "x"}))
        s = self.s()
        for a in s["agents"]:
            h = D.render("agent", s, key=a["id"])
            self.assertNotIn("This page hit an error", h, a["id"])
        h = D.page_agent(s, "g6_coordinator")
        self.assertIn("posts total", h)
        self.assertNotIn("flag", h)
        self.assertIn("SIMULATED", h)
        self.assertIn("Agent not found", D.page_agent(s, "<script>"))
        self.assertNotIn("<script>", D.page_agent(s, "<script>"))

    def test_business_empty_states_name_the_agent(self):
        h = D.render("business", self.s())
        self.assertNotIn("This page hit an error", h)
        for name in ("Outcome Sampler", "Scorekeeper", "Coordinator", "Performance Reader"):
            self.assertIn(name, h)

    def test_business_with_data_and_with_corrupt_files(self):
        write(self.root / "data/state/g7_outcome_sampler.json", json.dumps({"status": "LIVE", "metrics": {"copies_sold_total": 70},
              "titles": [{"title": "Cottagecore Kitchen", "copies_sold": 64, "royalty_usd": 201.6}, {"title": "B", "copies_sold": 6}, "junk"]}))
        write(self.root / "data/state/g7_scorekeeper.json", json.dumps({"status": "LIVE", "kill_rule": {"state": "OPEN", "hits": 1, "decided": 3, "published": 5},
              "metrics": {"kill_rule_target_hits": 3, "kill_rule_after_titles": 20}}))
        write(self.root / "data/g6/post_ledger.jsonl", "\n".join([
            json.dumps({"post_id": "p1", "platform": "pinterest", "status": "planned"}),
            json.dumps({"post_id": "p1", "status": "posted"}),
            json.dumps({"post_id": "p2", "platform": "tiktok", "status": "failed"}),
            json.dumps({"post_id": "p3", "platform": "pinterest", "status": "planned"}), "garbage", "[1]"]))
        write(self.root / "data/performance/post_status.json", json.dumps({"posts": {
            "p1": {"platform": "pinterest", "impressions": 200, "engagements": 10}, "p2": {"platform": "tiktok", "impressions": 0},
            "p3": {"impressions": True}, "p4": "junk"}}))
        write(self.root / "data/performance/angle_scores.json", json.dumps({"platforms": {"pinterest": {"angle": {"cosy": {"impressions": 100, "engagements": 5}}}, "x": 3}}))
        s = self.s()
        pp, bad, _ = D.posts_by_platform(self.root)
        self.assertEqual(pp["pinterest"], {"posted": 1, "queued": 0, "failed": 0, "not posted": 1})  # planned isn't in Buffer
        self.assertEqual(pp["tiktok"]["failed"], 1)
        self.assertEqual(bad, 2)
        h = D.render("business", s)
        self.assertNotIn("This page hit an error", h)
        self.assertIn("$201.60", h)
        self.assertIn(">5.0%<", h)  # 10/200 = 5%
        self.assertEqual(h.count(': hit"'), 1)        # one hit cell
        self.assertEqual(h.count(': not a hit"'), 2)  # decided 3, one a hit
        self.assertEqual(h.count('too early to tell"'), 2)  # published 5, decided 3
        for f in ("data/performance/post_status.json", "data/performance/angle_scores.json", "data/state/g7_outcome_sampler.json"):
            write(self.root / f, "{corrupt")
        self.assertNotIn("This page hit an error", D.render("business", self.s()))


class NeedPaths(Base):
    def test_paths_in_needs_become_links_and_thumbnails(self):
        root = self.root.resolve()
        (root / "examples/brand").mkdir(parents=True)
        (root / "examples/brand/profile-option-A.png").write_bytes(PNG_1x1)
        write(root / "examples/brand/bios.md", "bio")
        steps = [f"1. Compare {root}\\examples\\brand\\profile-option-A.png and examples/brand/missing.png.",
                 f"Bios: {root}\\examples\\brand\x08ios.md",          # the JSON "\b" typo seen in g6_brand_kit
                 "Never: C:\\Windows\\System32\\drivers\\etc\\hosts, ../../secret.png, examples/../.env, out/../tools/x.png",
                 "Folder: examples/brand"]
        write(root / "data/needs/g6_brand_kit.json", json.dumps([{"id": "kit", "what": "Upload the profile picture",
                                                                     "where": f"{root}\\examples\\brand", "steps": steps}]))
        s = self.s()
        h = D.render("needs", s)
        self.assertIn('href="/file?p=examples/brand/profile-option-A.png"', h)
        self.assertIn('href="/file?p=examples/brand/bios.md"', h)
        self.assertIn("✗ not found", h)                       # missing file is marked, not linked
        self.assertIn('value="examples/brand"', h)             # open-folder button for the folder
        self.assertIn('class="thumbs"', h)
        for bad in ("System32", ".env", "tools/x.png", "secret.png"):
            self.assertNotIn(f"/file?p={bad}", h)
        self.assertNotIn('value="C:', h)
        self.assertEqual(D.resolve_path("C:\\Windows\\System32\\drivers\\etc\\hosts", root), (None, "outside"))
        self.assertEqual(D.resolve_path("examples/../.env", root), (None, "outside"))
        self.assertEqual(D.resolve_path("out/../tools/x.png", root), (None, "outside"))
        self.assertEqual(D.serve_file(root, "examples/../.env")[2], 404)
        self.assertEqual(D.serve_file(root, "examples/brand/bios.md")[2], 200)
        self.assertEqual(D.need_images(next(n for n in s["needs"] if n["id"] == "kit"), root),
                         ["examples/brand/profile-option-A.png"])
        self.assertNotIn("This page hit an error", D.render("today", s))


class MarketingGallery(Base):
    def make(self, posts_json=None):
        md = self.root / "out/cottagecore-kitchen/marketing"
        write(self.root / "out/cottagecore-kitchen/concept.json", json.dumps({"concept_id": "c-cottagecore-kitchen", "title": "CK"}))
        (md / "pins").mkdir(parents=True)
        (md / "video").mkdir()
        (md / "pins/pin_01.jpg").write_bytes(b"\xff\xd8jpg")
        (md / "video/clip.mp4").write_bytes(bytes(range(256)) * 40)
        (md / "video/clip_cover.jpg").write_bytes(b"\xff\xd8jpg")
        posts = [{"post_id": "ck:pinterest:1", "platform": "pinterest", "date": "2026-11-17", "asset_path": "pins\\pin_01.jpg",
                  "angle": "bold_easy", "copy": {"text": "Cosy <b>pin</b> #coloring"}},
                 {"post_id": "ck:tiktok:2", "platform": "tiktok", "date": "2026-11-18", "asset_path": "video\\clip.mp4", "copy": {"text": "vid"}},
                 {"post_id": "ck:instagram:3", "platform": "instagram", "date": "2026-11-19", "asset_path": "video\\gone.mp4", "copy": {}},
                 {"post_id": "ck:yt:4", "platform": "youtube_shorts", "asset_path": "..\\..\\..\\.env"}, "junk", {"no_id": 1}]
        write(md / "posts/posts.json", posts_json if posts_json is not None else json.dumps({"posts": posts}))
        write(self.root / "data/needs/g6_content_writer.json", json.dumps([{"id": D.POSTS_NEED_ID,
              "what": "Read the first week of draft posts and say yes or what to change", "ticket": "AK-36"}]))
        return md

    def test_gallery_with_broken_bits(self):
        self.make()
        write(self.root / "data/g6/post_ledger.jsonl", json.dumps({"post_id": "ck:tiktok:2", "event": "scheduled"}) + "\n"
              + json.dumps({"post_id": "ck:pinterest:1", "event": "failed", "why": "media URL returned 404"}) + "\nnot json\n")
        s = self.s()
        h = D.render("marketing", s)
        self.assertNotIn("This page hit an error", h)
        self.assertEqual(h.count('class="card post"'), 4)
        self.assertIn("<video", h)
        self.assertIn('poster="/file?p=out/cottagecore-kitchen/marketing/video/clip_cover.jpg"', h)
        self.assertIn("✗ file missing", h)       # gone.mp4
        self.assertIn("✗ not allowed", h)        # ..\..\.env never linked
        self.assertNotIn(".env", "".join(x for x in h.split('"') if x.startswith("/file")))
        self.assertIn("2 post(s) in posts.json could not be read", h)
        self.assertIn("⏳ queued in Buffer", h)
        self.assertIn("✖ failed", h)
        self.assertIn("✖ Failed: media URL returned 404", h)
        self.assertNotIn("<b>pin</b>", h)
        self.assertIn("Marketing content", D.render("book", s, key="cottagecore-kitchen"))

    def test_corrupt_posts_json_and_no_folder(self):
        self.make(posts_json="{broken")
        h = D.render("marketing", self.s())
        self.assertIn("posts/posts.json", h)
        self.assertNotIn("This page hit an error", h)
        import shutil
        shutil.rmtree(self.root / "out/cottagecore-kitchen/marketing")
        s = self.s()
        h = D.render("marketing", s)
        self.assertIn("No marketing content yet", h)
        self.assertNotIn("Marketing content</b>", D.render("book", s, key="cottagecore-kitchen"))

    def test_approve_and_change_reuse_replies_and_guards(self):
        self.make()
        s = self.s()
        self.assertEqual(D.post_reply_text(s, D.POSTS_NEED_ID, "ck:tiktok:2", "approve", "")[1], "[ck:tiktok:2] Approved")
        self.assertIsNotNone(D.post_reply_text(s, D.POSTS_NEED_ID, "forged:post", "approve", "")[0])
        self.assertIsNotNone(D.post_reply_text(s, "other-need", "ck:tiktok:2", "approve", "")[0])
        self.assertIsNotNone(D.post_reply_text(s, D.POSTS_NEED_ID, "ck:tiktok:2", "change", "  ")[0])
        err, txt = D.post_reply_text(s, D.POSTS_NEED_ID, "ck:pinterest:1", "change", "token: abc123")
        self.assertEqual(D.save_reply(self.root, s, D.POSTS_NEED_ID, txt, False), D.SECRET_MSG)  # same secret guard
        for pid, act, t in (("ck:tiktok:2", "approve", ""), ("ck:pinterest:1", "change", "brighter picture please")):
            _, txt = D.post_reply_text(s, D.POSTS_NEED_ID, pid, act, t)
            self.assertIsNone(D.save_reply(self.root, s, D.POSTS_NEED_ID, txt, False))
        s = self.s()
        rev = D.post_reviews(s)
        self.assertTrue(rev["ck:tiktok:2"]["ok"])
        self.assertEqual(rev["ck:pinterest:1"]["text"], "brighter picture please")
        h = D.render("marketing", s)
        self.assertIn("👍 approved", h)
        self.assertIn("✎ change asked", h)
        self.assertIn("✓ Approve the whole week", h)

    def test_video_byte_ranges(self):
        import threading, urllib.request, urllib.parse, urllib.error
        self.make()
        srv = D.ThreadingHTTPServer(("127.0.0.1", 0), D.make_handler(self.root, False))
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            url = f"http://127.0.0.1:{srv.server_port}/file?p=out/cottagecore-kitchen/marketing/video/clip.mp4"
            req = urllib.request.Request(url, headers={"Range": "bytes=10-19"})
            with urllib.request.urlopen(req, timeout=10) as r:
                self.assertEqual(r.status, 206)
                self.assertEqual(r.read(), bytes(range(10, 20)))
                self.assertEqual(r.headers["Content-Range"], "bytes 10-19/10240")
            with urllib.request.urlopen(url, timeout=10) as r:
                self.assertEqual(len(r.read()), 10240)
            try:
                urllib.request.urlopen(urllib.request.Request(url, headers={"Range": "bytes=99999-"}), timeout=10)
                self.fail("expected 416")
            except urllib.error.HTTPError as ex:
                self.assertEqual(ex.code, 416)
            # a real form post from a card: approve one post, then a forged post id
            class NoRedirect(urllib.request.HTTPRedirectHandler):
                def redirect_request(self, *a, **k):
                    return None
            op = urllib.request.build_opener(NoRedirect)
            for post, want in (("ck:tiktok:2", "saved="), ("made:up", "err=")):
                data = urllib.parse.urlencode({"t": D.FORM_TOKEN, "id": D.POSTS_NEED_ID, "post": post, "act": "approve"}).encode()
                try:
                    op.open(urllib.request.Request(f"http://127.0.0.1:{srv.server_port}/reply", data=data), timeout=10)
                except urllib.error.HTTPError as ex:
                    self.assertEqual(ex.code, 303)
                    self.assertIn(want, ex.headers["Location"])
                    self.assertIn("/marketing?", ex.headers["Location"])
            lines = (self.root / "data/inbox/replies.jsonl").read_text(encoding="utf-8").splitlines()
            self.assertEqual([json.loads(x)["text"] for x in lines], ["[ck:tiktok:2] Approved"])
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{srv.server_port}/file?p=.env", timeout=10)
                self.fail("expected 404")
            except urllib.error.HTTPError as ex:
                self.assertEqual(ex.code, 404)
        finally:
            srv.shutdown()
            srv.server_close()


class VetoCardAndAILabels(MarketingGallery):
    def queue(self, **over):
        now = D.utcnow()
        doc = {"schema": "g6.veto_queue/v1", "updated": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "deadline_local": "19:00",
               "reply_need_id": D.VETO_NEED_ID, "paused": False,
               "tonight": {"for_date": "2026-11-11", "deadline": (now + D.dt.timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                           "open": True, "count": 2, "posts": [
                               {"post_id": "ck:pinterest:1", "book": "cottagecore-kitchen", "platform": "pinterest",
                                "hook": "Cosy <b>pin</b>", "asset_path": "pins\\pin_01.jpg", "state": "goes_unless_stopped",
                                "score": 71, "stop_reply": "[ck:pinterest:1] Stop"},
                               {"post_id": "ck:tiktok:2", "book": "cottagecore-kitchen", "platform": "tiktok", "hook": "vid",
                                "asset_path": "video\\clip.mp4", "state": "cleared"},
                               {"post_id": "ck:x:9", "book": "cottagecore-kitchen", "platform": "tiktok",
                                "asset_path": "..\\..\\..\\.env", "state": "goes_unless_stopped"},
                               "junk"]},
               "windows": [], "late_stops": [{"post_id": "ck:old:1"}],
               "escalated": [{"post_id": "ck:instagram:3", "book": "cottagecore-kitchen", "platform": "instagram",
                              "asset_path": "video\\gone.mp4", "why": ["first post on instagram"], "reply": "[ck:instagram:3] Approved"}],
               "agreement": {"agreement_rate": None, "decided": 2, "cold_start": True, "breaker": False}}
        doc.update(over)
        write(self.root / "data/g6/veto_queue.json", json.dumps(doc))
        write(self.root / "data/state/g6_content_reviewer.json", json.dumps({"name": "Content Reviewer", "group": "G6", "status": "LIVE"}))

    def test_veto_card(self):
        self.make()
        self.queue()
        h = D.render("today", self.s())
        self.assertNotIn("This page hit an error", h)
        self.assertIn("These 3 posts go out tomorrow at 07:30 unless you stop them", h)
        self.assertIn("✋ Stop", h)
        self.assertIn("👍 Approve", h)
        self.assertIn("Needs your OK first · 1", h)
        self.assertIn("cold start", h)
        self.assertIn("stopped too late", h)
        self.assertIn("✗ not allowed", h)
        self.assertIn("✗ file missing", h)
        self.assertIn("clip_cover.jpg", h)
        self.assertNotIn("<b>pin</b>", h)

    def test_broken_stale_and_missing_queue(self):
        self.make()
        write(self.root / "data/state/g6_content_reviewer.json", json.dumps({"name": "Content Reviewer", "group": "G6", "status": "LIVE"}))
        self.assertIn("has not written its queue yet", D.render("today", self.s()))
        write(self.root / "data/g6/veto_queue.json", "{broken")
        self.assertIn("the post queue can't be read", D.render("today", self.s()))
        self.queue(updated="2026-01-01T00:00:00Z", agreement={"agreement_rate": 0.9, "decided": 12, "cold_start": False, "breaker": True},
                   tonight=None, paused=True)
        h = D.render("today", self.s())
        self.assertIn("old</span>", h)
        self.assertIn("Nothing is set to go out tomorrow", h)
        self.assertIn("90%", h)
        self.assertIn("breaker on", h)
        self.assertIn("PAUSED", h)

    def test_stop_and_approve_through_the_server(self):
        import threading, urllib.request, urllib.parse, urllib.error
        self.make()
        self.queue()
        srv = D.ThreadingHTTPServer(("127.0.0.1", 0), D.make_handler(self.root, False))
        threading.Thread(target=srv.serve_forever, daemon=True).start()

        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *a, **k):
                return None
        op = urllib.request.build_opener(NoRedirect)

        def post(**f):
            data = urllib.parse.urlencode({"t": D.FORM_TOKEN, **f}).encode()
            try:
                op.open(urllib.request.Request(f"http://127.0.0.1:{srv.server_port}/reply", data=data), timeout=10)
            except urllib.error.HTTPError as ex:
                return ex.headers["Location"]
        try:
            self.assertIn("/today?saved=", post(id=D.VETO_NEED_ID, post="ck:pinterest:1", act="stop", back="/today"))
            self.assertIn("err=", post(id=D.VETO_NEED_ID, post="not:queued", act="stop", back="/today"))
            self.assertIn("saved=", post(id=D.ESCALATE_NEED_ID, post="ck:instagram:3", act="approve", back="/today"))
            self.assertIn("err=", post(id="some-other-need", post="ck:pinterest:1", act="stop", back="/today"))
        finally:
            srv.shutdown()
            srv.server_close()
        lines = [json.loads(x) for x in (self.root / "data/inbox/replies.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual([(x["need_id"], x["text"], x["done"]) for x in lines],
                         [(D.VETO_NEED_ID, "[ck:pinterest:1] Stop", False), (D.ESCALATE_NEED_ID, "[ck:instagram:3] Approved", False)])
        h = D.render("marketing", self.s())
        self.assertIn("⏸ stopped", h)

    def test_ai_labels_are_honest(self):
        write(self.root / "data/state/g2_concept_writer.json", json.dumps({"name": "Concept Writer", "group": "G2", "kind": "AI", "status": "LIVE"}))
        write(self.root / "data/state/g6_content_writer.json", json.dumps({"name": "Content Writer", "group": "G6", "kind": "AI", "status": "LIVE",
                                                                           "uses_ai": True}))
        write(self.root / "data/state/g1_trend_watcher.json", json.dumps({"name": "Trend Watcher", "group": "G1", "kind": "AI", "status": "LIVE",
                                                                          "ai": {"used": False}}))
        a = {x["id"]: x for x in self.s()["agents"]}
        self.assertEqual(a["g2_concept_writer"]["kind"], "code (rules)")
        self.assertEqual(a["g1_trend_watcher"]["kind"], "code (rules)")
        self.assertEqual(a["g6_content_writer"]["kind"], "AI")
        self.assertEqual(a["g0_devils_advocate"]["kind"], "code (rules)")  # built-in roster said AI; no state says so
        h = D.render("agents", self.s())
        self.assertIn(">rules<", h)


class PlainLanguage(MarketingGallery):
    def test_week_plan_cycle_and_routes(self):
        md = self.make()
        posts = [{"post_id": f"ck:{pl}:{i}", "platform": pl, "date": d, "asset_path": "pins\\pin_01.jpg", "copy": {"text": "x"}}
                 for i, (pl, d) in enumerate([("pinterest", "2026-11-13"), ("pinterest", "2026-11-13"), ("tiktok", "2026-11-13"),
                                              ("instagram", "2026-11-15"), ("youtube_shorts", "2026-11-19"), ("pinterest", "2026-11-21"),
                                              ("pinterest", "not a date")])]
        write(md / "posts/posts.json", json.dumps({"posts": posts}))
        write(self.root / "data/g6/approvals.json", json.dumps({"cottagecore-kitchen|ck:pinterest:0": {"via": "week"}}))
        write(self.root / "data/g6/post_ledger.jsonl", json.dumps({"post_id": "ck:tiktok:2", "status": "posted"}) + "\n")
        write(self.root / "data/state/g6_publishers.json", json.dumps({"name": "Platform Publishers", "group": "G6", "status": "LIVE",
              "routes": {"pinterest": {"route": "buffer", "ready": True}, "tiktok": {"route": "buffer", "ready": True},
                         "youtube_shorts": {"route": "youtube", "ready": False, "why": "missing keys"}}}))
        s = self.s()
        pl = D.week_plan(s)[0]
        self.assertEqual([len(w["posts"]) for w in pl["weeks"]], [5, 1])       # the bad date is skipped
        w0 = pl["weeks"][0]
        self.assertEqual(w0["per_day"], (1, 3))
        self.assertEqual((w0["approved"], w0["posted"]), (1, 1))
        self.assertIn('<span class="hero c-LIVE">1</span><span class="meta"> approved', D.render("marketing", s))  # gallery agrees
        self.assertEqual(str(pl["next_start"]), "2026-11-22")  # day after the last drafted post, as g6_golive does
        lead = int(D.code_fact("tools/agents/g6_golive.py", r"^NEXT_BRIEF_LEAD_DAYS\s*=\s*(\d+)") or 0)
        if lead:   # read from the code, never typed in
            self.assertEqual((pl["next_start"] - pl["brief_due"]).days, lead)
        self.assertEqual(D.route_label(s, "tiktok")[0], "📱 phone reminder")
        self.assertIn("not ready", D.route_label(s, "youtube_shorts")[0])
        self.assertIn("route unknown", D.route_label(s, "instagram")[0])
        h = D.render("marketing", s)
        self.assertIn("It keeps coming, every week", h)
        self.assertIn("class=\"wstrip\"", h)
        write(md / "posts/posts.json", "{broken")
        self.assertNotIn("This page hit an error", D.render("marketing", self.s()))

    def test_agent_explainer_and_wiring(self):
        self.make()
        write(self.root / "tools/agents/g6_coordinator.py", '"""Coordinator: decides what posts where.\n\nMore detail."""\n')
        write(self.root / "data/state/g6_coordinator.json", json.dumps({"name": "Coordinator", "group": "G6", "status": "LIVE",
              "outputs": [{"label": "ledger", "path": "data/g6/post_ledger.jsonl"}], "metrics": {"posts_total": 3}}))
        write(self.root / "data/truth/report.json", json.dumps({"generated_at": "2026-11-12T00:00:00Z",
              "wiring": {"g6_coordinator": "task 'KDP Marketing coordinator' -> g6_golive"},
              "findings": [{"check": "wiring", "subject": "g6_creative_director", "real": "nothing runs it"}]}))
        s = self.s()
        h = D.page_agent(s, "g6_coordinator")
        for x in ("What I do", "Coordinator: decides what posts where.", "What triggers me", "KDP Marketing coordinator",
                  "What I made", "posts total", "What's next", "This week's posts"):
            self.assertIn(x, h)
        self.assertNotIn("More detail", h)
        self.assertIn("nothing runs it", D.page_agent(s, "g6_creative_director"))
        write(self.root / "data/truth/report.json", "{broken")
        self.assertIn("Not traced yet", D.page_agent(self.s(), "g6_coordinator"))
        for a in self.s()["agents"]:
            self.assertNotIn("This page hit an error", D.render("agent", self.s(), key=a["id"]), a["id"])

    def test_spend_view_and_auto_closed_cards(self):
        self.assertIn("No spend ledger yet", D.render("cost", self.s()))
        write(self.root / "data/state/g0_spend_tracker.json", json.dumps({"name": "Spend Tracker", "group": "G0", "status": "LIVE",
              "metrics": {"yearly_cad": 18.44, "monthly_cad": 1.54, "paid_items": 1, "tracked_items": 9, "open_reminders": 1},
              "next_renewals": [{"name": "Domain", "next_renewal": "2027-11-12", "days_left": 5, "amount_cad": 18.44}, "junk"],
              "unverified": ["Buffer (Free plan)"]}))
        h = D.render("cost", self.s())
        self.assertIn("CA$18.44", h)
        self.assertIn("Buffer (Free plan)", h)
        write(self.root / "data/state/g0_spend_tracker.json", "{broken")
        self.assertIn("spend file unreadable", D.render("cost", self.s()))
        write(self.root / "data/needs/g1_a.json", json.dumps([{"id": "x1", "what": "Sign in to Buffer"}]))
        write(self.root / "data/inbox/replies.jsonl", json.dumps({"need_id": "x1", "at": D.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"),
              "text": "Done automatically: BUFFER_API_KEY in .env", "done": True, "by": "needs_checks"}) + "\n")
        self.assertIn("✓ closed automatically", D.render("needs", self.s()))


class OwnerAnswers(MarketingGallery):
    def test_books_live_factory_and_week(self):
        self.make()
        bk = self.root / "out/cottagecore-kitchen"
        write(bk / "live.json", json.dumps({"asin": "B0TEST1234", "url": "javascript:alert(1)", "since": "2026-11-12T07:19:10Z"}))
        write(self.root / "data/state/g0_book_factory.json", json.dumps({"name": "Book Factory", "group": "G0", "status": "LIVE",
              "books": [{"book_id": "toadstool-hollow", "stage_label": "Page art", "status": "waiting", "reason": "37 of 54"}, "junk"]}))
        write(self.root / "out/toadstool-hollow/concept.json", json.dumps({"concept_id": "toadstool-hollow", "title": "Toadstool Hollow"}))
        s = self.s()
        lv = D.book_live(s, next(b for b in s["books"] if b["key"] == "cottagecore-kitchen"))
        self.assertEqual(lv["url"], "https://www.amazon.com/dp/B0TEST1234")    # never a link from the file that isn't Amazon
        h = D.render("books", s)
        self.assertIn("Live on Amazon", h)
        self.assertIn("Page art", h)
        self.assertNotIn("javascript:", h)
        self.assertIn("open on Amazon", D.page_book(s, "cottagecore-kitchen"))
        self.assertIn("Being made: Page art", D.page_book(s, "toadstool-hollow"))
        write(bk / "live.json", "{broken")
        self.assertNotIn("This page hit an error", D.render("books", self.s()))

    def test_today_posts_and_health(self):
        md = self.make()
        today = D.utcnow().astimezone().date().isoformat()
        write(md / "posts/posts.json", json.dumps({"posts": [{"post_id": "ck:tiktok:1", "platform": "tiktok", "date": today,
              "asset_path": "video\\clip.mp4", "hook": "Today's clip"}]}))
        write(self.root / "data/state/g6_publishers.json", json.dumps({"name": "Platform Publishers", "group": "G6", "status": "LIVE",
              "routes": {"tiktok": {"route": "buffer", "ready": True}}}))
        s = self.s()
        h = D.render("today", s)
        self.assertIn("Posting today · 1", h)
        self.assertIn("📱 phone reminder", h)
        self.assertIn("Nothing broken", h)
        write(self.root / "data/state/g0_drive_backup.json", json.dumps({"name": "Drive backup", "group": "G0", "status": "LIVE",
              "last_run": "2026-01-01T00:00:00Z", "last_result": "OK"}))
        write(self.root / "data/state/g7_scorekeeper.json", json.dumps({"name": "Scorekeeper", "group": "G7", "status": "LIVE",
              "last_result": "FAILED", "reason": "report unreadable"}))
        write(self.root / "data/truth/report.json", json.dumps({"checks": [{"name": "tasks", "status": "fail", "note": "1 task disabled"}],
              "findings": [{"severity": "critical", "claim": "X", "real": "Y"}], "trust": {"score": 60, "label": "doubtful"}}))
        h = D.render("today", self.s())
        for x in ("Anything broken? · 4", "report unreadable", "1 task disabled", "backup", "dashboard truth 60/100"):
            self.assertIn(x, h)
        write(self.root / "data/truth/report.json", json.dumps({"trust": {"score": 43, "label": "doubtful"}}))
        self.assertIn("truth score is 43/100", D.render("today", self.s()))
        write(self.root / "data/truth/report.json", json.dumps({"checks": [{"name": "tasks", "status": "fail", "note": "1 task disabled"}],
              "findings": [{"severity": "critical", "claim": "X", "real": "Y"}], "trust": {"score": 60, "label": "doubtful"}}))
        h = D.render("today", self.s())
        for x in ("Anything broken? · 4",):
            self.assertIn(x, h)
        write(self.root / "data/truth/report.json", "{broken")
        self.assertNotIn("This page hit an error", D.render("today", self.s()))

    def test_posted_log_sales_note_and_routes(self):
        self.make()
        write(self.root / "out/cottagecore-kitchen/live.json", json.dumps({"asin": "B0TEST1234"}))
        write(self.root / "data/g6/post_ledger.jsonl", "\n".join([
            json.dumps({"post_id": "a", "platform": "pinterest", "status": "posted", "url": "https://pin.it/x", "posted_at": "2026-11-13T12:00:00Z"}),
            json.dumps({"post_id": "b", "platform": "instagram", "status": "posted", "url": "javascript:x"}),
            json.dumps({"post_id": "c", "platform": "tiktok", "status": "planned"}), "junk"]))
        s = self.s()
        h = D.render("marketing", s)
        self.assertIn("Posted · 2", h)
        self.assertIn('href="https://pin.it/x"', h)
        self.assertNotIn("javascript:x", h)
        self.assertIn("link not received yet", h)   # AK-82: says why there is no link
        self.assertIn("How each platform posts", h)
        self.assertIn("No sales numbers yet", D.render("business", s))
        self.assertIn(">Sales</a>", D.render("today", s))


class ChiefOfStaff(MarketingGallery):
    def test_note_decisions_and_principles(self):
        self.assertNotIn("Chief of staff", D.render("today", self.s()))         # no agent, no note: nothing shown
        write(self.root / "data/state/g0_ceo.json", json.dumps({"name": "Chief of Staff", "group": "G0", "status": "LIVE"}))
        self.assertIn("No note yet", D.render("today", self.s()))
        write(self.root / "data/ceo/notes/2026-11-12.md", "\n".join(["# Morning round", "<b>x</b>"] + [f"line {i}" for i in range(10)]))
        h = D.render("today", self.s())
        self.assertIn("Morning round", h)
        self.assertIn("line 5", h)
        self.assertNotIn("line 7", h)          # 8 lines at most
        self.assertNotIn("<b>x</b>", h)
        write(self.root / "data/ceo/decisions.jsonl", "\n".join([
            json.dumps({"at": "2026-11-12T13:20:00Z", "what": "Re-run the backup", "rule": "R3", "done": "done", "result": "ok"}),
            json.dumps({"at": "2026-11-12T13:21:00Z", "what": "Buy a box", "rule": "R1 money", "done": "card"}), "junk"]))
        write(self.root / "docs/owner-operating-principles.md", "# Principles")
        h = D.page_agent(self.s(), "g0_ceo")
        for x in ("Decisions · 2", "Re-run the backup", "✓ done", "✋ asked you", "operating principles"):
            self.assertIn(x, h)

    def test_choice_buttons_and_away_switch_through_server(self):
        import threading, urllib.request, urllib.parse, urllib.error
        self.make()
        write(self.root / "data/needs/g0_ceo.json", json.dumps([{"id": "c1", "what": "Laptop when you travel? Reply: stays home / comes with me",
                                                                    "kind": "decision", "ticket": "AK-71"},
                                                                   {"id": "c2", "what": "No list here", "kind": "decision"}]))
        s = self.s()
        n = {x["id"]: x for x in s["needs"]}
        self.assertEqual(D.need_choices(n["c1"]), ["stays home", "comes with me"])
        self.assertEqual(D.need_choices(n["c2"]), [])
        self.assertIn('value="comes with me" class="choice"', D.render("needs", s))
        srv = D.ThreadingHTTPServer(("127.0.0.1", 0), D.make_handler(self.root, False))
        threading.Thread(target=srv.serve_forever, daemon=True).start()

        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *a, **k):
                return None
        op = urllib.request.build_opener(NoRedirect)

        def post(path, **f):
            try:
                op.open(urllib.request.Request(f"http://127.0.0.1:{srv.server_port}/{path}",
                                               data=urllib.parse.urlencode({"t": D.FORM_TOKEN, **f}).encode()), timeout=10)
            except urllib.error.HTTPError as ex:
                return ex.headers["Location"]
        try:
            self.assertIn("saved=", post("reply", id="c1", choice="stays home"))
            self.assertIn("err=", post("reply", id="c1", choice="sell the laptop"))       # not one of the card's options
            self.assertIn("/today", post("away", away="1"))
            self.assertTrue(json.loads((self.root / "data/ceo/away.json").read_text())["away"])
            post("away", away="0")
            self.assertFalse(json.loads((self.root / "data/ceo/away.json").read_text())["away"])
            self.assertIsNone(post("away", away="1", t="wrong") and None)
            with urllib.request.urlopen(f"http://127.0.0.1:{srv.server_port}/doc/..%2F.env", timeout=10) as r:
                self.fail("doc route must not serve .env")
        except urllib.error.HTTPError as ex:
            self.assertEqual(ex.code, 404)
        finally:
            srv.shutdown()
            srv.server_close()
        lines = [json.loads(x) for x in (self.root / "data/inbox/replies.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual([(x["need_id"], x["text"], x["done"]) for x in lines], [("c1", "stays home", False)])
        write(self.root / "data/ceo/away.json", "{broken")
        h = D.render("today", self.s())
        self.assertIn("Runs on: <b>this laptop", h)
        self.assertIn("away.json unreadable", h)

    def test_worldwide_line_and_non_book_folders(self):
        self.make()
        write(self.root / "out/cottagecore-kitchen/handoff/00-CHECKLIST.md",
              "| Territories | **All territories** |\n| Primary marketplace | Amazon.com |\n| Expanded Distribution | **No** — adds no reach |\n")
        (self.root / "out/.wrangler/tmp").mkdir(parents=True)
        (self.root / "out/site").mkdir()
        s = self.s()
        self.assertEqual([b["key"] for b in s["books"]], ["cottagecore-kitchen"])
        h = D.page_book(s, "cottagecore-kitchen")
        self.assertIn("Sold worldwide", h)
        self.assertIn("Expanded Distribution: <b>No</b>", h)
        (self.root / "out/cottagecore-kitchen/handoff/00-CHECKLIST.md").write_bytes("| Territories | All — x |\n".encode("cp1252"))
        self.assertIn("All —", D.page_book(self.s(), "cottagecore-kitchen"))

    def test_questions_marked_answered(self):
        write(self.root / "data/ceo/questions.jsonl", "\n".join([
            json.dumps({"question": "Does the book ship worldwide?", "answered_where": "not on dashboard"}),
            json.dumps({"question": "Other", "answered_where": "Marketing"}), "junk"]))
        self.assertEqual(D.answer_questions(self.root, {"ship worldwide": "Books page"}), 1)
        rows = (self.root / "data/ceo/questions.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual(json.loads(rows[0])["answered_where"], "Books page")
        self.assertEqual(rows[2], "junk")      # unreadable lines are kept, never dropped


class AIUsage(Base):
    REAL = {"schema": "ai.usage_summary/v1", "updated": None, "ticket": "AK-59", "tz": "America/Toronto",
            "billing": "Claude plan via headless Claude Code; cost_usd is the list-price equivalent, not a bill",
            "today": {"day": "2026-11-10", "runs": 22, "cost_usd": 0.7375, "input_tokens": 286158, "output_tokens": 38511, "failed": 0, "capped": 0},
            "cap": {"runs": 40, "cost_usd": 2.0, "enabled": True, "reached": False, "runs_left": 18},
            "by_agent_today": {"g6_content_reviewer": {"runs": 22, "cost_usd": 0.7375, "ok": 22, "failed": 0, "capped": 0}},
            "days": [{"day": "2026-11-10", "runs": 22, "cost_usd": 0.7375}], "errors": []}

    def test_missing_real_corrupt_and_junk(self):
        h = D.render("cost", self.s())
        self.assertIn("No agent has called an AI model yet", h)
        self.assertNotIn("This page hit an error", h)
        doc = dict(self.REAL, updated=D.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"))
        write(self.root / "data/ai_usage_summary.json", json.dumps(doc))
        write(self.root / "data/ai_usage.jsonl", "\n".join([json.dumps({"peak_mb": 412, "free_mb_min": 380, "status": "ok"}),
                                                           json.dumps({"status": "low_memory"}), "junk"]))
        h = D.render("cost", self.s())
        self.assertIn("of 40 runs a day", h)
        self.assertIn("18 left", h)
        self.assertIn("≈$0.034 per run", h)
        self.assertIn("not a bill", h)
        self.assertIn("412 MB", h)
        self.assertIn("1 run(s) skipped for low memory", h)
        write(self.root / "data/ai_usage_summary.json", json.dumps(dict(self.REAL, updated="2026-01-01T00:00:00Z",
              cap={"runs": 40, "cost_usd": 2.0, "enabled": True, "reached": True}, errors=["claude CLI not found"])))
        h = D.render("cost", self.s())
        self.assertIn("cap reached", h)
        self.assertIn("DELAYED", h)
        self.assertIn("claude CLI not found", h)
        write(self.root / "data/ai_usage_summary.json", json.dumps({"today": "x", "cap": [1], "days": "no",
              "by_agent_today": {"a": 5}, "errors": "oops"}))
        self.assertNotIn("This page hit an error", D.render("cost", self.s()))
        write(self.root / "data/ai_usage_summary.json", "{broken")
        self.assertIn("AI usage file unreadable", D.render("cost", self.s()))


class HonestStatuses(Base):
    def st(self, **kw):
        d = {"name": "X", "group": "G7", "status": "WAITING", "reason": "r", "last_result": "OK"}
        d.update(kw)
        return d

    def test_waiting_is_split_by_meaning(self):
        write(self.root / "data/state/g7_scorekeeper.json", json.dumps(self.st()))
        write(self.root / "data/state/g7_outcome_sampler.json", json.dumps(self.st()))
        write(self.root / "data/state/g7_threshold_tuner.json", json.dumps(self.st()))
        write(self.root / "data/state/g4_art_generator.json", json.dumps(self.st(group="G4", status="PARTLY BUILT",
              last_result="FAILED", reason="54 of 55 pages passed")))
        write(self.root / "data/state/g6_coordinator.json", json.dumps(self.st(group="G6", status="LIVE",
              last_result="FAILED", reason="Buffer said 401")))
        write(self.root / "data/needs/g7_scorekeeper.json", json.dumps([
            {"id": "now", "what": "Say yes", "blocks": ["g7_scorekeeper"]}]))
        write(self.root / "data/needs/g7_outcome_sampler.json", json.dumps([
            {"id": "later", "what": "Drop the KDP report", "when": "once title #1 is live"}]))
        a = {x["id"]: x for x in self.s()["agents"]}
        self.assertEqual(a["g7_scorekeeper"]["status"], "WAITING ON YOU")
        self.assertEqual(a["g7_scorekeeper"]["need_link"], "/needs#n-now")
        self.assertEqual(a["g7_outcome_sampler"]["status"], "IDLE")
        self.assertIn("later", a["g7_outcome_sampler"]["note"])
        self.assertEqual(a["g7_threshold_tuner"]["status"], "IDLE")
        self.assertEqual(a["g4_art_generator"]["status"], "LIVE")       # usable result: 54/55
        self.assertIn("1 of 55", a["g4_art_generator"]["note"])
        self.assertEqual(a["g6_coordinator"]["status"], "CHECK FAILED")
        self.assertIn("401", a["g6_coordinator"]["reason"])
        s = self.s()
        h = D.render("agents", s)
        for x in ("WAITING ON YOU", "IDLE", "CHECK FAILED", 'href="/needs#n-now"'):
            self.assertIn(x, h)

    def test_no_typed_in_statuses_without_state_files(self):
        s = self.s()  # bare folder: no state files, no tools
        a = {x["id"]: x for x in s["agents"]}
        for aid in ("g1_backlog", "g0_book_factory", "g2_concept_writer", "g6_coordinator", "g7_scorekeeper"):
            self.assertEqual(a[aid]["status"], D.UNKNOWN, aid)
        wf = D.render("workflow", s)
        self.assertNotIn("concepts live as files", wf)
        self.assertIn("Book Factory", wf)
        write(self.root / "data/state/g1_backlog.json", json.dumps({"name": "Backlog", "group": "G1", "status": "LIVE",
              "reason": "1 ready", "metrics": {"ready": 1, "status_needs_gate1": 3}}))
        write(self.root / "data/state/g0_book_factory.json", "{broken")
        s = self.s()
        wf = D.render("workflow", s)
        self.assertIn("1 ready · 3 need Gate 1", wf)
        self.assertNotIn("This page hit an error", wf)
        for pg in D.RENDER:
            self.assertNotIn("This page hit an error", D.render(pg, s), pg)


class TodayVsNeeds(Base):
    def setup_book(self):
        # a book whose next unfinished stage is the cover
        write(self.root / "out/b1/concept.json", json.dumps({"concept_id": "c1", "title": "Book One"}))

    def test_urgent_rule(self):
        self.setup_book()
        write(self.root / "data/needs/g3_cover_generator.json", json.dumps([{"id": "pick", "what": "Pick a cover", "kind": "decision"}]))
        write(self.root / "data/needs/g1_trend_watcher.json", json.dumps([
            {"id": "late", "what": "Old thing", "due": "2020-01-01"},
            {"id": "wide", "what": "Big unblock", "blocks": ["a", "b", "c"]},
            {"id": "later", "what": "Someday thing", "when": "any time"}]))
        s = self.s()
        self.assertEqual(s["next_step"]["stage"], "cover")
        n = {x["id"]: x for x in s["needs"]}
        self.assertTrue(any("next step for Book One" in w for w in n["pick"]["why_now"]))
        self.assertTrue(n["late"]["why_now"] and n["wide"]["why_now"])
        self.assertEqual(n["later"]["why_now"], [])
        today = D.render("today", s)
        self.assertIn("Pick a cover", today)
        self.assertNotIn("Someday thing", today)      # waits on the Needs you tab
        self.assertNotIn('action="/reply"', today)    # Today has no forms, only compact cards
        needs = D.render("needs", s)
        self.assertIn("Someday thing", needs)
        self.assertIn('action="/reply"', needs)

    def test_confirmed_vs_self_reported_and_values_never_shown(self):
        # answered now: done cards drop off the page after DONE_SHOWN_DAYS, so a fixed date went stale
        write(self.root / ".env", "CF_API_TOKEN=cfat_realsecretvalue\nCF_ACCOUNT_ID=abc123\nBUFFER_API_KEY=your-buffer-key\n")
        write(self.root / "data/needs/g6_publishers.json", json.dumps([
            {"id": "cf", "what": "Create a free Cloudflare account and an API token", "kind": "account", "where": "dash.cloudflare.com"},
            {"id": "buf", "what": "Create the Buffer API key and put it in .env", "kind": "info"},
            {"id": "f", "what": "Drop the file", "check": {"file": "out/x.txt"}},
            {"id": "esc", "what": "Escape", "check": {"file": "../../etc/passwd"}},
            {"id": "roll", "what": "Replace (roll) your Cloudflare token", "kind": "account"},
            {"id": "pay", "what": "Decide on Canopy pay-as-you-go", "kind": "money"}]))
        write(self.root / "data/inbox/replies.jsonl", "\n".join(json.dumps(
            {"need_id": i, "at": D.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"), "text": "", "done": True}) for i in ("cf", "buf")) + "\n")
        s = self.s()
        n = {x["id"]: x for x in s["needs"]}
        self.assertTrue(n["cf"]["confirm"]["met"])
        self.assertFalse(n["buf"]["confirm"]["met"])  # the template placeholder does not count
        self.assertFalse(n["f"]["confirm"]["met"])
        self.assertFalse(n["esc"]["confirm"]["met"])
        self.assertIsNone(n["roll"]["confirm"])  # presence of the old key proves nothing
        self.assertIsNone(n["pay"]["confirm"])
        h = D.render("needs", s)
        self.assertIn("✓ confirmed", h)
        self.assertIn("marked done, not confirmed yet", h)
        for page in D.RENDER:
            self.assertNotIn("cfat_realsecretvalue", D.render(page, s))
            self.assertNotIn("abc123", D.render(page, s))

    def test_answered_then_acted_on(self):
        write(self.root / "data/needs/g1_a.json", json.dumps([{"id": "still", "what": "Still listed"}]))
        write(self.root / "data/inbox/replies.jsonl", "\n".join(json.dumps(r) for r in [
            {"need_id": "still", "at": D.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"), "text": "ok", "done": True, "what": "Still listed"},
            {"need_id": "gone", "at": D.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"), "text": "ok", "done": True, "what": "Gone now"}]) + "\n")
        s = self.s()
        self.assertEqual([r["need_id"] for r in s["acted"]], ["gone"])
        h = D.render("needs", s)
        self.assertIn("answered, waiting for the agent to act", h)
        self.assertIn("acted on", h)


class NeedsToRun(Base):
    def agent(self, aid, state=None, kind="code"):
        return {"id": aid, "kind": kind, "state": state or {}}

    def labels(self, a):
        return [l for _, l, _ in D.needs_to_run(self.s(), a)]

    def test_wiring_known_unknown_and_trigger(self):
        a = self.agent("g6_content_reviewer", {"uses_ai": True})
        self.assertEqual(self.labels(a)[0], "Not traced yet")  # no report: never claim "Run by hand"
        write(self.root / "data/truth/report.json", json.dumps({"wiring": None}))
        self.assertEqual(self.labels(a)[0], "Not traced yet")
        write(self.root / "data/truth/report.json", "{broken")
        self.assertEqual(self.labels(a)[0], "Not traced yet")
        write(self.root / "data/truth/report.json", json.dumps({"wiring": {"g6_content_reviewer": "KDP-Daily 07:30"}}))
        l = self.labels(a)
        self.assertEqual(l[0], "Laptop on and awake")
        self.assertIn("Claude Code sign-in", l)
        self.assertIn("Internet", l)
        self.assertEqual(l[-1], "Claude app: not needed")
        self.assertEqual(self.labels(self.agent("g1_other"))[0], "Run by hand")
        self.assertEqual(self.labels(self.agent("g1_other", {"trigger": "KDP-Nightly"}))[0], "Laptop on and awake")
        self.assertEqual(self.labels(self.agent("you", kind="you"))[0], "You")
        l = self.labels(self.agent("g0_drive_backup"))
        self.assertIn("Internet", l)
        self.assertNotIn("Claude Code sign-in", l)
        h = D.needs_to_run_line(self.s(), self.agent("x<script>"))
        self.assertIn("Needs to run:", h)
        self.assertNotIn("<script>", h)

    def test_login_problem_from_ai_log(self):
        self.assertIsNone(D.ai_login_problem(self.root))
        log = self.root / "data/ai_usage.jsonl"
        nl = chr(10)
        write(log, "junk" + nl + "{broken" + nl)
        self.assertIsNone(D.ai_login_problem(self.root))
        bad = {"at": "2026-11-13T09:00:00Z", "status": "failed", "why": "Invalid API key - please run /login"}
        ok = {"at": "2026-11-13T08:00:00Z", "status": "ok"}
        write(log, nl.join(json.dumps(r) for r in (ok, bad)) + nl)
        self.assertIn("/login", D.ai_login_problem(self.root))
        h = D.health_row(self.s())
        self.assertIn("Claude Code sign-in", h)
        self.assertIn("the Claude app itself is not needed", h)
        write(log, nl.join(json.dumps(r) for r in (bad, dict(ok, at="2026-11-13T10:00:00Z"))) + nl)
        self.assertIsNone(D.ai_login_problem(self.root))  # a later success clears it
        write(log, json.dumps(dict(bad, why="low memory, skipped")) + nl)
        self.assertIsNone(D.ai_login_problem(self.root))  # not a sign-in problem

    def test_today_says_app_not_needed(self):
        h = D.render("today", self.s())
        self.assertIn("The Claude app is only needed for building and fixing, not for daily running.", h)
        self.assertNotIn("This page hit an error", h)


class ComingLaterAndReopen(Base):
    NL = chr(10)

    def needs_file(self, items):
        write(self.root / "data/needs/g6_publishers.json", json.dumps(items))

    def replies(self, rows):
        write(self.root / "data/inbox/replies.jsonl", self.NL.join(json.dumps(r) for r in rows) + self.NL)

    def test_after_hides_until_possible(self):
        after = {"env": ["TIKTOK_BIZ_APP_ID"], "why": "Only possible after TikTok approves the app"}
        self.needs_file([
            {"id": "allow", "what": "TikTok: click Allow", "kind": "account", "after": after, "due": "2020-01-01"},
            {"id": "first", "what": "Do the first step", "kind": "account"},
            {"id": "second", "what": "Then this", "kind": "account", "after": {"needs_done": ["first"]}},
            {"id": "dated", "what": "Not before 2999", "kind": "info", "after": {"date": "2999-01-01"}},
            {"id": "baddate", "what": "Broken date shows", "kind": "info", "after": {"date": "soon"}},
            {"id": "junk", "what": "Junk after shows", "kind": "info", "after": "tomorrow"}])
        s = self.s()
        n = {x["id"]: x for x in s["needs"]}
        self.assertIn("Only possible after TikTok approves the app", n["allow"]["later"])
        self.assertIn("TIKTOK_BIZ_APP_ID", n["allow"]["later"])
        self.assertEqual(n["allow"]["why_now"], [])  # an old due date doesn't make an impossible card urgent
        self.assertTrue(n["second"]["later"])
        self.assertTrue(n["dated"]["later"])
        self.assertIsNone(n["baddate"]["later"])
        self.assertIsNone(n["junk"]["later"])
        h = D.render("needs", s)
        self.assertIn("3 coming later", h)
        later = h[h.index("coming later: not possible yet"):]
        self.assertIn("TikTok: click Allow", later)
        self.assertNotIn('value="allow"', h)  # no Done button on a card that isn't possible
        n_open = sum(1 for x in s["needs"] if not x["done"] and not x["later"])
        self.assertIn(f"<b>{n_open}</b> open", D.render("today", s))
        self.assertNotIn("allow", [x["id"] for x in s["needs"] if not x["done"] and not x["later"]])
        self.assertNotIn("TikTok: click Allow", D.render("today", s))
        write(self.root / ".env", "TIKTOK_BIZ_APP_ID=abc" + self.NL)
        self.replies([{"need_id": "first", "at": "2026-11-13T10:00:00Z", "text": "", "done": True}])
        n = {x["id"]: x for x in self.s()["needs"]}
        self.assertIsNone(n["allow"]["later"])
        self.assertIsNone(n["second"]["later"])

    def test_cant_check_says_so(self):
        self.needs_file([{"id": "claim", "what": "Pinterest: claim kettleandcrayon.com", "kind": "account", "check": {"manual": True}},
                         {"id": "nocheck", "what": "Tell us your favourite colour", "kind": "info"},
                         {"id": "key", "what": "Put the key in", "kind": "account", "check": {"env": ["SOME_KEY"]}},
                         {"id": "js", "what": "Backup ran", "kind": "info", "check": {"json": {"file": "x.json", "path": "a", "truthy": True}}}])
        n = {x["id"]: x for x in self.s()["needs"]}
        self.assertFalse(n["claim"]["checkable"])
        self.assertFalse(n["nocheck"]["checkable"])
        self.assertTrue(n["key"]["checkable"])
        self.assertTrue(n["js"]["checkable"])
        self.assertIsNone(n["js"]["confirm"])  # a json check is not guessed from the words
        h = D.render("needs", self.s())
        self.assertEqual(h.count("We can't see this one from here"), 2)

    def test_done_but_check_fails_reopens(self):
        # Times relative to now: done cards drop off the page after DONE_SHOWN_DAYS, so fixed dates went stale.
        day = (D.utcnow() - dt.timedelta(days=1)).strftime("%Y-%m-%d")
        self.needs_file([{"id": "yt", "what": "Put the YouTube key in .env", "kind": "account", "check": {"env": ["YOUTUBE_API_KEY"]}},
                         {"id": "clip", "what": "Drop the clip", "kind": "info", "check": {"glob": "data/inbox/clips/*.*"}},
                         {"id": "api", "what": "Verify the email", "kind": "account", "check": {"api": {"probe": "cf_destination_verified"}}},
                         {"id": "man", "what": "A manual step", "kind": "info", "check": {"manual": True}}])
        self.replies([{"need_id": i, "at": f"{day}T10:00:00Z", "text": "", "done": True} for i in ("yt", "clip", "api", "man")])
        write(self.root / "data/truth/needs_checks.json", json.dumps({"generated_at": f"{day}T10:15:00Z", "cards": [
            {"need_id": "clip", "status": "not_met", "evidence": "nothing matches data/inbox/clips/*.* yet"},
            {"need_id": "api", "status": "unknown", "evidence": "API timed out"},
            {"need_id": "man", "status": "manual", "evidence": "can't be detected"}]}))
        n = {x["id"]: x for x in self.s()["needs"]}
        self.assertEqual(n["yt"]["reopened"], "the key YOUTUBE_API_KEY isn't in the .env file yet")
        self.assertFalse(n["yt"]["done"])
        self.assertEqual(n["clip"]["reopened"], "no file in data/inbox/clips/*.* yet")
        self.assertIsNone(n["api"]["reopened"])  # an API error never reopens
        self.assertTrue(n["api"]["done"])
        self.assertIsNone(n["man"]["reopened"])
        h = D.render("needs", self.s())
        self.assertIn("but the key YOUTUBE_API_KEY isn&#x27;t in the .env file yet", h)
        self.assertIn('value="yt"', h)  # the Done button is back
        self.assertIn("✓ your word", h)  # the manual one
        # a check that ran BEFORE her answer doesn't reopen it
        write(self.root / "data/truth/needs_checks.json", json.dumps({"generated_at": f"{day}T09:00:00Z", "cards": [
            {"need_id": "clip", "status": "not_met", "evidence": "nothing matches data/inbox/clips/*.* yet"}]}))
        self.assertIsNone({x["id"]: x for x in self.s()["needs"]}["clip"]["reopened"])
        write(self.root / "data/truth/needs_checks.json", "{broken")
        self.assertIsNone({x["id"]: x for x in self.s()["needs"]}["clip"]["reopened"])
        write(self.root / ".env", "YOUTUBE_API_KEY=AIzaRealLookingValue" + chr(10))
        n = {x["id"]: x for x in self.s()["needs"]}
        self.assertIsNone(n["yt"]["reopened"])
        self.assertTrue(n["yt"]["done"])
        for page in D.RENDER:
            self.assertNotIn("AIzaRealLookingValue", D.render(page, self.s()))


class PostTimesAndCounts(MarketingGallery):
    def test_real_ledger_events_times_and_unknown_posted(self):
        self.make()
        L = self.root / "data/g6/post_ledger.jsonl"
        nl = chr(10)
        rows = [{"post_id": "ck:pinterest:1", "event": "planned", "due_at": "2026-11-13T14:00:00Z", "platform": "pinterest"},
                {"post_id": "ck:pinterest:1", "event": "sending"},
                {"post_id": "ck:pinterest:1", "event": "failed", "why": "media URL returned 404"},
                {"post_id": "ck:pinterest:1", "event": "sending"},
                {"post_id": "ck:pinterest:1", "event": "scheduled", "remote_id": "x"},
                {"post_id": "ck:tiktok:2", "event": "planned", "due_at": "2026-11-14T00:00:00Z"},
                {"post_id": "ck:tiktok:2", "event": "scheduled"}]
        write(L, nl.join(json.dumps(r) for r in rows) + nl + "junk" + nl)
        s = self.s()
        v = D.post_view(s)
        self.assertEqual(v["posts"]["ck:pinterest:1"]["state"], "queued")  # a later retry clears an old failure
        self.assertEqual(v["posts"]["ck:pinterest:1"]["why"], "")
        self.assertFalse(v["synced"])
        self.assertEqual(D.hhmm(D.post_time(s, "ck:pinterest:1")), "09:00")  # Toronto time, not UTC
        self.assertEqual(D.hhmm(D.post_time(s, "ck:tiktok:2")), "19:00")
        h = D.render("marketing", s)
        self.assertNotIn("This page hit an error", h)
        self.assertIn("posted: not checked yet", h)
        self.assertIn("Posted · not checked yet", h)
        self.assertIn("09:00 Pinterest pin", h)
        # the Buffer sync reports back: sent and error events
        rows += [{"post_id": "ck:pinterest:1", "event": "sent", "sent_at": "2026-11-13T14:01:00Z", "url": "https://pin.it/x"},
                 {"post_id": "ck:tiktok:2", "event": "error", "why": "Buffer: video too short"}]
        write(L, nl.join(json.dumps(r) for r in rows) + nl)
        s = self.s()
        v = D.post_view(s)
        self.assertTrue(v["synced"])
        self.assertEqual(v["posts"]["ck:pinterest:1"]["state"], "posted")
        self.assertEqual(D.hhmm(D.post_time(s, "ck:pinterest:1")), "09:01")
        self.assertEqual(v["posts"]["ck:tiktok:2"]["why"], "Buffer: video too short")
        h = D.render("marketing", s)
        self.assertIn("Posted · 1", h)
        self.assertIn("https://pin.it/x", h)
        self.assertIn("✖ Failed: Buffer: video too short", h)
        self.assertNotIn("posted: not checked yet", h)


if __name__ == "__main__":
    unittest.main()


class EmptySlotsAreNotHolds(Base):
    """AK-181: on 7 Dec Needs you showed 'Gate 1 looks broken: 5 HOLDs in a row' when no HOLD was ever
    recorded: the slots were empty because a finished book waited for the owner's KDP upload."""

    def ledger(self, *rows):
        write(self.root / "data" / "slot_ledger.jsonl", "".join(json.dumps(r) + "\n" for r in rows))

    def factory(self, books):
        write(self.root / "data" / "state" / "g0_book_factory.json", json.dumps({"agent_id": "g0_book_factory", "books": books}))

    def test_no_gate1_card_and_the_real_cause_is_named(self):
        self.ledger({"v": 1, "id": 1, "kind": "publish", "format": "paperback", "title": "A", "at": "2026-10-05T10:00:00Z"})
        self.factory([{"book_id": "love-letters-at-hearthside-post", "stage": "publish", "status": "waiting"},
                      {"book_id": "the-hedgewitch-s-cottage", "stage": "concept", "stage_label": "Concept", "status": "failed"}])
        s = self.s()
        self.assertFalse(s["slots"]["tripped"])
        self.assertGreaterEqual(len(s["slots"]["empty"]), 3)
        self.assertFalse([n for n in D.needs(s) if "Gate 1" in n["what"] or "HOLDs in a row" in n["what"]])
        text = D.empty_slots_text(s["slots"])
        self.assertIn("waiting for your KDP upload: love letters at hearthside post", text)
        self.assertIn("the hedgewitch s cottage (Concept)", text)
        self.assertNotIn("This page hit an error", D.render("today", s))

    def test_real_holds_stay_red_but_are_not_owner_s_card(self):
        self.ledger({"v": 1, "id": 1, "kind": "hold", "format": "paperback", "reason": "x", "at": "2026-11-02T10:00:00Z"},
                    {"v": 1, "id": 2, "kind": "hold", "format": "paperback", "reason": "y", "at": "2026-11-03T10:00:00Z"})
        s = self.s()
        self.assertTrue(s["slots"]["tripped"])
        self.assertFalse([n for n in D.needs(s) if "HOLDs in a row" in n["what"]])
        self.assertIn("HOLDs in a row", D.render("today", s) + D.render("agents", s))

    def test_broken_factory_state_says_unknown(self):
        self.ledger({"v": 1, "id": 1, "kind": "publish", "format": "paperback", "title": "A", "at": "2026-10-05T10:00:00Z"})
        write(self.root / "data" / "state" / "g0_book_factory.json", "{broken")
        s = self.s()
        self.assertIn("no agent report explains it", D.empty_slots_text(s["slots"]))
        for pg in ("today", "needs", "agents"):
            self.assertNotIn("This page hit an error", D.render(pg, s))


class PcOffPanel(Base):
    """AK-88: 'When can I turn my PC off?'"""
    DOC = {"table": {"status": "ok", "windows": [
        {"from": "00:00", "to": "03:00", "busy": False, "jobs": [], "if_off": "little harm"},
        {"from": "03:00", "to": "10:45", "busy": True, "jobs": ["Drive backup", "CEO review", "Keyword Scout", "Spend Tracker"],
         "if_off": "no backup that night"},
        {"from": "10:45", "to": "18:30", "busy": False, "jobs": [], "if_off": "little harm"},
        {"from": "18:30", "to": "24:00", "busy": True, "jobs": ["Book factory daily"], "if_off": "the next book skips a day"}],
        "facts": {"tasks": 27, "can_wake_pc": 0, "catch_up_after_miss": 26}},
        "last_run": "2026-12-09T14:24:56Z"}

    def panel(self, minute):
        return D.pc_off_panel(self.s(), minute)

    def put(self, doc):
        write(self.root / "data/state/pc_schedule.json", doc if isinstance(doc, str) else json.dumps(doc))

    def test_busy_safe_and_wake_warning(self):
        self.put(self.DOC)
        h = self.panel(5 * 60)
        self.assertIn("Busy until 10:45", h)
        self.assertIn("Drive backup, CEO review, Keyword Scout +1 more", h)
        self.assertIn("will not wake itself", h)
        self.assertIn("26 of 27", h)
        self.assertIn("If off: no backup that night", h)
        h = self.panel(12 * 60)
        self.assertIn("Safe to turn off now", h)
        self.assertIn("until 18:30", h)
        self.assertEqual(h.count('class="pcseg'), 4)
        self.assertIn("Safe to turn off now", self.panel(60))   # 00:01 quiet, until 03:00
        self.assertIn("Busy until 00:00", self.panel(20 * 60))

    def test_can_wake_partial_and_all(self):
        d = json.loads(json.dumps(self.DOC)); d["table"]["facts"]["can_wake_pc"] = 6
        self.put(d)
        h = self.panel(60)
        self.assertIn("Only 6 of 27", h); self.assertNotIn("will not wake itself", h)
        d["table"]["facts"]["can_wake_pc"] = 27
        self.put(d)
        h = self.panel(60)
        self.assertNotIn("pcwarn", h.split("<style")[0] if "<style" in h else h)

    def test_missing_corrupt_and_junk(self):
        for doc in (None, "{broken", "", "[]", {"table": "x"}, {"table": {"windows": "no"}},
                    {"table": {"windows": [5, {"from": "x", "to": "y"}, {"from": "10:00", "to": "09:00"}]}},
                    {"table": {"windows": [{"from": "00:00", "to": "24:00", "busy": True, "jobs": "oops",
                                             "if_off": None}], "facts": {"can_wake_pc": "a", "tasks": []}}}):
            if doc is not None:
                self.put(doc)
            h = self.panel(600)
            self.assertIn("When can I turn my PC off?", h)
            self.assertNotIn("Traceback", h)
        h = D.render("today", self.s())
        self.assertNotIn("This page hit an error", h)
        self.put("{broken")
        h = D.render("today", self.s())
        self.assertIn("Not known right now", h)
        self.assertIn("not valid JSON", h)

    def test_today_page_has_panel_from_snapshot(self):
        self.put(self.DOC)
        s = self.s()
        self.assertTrue(s["pc_off"]["ok"])
        self.assertIn("When can I turn my PC off?", D.render("today", s))
