"""Tests for the shared Canopy ledger, Gate 1's ledger/archive logging and the
G1 Keyword Scout (AK-27). Mostly broken input. No network: every Canopy call is mocked.

    python -m unittest tests/test_g1_keyword_scout.py -v
"""
import contextlib
import datetime as dt
import io
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE / "tools"))
sys.path.insert(0, str(HERE / "tools" / "agents"))
import canopy_ledger as L  # noqa: E402
import niche_gate as G  # noqa: E402
import g1_keyword_scout as S  # noqa: E402

REQUIRED_STATE_KEYS = {"agent_id", "name", "group", "kind", "status", "reason", "ticket", "last_run",
                       "last_result", "inputs", "outputs", "metrics", "quality", "honesty"}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        self.db = self.d / "archive.db"
        self.con = L.connect(self.db)

    def tearDown(self):
        self.con.close()
        self.tmp.cleanup()

    def fill(self, purpose, n, at=None):
        at = at or L.now()
        self.con.executemany("INSERT INTO canopy_requests (at, purpose, asin, ok, note) VALUES (?,?,?,?,?)",
                             [(at, purpose, None, 1, None)] * n)
        self.con.commit()


# ------------------------------------------------------------------ ledger --

class LedgerTests(Base):
    def test_caps_add_up_to_free_tier(self):
        self.assertEqual(sum(L.CAPS.values()), L.TOTAL_CAP)

    def test_fresh_month(self):
        self.assertEqual(L.remaining(self.con, "gate1"), L.CAPS["gate1"])
        self.assertEqual(L.remaining(self.con, "scout"), L.CAPS["scout"])

    def test_gate1_and_scout_never_eat_the_sampler_reserve(self):
        self.fill("gate1", L.CAPS["gate1"])
        self.fill("scout", L.CAPS["scout"])
        self.assertEqual(L.remaining(self.con, "gate1"), 0)
        self.assertEqual(L.remaining(self.con, "scout"), 0)
        self.assertEqual(L.remaining(self.con, "sampler"), L.CAPS["sampler"])

    def test_sampler_overspend_shrinks_the_others_not_the_total(self):
        # the sampler can be run with a higher --monthly-cap; the total must still hold
        over = L.CAPS["sampler"] + 20
        self.fill("sampler", over)
        left = L.TOTAL_CAP - over - L.CAPS["scout"] - L.CAPS["keywords"]
        self.assertEqual(L.remaining(self.con, "gate1"), left)
        self.fill("gate1", left)
        self.assertEqual(L.remaining(self.con, "gate1"), 0)
        self.assertEqual(L.remaining(self.con, "scout"), L.CAPS["scout"])

    def test_unknown_purposes_count_toward_total(self):
        self.fill("manual", L.TOTAL_CAP - 5)
        self.assertEqual(L.remaining(self.con, "gate1"), 0)

    def test_last_month_does_not_count(self):
        self.fill("gate1", L.CAPS["gate1"], at="2000-01-15T00:00:00Z")
        self.assertEqual(L.remaining(self.con, "gate1"), L.CAPS["gate1"])

    def test_unknown_purpose_rejected(self):
        with self.assertRaises(ValueError):
            L.remaining(self.con, "Gate1")

    def test_spend_refuses_without_calling(self):
        self.fill("scout", L.CAPS["scout"])
        called = []
        with self.assertRaises(L.BudgetExceeded):
            L.spend(self.con, "scout", lambda: called.append(1))
        self.assertEqual(called, [])
        self.assertEqual(L.used(self.con, "scout"), L.CAPS["scout"])

    def test_failed_call_still_counts(self):
        def boom():
            raise ConnectionResetError("dropped")
        with self.assertRaises(ConnectionResetError):
            L.spend(self.con, "gate1", boom, label="X")
        row = self.con.execute("SELECT ok, note FROM canopy_requests").fetchone()
        self.assertEqual(row[0], 0)
        self.assertIn("ConnectionResetError", row[1])
        self.assertEqual(L.used(self.con, "gate1"), 1)

    def test_bad_response_marked_not_ok(self):
        L.spend(self.con, "gate1", lambda: {"errors": ["x"]}, ok=lambda d: not d.get("errors"))
        L.spend(self.con, "gate1", lambda: None, ok=lambda d: d["data"])  # ok() itself crashes
        self.assertEqual([r[0] for r in self.con.execute("SELECT ok FROM canopy_requests")], [0, 0])

    def test_row_written_before_the_call(self):
        seen = []
        L.spend(self.con, "scout", lambda: seen.append(L.used(self.con, "scout")) or {})
        self.assertEqual(seen, [1])  # a crash mid-call would still be counted


# ------------------------------------------------------------------ gate 1 --

def fake_canopy(listings=50, ranks=None, fail_asins=(), errors_on=None):
    ranks = ranks if ranks is not None else [5_000 * (i + 1) for i in range(10)]

    def call(q, label):
        if errors_on == label:
            return {"errors": [{"message": "rate limited"}]}
        if label == "autocomplete":
            return {"data": {"amazonSearchAutocompleteResults": [{"suggestion": "a coloring book"}]}}
        if label == "search":
            return {"data": {"amazonProductSearchResults": {"productResults": {"results": [
                {"asin": f"B{i:09d}", "title": f"T{i}", "price": {"display": "$9.99"}}
                for i in range(listings)]}}}}
        if label in fail_asins:
            raise TimeoutError("slow")
        i = int(label[1:])
        r = ranks[i] if i < len(ranks) else None
        return {"data": {"amazonProduct": {
            "asin": label, "title": f"T{i}", "ratingsTotal": 50, "rating": 4.5,
            "bestSellerRankings": ([{"categoryName": "Books", "rank": r}] if r else []) +
                                  [{"categoryName": "Adult Coloring Books", "rank": 40}]}}}
    return call


class GateTests(Base):
    def test_good_niche_passes_and_counts_requests(self):
        res = G.assess("x coloring book", "k", 10, fake_canopy())
        self.assertEqual(res["verdict"], "PASS")
        self.assertEqual(res["requests_used"], 12)
        self.assertTrue(all(s["observed_at"] for s in res["snapshots"]))

    def test_thin_results_stop_before_lookups(self):
        calls = []
        inner = fake_canopy(listings=20)

        def call(q, label):
            calls.append(label)
            return inner(q, label)
        res = G.assess("brutalist", "k", 10, call)
        self.assertEqual(res["verdict"], "INSUFFICIENT-DATA")
        self.assertEqual(calls, ["autocomplete", "search"])
        self.assertEqual(res["requests_used"], 2)

    def test_autocomplete_schema_error_is_recorded_not_silent(self):
        # the AK-10 query failed validation on every call and showed as an empty list
        res = G.assess("x", "k", 10, fake_canopy(errors_on="autocomplete"))
        self.assertIn("autocomplete_error", res["evidence"])
        self.assertNotIn("autocomplete", res["evidence"])
        self.assertEqual(res["verdict"], "PASS")  # still not fatal to the gate

    def test_parse_autocomplete_shapes(self):
        self.assertEqual(G.parse_autocomplete(ac(" Frog  Coloring Book ", "", None)), ["frog coloring book"])
        self.assertEqual(G.parse_autocomplete(ac()), [])
        for bad in (None, [], {"errors": [1]}, {"data": None}, {"data": {"amazonSearchAutocompleteResults": {"suggestions": ["x"]}}}):
            self.assertIsNone(G.parse_autocomplete(bad))

    def test_search_error_is_insufficient_not_a_guess(self):
        res = G.assess("x", "k", 10, fake_canopy(errors_on="search"))
        self.assertEqual(res["verdict"], "INSUFFICIENT-DATA")

    def test_budget_runs_out_mid_assessment(self):
        self.fill("gate1", L.CAPS["gate1"] - 5)  # only 5 left: autocomplete, search, 3 lookups
        inner = fake_canopy()

        def call(q, label):
            return L.spend(self.con, "gate1", lambda: inner(q, label))
        res = G.assess("x", "k", 10, call)
        self.assertEqual(res["verdict"], "INSUFFICIENT-DATA")
        self.assertIn("budget", " ".join(res["reasons"]))
        self.assertEqual(res["requests_used"], 5)
        self.assertEqual(L.used(self.con, "gate1"), L.CAPS["gate1"])

    def test_record_archives_ranks_verdict_and_autocomplete(self):
        res = G.assess("Cosy Cat Coloring Book", "k", 10, fake_canopy(ranks=[1000, None, 3000, 4000, 5000, 6000]))
        G.record(self.con, res)
        n = self.con.execute("SELECT COUNT(*) FROM snapshots WHERE source='canopy-gate1'").fetchone()[0]
        self.assertEqual(n, 10)  # unranked in Books but ranked in a subcategory: still an observation
        res["snapshots"].append({"observed_at": L.now(), "asin": "BEMPTY", "books_rank": None, "sub_rank": None})
        G.record(self.con, res)
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM snapshots WHERE asin='BEMPTY'").fetchone()[0], 0)
        kw, verdict = self.con.execute("SELECT keyword, verdict FROM gate1_results").fetchone()
        self.assertEqual(kw, "cosy cat coloring book")
        self.assertEqual(self.con.execute("SELECT term FROM autocomplete").fetchone()[0], kw)

    def test_record_skips_autocomplete_that_failed(self):
        res = G.assess("x", "k", 10, fake_canopy(errors_on="autocomplete"))
        res["evidence"]["autocomplete_error"] = "boom"
        G.record(self.con, res)
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM autocomplete").fetchone()[0], 0)

    def run_main(self, *argv):
        out = io.StringIO()
        with mock.patch.object(sys, "argv", ["niche_gate.py", *argv]), \
                mock.patch.dict("os.environ", {"CANOPY_KEY": "test"}), \
                contextlib.redirect_stdout(out):
            return G.main(), out.getvalue()

    def test_main_refuses_when_assessment_does_not_fit(self):
        self.fill("gate1", L.CAPS["gate1"] - 5)  # 5 left, needs 12
        with mock.patch.object(G, "gql", side_effect=AssertionError("network called")):
            code, out = self.run_main("x coloring book", "--db", str(self.db))
        self.assertEqual(code, 3)
        self.assertIn("NOT RUN", out)
        self.assertEqual(L.used(self.con, "gate1"), L.CAPS["gate1"] - 5)

    def test_main_logs_every_request_and_archives(self):
        fake = fake_canopy()
        labels = iter(["autocomplete", "search"] + [f"B{i:09d}" for i in range(10)])
        with mock.patch.object(G, "gql", side_effect=lambda q, k: fake(q, next(labels))):
            code, _ = self.run_main("x coloring book", "--db", str(self.db))
        self.assertEqual(code, 0)
        self.assertEqual(L.used(self.con, "gate1"), 12)
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM gate1_results").fetchone()[0], 1)

    def test_main_missing_archive(self):
        code, out = self.run_main("x", "--db", str(self.d / "nope.db"))
        self.assertEqual(code, 2)


# ------------------------------------------------------------------- scout --

def ac(*sugg):
    # the live shape, checked 2026-11-07
    return {"data": {"amazonSearchAutocompleteResults": [{"suggestion": s} for s in sugg]}}


class ScoutTests(Base):
    T = dt.datetime(2026, 11, 7, 12, tzinfo=dt.timezone.utc)

    def run_scout(self, fetch, key="k", themes=("mushroom",), max_requests=6, trends=None, dry=False, t=None):
        trends_path = self.d / "trends.json"
        if trends is not None:
            trends_path.write_text(trends, encoding="utf-8")
        return S.run(self.db, self.d / "state", self.d / "needs", self.d / "out" / "candidates.json",
                     trends_path, themes=list(themes), max_requests=max_requests, dry_run=dry,
                     key=key, fetch=fetch, t=t or self.T)

    def state(self):
        return json.loads((self.d / "state" / "g1_keyword_scout.json").read_text(encoding="utf-8"))

    def needs(self):
        return json.loads((self.d / "needs" / "g1_keyword_scout.json").read_text(encoding="utf-8"))

    def test_ranks_and_writes_contract_files(self):
        def fetch(term, key):
            return ac("mushroom coloring book for adults", "mushroom coloring book",
                      "coloring book for adults", "mushroom cookbook")
        res = self.run_scout(fetch, max_requests=3)
        st = self.state()
        self.assertTrue(REQUIRED_STATE_KEYS <= st.keys())
        self.assertEqual(st["status"], "LIVE")
        self.assertEqual(st["honesty"], "live")
        self.assertEqual(st["metrics"]["requests_this_run"], 3)
        self.assertEqual(self.needs(), [])
        kws = [c["keyword"] for c in res["candidates"]]
        self.assertNotIn("mushroom cookbook", kws)  # not a colouring search
        self.assertEqual(res["next_for_gate1"][0], "mushroom coloring book for adults")
        broad = next(c for c in res["candidates"] if c["keyword"] == "coloring book for adults")
        self.assertIn("too broad", " ".join(broad["reasons"]))
        self.assertEqual(L.used(self.con, "scout"), 3)
        self.assertFalse(list((self.d / "state").glob("*.tmp")))

    def test_trademarks_and_health_claims_excluded(self):
        res = self.run_scout(lambda t, k: ac("disney princess coloring book", "anxiety relief coloring book",
                                             "pokémon coloring book", "frog coloring book"), max_requests=1)
        why = {e["keyword"]: e["why"] for e in res["excluded"]}
        self.assertIn("trademark", why["disney princess coloring book"])
        self.assertIn("health", why["anxiety relief coloring book"])
        self.assertIn("pokémon coloring book", why)
        self.assertEqual([c["keyword"] for c in res["candidates"]], ["frog coloring book"])

    def test_word_boundaries_in_exclusions(self):
        # "stitch" must not hit "stitching"; "mario" must not hit "marionette"
        res = self.run_scout(lambda t, k: ac("cross stitching coloring book", "marionette coloring book"),
                             max_requests=1)
        self.assertEqual(res["excluded"], [])

    def test_garbage_responses_write_nothing_and_abort(self):
        replies = iter([ac(), {"errors": ["x"]}, None, "not json", ac("owl coloring book")])
        calls = []

        def fetch(term, key):
            calls.append(term)
            r = next(replies)
            if r == "not json":
                raise ValueError("bad json")
            return r
        res = self.run_scout(fetch, max_requests=6)
        # {"errors"} and None are unusable; [] is a valid empty answer
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM autocomplete").fetchone()[0], 1)
        self.assertEqual(res["run"]["failed"], 3)
        self.assertEqual(len(calls), 4)
        self.assertIn("stopped after 3", " ".join(res["run"]["notes"]))
        self.assertEqual(L.used(self.con, "scout"), 4)  # failures still cost budget
        self.assertEqual(self.state()["status"], "WAITING")

    def test_all_failures_marked_failed(self):
        res = self.run_scout(lambda t, k: (_ for _ in ()).throw(TimeoutError()), max_requests=2)
        self.assertEqual(res["run"]["failed"], 2)
        self.assertEqual(self.state()["last_result"], "FAILED")

    def test_cache_prevents_paying_twice(self):
        calls = []

        def fetch(term, key):
            calls.append(term)
            return ac("mushroom coloring book")
        # The ledger stamps each answer with the real clock, so the runs start from today, not the fixed self.T
        # (with self.T the "40 days later" run fell inside the 30-day cache once the real date passed 17 Nov).
        t0 = dt.datetime.now(dt.timezone.utc)
        self.run_scout(fetch, max_requests=3, t=t0)
        self.run_scout(fetch, max_requests=3, t=t0 + dt.timedelta(days=1))
        self.assertEqual(len(calls), 6)
        self.assertEqual(len(set(calls)), 6)
        calls.clear()
        self.run_scout(fetch, max_requests=6, t=t0 + dt.timedelta(days=40))
        self.assertEqual(len(calls), 6)  # the cache expired; old terms come back

    def test_budget_used_ranks_from_cache(self):
        self.run_scout(lambda t, k: ac("mushroom coloring book for adults"), max_requests=1)
        self.fill("scout", L.CAPS["scout"])
        res = self.run_scout(lambda t, k: self.fail("must not call"), max_requests=6)
        self.assertEqual(res["run"]["made"], 0)
        self.assertEqual(self.state()["honesty"], "delayed")
        self.assertEqual(res["next_for_gate1"], ["mushroom coloring book for adults"])

    def test_no_key_no_cache_asks_owner(self):
        self.run_scout(lambda t, k: self.fail("must not call"), key=None)
        self.assertEqual(self.state()["status"], "WAITING")
        self.assertEqual(self.needs()[0]["kind"], "info")

    def test_gate1_reuse_and_judged_keywords(self):
        L.save_autocomplete(self.con, "frog coloring book", "gate1", ["frog coloring book for adults", "frog coloring book"])
        self.con.execute("INSERT INTO gate1_results VALUES (?,?,?,?,?,?)",
                         ("2026-11-01T00:00:00Z", "frog coloring book", "FAIL", 12, "[]", "{}"))
        self.con.commit()
        L.save_autocomplete(self.con, "owl coloring book", "gate1", ["owl coloring book", "snowy owl coloring book"])
        res = self.run_scout(lambda t, k: self.fail("no"), max_requests=0)
        self.assertEqual(res["next_for_gate1"], ["owl coloring book", "snowy owl coloring book"])
        status = {c["keyword"]: c["status"] for c in res["candidates"]}
        self.assertEqual(status["frog coloring book"], "judged FAIL 2026-11-01")
        self.assertEqual(status["frog coloring book for adults"], "variant of frog coloring book (judged FAIL)")
        self.assertEqual(status["snowy owl coloring book"], "ready for Gate 1")  # owl was not judged

    def test_corrupt_trends_and_cache_rows_ignored(self):
        L.save_autocomplete(self.con, "x", "gate1", [])
        self.con.execute("INSERT INTO autocomplete VALUES (?,?,?,?)", (L.now(), "y", "gate1", "{not json"))
        self.con.execute("INSERT INTO autocomplete VALUES (?,?,?,?)", (L.now(), "z", "gate1", '{"a": 1}'))
        self.con.commit()
        for bad in ("{oops", "[]", '{"themes": "frog"}', '{"themes": [1, null, {"theme": 3}]}'):
            res = self.run_scout(lambda t, k: ac("owl coloring book"), max_requests=1, trends=bad,
                                 t=dt.datetime.now(dt.timezone.utc))
            self.assertEqual(res["run"]["notes"], [])

    def test_trend_themes_go_first_and_boost(self):
        calls = []

        def fetch(term, key):
            calls.append(term)
            return ac("axolotl coloring book", "mushroom coloring book")
        res = self.run_scout(fetch, max_requests=1,
                             trends='{"themes": [{"theme": "Axolotl"}, {"theme": "skip", "feed_scout": false}]}')
        self.assertEqual(calls, ["axolotl coloring book"])
        top = res["candidates"][0]
        self.assertEqual(top["keyword"], "axolotl coloring book")
        self.assertIn("rising theme", " ".join(top["reasons"]))

    def test_dry_run_spends_and_writes_nothing(self):
        res = self.run_scout(lambda t, k: self.fail("no"), dry=True, max_requests=4)
        self.assertEqual(len(res["run"]["planned"]), 4)
        self.assertEqual(L.used(self.con, "scout"), 0)
        self.assertFalse((self.d / "state").exists())

    def test_pick_quality_needs_five_judgements(self):
        self.run_scout(lambda t, k: ac(*[f"{a} coloring book" for a in "owl fox bee elk yak".split()]),
                       max_requests=1)
        self.assertIsNone(self.state()["quality"]["score"])
        for i, kw in enumerate(f"{a} coloring book" for a in "owl fox bee elk yak".split()):
            self.con.execute("INSERT INTO gate1_results VALUES (?,?,?,?,?,?)",
                             ("2026-11-08T00:00:00Z", kw, "PASS" if i < 2 else "FAIL", 12, "[]", "{}"))
        self.con.commit()
        self.run_scout(lambda t, k: ac(), max_requests=0, t=self.T + dt.timedelta(days=2))
        self.assertEqual(self.state()["quality"]["score"], 0.4)

    def test_missing_archive(self):
        with self.assertRaises(FileNotFoundError):
            S.run(self.d / "nope.db", self.d, self.d, self.d / "c.json", self.d / "t.json", key="k")


if __name__ == "__main__":
    unittest.main()
