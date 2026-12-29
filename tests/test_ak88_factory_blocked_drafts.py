"""AK-88: a few draft posts blocked by a check must not fail a whole book (Toadstool Hollow, 16 Nov:
1 duplicate pin title out of 52 stopped the book before its publish step). Broken input included."""
import json
import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "tools"))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "tools", "agents"))
import book_factory as F  # noqa: E402


class FakeBook:
    def __init__(self, root):
        self.root, self.slug, self.log = root, "bk", lambda *a, **k: None
        self.dir = os.path.join(root, "out", "bk")
        os.makedirs(os.path.join(self.dir, "marketing", "posts"), exist_ok=True)
        with open(os.path.join(self.dir, "g6-brief.locked"), "w") as f:
            f.write("x")

    def p(self, *parts):
        return os.path.join(self.dir, *parts)


def posts(n, blocked):
    return {"posts": [{"post_id": f"p{i}", "status": "blocked" if i < blocked else "draft"} for i in range(n)]}


class BlockedShare(unittest.TestCase):
    def test_counts_and_survives_bad_files(self):
        d = tempfile.mkdtemp()
        p = os.path.join(d, "posts.json")
        self.assertEqual(F.blocked_share(p), (0, 0))                      # missing
        for raw in ("{not json", "null", "7", '{"posts": "x"}'):
            with open(p, "w") as f:
                f.write(raw)
            self.assertEqual(F.blocked_share(p)[1], 0, raw)
        with open(p, "w") as f:
            json.dump({"posts": [{"status": "blocked"}, {"status": "draft"}, "junk", None, {"status": None}]}, f)
        self.assertEqual(F.blocked_share(p), (3, 1))
        with open(p, "w") as f:
            json.dump([{"status": "blocked"}], f)                          # a bare list is accepted too
        self.assertEqual(F.blocked_share(p), (1, 1))


class Stage(unittest.TestCase):
    """Calls the real book_factory.marketing_intel with every tool faked."""

    def run_stage(self, writer_rc, n, blocked, write=True):
        root = tempfile.mkdtemp()
        b = FakeBook(root)
        pj = os.path.join(b.p("marketing", "posts"), "posts.json")

        def fake_run(args, log, **kw):
            if os.path.basename(args[0]) == "g6_content_writer.py":
                if write:
                    with open(pj, "w") as f:
                        json.dump(posts(n, blocked), f)
                return writer_rc, f"{n} drafts ({blocked} blocked)"
            return 0, "ok"
        orig = F.run_tool
        F.run_tool = fake_run
        try:
            return F.marketing_intel(b, b.p("marketing", "manifest.json"))
        finally:
            F.run_tool = orig

    def test_one_of_52_blocked_is_not_a_failure(self):
        note = self.run_stage(3, 52, 1)
        self.assertIn("1 of 52 draft posts blocked", note)
        self.assertIn("posts drafted and scored", note)          # the stage carried on to scoring

    def test_exactly_a_fifth_passes_and_just_over_fails(self):
        self.run_stage(3, 50, 10)
        with self.assertRaises(F.Stop):
            self.run_stage(3, 50, 11)

    def test_all_blocked_or_nothing_written_fails(self):
        with self.assertRaises(F.Stop):
            self.run_stage(3, 10, 10)
        with self.assertRaises(F.Stop):
            self.run_stage(3, 0, 0)
        with self.assertRaises(F.Stop):
            self.run_stage(3, 52, 1, write=False)          # says 3 but left no file: never trusted

    def test_any_other_error_code_still_fails(self):
        for rc in (1, 2, 4, -1):
            with self.assertRaises(F.Stop):
                self.run_stage(rc, 52, 0)

    def test_clean_run_still_passes(self):
        self.assertNotIn("blocked", self.run_stage(0, 52, 0))


if __name__ == "__main__":
    unittest.main()
