"""AK-72: post media must be public before a post is sent, and a hiccup must never lose a post.

    python -m unittest discover -s tests -p "test_ak72_media.py"

What went wrong on 12 Nov 2026, each with a test here:
  1. the brand site looked for post media one folder too high and silently published none;
  2. a "media not on the website" failure was final, so 7 approved posts were dropped;
  3. the ledger kept the words from planning time, so a corrected post would go out uncorrected;
  4. a new video asset without visual_dhash made the Coordinator refuse the whole manifest.
"""
import datetime as dt
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import g6_fixtures as F
import g6_brand_site as S
import g6_coordinator as C
import g6_golive as G
import g6_publishers as P
import g0_truth_auditor as T

UTC = dt.timezone.utc
NOW = dt.datetime(2026, 11, 16, 13, 0, tzinfo=UTC)


def mock_pubs(**kw):
    return P.Publishers({}, mock=True, channels=F.CHANNELS, **kw)


class SiteMedia(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def put(self, rel):
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"x")
        return str(p)

    def test_media_is_found_beside_the_manifest(self):
        want = self.put("out/b/marketing/video/t.mp4")
        for ap in ("video/t.mp4", "video\\t.mp4"):
            self.assertEqual(S.media_source(str(self.root), {"book_slug": "b", "asset_path": ap}), want)
        old = self.put("out/c/pins/p.jpg")                       # the older layout still works
        self.assertEqual(S.media_source(str(self.root), {"book_slug": "c", "asset_path": "pins/p.jpg"}), old)

    def test_missing_or_unsafe_paths_find_nothing(self):
        self.put("out/b/marketing/video/t.mp4")
        for rec in ({}, {"book_slug": "b"}, {"book_slug": "b", "asset_path": "video/gone.mp4"},
                    {"book_slug": "b", "asset_path": "../../secret.txt"}, {"asset_path": "video/t.mp4"},
                    {"book_slug": "b", "asset_path": None}):
            self.assertIsNone(S.media_source(str(self.root), rec), rec)

    def ledger(self, status, asset="video/t.mp4"):
        led = self.root / "data" / "g6" / "post_ledger.jsonl"
        C.append_event(str(led), "b:tiktok:1", status, NOW, platform="tiktok", book_slug="b",
                       asset_path=asset, media_path="media/b/video/t.mp4", route="buffer",
                       due_at="2026-11-17T14:00:00Z")

    def test_planned_post_media_goes_into_the_site(self):
        want = self.put("out/b/marketing/video/t.mp4")
        self.ledger("planned")
        media, _ = S.g6_rss_items(str(self.root))
        self.assertEqual(media, [(want, "media/b/video/t.mp4")])

    def test_planned_post_with_no_file_stops_the_build_loudly(self):
        self.ledger("planned")                                   # no file on disk
        with self.assertRaises(S.SiteError) as e:
            S.g6_rss_items(str(self.root))
        self.assertIn("b:tiktok:1", str(e.exception))

    def test_already_sent_post_with_no_file_does_not_block_the_site(self):
        self.ledger("scheduled")
        self.assertEqual(S.g6_rss_items(str(self.root))[0], [])


class CoordinatorKeepsThePost(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.manifest = F.make_book(self.root)
        self.led = str(self.root / "data" / "g6" / "post_ledger.jsonl")

    def tearDown(self):
        self.tmp.cleanup()

    def run_(self, doc=None, pubs=None, now=NOW):
        return C.run(str(self.root), [str(self.manifest)], [doc or F.copy_doc(self.manifest)], now,
                     pubs or mock_pubs())

    def test_media_not_public_keeps_the_post_planned_and_it_goes_out_next_run(self):
        buf = P.MockBuffer(fail={"pinterest": P.PublishError("media", "media URL returned 404: https://x/y.jpg")})
        rep = self.run_(pubs=mock_pubs(buffer=buf))
        lost = [f["post_id"] for f in rep.get("media_wait", []) if f["kind"] == "media"]
        self.assertTrue(lost)
        self.assertFalse([f for f in rep["failed"] if f["kind"] == "media"])
        recs, _ = C.read_ledger(self.led)
        self.assertTrue(all(recs[p]["status"] == "planned" for p in lost))      # not "failed"
        # AK-114: retried once after a wait, then it waits for the next run; the run itself is not failed
        # (the media check's card says what is missing)
        self.assertEqual(rep["result"], "OK")
        rep2 = self.run_(now=NOW + dt.timedelta(minutes=30))
        self.assertTrue(set(lost) & {s["post_id"] for s in rep2["sent"]})

    def test_a_rejected_post_is_still_final(self):
        buf = P.MockBuffer(fail={"tiktok": P.PublishError("rejected", "Buffer: bad caption")})
        rep = self.run_(pubs=mock_pubs(buffer=buf))
        pid = next(f["post_id"] for f in rep["failed"] if f["kind"] == "rejected")
        self.assertEqual(C.read_ledger(self.led)[0][pid]["status"], "failed")

    def test_words_corrected_after_planning_are_the_words_that_go_out(self):
        doc = F.copy_doc(self.manifest)
        for p in doc["posts"]:
            if p["platform"] == "pinterest":
                p["text"] = "Cottage Kitchen is a herb garden coloring book."
        paused = self.root / "data" / "g6" / "PAUSE"
        paused.parent.mkdir(parents=True, exist_ok=True)
        paused.write_text("")
        self.run_(doc=doc)                                        # planned with the wrong words, nothing sent
        paused.unlink()
        fixed = json.loads(json.dumps(doc).replace("a herb garden coloring book", "a cozy cottage kitchen coloring book"))
        buf = P.MockBuffer()
        rep = self.run_(doc=fixed, pubs=mock_pubs(buffer=buf), now=NOW + dt.timedelta(minutes=10))
        self.assertTrue(rep.get("reworded"))
        recs, bad = C.read_ledger(self.led)
        self.assertEqual(bad, [])
        self.assertFalse([p for p, r in recs.items() if "herb garden" in (r.get("text") or "")])
        sent = json.dumps(getattr(buf, "posts", None) or getattr(buf, "created", None) or buf.__dict__, default=str)
        self.assertNotIn("herb garden", sent)

    def test_manifest_from_the_video_tools_is_accepted(self):
        # the Coordinator refuses a manifest when any asset lacks visual_dhash: both video tools add it
        for name in ("g6_paper_video.py", "g6_hands_video.py"):
            src = (F.AGENTS / name).read_text(encoding="utf-8")
            self.assertIn('"visual_dhash"', src, name)
        m = json.loads(self.manifest.read_text(encoding="utf-8"))
        m["assets"].append({"path": "video/c.mp4", "type": "video_closeup", "variant_id": "x:c",
                            "dedupe_group": "x:c", "platforms": ["tiktok"]})          # the 12 Nov shape
        self.manifest.write_text(json.dumps(m), encoding="utf-8")
        self.assertTrue(C.load_manifest(str(self.manifest))[1])


class EnsureMedia(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.led = str(self.root / "data" / "g6" / "post_ledger.jsonl")
        for i, (due, path) in enumerate((("2026-11-17T14:00:00Z", "media/b/pins/a.jpg"),
                                         ("2026-11-18T14:00:00Z", "media/b/video/v.mp4"),
                                         ("2026-11-25T14:00:00Z", "media/b/pins/far.jpg"))):
            C.append_event(self.led, f"b:p:{i}", "planned", NOW, platform="pinterest", book_slug="b",
                           asset_path=path[8:], media_path=path, route="buffer", due_at=due)
        self.up: set = set()
        self.deploys = []

    def tearDown(self):
        self.tmp.cleanup()

    def pubs(self, fn=None):
        def http(method, url, headers, body):
            if url.split("/media/")[-1] in self.up:
                return 200, {"content-type": ["video/mp4" if url.endswith(".mp4") else "image/jpeg"]}, b""
            return 404, {"content-type": ["text/html"]}, b""
        return P.Publishers({"G6_SITE_BASE_URL": "https://www.example.test"}, mock=False, channels={},
                            transport=F.FakeTransport(fn=fn or http))

    def deploy(self, works=True, rc=0):
        def run(cmd, **kw):
            self.deploys.append(cmd[-1])
            if works:
                self.up |= {"b/pins/a.jpg", "b/video/v.mp4"}
            return SimpleNamespace(returncode=rc, stdout="deployed: x", stderr="")
        return run

    def check_file(self):
        return json.loads((self.root / "data" / "g6" / "media_check.json").read_text(encoding="utf-8"))

    def test_only_posts_due_within_72_hours_are_checked(self):
        self.assertEqual([d["post_id"] for d in G.media_due(str(self.root), NOW)], ["b:p:0", "b:p:1"])

    def test_missing_media_triggers_a_deploy_and_then_passes(self):
        out = G.ensure_media(str(self.root), self.pubs(), NOW, runner=self.deploy())
        self.assertEqual(self.deploys, ["deploy"])
        self.assertTrue(out["ok"])
        self.assertEqual(out["deployed"], "ok")
        self.assertEqual(G.media_need(out), [])
        self.assertTrue(self.check_file()["ok"])

    def test_all_public_means_no_deploy(self):
        self.up = {"b/pins/a.jpg", "b/video/v.mp4"}
        out = G.ensure_media(str(self.root), self.pubs(), NOW, runner=self.deploy())
        self.assertEqual(self.deploys, [])
        self.assertTrue(out["ok"])

    def test_still_missing_after_deploy_raises_a_card_and_a_finding(self):
        for works, rc in ((False, 0), (False, 1)):
            out = G.ensure_media(str(self.root), self.pubs(), NOW, runner=self.deploy(works, rc))
            self.assertFalse(out["ok"])
            self.assertEqual(len(out["missing"]), 2)
            card = G.media_need(out)
            self.assertEqual(card[0]["id"], G.MEDIA_NEED)
            self.assertIn("2 post(s)", card[0]["what"])
            self.assertIn("check", card[0])
            for k in ("where", "why", "when", "effort", "blocks", "ticket", "kind"):
                self.assertIn(k, card[0])
        a = T.Audit(self.root, NOW, 0, None, None, None, None)
        a.run_check("post_media", a.check_post_media)
        self.assertTrue([f for f in a.findings if f["check"] == "post_media" and f["severity"] == "critical"])

    def test_truth_auditor_passes_when_media_is_fine_and_flags_a_stale_or_broken_check(self):
        G.ensure_media(str(self.root), self.pubs(), NOW, runner=self.deploy())
        a = T.Audit(self.root, NOW, 0, None, None, None, None)
        a.run_check("post_media", a.check_post_media)
        self.assertEqual([f for f in a.findings if f["check"] == "post_media"], [])
        late = T.Audit(self.root, NOW + dt.timedelta(days=3), 0, None, None, None, None)                    # nobody checked for 3 days
        late.run_check("post_media", late.check_post_media)
        self.assertTrue([f for f in late.findings if f["check"] == "post_media"])
        (self.root / "data" / "g6" / "media_check.json").write_text("{oops", encoding="utf-8")
        bad = T.Audit(self.root, NOW, 0, None, None, None, None)
        bad.run_check("post_media", bad.check_post_media)
        self.assertTrue([f for f in bad.findings if f["check"] == "post_media" and f["severity"] == "high"])

    def test_wrong_content_type_and_network_errors_count_as_missing(self):
        html = lambda m, u, h, b: (200, {"content-type": ["text/html"]}, b"")           # noqa: E731
        out = G.ensure_media(str(self.root), self.pubs(html), NOW, runner=self.deploy(False))
        self.assertEqual(len(out["missing"]), 2)

        def down(m, u, h, b):
            raise OSError("network down")
        out = G.ensure_media(str(self.root), self.pubs(down), NOW, runner=self.deploy(False))
        self.assertFalse(out["ok"])
        self.assertEqual(len(out["missing"]), 2)

    def test_dry_run_checks_but_never_deploys_or_writes(self):
        out = G.ensure_media(str(self.root), self.pubs(), NOW, dry_run=True, runner=self.deploy())
        self.assertEqual(self.deploys, [])
        self.assertFalse(out["ok"])
        self.assertFalse((self.root / "data" / "g6" / "media_check.json").exists())

    def test_broken_ledger_or_crashing_runner_never_raises(self):
        def boom(cmd, **kw):
            raise OSError("no python")
        out = G.ensure_media(str(self.root), self.pubs(), NOW, runner=boom)
        self.assertFalse(out["ok"])
        self.assertIn("error", out)
        self.assertTrue(G.media_need(out))
        with open(self.led, "a", encoding="utf-8") as f:
            f.write("{not json\n")
        self.assertIn("ok", G.ensure_media(str(self.root), self.pubs(), NOW, runner=self.deploy()))

    def test_mock_publishers_are_not_checked(self):
        out = G.ensure_media(str(self.root), P.Publishers({}, mock=True, channels={}), NOW, runner=self.deploy())
        self.assertTrue(out["ok"])
        self.assertEqual(self.deploys, [])


if __name__ == "__main__":
    unittest.main()
