"""AK-43: Gate 3 must accept repeated blank backs (single-sided books) but still catch a repeated design."""
import os, sys, tempfile, unittest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))
from PIL import Image, ImageDraw
import kdp_compliance as kc


def book(d, dup_design=False, n=24):
    for i in range(n):
        im = Image.new("L", (300, 300), 255)
        if i % 2 == 0:                       # design on every recto, blank verso
            k = 0 if (dup_design and i == 2) else i
            ImageDraw.Draw(im).rectangle([140, 120, 160 + k, 180], outline=0, width=3)
        im.save(os.path.join(d, f"page_{i + 1:03d}.png"), dpi=(300, 300))


class SingleSided(unittest.TestCase):
    def test_blank_backs_are_not_duplicates(self):
        with tempfile.TemporaryDirectory() as d:
            book(d)
            rep = kc.check_pages(d, 1.0, 1.0)
            self.assertFalse([x for x in rep.defects if "duplicate" in str(x)], rep.defects)

    def test_repeated_design_still_fails(self):
        with tempfile.TemporaryDirectory() as d:
            book(d, dup_design=True)
            rep = kc.check_pages(d, 1.0, 1.0)
            self.assertTrue([x for x in rep.defects if "duplicate" in str(x)])


if __name__ == "__main__":
    unittest.main()
