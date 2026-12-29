"""AK-45: the brand kit must only ever show the www address (the bare one doesn't resolve).
AK-72: and only the brand's own domain, never the old workers.dev address."""
import os
import re
import sys
import unittest

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, os.path.join(ROOT, "tools"))
sys.path.insert(0, os.path.join(ROOT, "examples", "brand"))

BARE = re.compile(r"(?<!www\.)kettleandcrayon\.com")
OLD = re.compile(r"kettleandcrayon\.workers\.dev")
FILES = ["tools/brand_kit.py", "examples/brand/bios_src.py", "examples/brand/bios.md",
         "data/needs/g6_brand_kit.json", "docs/research/g6_brand_kit.md"]



class BrandKitUsesWww(unittest.TestCase):
    @unittest.skip("needs private files that are not in this copy")
    def test_no_bare_domain_in_files(self):
        for f in FILES:
            text = open(os.path.join(ROOT, f), encoding="utf-8").read()
            assert not BARE.search(text.replace("brand@example.com", "")), f"bare kettleandcrayon.com in {f}"
            assert not OLD.search(text), f"old workers.dev address in {f}"


    def test_regex_catches_bare_forms(self):
        for bad in ("https://kettleandcrayon.com", "visit kettleandcrayon.com"):
            assert BARE.search(bad)
        assert not BARE.search("https://www.kettleandcrayon.com")
        assert OLD.search("https://www.kettleandcrayon.workers.dev")


    def test_banner_and_bio_constants_use_www(self):
        import brand_kit
        import bios_src
        assert brand_kit.URL.startswith("www.")
        assert bios_src.URL == "https://www.kettleandcrayon.com"
        assert brand_kit.URL == "www.kettleandcrayon.com"

    def test_bios_say_the_book_is_out_with_the_right_page_count(self):
        import bios_src
        text = " ".join(t for _, _, t in bios_src.BIOS.values())
        assert "coming soon" not in text.lower()
        assert "52 bold" in text and "50 bold" not in text


class StatusFromFacts(unittest.TestCase):
    """AK-48: state comes from the kit files + the owner's reply, including broken/missing input."""

    def setUp(self):
        import tempfile
        import brand_kit
        self.bk = brand_kit
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        os.makedirs(os.path.join(self.root, "examples", "brand"))
        os.makedirs(os.path.join(self.root, "data", "inbox"))
        for _, f, _ in brand_kit.KIT_FILES:
            open(os.path.join(self.root, "examples", "brand", f), "wb").close()

    def tearDown(self):
        self.tmp.cleanup()

    def replies(self, text):
        with open(os.path.join(self.root, "data", "inbox", "replies.jsonl"), "w", encoding="utf-8") as fh:
            fh.write(text)

    def test_uploaded_reply_makes_it_live(self):
        self.replies('{"need_id": "g6_brand_kit-upload-profile", "at": "2026-11-09T13:45:21Z", "done": true}\n')
        st = self.bk.write_status(self.root, os.path.join(self.root, "state"))
        self.assertEqual(st["status"], "LIVE")
        self.assertIn("2026-11-09", st["reason"])

    def test_no_reply_is_waiting(self):
        self.assertEqual(self.bk.derive_state(self.root)["status"], "WAITING")

    def test_not_done_reply_is_waiting(self):
        self.replies('{"need_id": "g6_brand_kit-upload-profile", "at": "x", "done": false}\n')
        self.assertEqual(self.bk.derive_state(self.root)["status"], "WAITING")

    def test_corrupt_reply_lines_skipped_not_fatal(self):
        self.replies('{garbage\n[1]\n{"need_id": "g6_brand_kit-upload-profile", "at": "2026-11-09T13:45:21Z", "done": true}\n')
        self.assertEqual(self.bk.derive_state(self.root)["status"], "LIVE")

    def test_non_utf8_replies_is_not_live(self):
        with open(os.path.join(self.root, "data", "inbox", "replies.jsonl"), "wb") as fh:
            fh.write(b"\xff\xfe\x00bad")
        st = self.bk.derive_state(self.root)
        self.assertEqual(st["status"], "WAITING")
        self.assertIn("unreadable", st["reason"])

    def test_missing_kit_file_is_partly_built(self):
        self.replies('{"need_id": "g6_brand_kit-upload-profile", "at": "2026-11-09T13:45:21Z", "done": true}\n')
        os.remove(os.path.join(self.root, "examples", "brand", "bios.md"))
        st = self.bk.derive_state(self.root)
        self.assertEqual(st["status"], "PARTLY BUILT")
        self.assertIn("bios.md", st["reason"])


if __name__ == "__main__":
    unittest.main()
