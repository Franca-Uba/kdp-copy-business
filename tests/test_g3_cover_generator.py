"""G3 Cover Generator tests. Offline: placeholder route only.

Run: python -m unittest tests/test_g3_cover_generator.py
"""
import json
import os
import sys
import tempfile
import unittest

from PIL import Image

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(ROOT, "tools", "agents"))
import g3_cover_generator as g3  # noqa: E402
import image_backends as ib  # noqa: E402


class CoverText(unittest.TestCase):
    def test_title_subtitle_badge(self):
        t, s, b = g3.cover_text({"title": "Cottagecore Kitchen",
                                 "subtitle": "A Bold and Easy Coloring Book for Adults - 50 Cosy Scenes"})
        self.assertEqual((t, s, b), ("Cottagecore Kitchen", "A Bold and Easy Coloring Book for Adults", "50 Designs"))

    def test_no_title(self):
        with self.assertRaises(ValueError):
            g3.cover_text({"subtitle": "x"})

    def test_health_claim(self):
        with self.assertRaises(ValueError):
            g3.cover_text({"title": "Kitchen", "subtitle": "Colouring that heals - 50 scenes"})


class Run(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = self.tmp.name
        self.concept = os.path.join(self.d, "c.json")
        with open(self.concept, "w") as fh:
            json.dump({"title": "Cottagecore Kitchen",
                       "subtitle": "A Bold and Easy Coloring Book for Adults - 50 Cosy Scenes"}, fh)

    def tearDown(self):
        self.tmp.cleanup()

    def args(self, *extra):
        return ["run", "--concept", self.concept, "--book-id", "t", "--out", os.path.join(self.d, "c"),
                "--state-dir", os.path.join(self.d, "state"), "--gen-width", "512", *extra]

    def state(self):
        with open(os.path.join(self.d, "state", "g3_cover_generator.json")) as fh:
            return json.load(fh)

    def test_placeholder_covers_are_kdp_shape_and_simulated(self):
        self.assertEqual(g3.main(self.args("--route", "placeholder", "--options", "2")), 0)
        out = os.path.join(self.d, "c")
        for name in ("cover-option-A.png", "cover-option-B.png", "cover-sheet.png", "covers.json"):
            self.assertTrue(os.path.exists(os.path.join(out, name)), name)
        self.assertEqual(Image.open(os.path.join(out, "cover-option-A.png")).size, (2550, 3300))
        with open(os.path.join(out, "covers.json")) as fh:
            rep = json.load(fh)
        self.assertTrue(all(o["auto_verdict"] != "WRONG-SHAPE" for o in rep["options"]))
        self.assertTrue(all(o["prov"]["placeholder"] for o in rep["options"]))
        st = self.state()
        self.assertEqual(st["honesty"], "simulated")
        self.assertNotEqual(st["status"], "LIVE")

    def test_bad_option_count(self):
        self.assertEqual(g3.main(self.args("--route", "placeholder", "--options", "0")), 2)
        self.assertEqual(self.state()["last_result"], "FAILED")

    def test_ip_scene_refused(self):
        sc = os.path.join(self.d, "s.txt")
        with open(sc, "w") as fh:
            fh.write("a Hello Kitty kitchen\n")
        self.assertEqual(g3.main(self.args("--route", "placeholder", "--scenes", sc)), 2)

    def test_route_down(self):
        orig = ib.load_env
        ib.load_env = lambda path=None: {}
        try:
            rc = g3.main(self.args("--route", "cloudflare", "--options", "1"))
        finally:
            ib.load_env = orig
        self.assertEqual(rc, 1)
        st = self.state()
        self.assertEqual((st["status"], st["last_result"]), ("WAITING", "FAILED"))

    def test_corrupt_concept(self):
        with open(self.concept, "w") as fh:
            fh.write("[]")
        self.assertEqual(g3.main(self.args("--route", "placeholder")), 2)

    # ---- AK-42: the "liked" look, NSFW retry, --from-raw, Cloudflare klein

    def _fake_generate(self, fail_first_with=None):
        calls, orig = [], ib.generate

        def fake(route, prompt, seed, w, h, colour=False, env=None, cf_model="schnell"):
            calls.append(prompt)
            if fail_first_with and len(calls) == 1:
                raise ib.BackendError(fail_first_with)
            return orig("placeholder", prompt, seed, 256, 256, colour)
        return calls, fake

    def _with(self, fake, *argv):
        orig = ib.generate
        ib.generate = fake
        try:
            return g3.main(self.args(*argv))
        finally:
            ib.generate = orig

    def test_liked_look_makes_three_styles_at_print_size(self):
        self.assertEqual(g3.main(self.args("--route", "placeholder", "--look", "liked", "--options", "3")), 0)
        out = os.path.join(self.d, "c")
        with open(os.path.join(out, "covers.json")) as fh:
            rep = json.load(fh)
        self.assertEqual([o["style"] for o in rep["options"]], ["sage-flat", "painted-window", "coloured-lineart"])
        for k in "ABC":
            self.assertEqual(Image.open(os.path.join(out, f"cover-option-{k}.png")).size, (2550, 3300))
        self.assertTrue(all("\\" not in o["path"] for o in self.state()["outputs"]))

    def test_nsfw_false_positive_retries_with_reworded_scene(self):
        calls, fake = self._fake_generate("Cloudflare Workers AI failed: HTTP 400 NSFW content detected")
        self.assertEqual(self._with(fake, "--route", "cloudflare", "--look", "liked", "--options", "1"), 0)
        self.assertEqual(len(calls), 2)
        self.assertNotEqual(calls[0], calls[1])

    def test_other_errors_are_not_retried(self):
        calls, fake = self._fake_generate("Cloudflare Workers AI failed: HTTP 401 Authentication error")
        self.assertEqual(self._with(fake, "--route", "cloudflare", "--look", "liked", "--options", "1"), 1)
        self.assertEqual(len(calls), 1)

    def test_from_raw_reuses_art_without_generating(self):
        self.assertEqual(g3.main(self.args("--route", "placeholder", "--look", "liked", "--options", "2")), 0)

        def boom(*a, **k):
            raise AssertionError("generate must not be called when raw art exists")
        self.assertEqual(self._with(boom, "--route", "cloudflare", "--look", "liked", "--options", "2",
                                    "--from-raw"), 0)

    def test_unknown_cloudflare_model_refused(self):
        with self.assertRaises(ib.BackendError):
            ib.generate("cloudflare", "a teapot", 1, 512, 512, env={"CF_ACCOUNT_ID": "x", "CF_API_TOKEN": "y"},
                        cf_model="nope")

    def test_klein_without_credentials_says_what_is_missing(self):
        with self.assertRaises(ib.BackendError) as cm:
            # A non-empty env without the keys: {} is falsy and would fall through
            # to the real .env and the network (the c39bc58 bug).
            ib.generate("cloudflare", "a teapot", 1, 1472, 1904, env={"UNRELATED": "1"}, cf_model="klein")
        self.assertIn("CF_ACCOUNT_ID", str(cm.exception))


if __name__ == "__main__":
    unittest.main()
