"""AK-67: Needs-you cards close themselves only on observed evidence. Includes broken input."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools" / "agents"))
import owner_answers as fa  # noqa: E402
import needs_checks as nc  # noqa: E402

NOW = "2026-11-12T15:00:00Z"


class FakeTransport:
    """routes: substring of URL -> (status, json) or an Exception to raise. Records calls."""

    def __init__(self, routes):
        self.routes, self.calls = routes, []

    def request(self, method, url, headers=None, body=None):
        self.calls.append((method, url))
        for k, v in self.routes.items():
            if k in url:
                if isinstance(v, Exception):
                    raise v
                return v
        return 404, None


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "data" / "needs").mkdir(parents=True)
        (self.root / "data" / "inbox").mkdir(parents=True)

    def tearDown(self):
        self.tmp.cleanup()

    def needs(self, agent, items):
        (self.root / "data" / "needs" / f"{agent}.json").write_text(json.dumps(items), encoding="utf-8")

    def env(self, text):
        (self.root / ".env").write_text(text, encoding="utf-8")

    def write(self, rel, data):
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")

    def replies(self):
        p = self.root / "data" / "inbox" / "replies.jsonl"
        return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines()] if p.exists() else []


class EnvAndFiles(Base):
    def test_env_key_present_closes_with_evidence_and_no_value(self):
        self.env("TIKTOK_BIZ_REFRESH_TOKEN=supersecretvalue\n")
        self.needs("g6_publishers", [{"id": "g6_publishers-tiktok-allow", "what": "Allow", "ticket": "AK-37"}])
        rep = nc.reconcile(self.root, apply=True, probe=False, now=NOW)
        self.assertEqual(rep["closed"], ["g6_publishers-tiktok-allow"])
        r = self.replies()[0]
        self.assertTrue(r["done"])
        self.assertEqual(r["by"], "needs_checks")
        self.assertIn("TIKTOK_BIZ_REFRESH_TOKEN in .env", r["evidence"])
        raw = (self.root / "data" / "inbox" / "replies.jsonl").read_text(encoding="utf-8")
        status = (self.root / "data" / "truth" / "needs_checks.json").read_text(encoding="utf-8")
        self.assertNotIn("supersecretvalue", raw + status)
        # the dashboard/agents read it as an ordinary done answer
        self.assertEqual(fa.verdict(fa.load(self.root)["latest"]["g6_publishers-tiktok-allow"]), "done")

    def test_missing_env_key_stays_open(self):
        self.env("OTHER=1\nTIKTOK_BIZ_REFRESH_TOKEN=\n")       # empty value counts as missing
        self.needs("g6_publishers", [{"id": "g6_publishers-tiktok-allow"}])
        rep = nc.reconcile(self.root, apply=True, probe=False, now=NOW)
        self.assertEqual(rep["closed"], [])
        self.assertEqual(self.replies(), [])
        self.assertEqual(rep["cards"][0]["status"], "not_met")

    def test_no_env_file_at_all_stays_open(self):
        self.needs("x", [{"id": "x-key", "check": {"env": ["SOME_KEY"]}}])
        self.assertEqual(nc.reconcile(self.root, apply=True, probe=False)["closed"], [])

    def test_file_glob_and_outside_repo(self):
        self.needs("x", [{"id": "x-a", "check": {"glob": "data/reports/*.xlsx"}},
                         {"id": "x-b", "check": {"file": "../../etc/passwd"}}])
        rep = nc.reconcile(self.root, probe=False)
        self.assertEqual(rep["closed"], [])
        self.write("data/reports/week1.xlsx", "x")
        rep = nc.reconcile(self.root, probe=False)
        self.assertEqual(rep["closed"], ["x-a"])
        self.assertEqual({c["need_id"]: c["status"] for c in rep["cards"]}["x-b"], "unknown")


class StateAndEmail(Base):
    def test_agent_state_json(self):
        self.needs("g0_drive_backup", [{"id": "g0_drive_backup-failed"}])
        self.write("data/state/g0_drive_backup.json", {"last_result": "FAILED"})
        self.assertEqual(nc.reconcile(self.root, probe=False)["closed"], [])
        self.write("data/state/g0_drive_backup.json", {"last_result": "OK"})
        self.assertEqual(nc.reconcile(self.root, probe=False)["closed"], ["g0_drive_backup-failed"])

    def test_corrupt_state_is_unknown_not_closed(self):
        self.needs("g0_drive_backup", [{"id": "g0_drive_backup-failed"}])
        self.write("data/state/g0_drive_backup.json", "{not json")
        rep = nc.reconcile(self.root, probe=False)
        self.assertEqual(rep["closed"], [])
        self.assertEqual(rep["cards"][0]["status"], "unknown")

    def test_list_selector_in_ledger(self):
        self.needs("g0_spend_tracker", [{"id": "g0_spend_tracker-dom-autorenew"}])
        self.write("data/spend/ledger.json", {"items": [{"id": "dom", "auto_renew": "check"}]})
        self.assertEqual(nc.reconcile(self.root, probe=False)["closed"], [])
        self.write("data/spend/ledger.json", {"items": [{"id": "other", "auto_renew": "on"},
                                                       {"id": "dom", "auto_renew": "on"}]})
        self.assertEqual(nc.reconcile(self.root, probe=False)["closed"], ["g0_spend_tracker-dom-autorenew"])

    def test_email_fact(self):
        self.needs("g6_publishers", [{"id": "x-tiktok-approved", "check": {"email": {"kind": "tiktok_app_approved"}}}])
        self.write("data/g8/facts.jsonl", '{"at": "2026-11-12T10:00:00Z", "kind": "book_live"}\nnot json\n')
        self.assertEqual(nc.reconcile(self.root, probe=False)["closed"], [])
        with open(self.root / "data/g8/facts.jsonl", "a", encoding="utf-8") as fh:
            fh.write('{"at": "2026-11-12T11:00:00Z", "kind": "tiktok_app_approved"}\n')
        self.assertEqual(nc.reconcile(self.root, probe=False)["closed"], ["x-tiktok-approved"])

    def test_jsonl_respects_raised_at(self):
        self.write("data/ai_usage.jsonl", '{"at": "2026-11-01T00:00:00Z", "status": "ok", "called": true}\n')
        self.needs("g6_content_writer", [{"id": "g6_content_writer-ai-pilot-blocked",
                                          "raised_at": "2026-11-10T00:00:00Z"}])
        self.assertEqual(nc.reconcile(self.root, probe=False)["closed"], [])


class ApiProbes(Base):
    def setUp(self):
        super().setUp()
        self.env("CF_API_TOKEN=tok\nCF_ACCOUNT_ID=acc\nYOUTUBE_API_KEY=k3y\n")

    def test_api_down_stays_open(self):
        self.needs("g0_domain", [{"id": "g0_domain-cloudflare-token-email-dns"}])
        t = FakeTransport({"cloudflare": OSError("network down")})
        rep = nc.reconcile(self.root, apply=True, transport=t, now=NOW)
        self.assertEqual(rep["closed"], [])
        self.assertEqual(self.replies(), [])
        self.assertEqual(rep["cards"][0]["status"], "unknown")
        self.assertIn("OSError", rep["cards"][0]["evidence"])

    def test_api_server_error_stays_open(self):
        self.needs("g6_creative_intel", [{"id": "g6_creative_intel-youtube-api-key"}])
        rep = nc.reconcile(self.root, apply=True, transport=FakeTransport({"youtube": (500, None)}))
        self.assertEqual(rep["closed"], [])

    def test_permission_denied_then_granted(self):
        self.needs("g0_domain", [{"id": "g0_domain-cloudflare-token-email-dns"}])
        zone = {"/zones?name=": (200, {"result": [{"id": "z1"}]})}
        denied = FakeTransport({**zone, "dns_records": (200, {}), "routing/rules": (403, {}),
                                "routing/addresses": (403, {})})
        rep = nc.reconcile(self.root, transport=denied)
        self.assertEqual(rep["closed"], [])
        self.assertIn("Email Routing rules", rep["cards"][0]["evidence"])
        ok = FakeTransport({**zone, "dns_records": (200, {}), "routing/rules": (200, {}),
                            "routing/addresses": (200, {})})
        self.assertEqual(nc.reconcile(self.root, transport=ok)["closed"], ["g0_domain-cloudflare-token-email-dns"])

    def test_destination_verified(self):
        self.needs("g0_domain", [{"id": "g0_domain-verify-forwarding"}])
        unver = FakeTransport({"routing/addresses": (200, {"result": [{"email": "a@b", "verified": None}]})})
        self.assertEqual(nc.reconcile(self.root, transport=unver)["closed"], [])
        ver = FakeTransport({"routing/addresses": (200, {"result": [{"email": "a@b",
                                                                     "verified": "2026-11-12T14:00:00Z"}]})})
        self.assertEqual(nc.reconcile(self.root, transport=ver)["closed"], ["g0_domain-verify-forwarding"])

    def test_youtube_key_valid_and_key_never_in_evidence(self):
        self.needs("g6_creative_intel", [{"id": "g6_creative_intel-youtube-api-key",
                                          "check": {"env": ["YOUTUBE_API_KEY"]}}])
        rep = nc.reconcile(self.root, apply=True, transport=FakeTransport({"i18nRegions": (200, {"items": []})}))
        self.assertEqual(rep["closed"], ["g6_creative_intel-youtube-api-key"])
        self.assertNotIn("k3y", json.dumps(self.replies()))

    def test_google_refused_signin(self):
        self.env("GMAIL_REFRESH_TOKEN=r\nYOUTUBE_CLIENT_ID=c\nYOUTUBE_CLIENT_SECRET=s\n")
        self.needs("g8_email_agent", [{"id": "g8_email_agent-connect-gmail-again"}])
        rep = nc.reconcile(self.root, transport=FakeTransport({"oauth2": (400, {"error": "invalid_grant"})}))
        self.assertEqual(rep["closed"], [])
        self.assertEqual(rep["cards"][0]["status"], "not_met")
        good = FakeTransport({"oauth2": (200, {"access_token": "at"}),
                              "gmail/v1/users/me/profile": (200, {"emailAddress": "x@y", "messagesTotal": 3})})
        self.assertEqual(nc.reconcile(self.root, transport=good)["closed"], ["g8_email_agent-connect-gmail-again"])

    def test_no_api_flag_never_probes(self):
        self.needs("g0_domain", [{"id": "g0_domain-verify-forwarding"}])
        t = FakeTransport({})
        rep = nc.reconcile(self.root, transport=t, probe=False)
        self.assertEqual((rep["closed"], t.calls), ([], []))


class BrokenAndSafety(Base):
    def test_malformed_cards_and_files(self):
        self.write("data/needs/broken.json", "{oops")
        self.needs("notalist", {"id": "x"})
        self.needs("mixed", ["string", {"no": "id"}, {"id": ""}, {"id": "ok", "check": "env"},
                             {"id": "weird", "check": {"teleport": True}},
                             {"id": "badjson", "check": {"json": {"file": "x"}}},
                             {"id": "badapi", "check": {"api": {"probe": "rm -rf"}}}])
        rep = nc.reconcile(self.root, apply=True, probe=True, transport=FakeTransport({}))
        self.assertEqual(rep["closed"], [])
        self.assertEqual(self.replies(), [])
        self.assertGreaterEqual(len(rep["bad"]), 4)
        st = {c["need_id"]: c["status"] for c in rep["cards"]}
        self.assertEqual(st["ok"], "none")              # check that isn't a dict: nothing to check
        self.assertEqual(st["weird"], "unknown")
        self.assertEqual(st["badjson"], "unknown")
        self.assertEqual(st["badapi"], "unknown")

    def test_manual_and_agent_cards_never_close(self):
        self.write("data/kdp_reports/inbox/r.xlsx", "x")
        self.needs("g7_outcome_sampler", [{"id": "g7_outcome_sampler-kdp-report"}])
        self.needs("g6_publishers", [{"id": "g6_publishers-tiktok-disclosure"}])
        rep = nc.reconcile(self.root, apply=True, probe=False)
        self.assertEqual(rep["closed"], [])
        self.assertEqual(sorted(c["status"] for c in rep["cards"]), ["agent", "manual"])

    def test_already_closed_is_not_closed_twice_and_idempotent(self):
        self.env("K=1\n")
        self.needs("x", [{"id": "x-k", "check": {"env": ["K"]}}])
        nc.reconcile(self.root, apply=True, probe=False, now=NOW)
        nc.reconcile(self.root, apply=True, probe=False, now=NOW)
        self.assertEqual(len(self.replies()), 1)

    def test_raised_again_after_done_is_checked_again(self):
        self.write("data/state/g0_drive_backup.json", {"last_result": "FAILED"})
        self.write("data/inbox/replies.jsonl", json.dumps({"need_id": "g0_drive_backup-failed",
                                                           "at": "2026-11-11T00:00:00Z", "done": True}) + "\n")
        item = {"id": "g0_drive_backup-failed", "raised_at": "2026-11-12T03:00:00Z"}
        self.needs("g0_drive_backup", [item])
        rep = nc.reconcile(self.root, probe=False)
        self.assertEqual(rep["cards"][0]["status"], "not_met")     # re-raised card is not hidden
        keep, _ = fa.settle(self.root, "g0_drive_backup", [item])   # nor dropped by the agent's settle
        self.assertEqual([k["id"] for k in keep], ["g0_drive_backup-failed"])

    def test_card_own_check_wins_over_known(self):
        self.write("data/state/g0_drive_backup.json", {"last_result": "OK"})
        self.needs("g0_drive_backup", [{"id": "g0_drive_backup-failed", "check": {"manual": True}}])
        self.assertEqual(nc.reconcile(self.root, probe=False)["closed"], [])

    def test_settle_drops_auto_closed_card(self):
        self.env("K=1\n")
        self.needs("x", [{"id": "x-k", "check": {"env": ["K"]}}])
        nc.reconcile(self.root, apply=True, probe=False, now=NOW)
        r = fa.apply_to_files(self.root, "x")
        self.assertEqual(r["open"], 0)
        self.assertEqual(r["acted"][0]["verdict"], "confirmed")


if __name__ == "__main__":
    unittest.main()
