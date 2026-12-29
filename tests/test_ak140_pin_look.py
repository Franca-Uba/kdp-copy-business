"""AK-140: Pinterest pins are drawn as the coloured page itself (AK-139 marker texture on paper),
with no slide-style title band, table mockup or card, and carry the fill_look stamp. Old flat pins
are skipped by the planner, and go-live re-makes them and re-plans their unsent posts.

    python -m unittest tests/test_ak140_pin_look.py
"""
import contextlib
import datetime as dt
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw
from scipy import ndimage

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "tools" / "agents"))
sys.path.insert(0, str(ROOT / "tests"))
import brand_palette as BP  # noqa: E402
import marketing_assets as M  # noqa: E402
import g6_bloom_video as B  # noqa: E402
import g6_creative_director as D  # noqa: E402
import g6_feels_human as FH  # noqa: E402
import g6_golive as G  # noqa: E402
import g6_search_pins as S  # noqa: E402
import test_ak91_format_mix as F  # noqa: E402  (go-live fixture: a real week on a temp copy)

CONCEPT = {"title": "Cottagecore Kitchen", "niche_keyword": "cottagecore coloring book for adults",
           "keywords": ["herb garden coloring book"], "world": "a cottage kitchen"}


def line_art(path: Path, size=(600, 800)) -> None:
    w, h = size
    im = Image.new("L", size, 255)
    d = ImageDraw.Draw(im)
    d.rectangle([30, 30, w - 30, h - 30], outline=0, width=7)
    for k in range(4):
        d.ellipse([60 + k * 30, 60 + k * 120, w - 60 - k * 30, 220 + k * 140], outline=0, width=7)
    d.line([(30, h // 2), (w - 30, h // 2)], fill=0, width=7)
    im.save(path)


def fine_texture(im: np.ndarray) -> float:
    """The feels-human flat_fill measure (g6_feels_human.measure_video), on a still."""
    lum = im.mean(-1)
    sat = im.max(-1) - im.min(-1)
    local = np.abs(lum - ndimage.gaussian_filter(lum, 1.0))
    edges = ndimage.maximum_filter((lum < 110).astype("uint8"), 9) > 0
    return float(np.median(local[(sat > 22) & ~edges]))


def old_flat_pin(design, size=(M.PIN_W, M.PIN_H)) -> np.ndarray:
    """How the withdrawn pins looked: a cream title band over a bucket-filled page."""
    W, H = size
    plan = M.ColourPlan(M.load_art(design.path), (int(W * 0.8), int(H * 0.7)), 1, 5.0)
    flat = (plan.colour_of[np.clip(plan.comp, 0, None)] * plan.line).astype(np.float32)
    im = np.full((H, W, 3), 250.0, np.float32)
    im[int(H * 0.25):int(H * 0.25) + flat.shape[0], int(W * 0.1):int(W * 0.1) + flat.shape[1]] = flat
    return im


class Looks(unittest.TestCase):
    def test_pins_need_the_textured_look(self):
        self.assertEqual(BP.look_stamp("pinterest_pin"), {"look": BP.LOOK, "fill_look": BP.FILL_LOOK})
        self.assertFalse(BP.look_ok({"type": "pinterest_pin"}))                         # every pin before AK-140
        self.assertFalse(BP.look_ok({"type": "pinterest_pin", "look": BP.LOOK}))
        self.assertFalse(BP.look_ok({"type": "pinterest_pin", "look": BP.LOOK, "fill_look": "ak102/1"}))
        self.assertTrue(BP.look_ok({"type": "pinterest_pin", **BP.look_stamp("pinterest_pin")}))

    def test_planner_skips_an_old_flat_pin_and_plans_a_textured_one(self):
        old = {"type": "pinterest_pin", "template": "search_table", "variant_id": "b:pin:old", "path": "p/o.jpg"}
        new = dict(old, variant_id="b:pin:new", **BP.look_stamp("pinterest_pin"))
        keep, skipped = D.format_rules([old, new], dt.date(2026, 11, 27))
        self.assertEqual([a["variant_id"] for a in keep], ["b:pin:new"])
        self.assertEqual(skipped[0]["asset_variant_id"], "b:pin:old")
        self.assertIn("AK-140", skipped[0]["why"])
        # weeks before the brand look are left as they were
        self.assertEqual(len(D.format_rules([old, new], dt.date(2026, 11, 13))[0]), 2)

    def test_broken_assets_are_not_planned_and_do_not_crash(self):
        for bad in (None, 3, "pin", {}, {"type": "pinterest_pin", "look": None, "fill_look": None}):
            self.assertFalse(BP.look_ok(bad))


class Picture(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.d = Path(cls.tmp.name)
        line_art(cls.d / "p.png")
        cls.design = M.Design(str(cls.d / "p.png"), 0)
        cls.new = np.asarray(M.page_pin(cls.design, 5).convert("RGB")).astype(np.float32)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_new_pin_is_2_to_3_with_marker_texture(self):
        self.assertEqual(self.new.shape, (M.PIN_H, M.PIN_W, 3))
        self.assertGreaterEqual(fine_texture(self.new), FH.FLAT_FILL)

    def test_old_flat_pin_measures_flat(self):
        self.assertLess(fine_texture(old_flat_pin(self.design)), FH.FLAT_FILL)

    def test_no_title_band_text_or_card(self):
        drawing = ((self.new.max(-1) - self.new.min(-1)) > 22) | (self.new.mean(-1) < 110)
        rows = drawing.mean(1)
        top = int(np.argmax(rows > 0.02))
        self.assertLess(top, 160)                                    # the page starts at the top
        above = self.new[:max(1, top - 2)]
        self.assertLess(float(np.ptp(above.mean(-1))), 60)          # only paper above it
        # no drop shadow or card edge: the paper around the page is one even tone
        edge = np.concatenate([self.new[:, :20].reshape(-1, 3), self.new[:, -20:].reshape(-1, 3)])
        self.assertLess(float(edge.mean(-1).std()), 6)

    def test_seed_changes_the_grain_not_the_page(self):
        other = np.asarray(M.page_pin(self.design, 6).convert("RGB")).astype(np.float32)
        self.assertGreater(float(np.abs(other - self.new).mean()), 0.5)

    def test_blank_and_tiny_pages_still_make_a_pin(self):
        Image.new("L", (300, 400), 255).save(self.d / "blank.png")
        tiny = Image.new("L", (40, 30), 255)
        ImageDraw.Draw(tiny).rectangle([5, 5, 34, 24], outline=0, width=2)
        tiny.save(self.d / "tiny.png")
        for n in ("blank.png", "tiny.png"):
            im = M.page_pin(M.Design(str(self.d / n), 0), 1)
            self.assertEqual(im.size, (M.PIN_W, M.PIN_H))

    def test_bloom_pin_uses_the_same_scan_layout(self):
        fin = Image.fromarray(np.clip(self.new, 0, 255).astype(np.uint8))
        out = self.d / "bloom_pin.jpg"
        B.render_pin(fin, str(out), 3)
        im = np.asarray(Image.open(out).convert("RGB")).astype(np.float32)
        self.assertEqual(im.shape, (M.PIN_H, M.PIN_W, 3))
        edge = np.concatenate([im[:, :20].reshape(-1, 3), im[:, -20:].reshape(-1, 3)])
        self.assertLess(float(edge.mean(-1).std()), 6)               # no cream card with a shadow


class SearchPins(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        (self.d / "art").mkdir()
        self.ids = ["001-001-wide", "002-002-tall", "003-003-jam"]
        line_art(self.d / "art" / "001-001-wide.png", (900, 400))
        line_art(self.d / "art" / "002-002-tall.png", (600, 900))
        line_art(self.d / "art" / "003-003-jam.png", (600, 800))
        (self.d / "c.json").write_text(json.dumps(CONCEPT), encoding="utf-8")
        self.mk = self.d / "mk"
        (self.mk / "pins").mkdir(parents=True)
        # an old flat pin of page 001 whose file name the new pin of page 001 would have had
        (self.mk / "pins" / "pin_page_01_001-001-wide.jpg").write_bytes(b"old flat pin")
        (self.mk / "pins" / "pin_search_01_001-001-wide.jpg").write_bytes(b"old flat pin")
        self.old = {"type": "pinterest_pin", "template": "search_table", "path": "pins/pin_page_01_001-001-wide.jpg",
                    "variant_id": "b:pinterest_pin:search_table:001-001-wide:old", "design_ids": ["001-001-wide"]}
        self.man = self.mk / "manifest.json"
        self.man.write_text(json.dumps({
            "book": {"slug": "b", "title": "Cottagecore Kitchen"}, "assets": [self.old],
            "selection": {"candidates": [{"design_id": n, "selected": True, "score": 3 - i}
                                         for i, n in enumerate(self.ids)]}}), encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def run_main(self, n):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = S.main(["--manifest", str(self.man), "--concept", str(self.d / "c.json"),
                         "--art-dir", str(self.d / "art"), "--n", str(n)])
        return rc, buf.getvalue(), json.loads(self.man.read_text(encoding="utf-8"))

    def test_old_flat_pin_does_not_count_and_its_file_is_never_overwritten(self):
        rc, out, m = self.run_main(2)
        self.assertEqual(rc, 0, out)
        new = [a for a in m["assets"] if BP.look_ok(a)]
        self.assertEqual(len(new), 2)                                  # the old one didn't count toward --n
        self.assertIn(self.old, m["assets"])                           # kept: posts point at it
        self.assertEqual((self.mk / "pins" / "pin_page_01_001-001-wide.jpg").read_bytes(), b"old flat pin")
        self.assertEqual((self.mk / "pins" / "pin_search_01_001-001-wide.jpg").read_bytes(), b"old flat pin")
        self.assertEqual(len({a["path"] for a in m["assets"]}), 3)

    def test_unpinned_pages_shaped_like_a_pin_go_first(self):
        rc, out, m = self.run_main(1)
        new = [a for a in m["assets"] if BP.look_ok(a)]
        self.assertEqual(new[0]["design_ids"], ["002-002-tall"])      # 001 already pinned; 002 closest to 2:3

    def test_counts_every_textured_pin_and_repeats_phrases_on_new_pages(self):
        rc, out, m = self.run_main(3)
        self.assertEqual(rc, 0, out)
        self.assertEqual(len([a for a in m["assets"] if BP.look_ok(a)]), 3)
        rc, out, m2 = self.run_main(3)
        self.assertIn("3 in the current look kept, 0 made", out)
        self.assertEqual(m, m2)


class GoLiveRemakesPins(unittest.TestCase):
    """The go-live re-plan on a real week (the AK-91 fixture), with the week's pins drawn flat."""
    setUp, tearDown = F.Replan.setUp, F.Replan.tearDown
    write_manifest, post = F.Replan.write_manifest, staticmethod(F.Replan.post)
    posts = F.Replan.posts if hasattr(F.Replan, "posts") else None
    pin_rc = 0

    def runner(self, cmd, **kw):
        if Path(cmd[1]).name == "g6_search_pins.py":
            self.calls.append(cmd)
            if self.pin_rc == 0:     # what the real script does: textured pins added beside the old ones
                m = json.loads((self.mdir / "manifest.json").read_text(encoding="utf-8"))
                m["assets"] += [F.asset("pinterest_pin", "search_table", 50 + i, ["pinterest"]) for i in range(4)]
                self.write_manifest(m)
            return type("R", (), {"returncode": self.pin_rc, "stdout": "made" if not self.pin_rc else "FAILED: no art",
                                  "stderr": ""})()
        return F.Replan.runner(self, cmd, **kw)

    def flat_pins(self):
        m = json.loads((self.mdir / "manifest.json").read_text(encoding="utf-8"))
        old = set()
        for a in m["assets"]:
            if a["type"] == "pinterest_pin":
                a.pop("look", None)
                a.pop("fill_look", None)
                old.add(a["variant_id"])
        self.write_manifest(m)
        return old

    def read_posts(self):
        return json.loads((self.mdir / "posts" / "posts.json").read_text(encoding="utf-8"))["posts"]

    def test_old_pin_posts_are_withdrawn_after_new_pins_exist_and_their_days_replanned(self):
        old = self.flat_pins()
        res = G.replan_formats(str(self.root), F.NOW, runner=self.runner)
        rec = res["books"][0]
        self.assertTrue(any(Path(c[1]).name == "g6_search_pins.py" for c in self.calls))
        posts = self.read_posts()
        gone = [p for p in posts if p.get("withdrawn_by") == "AK-140"]
        self.assertTrue(gone, rec)
        self.assertTrue(all(p["asset_variant_id"] in old for p in gone))
        self.assertTrue(all("textured look" in p["withdrawn_why"] for p in gone))
        new = [p for p in posts if ":r1" in p["post_id"]]
        self.assertFalse([p for p in new if p["asset_variant_id"] in old])     # an old flat pin is never re-planned
        self.assertTrue({(p["platform"], p["date"]) for p in gone} & {(p["platform"], p["date"]) for p in new})

    def test_nothing_is_withdrawn_while_textured_pins_cannot_be_made(self):
        self.flat_pins()
        self.pin_rc = 2
        res = G.replan_formats(str(self.root), F.NOW, runner=self.runner)
        rec = res["books"][0]
        self.assertIn("waiting for textured pins", rec["why"])
        self.assertIn("FAILED: no art", rec["why"])
        self.assertFalse([p for p in self.read_posts() if p.get("withdrawn_by") == "AK-140"])

    def test_dry_run_withdraws_nothing_and_renders_nothing(self):
        self.flat_pins()
        before = self.read_posts()
        res = G.replan_formats(str(self.root), F.NOW, runner=self.runner, dry_run=True)
        self.assertFalse([c for c in self.calls if Path(c[1]).name == "g6_search_pins.py"])
        self.assertEqual(self.read_posts(), before)
        self.assertGreater(res["books"][0].get("would_withdraw", 0), 0)

    def test_a_slot_the_writer_withdrew_ak138_is_replanned(self):
        """AK-138 withdraws a post whose words failed twice 'so the slot is re-planned': it must be."""
        doc = json.loads((self.mdir / "posts" / "posts.json").read_text(encoding="utf-8"))
        busy = {(x["platform"], x["date"]) for x in doc["posts"]
                if ":video_ai_hands:" in x["asset_variant_id"]}       # those slots are re-planned anyway
        p = next(x for x in doc["posts"] if x["platform"] == "pinterest" and x["date"] >= "2026-11-16"
                 and (x["platform"], x["date"]) not in busy)
        p.update(status="withdrawn", withdrawn_by="AK-138",
                 withdrawn_why="2 template redrafts were still sent back; the slot is re-planned")
        (self.mdir / "posts" / "posts.json").write_text(json.dumps(doc), encoding="utf-8")
        G.replan_formats(str(self.root), F.NOW, runner=self.runner)
        new = [x for x in self.read_posts() if ":r1" in x["post_id"]]
        self.assertIn(("pinterest", p["date"]), {(x["platform"], x["date"]) for x in new})

    def test_a_pin_already_with_the_coordinator_is_left_alone(self):
        old = self.flat_pins()
        posts = self.read_posts()
        sent = next(p for p in posts if p["asset_variant_id"] in old and p["date"] >= "2026-11-16")
        with open(self.root / "data" / "g6" / "post_ledger.jsonl", "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"schema": F.CO.LEDGER_SCHEMA, "post_id": sent["post_id"], "event": "scheduled",
                                 "at": "2026-11-15T10:00:00Z", "platform": "pinterest", "remote_id": "buf-9"}) + "\n")
        G.replan_formats(str(self.root), F.NOW, runner=self.runner)
        after = next(p for p in self.read_posts() if p["post_id"] == sent["post_id"])
        self.assertNotEqual(after.get("status"), "withdrawn")


if __name__ == "__main__":
    unittest.main()
