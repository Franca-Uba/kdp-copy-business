"""AK-107: platform text limits as the route (Buffer) enforces them, and a refused post is not lost.

16 Nov: Buffer refused cottagecore-kitchen:pinterest:2026-11-19:09 with "Pinterest posts cannot exceed
500 characters" (Pinterest itself allows 800). Nothing checked it before sending, and a reject is
never redrafted, so the slot was lost.
"""
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import g6_fixtures as F  # noqa: E402,F401  (sets sys.path)
import g6_coordinator as C  # noqa: E402
import g6_content_reviewer as R  # noqa: E402
import g6_content_writer as W  # noqa: E402
from test_g6_coordinator import NOW, Base  # noqa: E402

LIM = C.RULES["pinterest"]["text_max"]
OK_TITLE = "Cozy kitchen coloring page"


def problems(text, title=OK_TITLE):
    return C.copy_problems("pinterest", title, text)


class Limits(unittest.TestCase):
    def test_pinterest_limit_sits_under_buffers_500(self):
        self.assertLessEqual(LIM, 500)
        self.assertGreaterEqual(LIM, 480)                    # a small safety margin, not a big cut

    def test_writer_and_coordinator_limits_agree(self):
        for plat, r in C.RULES.items():
            self.assertEqual(W.LIMITS[plat]["text"], r["text_max"], plat)
            if "title" in W.LIMITS[plat]:
                self.assertEqual(W.LIMITS[plat]["title"], r["title_max"], plat)
        self.assertEqual(W.text_len("🍵a"), C.text_len("🍵a"))

    def test_501_500_and_the_limit_itself(self):
        self.assertTrue(any("text over" in p for p in problems("a" * 501)))
        self.assertTrue(any("text over" in p for p in problems("a" * 500)))      # Buffer's own edge
        self.assertFalse(any("text over" in p for p in problems("a" * LIM)))
        self.assertTrue(any("text over" in p for p in problems("a" * (LIM + 1))))

    def test_emoji_and_multibyte_count_as_buffer_counts_them(self):
        # Python counts code points; an emoji outside the BMP is 2 UTF-16 units, which is how JavaScript
        # (Buffer's composer) measures length. 245 such emoji = 245 code points but 490 UTF-16 units.
        t = "\U0001F375" * 246                                  # 246 code points, 492 UTF-16 units
        self.assertTrue(any("text over" in p for p in problems(t)))
        self.assertFalse(any("text over" in p for p in problems("é" * LIM)))   # 1 unit each

    def test_instagram_line_breaks_count_twice(self):
        lim = C.RULES["instagram"]["text_max"]
        self.assertLessEqual(lim, 2196)                          # Buffer's API limit for Instagram
        flat = "a" * (lim - 10)
        self.assertFalse(any("text over" in p for p in C.copy_problems("instagram", "", flat)))
        broken = "a" * (lim - 10) + "\n" * 6                      # 6 breaks = 12 units: over
        self.assertTrue(any("text over" in p for p in C.copy_problems("instagram", "", broken)))

    def test_youtube_bytes_and_angle_brackets(self):
        t = "é" * 2600                                         # 2600 characters but 5200 bytes
        self.assertTrue(any("bytes" in p for p in C.copy_problems("youtube_shorts", "A title", t)))
        self.assertTrue(any("< or >" in p for p in C.copy_problems("youtube_shorts", "Cozy <3", "fine")))
        self.assertFalse(any("< or >" in p for p in C.copy_problems("pinterest", OK_TITLE, "Cozy <3")))

    def test_youtube_description_is_trimmed_by_bytes(self):
        import g6_publishers as P
        src = open(P.__file__, encoding="utf-8").read()
        self.assertIn('.encode("utf-8")[:5000]', src)
        d = ("é" * 3000 + "\n\n#Shorts").encode("utf-8")[:5000].decode("utf-8", "ignore")
        self.assertLessEqual(len(d.encode("utf-8")), 5000)

    def test_empty_text(self):
        self.assertIn("empty text", problems(""))
        self.assertIn("empty text", problems("   "))

    def test_reviewer_sends_an_over_long_pin_back_not_rejects_it(self):
        post = {"post_id": "b:pinterest:2026-11-19:09", "platform": "pinterest", "date": "2026-11-19",
                "angle": "slow_evening", "asset_variant_id": "b:pin:t0", "title": OK_TITLE,
                "text": "A cozy page with bold lines for a slow evening. " * 12, "hashtags": []}
        j = R.judge(post, {"score": 80, "verdict": "strong", "components": {"hook": 0.8, "legibility": 0.8}},
                    [], {"seen": {"pinterest": {"angles": {"slow_evening"}, "formats": {"pinterest_pin"}}}},
                    dict(R.DEFAULTS))
        self.assertEqual(j["verdict"], "revise")
        self.assertTrue(any(r.startswith("text over") for r in j["reasons"]))
        self.assertIn("rewrites it first", R.ai_skip_why(j, True, R._due("2026-11-19")))  # no AI check spent

    def test_writer_shortens_to_fit_keeping_the_hook_and_the_ai_label(self):
        parts = ["Put the kettle on.", "x " * 300, "Cottagecore Kitchen is a cozy coloring book.", "Save this pin."]
        out = W.fit_text(parts, LIM, "Made with AI; colored by hand.")
        self.assertLessEqual(C.text_len(out), LIM)
        self.assertTrue(out.startswith("Put the kettle on."))
        self.assertTrue(out.endswith("Made with AI; colored by hand."))
        self.assertIn("Save this pin.", out)                  # shorter parts still fit after a long one is dropped
        long_first = W.fit_text(["word " * 200], 100)
        self.assertLessEqual(len(long_first), 100)
        self.assertTrue(long_first.endswith("…"))
        self.assertEqual(W.fit_text([], LIM), "")


class RefusedPostIsReplanned(Base):
    def first_pin(self, doc):
        return next(p for p in doc["posts"] if p["platform"] == "pinterest")

    def refuse(self, pid, text):
        C.append_event(str(self.ledger), pid, "failed", NOW, kind="rejected", why="Buffer: Invalid post: Pinterest posts cannot "
            "exceed 500 characters.", sent_text=text)

    def planned_count(self, pid):
        return sum(1 for e in self.events() if e["post_id"] == pid and e["event"] == "planned")

    def test_rewritten_after_a_refusal_gets_a_new_plan_unchanged_does_not(self):
        doc = F.copy_doc(self.manifest)
        self.run_(self.write_copy(doc))
        pin = self.first_pin(doc)
        pid = pin.get("slot_id") or pin.get("post_id")
        self.refuse(pid, pin["text"])
        n = self.planned_count(pid)
        self.run_(self.write_copy(doc))                        # same words: refused again would be pointless
        self.assertEqual(self.planned_count(pid), n)
        pin["text"] = "A shorter pin about a cozy kitchen page with bold, easy lines."
        self.run_(self.write_copy(doc))
        self.assertEqual(self.planned_count(pid), n + 1)


if __name__ == "__main__":
    unittest.main()
