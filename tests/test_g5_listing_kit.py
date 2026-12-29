"""AK-95 Listing Kit: a good book and deliberately broken ones."""
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "tools" / "agents"))

from PIL import Image, ImageDraw  # noqa: E402

import g5_listing_kit as LK  # noqa: E402

SLUG = "test-kitchen"


def art_page(path: Path, seed: int, size=(1100, 1420)):
    im = Image.new("L", size, 255)
    d = ImageDraw.Draw(im)
    w, h = size
    d.rectangle([60, 60, w - 60, h - 60], outline=0, width=10)
    for i in range(5):
        x0 = 120 + (i * 170 + seed * 37) % max(1, w - 400)
        y0 = 150 + (i * 230 + seed * 53) % max(1, h - 500)
        d.ellipse([x0, y0, x0 + 220, y0 + 180], outline=0, width=9)
        d.rectangle([x0 + 40, y0 + 230, x0 + 260, y0 + 380], outline=0, width=9)
        d.line([x0, y0 + 200, x0 + 300, y0 + 200], fill=0, width=8)
    im.save(path)


CONCEPT = {
    "concept_id": "T-1", "title": "Test Kitchen",
    "subtitle": "A Year of Cozy Scenes - Bold and Easy Coloring Book for Adults with 12 Single-Sided Designs",
    "thread": "The same kitchen through the seasons, with a cat in every scene.",
    "world": "One kitchen.", "description": "Twelve cozy kitchen scenes in bold lines.",
    "style": {"line_weight": "thick uniform outlines", "detail": "low: large open shapes",
              "layout": "one framed scene per page, printed single-sided"},
    "angle": ["single_sided", "bold_easy"], "design_count": 12, "front_matter_pages": 2,
    "sections": ["Spring", "Summer", "Autumn", "Winter"],
    "page_plan": [{"n": i, "section": ["Spring", "Summer", "Autumn", "Winter"][(i - 1) // 3],
                   "subject": f"Kitchen scene number {i}"} for i in range(1, 13)],
    "page_count": 30, "trim": "8.5 x 11 in", "audience": ["adults", "seniors"],
    "keywords": ["seasonal coloring book", "tea and baking", "kitchen garden coloring"],
    "categories": ["Books > Crafts, Hobbies & Home > Crafts & Hobbies > Coloring Books for Grown-Ups > Flowers & Landscapes"],
    "category_3": "Books > Crafts, Hobbies & Home > Crafts & Hobbies > Coloring Books for Grown-Ups",
    "cover_file": "cover/cover-final-option-C.png",
}


def make_book(root: Path, slug=SLUG, concept=None, art_size=(1100, 1420), cover=True, art=True):
    b = root / "out" / slug
    (b / "handoff").mkdir(parents=True)
    c = dict(CONCEPT if concept is None else concept)
    (b / "concept.json").write_text(json.dumps(c), encoding="utf-8")
    if art:
        (b / "final-art").mkdir()
        for i in range(1, 13):
            art_page(b / "final-art" / f"{i:03d}-{i:03d}-scene-{i}.png", i, art_size)
    if cover:
        (b / "cover").mkdir()
        Image.new("RGB", (850, 1100), (240, 200, 120)).save(b / "cover" / "cover-final-option-C.png")
    (b / "handoff" / "description.txt").write_text(c.get("description", ""), encoding="utf-8")
    (b / "handoff" / "metadata.yaml").write_text(
        "title: Test Kitchen\nsubtitle: " + c.get("subtitle", "") + "\npage_count: 30\nkeywords:\n"
        + "".join(f"  - {k}\n" for k in c.get("keywords", [])) + "categories:\n"
        + "".join(f"  - {k}\n" for k in c.get("categories", [])) + "style: {'a': 'b: c'}\n", encoding="utf-8")
    (b / "handoff" / "00-CHECKLIST.md").write_text(
        "### Categories\n" + "".join(f"- `{k}`\n" for k in c.get("categories", [])), encoding="utf-8")
    (b / "live.json").write_text(json.dumps({"slug": slug, "title": c.get("title"), "asin": "B0TESTASIN"}),
                                 encoding="utf-8")
    return b


class GoodBook(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        cls.root = Path(cls.tmp)
        make_book(cls.root)
        cls.res = LK.build(cls.root, SLUG, now="2026-11-15T10:00:00Z")
        cls.kit = cls.root / "out" / SLUG / LK.KIT_DIR

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_ok_and_every_item_exists(self):
        self.assertEqual(self.res["result"], "OK", self.res)
        for f in ("a-plus.md", "author-central.md", "author-photo.png", "keyword-audit.md",
                  "review-request-page.png", "review-request-page.md", "00-STEPS.md", "00-preview.png", "kit.json"):
            self.assertTrue((self.kit / f).exists(), f)
        self.assertFalse((self.root / "out" / SLUG / (LK.KIT_DIR + ".tmp")).exists())

    def test_images_exact_amazon_sizes_rgb_under_2mb(self):
        m = json.loads((self.kit / "kit.json").read_text(encoding="utf-8"))
        self.assertGreaterEqual(len(m["images"]), 5)
        self.assertLessEqual(len(m["modules"]), 5)   # KDP: up to five modules
        for i in m["images"]:
            im = Image.open(self.kit / "a-plus" / i["file"])
            self.assertEqual(im.size, (i["w"], i["h"]))
            self.assertEqual(im.mode, "RGB")
            self.assertIn(im.size, [(1940, 600), (600, 600)])
            self.assertLess((self.kit / "a-plus" / i["file"]).stat().st_size, LK.MAX_BYTES)

    def test_review_page_print_ready_and_neutral(self):
        im = Image.open(self.kit / "review-request-page.png")
        self.assertEqual(im.size, (2550, 3300))
        self.assertEqual(im.mode, "L")
        txt = (self.kit / "review-request-page.md").read_text(encoding="utf-8")
        self.assertEqual(LK.copy_problems(txt.split("Text on the page:")[1], LK.REVIEW_BANNED), [])

    def test_aplus_text_follows_rules(self):
        t = (self.kit / "a-plus.md").read_text(encoding="utf-8")
        self.assertIn("four chapters", t)            # numbers under 10 spelled out
        self.assertIn("Standard Technical Specifications", t)
        customer = t.split("## Checked before writing")[0]
        self.assertNotIn("hand", customer.lower())
        shown = "\n".join(ln for ln in customer.split("## Module 1")[1].splitlines()
                          if not ln.startswith(("_", "## ", "- Image")))   # notes for the owner aren't published
        self.assertEqual(LK.copy_problems(shown, LK.APLUS_EXTRA), [])

    def test_keyword_audit_flags_title_words_and_category(self):
        t = (self.kit / "keyword-audit.md").read_text(encoding="utf-8")
        self.assertIn("in title: coloring", t)
        self.assertIn("4 of 7 keyword boxes are empty", json.dumps(
            json.loads((self.kit / "kit.json").read_text(encoding="utf-8"))["keyword_audit"]))
        self.assertIn("probably never set", t)        # category_3 not in the checklist

    def test_banner_shows_the_real_cover_file(self):
        # the cover is pasted only scaled, never redrawn: its box in the banner matches the file
        m = json.loads((self.kit / "kit.json").read_text(encoding="utf-8"))
        x0, y0, x1, y1 = m["cover"]["banner_box"]
        banner = Image.open(self.kit / "a-plus" / "01-banner-1940x600.jpg").convert("RGB")
        cover = Image.open(self.root / "out" / SLUG / m["cover"]["file"]).convert("RGB")
        a = banner.crop((x0, y0, x1, y1)).resize((40, 52))
        b = cover.resize((x1 - x0, y1 - y0), Image.LANCZOS).resize((40, 52))
        diff = sum(abs(p - q) for pa, pb in zip(a.getdata(), b.getdata()) for p, q in zip(pa, pb)) / (40 * 52 * 3)
        self.assertLess(diff, 6, diff)
        import hashlib
        self.assertEqual(m["cover"]["sha256"], hashlib.sha256(
            (self.root / "out" / SLUG / m["cover"]["file"]).read_bytes()).hexdigest())

    def test_pages_scored_distinct_and_explained(self):
        m = json.loads((self.kit / "kit.json").read_text(encoding="utf-8"))
        used = [p for v in m["pages_used"].values() for p in (v if isinstance(v, list) else [v])]
        self.assertEqual(len(used), len(set(used)))           # never the same page twice
        self.assertEqual(len(used), LK.PAGES_NEEDED)
        self.assertEqual(len(m["page_scores"]), 12)
        for k in ("score", "line_px", "filled", "subject", "tiny", "rank"):
            self.assertIn(k, m["page_scores"][0])
        best = {r["page"] for r in m["page_scores"] if r["rank"] <= LK.PAGES_NEEDED}
        self.assertEqual(set(used), best)                     # the eight best-scoring pages
        t = (self.kit / "a-plus.md").read_text(encoding="utf-8")
        self.assertEqual(t.count("- Page used:"), LK.PAGES_NEEDED)

    def test_keyword_candidates_true_of_book_and_marked(self):
        a = LK.keyword_audit(LK.Book(self.root, SLUG))
        book_words = {LK.norm(w) for w in LK.tokens(json.dumps(CONCEPT))}
        for b in a["keywords"]:
            self.assertEqual(b["candidate_note"], "candidate, not checked against search data")
            self.assertIn("chars_freed", b)
            for c in b["candidates"]:
                self.assertLessEqual(len(c), 50)
                self.assertTrue(c.startswith(b["suggested"]))
                self.assertTrue({LK.norm(w) for w in LK.tokens(c)} <= book_words, c)
        t = (self.kit / "keyword-audit.md").read_text(encoding="utf-8")
        self.assertIn("candidate, not checked against search data", t)
        self.assertIn("Chars freed", t)

    def test_steps_name_the_asin_and_the_clicks(self):
        t = (self.kit / "00-STEPS.md").read_text(encoding="utf-8")
        for s in ("B0TESTASIN", "Manage A+ Content", "Submit for approval", "Manage author page",
                  "Edit book details"):
            self.assertIn(s, t)

    def test_bios_lengths(self):
        b = LK.bios(self.root, LK.Book(self.root, SLUG))
        self.assertTrue(90 <= b["long_words"] <= 115, b["long_words"])
        self.assertTrue(24 <= b["short_words"] <= 36, b["short_words"])
        self.assertGreaterEqual(len(b["long"]), 100)  # Author Central minimum

    def test_state_and_needs_card(self):
        st = LK.write_status(self.root, [self.res], now="2026-11-15T10:00:00Z")
        self.assertEqual(st["last_result"], "OK")
        needs = json.loads((self.root / "data" / "needs" / "g5_listing_kit.json").read_text(encoding="utf-8"))
        self.assertEqual(len(needs), 1)
        n = needs[0]
        self.assertEqual(n["id"], f"g5_listing_kit-upload-{SLUG}")
        self.assertTrue(n["what"].startswith("Upload the listing kit"))
        self.assertEqual(n["check"], {"manual": True})
        self.assertTrue(n["steps"])
        # the owner marks it done -> the card goes and the book shows as uploaded
        inbox = self.root / "data" / "inbox"
        inbox.mkdir(parents=True, exist_ok=True)
        (inbox / "replies.jsonl").write_text(json.dumps({"need_id": n["id"], "at": "2026-11-16T09:00:00Z",
                                                          "text": "", "done": True}) + "\n", encoding="utf-8")
        st = LK.write_status(self.root, [], now="2026-11-16T10:00:00Z")
        needs = json.loads((self.root / "data" / "needs" / "g5_listing_kit.json").read_text(encoding="utf-8"))
        self.assertEqual(needs, [])
        self.assertTrue(st["books"][SLUG]["uploaded"])
        self.assertEqual(st["last_run"], "2026-11-15T10:00:00Z")   # a status-only run isn't a build


class BrokenInput(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.root = Path(self.tmp)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def refused(self, slug=SLUG, contains=""):
        r = LK.build(self.root, slug)
        self.assertEqual(r["result"], "FAILED", r)
        self.assertIn(contains, r["reason"])
        if (self.root / "out" / slug).is_dir():
            self.assertFalse((self.root / "out" / slug / LK.KIT_DIR).exists())
            self.assertFalse((self.root / "out" / slug / (LK.KIT_DIR + ".tmp")).exists())
        return r

    def test_missing_art_folder(self):
        make_book(self.root, art=False)
        self.refused(contains="no final art")

    def test_corrupt_concept(self):
        b = make_book(self.root)
        (b / "concept.json").write_text("{not json", encoding="utf-8")
        self.refused(contains="concept.json")

    def test_medical_claim_in_concept(self):
        c = dict(CONCEPT, thread="Every page reduces anxiety and is therapeutic.")
        make_book(self.root, concept=c)
        self.refused(contains="refused")

    def test_hand_drawn_claim_in_concept(self):
        c = dict(CONCEPT, description="Fifty hand-drawn kitchen scenes.")
        make_book(self.root, concept=c)
        self.refused(contains="hand-drawn")

    def test_images_too_small(self):
        make_book(self.root, art_size=(400, 520))
        self.refused(contains="too small")

    def test_no_cover(self):
        make_book(self.root, cover=False)
        self.refused(contains="no cover")

    def test_cover_file_named_in_concept_is_missing(self):
        b = make_book(self.root)
        (b / "cover" / "cover-final-option-C.png").unlink()
        self.refused(contains="no cover")

    def test_thin_scattered_page_scores_below_bold_full_page(self):
        bold, thin = self.root / "bold.png", self.root / "thin.png"
        im = Image.new("L", (1100, 1420), 255)
        d = ImageDraw.Draw(im)
        d.ellipse([150, 200, 950, 1200], outline=0, width=16)            # one big subject, thick line
        d.rectangle([350, 450, 750, 950], outline=0, width=16)
        im.save(bold)
        im = Image.new("L", (1100, 1420), 255)
        d = ImageDraw.Draw(im)
        for x, y in [(120, 150), (800, 300), (300, 1100), (850, 1150)]:   # small floating bits, thin lines
            d.ellipse([x, y, x + 90, y + 70], outline=0, width=3)
            d.ellipse([x + 20, y + 20, x + 40, y + 35], outline=0, width=3)
        im.save(thin)
        rb, rt = LK.page_score(bold), LK.page_score(thin)
        self.assertGreater(rb["line_px"], rt["line_px"])
        self.assertGreater(rb["filled"], rt["filled"])
        self.assertGreater(rb["subject"], rt["subject"])

    def test_too_few_pages(self):
        b = make_book(self.root)
        for p in sorted((b / "final-art").iterdir())[:6]:
            p.unlink()
        self.refused(contains="different pages")

    def test_unknown_slug(self):
        self.refused(slug="no-such-book", contains="unknown book")
        self.refused(slug="../etc", contains="unknown book")

    def test_failed_rebuild_keeps_the_old_kit(self):
        b = make_book(self.root)
        self.assertEqual(LK.build(self.root, SLUG)["result"], "OK")
        (b / "concept.json").write_text("[]", encoding="utf-8")
        r = LK.build(self.root, SLUG)
        self.assertEqual(r["result"], "FAILED")
        self.assertTrue((b / LK.KIT_DIR / "kit.json").exists())
        st = LK.write_status(self.root, [r])
        self.assertEqual(st["last_result"], "FAILED")
        self.assertIn("concept.json", st["reason"])

    def test_guards_catch_bad_review_and_aplus_wording(self):
        self.assertTrue(LK.copy_problems("Please leave a 5 star review", LK.REVIEW_BANNED))
        self.assertTrue(LK.copy_problems("Review it and get a free gift", LK.REVIEW_BANNED))
        self.assertTrue(LK.copy_problems("The latest book, buy now at www.example.com", LK.APLUS_EXTRA))
        self.assertTrue(LK.copy_problems("A stress-free, calming book"))
        self.assertEqual(LK.copy_problems("Cozy scenes to unwind with, relaxing bold lines", LK.APLUS_EXTRA), [])

    def test_metadata_reader_tolerates_non_yaml(self):
        p = self.root / "m.yaml"
        p.write_text("title: A\nnote: **bold** x: y\nkeywords:\n  - one\n  - two\nother: z\n", encoding="utf-8")
        m = LK.read_metadata(p)
        self.assertEqual(m["keywords"], ["one", "two"])
        self.assertEqual(m["title"], "A")
        self.assertEqual(LK.read_metadata(self.root / "missing.yaml"), {})


if __name__ == "__main__":
    unittest.main()
