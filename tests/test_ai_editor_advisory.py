"""Lead ruling 24 Nov (AK-88): the AI editor's colour/crop/look notes are advice, never a hold.
Hard holds stay: realistic or AI-made looks, wrong book facts, captions and words, malformed art."""
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "tools", "agents"))
sys.path.insert(0, os.path.join(HERE, "..", "tools"))
import g6_content_reviewer as R  # noqa: E402


def rules(verdict="approve", reasons=None):
    return {"verdict": verdict, "reasons": reasons or [], "escalate": [], "_novel": []}


def ai(verdict, fixes):
    return {"status": "ok", "why": "", "model": "m", "cost_usd": 0.0,
            "answer": {"verdict": verdict, "scores": {}, "what_i_saw": "", "reasons": list(fixes),
                       "fixes": list(fixes), "escalate_why": ""}}


class Advisory(unittest.TestCase):
    def test_colour_and_crop_notes_alone_approve_and_are_logged(self):
        j = R.combine(rules(), ai("revise", ["Recolour in a restrained warm autumn palette, drop the rainbow stripes",
                                             "Re-crop so the page fills the pin, no drop-shadow card"]))
        self.assertEqual(j["verdict"], "approve")
        self.assertEqual(len(j["ai_advice"]), 2)

    def test_a_look_only_reject_does_not_hold_either(self):
        j = R.combine(rules(), ai("reject", ["Open with colour already going on; the palette is too loud"]))
        self.assertEqual(j["verdict"], "approve")

    def test_word_notes_still_send_it_back_with_only_the_word_fix(self):
        j = R.combine(rules(), ai("revise", ["Recolour in softer tones", "Rewrite the caption around this page"]))
        self.assertEqual(j["verdict"], "revise")
        self.assertEqual(j["reasons"], ["AI editor: Rewrite the caption around this page"])
        self.assertEqual(len(j["ai_advice"]), 1)

    def test_hard_matters_still_hold(self):
        for note in ("The hands look like real footage but are AI-made",
                     "Calls the book cottagecore, but that is not in its title",
                     "Regenerate this page so the cat has a coherent body and legs"):
            self.assertNotEqual(R.combine(rules(), ai("reject", [note]))["verdict"], "approve", note)

    def test_rule_reject_and_hard_rule_revise_are_untouched(self):
        self.assertEqual(R.combine(rules("reject", ["health claim"]), ai("approve", []))["verdict"], "reject")
        j = R.combine(rules("revise", ["blocked: video file missing"]), ai("revise", ["Recolour it"]))
        self.assertEqual(j["verdict"], "revise")
        self.assertEqual(j["reasons"], ["blocked: video file missing"])


if __name__ == "__main__":
    unittest.main()
