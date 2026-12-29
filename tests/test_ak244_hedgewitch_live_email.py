"""AK-244: The Hedgewitch's Cottage goes live on its own when KDP's email arrives.

Its title has an apostrophe. KDP may write it curly ("Hedgewitch’s"), and the email agent compared titles
character by character, so it said "the email names none of our books" and the book would never have gone
live without asking the owner. Mocked Gmail (a .eml built from the real 12 Dec KDP subject); no network.
The full path is tested: email -> live.json -> go-live store_live (manifest, sampler) and the live gate.
"""
import datetime as dt
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(REPO, "tools", "agents"))
sys.path.insert(0, os.path.join(REPO, "tools"))
import g8_email_agent as E  # noqa: E402
import g6_golive as GL  # noqa: E402

NOW = dt.datetime(2026, 12, 23, 15, 0, tzinfo=dt.timezone.utc)
SLUG, TITLE, ASIN = "the-hedgewitch-s-cottage", "The Hedgewitch's Cottage", "B0HWTEST01"
FIX = os.path.join(HERE, "fixtures", "g8", "01_kdp_live.eml")


class Off:
    def __call__(self, *a, **k):
        return {"status": "off", "ok": False, "answer": None, "why": "AI is switched off"}


def eml(title_in_mail: str, asin: str = ASIN) -> str:
    """The real KDP fixture, with the 12 Dec subject and Hedgewitch's title and ASIN."""
    s = open(FIX, encoding="utf-8").read()
    s = s.replace("Subject: Your book is now live on Amazon", "Subject: Your paperback book has been published!")
    s = s.replace("Cottagecore Kitchen: A year of cozy kitchen scenes to color", title_in_mail)
    return s.replace("0306406152", asin)


class HedgewitchLive(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="ak244-")
        self.addCleanup(shutil.rmtree, self.root, True)
        self.box = os.path.join(self.root, "_inbox")
        os.makedirs(self.box)
        self.mdir = os.path.join(self.root, "out", SLUG, "marketing")
        os.makedirs(self.mdir)
        for slug, title in ((SLUG, TITLE), ("cottagecore-kitchen", "Cottagecore Kitchen")):
            d = os.path.join(self.root, "out", slug, "marketing")
            os.makedirs(d, exist_ok=True)
            with open(os.path.join(d, "manifest.json"), "w", encoding="utf-8") as f:
                json.dump({"book": {"title": title, "slug": slug}}, f)
        os.makedirs(os.path.join(self.root, "data", "needs"))

    def deliver(self, text, name="hw.eml"):
        with open(os.path.join(self.box, name), "w", encoding="utf-8") as f:
            f.write(text)
        return E.run(self.root, now=NOW, gm=E.MockGmail(self.box), run_job=Off())

    def live(self):
        p = os.path.join(self.root, "out", SLUG, "live.json")
        return json.load(open(p, encoding="utf-8")) if os.path.exists(p) else None

    def test_title_forms_kdp_may_use(self):
        for t in (TITLE, "The Hedgewitch\u2019s Cottage", "THE HEDGEWITCH\u2019S COTTAGE: A Cozy Coloring Book for Adults",
                  "The  Hedgewitch&#39;s\u00a0Cottage"):
            msg = {"id": "m1", "subject": "Your paperback book has been published!",
                   "text": f"Your paperback {t} is now live.\nhttps://www.amazon.com/dp/{ASIN}", "date": None}
            got = E.extract_live(msg, E.known_books(self.root))
            self.assertTrue(got["ok"], f"{t!r}: {got}")
            self.assertEqual(got["slug"], SLUG)

    def test_curly_apostrophe_email_writes_live_json_then_go_live_does_the_rest(self):
        self.deliver(eml("The Hedgewitch\u2019s Cottage: A Cozy Coloring Book"))
        rec = self.live()
        self.assertIsNotNone(rec, "the KDP email did not write live.json")
        self.assertEqual((rec["slug"], rec["asin"], rec["url"]), (SLUG, ASIN, f"https://www.amazon.com/dp/{ASIN}"))
        # the go-live gate opens from that file, and store_live fills in the manifest and the sampler
        book = {"slug": SLUG, "title": TITLE, "live_file": os.path.join(self.root, "out", SLUG, "live.json"),
                "manifest": os.path.join(self.mdir, "manifest.json")}
        gate = GL.live_gate(self.root, book, [])
        self.assertTrue(gate["live"])
        ran = []
        rec = GL.store_live(self.root, book, gate, NOW, site=True,
                            runner=lambda cmd, **k: ran.append(cmd[2]) or type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})())
        self.assertEqual((rec["steps"]["manifest"], rec["steps"]["sampler"], rec["steps"]["site"]), ("ok", "ok", "deployed"))
        self.assertEqual(ran, ["add-book", "deploy", "verify-book"])
        m = json.load(open(book["manifest"], encoding="utf-8"))
        self.assertEqual(m["book"]["amazon_url"], f"https://www.amazon.com/dp/{ASIN}")
        con = sqlite3.connect(os.path.join(self.root, "data", "archive.db"))
        self.assertEqual(con.execute("SELECT title FROM our_titles WHERE asin=?", (ASIN,)).fetchone(), (TITLE,))
        con.close()

    def test_email_for_another_book_never_marks_hedgewitch_live(self):
        """Deliberately wrong input: a live email for a book we don't have."""
        self.deliver(eml("The Hedge Maze Mysteries"))
        self.assertIsNone(self.live())

    def test_second_email_with_a_different_asin_never_overwrites(self):
        self.deliver(eml(TITLE), "a.eml")
        self.deliver(eml(TITLE, "B0HWTEST99"), "b.eml")
        self.assertEqual(self.live()["asin"], ASIN)


if __name__ == "__main__":
    unittest.main()
