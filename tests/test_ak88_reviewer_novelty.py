"""AK-88: novelty alone (first post / new angle / new format) no longer needs the owner's explicit OK
once the independent AI editor has approved the post. Everything else still fails closed."""
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "tools", "agents"))
import g6_content_reviewer as R  # noqa: E402


def rules(esc, novel, verdict="approve"):
    return {"verdict": verdict, "reasons": ["passes every check"], "escalate": list(esc) if verdict == "approve" else [],
            "score": 70, "_esc_all": list(esc), "_novel": list(novel)}


def ai(verdict="approve", status="ok", why=""):
    if status not in ("ok", "cached"):
        return {"status": status, "why": why or "low memory"}
    return {"status": status, "why": "", "model": "sonnet", "cost_usd": 0.0,
            "answer": {"verdict": verdict, "scores": {}, "what_i_saw": "a page", "reasons": ["fine"],
                       "fixes": [], "escalate_why": "taste call" if verdict == "escalate" else ""}}


NOVEL = ["first post on tiktok"]


class Novelty(unittest.TestCase):
    def test_ai_approved_novelty_goes_to_veto_window(self):
        j = R.combine(rules(NOVEL, NOVEL), ai())
        self.assertEqual(j["verdict"], "approve")
        self.assertEqual(j["escalate"], [])
        self.assertEqual(j["novelty_waived"], NOVEL)

    def test_cached_ai_verdict_counts_too(self):
        self.assertEqual(R.combine(rules(NOVEL, NOVEL), ai(status="cached"))["escalate"], [])

    def test_safety_escalations_survive(self):
        esc = NOVEL + ["near-miss on health wording: 'stress'", "names a brand: 'copic'"]
        j = R.combine(rules(esc, NOVEL), ai())
        self.assertEqual(j["escalate"], esc[1:])

    def test_ai_unavailable_is_held_in_the_ai_queue_not_on_her_card(self):
        # AK-107: unjudged = held for the AI editor, never released, never on the owner's card; she is
        # asked afterwards only for real human-judgement cases (novelty is left out: AI approval waives it)
        esc = NOVEL + ["names a brand: 'copic'"]
        for st in ("unavailable", "capped", "low_memory", "invalid", "garbage"):
            j = R.combine(rules(esc, NOVEL), ai(status=st))
            self.assertEqual(j["escalate"], [], st)
            self.assertIn("waiting for the AI editor", j["ai_pending"], st)
            self.assertEqual(j["after_ai"], ["names a brand: 'copic'"], st)
            rec = j | {"queued_at": None, "deadline": None}
            self.assertFalse(R.release(rec, R.DEFAULTS, None, False)["ok"], st)

    def test_ai_off_keeps_old_rules(self):
        j = R.combine(rules(NOVEL, NOVEL), {"status": "off", "why": "off"})
        self.assertEqual(j["escalate"], NOVEL)

    def test_ai_escalate_keeps_novelty_and_adds_its_reason(self):
        j = R.combine(rules(NOVEL, NOVEL), ai("escalate"))
        self.assertIn("first post on tiktok", j["escalate"])
        self.assertTrue(any("AI editor asks you" in e for e in j["escalate"]))

    def test_ai_reject_and_rules_reject_are_final(self):
        self.assertEqual(R.combine(rules(NOVEL, NOVEL), ai("reject"))["verdict"], "reject")
        j = R.combine(rules(NOVEL, NOVEL, verdict="reject"), ai())
        self.assertEqual(j["verdict"], "reject")

    def test_missing_novel_key_is_safe(self):          # a rules dict from older code
        r = rules(NOVEL, NOVEL)
        del r["_novel"]
        self.assertEqual(R.combine(r, ai())["escalate"], NOVEL)


class Config(unittest.TestCase):
    def cfg(self, raw):
        d = tempfile.mkdtemp()
        os.makedirs(os.path.join(d, "data", "g6"))
        with open(os.path.join(d, "data", "g6", "reviewer_config.json"), "w") as f:
            f.write(raw)
        return R.config(d)

    def test_default_is_off_and_true_restores_old_behaviour(self):
        self.assertFalse(R.DEFAULTS["novelty_needs_ok"])
        cfg, notes = self.cfg(json.dumps({"novelty_needs_ok": True}))
        self.assertTrue(cfg["novelty_needs_ok"])
        self.assertEqual(notes, [])

    def test_bad_values_are_ignored_not_trusted(self):
        for bad in ('{"novelty_needs_ok": "yes"}', '{"novelty_needs_ok": 1}', "{not json", "[]"):
            cfg, _ = self.cfg(bad)
            self.assertIs(cfg["novelty_needs_ok"], False, bad)

    def test_judge_marks_novelty_and_respects_flag(self):
        post = {"post_id": "b:tiktok:2026-11-20:01", "platform": "tiktok", "text": "Color this page tonight?",
                "title": "", "angle": "cosy", "asset_type": "video_timelapse"}
        ctx = {"seen": {}}
        j = R.judge(post, {"score": 70, "verdict": "OK", "components": {}}, [], ctx, dict(R.DEFAULTS))
        self.assertEqual(j["_novel"], ["first post on tiktok"])
        j2 = R.judge(post, {"score": 70, "verdict": "OK", "components": {}}, [], ctx,
                     dict(R.DEFAULTS, novelty_needs_ok=True))
        self.assertEqual(j2["_novel"], [])
        self.assertIn("first post on tiktok", j2["_esc_all"])


if __name__ == "__main__":
    unittest.main()
