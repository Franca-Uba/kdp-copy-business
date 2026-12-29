"""12 Dec: the owner pressed Done on 'Publish Love Letters ... on KDP' and the factory kept waiting, because only a
slot-ledger line counted. A Done on the card now records the publish itself."""
import json
import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.join(HERE, "..", "tools"), os.path.join(HERE, "..", "tools", "agents")]
import book_factory as bf  # noqa: E402

TITLE = "Love Letters at Hearthside Post"


class PublishDone(unittest.TestCase):
    def make(self, replies, ledger=()):
        root = tempfile.mkdtemp()
        os.makedirs(os.path.join(root, "data", "inbox"))
        with open(os.path.join(root, "data", "inbox", "replies.jsonl"), "w", encoding="utf-8") as f:
            for r in replies:
                f.write(json.dumps(r) + "\n")
        with open(os.path.join(root, "data", "slot_ledger.jsonl"), "w", encoding="utf-8") as f:
            for r in ledger:
                f.write(json.dumps(r) + "\n")
        b = bf.Book(root, "love-letters-at-hearthside-post", log=lambda m: None)
        b.concept = lambda: {"title": TITLE}
        return root, b

    def nid(self):
        return "g0_book_factory-love-letters-at-hearthside-post-publish"

    def ledger(self, root):
        with open(os.path.join(root, "data", "slot_ledger.jsonl"), encoding="utf-8") as f:
            return [json.loads(l) for l in f if l.strip()]

    def test_done_click_counts_as_published(self):
        # the real replies: a note "published", then Done
        root, b = self.make([{"need_id": self.nid(), "at": "2026-12-10T02:03:57Z", "text": "published", "done": False},
                             {"need_id": self.nid(), "at": "2026-12-10T02:05:10Z", "text": "", "done": True}])
        bf.stage_publish(b)
        self.assertEqual(b.f["stages"]["publish"]["status"], "done")
        rows = self.ledger(root)
        self.assertEqual((rows[-1]["kind"], rows[-1]["title"], rows[-1]["at"]), ("publish", TITLE, "2026-12-10T02:05:10Z"))
        bf.stage_publish(b)                      # running again doesn't add a second line
        self.assertEqual(len(self.ledger(root)), 1)

    def test_no_answer_or_note_only_keeps_waiting(self):
        for replies in ([], [{"need_id": self.nid(), "at": "2026-12-10T02:03:57Z", "text": "published", "done": False}],
                        [{"need_id": self.nid(), "at": "2026-12-10T02:03:57Z", "text": "no, not yet", "done": True}],
                        [{"need_id": "some-other-card", "at": "2026-12-10T02:03:57Z", "text": "", "done": True}]):
            root, b = self.make(replies)
            with self.assertRaises(bf.Stop):
                bf.stage_publish(b)
            self.assertEqual(self.ledger(root), [])

    def test_refused_record_is_reported_not_lost(self):
        # two publishes already that week: the 2-a-week rule refuses a third, and the card says so
        full = [{"v": 1, "id": i, "recorded_at": "2026-12-08T10:00:00Z", "kind": "publish", "format": "paperback",
                 "title": f"Book {i}", "at": "2026-12-08T10:00:00Z"} for i in (1, 2)]
        root, b = self.make([{"need_id": self.nid(), "at": "2026-12-10T02:05:10Z", "text": "", "done": True}], full)
        with self.assertRaises(bf.Stop) as cm:
            bf.stage_publish(b)
        self.assertIn("pressed Done", str(cm.exception))


if __name__ == "__main__":
    unittest.main()
