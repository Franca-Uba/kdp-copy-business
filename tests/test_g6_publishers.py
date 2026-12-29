"""Tests for tools/agents/g6_publishers.py (AK-37). Buffer and YouTube are faked at the
HTTP layer; nothing touches the network.

    python -m unittest discover -s tests -p "test_g6_publishers.py" -v
"""
import json
import os
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

import g6_fixtures as F
import g6_publishers as P


def entry(**kw):
    e = {"post_id": "b:pinterest:1", "platform": "pinterest", "asset_type": "pinterest_pin",
         "title": "Cozy page", "text": "A relaxing page.", "due_at": "2026-11-10T14:00:00Z",
         "route": "buffer", "media_path": "media/b/pins/p.jpg", "link": None, "hashtags": []}
    e.update(kw)
    return e


class BufferInput(unittest.TestCase):
    def test_pinterest_shape(self):
        i = P.buffer_input(entry(link="https://x.pages.dev/books/b/"), "ch", "https://h/p.jpg", "bd")
        self.assertEqual(i["mode"], "customScheduled")
        self.assertEqual(i["schedulingType"], "automatic")
        self.assertEqual(i["assets"], [{"image": {"url": "https://h/p.jpg"}}])
        self.assertEqual(i["metadata"]["pinterest"]["boardServiceId"], "bd")
        self.assertEqual(i["metadata"]["pinterest"]["url"], "https://x.pages.dev/books/b/")

    def test_pinterest_needs_board(self):
        with self.assertRaises(P.PublishError) as c:
            P.buffer_input(entry(), "ch", "https://h/p.jpg", None)
        self.assertEqual(c.exception.kind, "config")

    def test_tiktok_and_instagram_label_ai_and_take_video(self):
        t = P.buffer_input(entry(platform="tiktok", asset_type="video_timelapse"), "c", "https://h/v.mp4",
                           None, tiktok_mode="auto")
        self.assertIs(t["metadata"]["tiktok"]["isAiGenerated"], True)
        self.assertEqual(t["schedulingType"], "automatic")
        self.assertIn("video", t["assets"][0])
        ig = P.buffer_input(entry(platform="instagram", asset_type="video_timelapse"), "c", "https://h/v.mp4", None)
        self.assertEqual(ig["metadata"]["instagram"]["type"], "reel")
        self.assertIs(ig["metadata"]["instagram"]["isAiGenerated"], True)
        with self.assertRaises(P.PublishError):
            P.buffer_input(entry(platform="tiktok"), "c", "https://h/p.jpg", None)  # image on TikTok
        with self.assertRaises(P.PublishError):
            P.buffer_input(entry(platform="youtube_shorts"), "c", "https://h/p.jpg", None)


class TikTokDisclosure(unittest.TestCase):
    def test_commercial_post_goes_as_phone_reminder(self):
        e = entry(platform="tiktok", asset_type="video_timelapse", commercial_disclosure="your_brand")
        for mode in ("notify", "auto"):   # disclosure always wins over auto
            t = P.buffer_input(e, "c", "https://h/v.mp4", None, tiktok_mode=mode)
            self.assertEqual(t["schedulingType"], "notification")
            self.assertNotIn("metadata", t)   # Buffer can't pass flags on reminder posts
        t = P.buffer_input(entry(platform="tiktok", asset_type="video_timelapse"), "c", "https://h/v.mp4", None)
        self.assertEqual(t["schedulingType"], "notification")   # default mode is notify
        p = P.buffer_input(entry(), "c", "https://h/p.jpg", "b")
        self.assertEqual(p["schedulingType"], "automatic")

    def test_board_name_and_default_link(self):
        ch = {**F.CHANNELS, "pinterest_boards": [{"id": "b1", "name": "Colouring Pages"},
                                                 {"id": "b2", "name": "Cozy Kitchen"}]}
        pubs = P.Publishers({"G6_SITE_BASE_URL": "https://k.pages.dev"}, mock=True, channels=ch)
        self.assertEqual(pubs.board_id("cozy kitchen"), "b2")
        self.assertEqual(pubs.board_id("No Such Board"), "board1")
        pubs.publish(entry(book_slug="bk", board="Cozy Kitchen"))
        made = pubs.buffer().posts_made[-1]["metadata"]["pinterest"]
        self.assertEqual(made["boardServiceId"], "b2")
        self.assertEqual(made["url"], "https://k.pages.dev/books/bk/")
        self.assertTrue(any(n["id"] == "g6_publishers-tiktok-disclosure" and n["kind"] == "decision"
                            for n in P.needs()))


class BufferClientTests(unittest.TestCase):
    def client(self, *responses):
        return P.BufferClient("k-test", F.FakeTransport(list(responses)))

    def test_placeholder_key_is_config_error(self):
        for k in (None, "", "your-buffer-key"):
            with self.assertRaises(P.PublishError) as c:
                P.BufferClient(k, F.FakeTransport())
            self.assertEqual(c.exception.kind, "config")

    def test_create_post_success_and_auth_header(self):
        c = self.client((200, {"RateLimit": ['"150-in-15min"; r=98; t=897', '"600-in-1day"; r=598; t=86397']},
                         {"data": {"createPost": {"__typename": "PostActionSuccess",
                                                  "post": {"id": "p1", "dueAt": "x", "status": "scheduled"}}}}))
        self.assertEqual(c.create_post({"text": "t"})["id"], "p1")
        _, url, headers, _ = c.t.calls[0]
        self.assertEqual(url, "https://api.buffer.com")
        self.assertEqual(headers["Authorization"], "Bearer k-test")
        self.assertEqual(c.remaining["15min"], 98)
        self.assertEqual(c.remaining["1day"], 598)

    def test_error_classification(self):
        cases = [
            ((200, {}, {"data": {"createPost": {"__typename": "LimitReachedError", "message": "Queue limit"}}}),
             "limit_reached"),
            ((200, {}, {"data": {"createPost": {"__typename": "MutationError",
                                                "message": "Failed to fetch image dimensions: Not Found"}}}),
             "media"),
            ((200, {}, {"data": {"createPost": {"__typename": "InvalidInputError", "message": "Text is required"}}}),
             "rejected"),
            ((200, {}, {"data": None, "errors": [{"message": "Not authorized",
                                                  "extensions": {"code": "UNAUTHORIZED"}}]}), "auth"),
            ((200, {}, {"errors": [{"message": "slow", "extensions": {"code": "RATE_LIMIT_EXCEEDED"}}]}),
             "rate_limit"),
            ((429, {"Retry-After": "120"}, {"error": "x"}), "rate_limit"),
            ((401, {}, {}), "auth"),
            ((502, {}, b"<html>bad gateway"), "transient"),
            ((200, {}, b"not json"), "transient"),
            ((200, {}, [1, 2]), "transient"),
            ((200, {}, {"data": {"createPost": {}}}), "rejected"),
        ]
        for resp, kind in cases:
            with self.subTest(kind=kind, resp=str(resp)[:60]):
                with self.assertRaises(P.PublishError) as c:
                    self.client(resp).create_post({"text": "t"})
                self.assertEqual(c.exception.kind, kind)
        with self.assertRaises(P.PublishError) as c:
            self.client((429, {"Retry-After": "120"}, {})).create_post({})
        self.assertEqual(c.exception.retry_after, 120.0)

    def test_find_post_matches_text_and_time(self):
        page = {"data": {"posts": {"edges": [
            {"node": {"id": "a", "text": "other", "dueAt": "2026-11-10T14:00:00Z"}},
            {"node": {"id": "b", "text": "A relaxing page.", "dueAt": "2026-11-10T14:00:30.000Z"}}],
            "pageInfo": {"hasNextPage": False}}}}
        self.assertEqual(self.client((200, {}, page)).find_post("o", "c", "A relaxing page.",
                                                                "2026-11-10T14:00:00Z"), "b")
        empty = {"data": {"posts": {"edges": [], "pageInfo": {"hasNextPage": False}}}}
        self.assertIsNone(self.client((200, {}, empty)).find_post("o", "c", "x", "2026-11-10T14:00:00Z"))

    def test_discover_saves_ids_and_board(self):
        with tempfile.TemporaryDirectory() as d:
            out = os.path.join(d, "ch.json")
            t = F.FakeTransport([
                (200, {}, {"data": {"account": {"organizations": [{"id": "org1", "name": "B"}]}}}),
                (200, {}, {"data": {"channels": [
                    {"id": "c1", "service": "pinterest", "isDisconnected": False},
                    {"id": "c2", "service": "tiktok", "isDisconnected": False},
                    {"id": "c3", "service": "instagram", "isDisconnected": True}]}}),
                (200, {}, {"data": {"channel": {"metadata": {"boards": [
                    {"serviceId": "b9", "name": "Other"}, {"serviceId": "b1", "name": "Colouring Pages"}]}}}}),
            ])
            res = P.buffer_discover({"BUFFER_API_KEY": "SECRET-KEY-9f3", "G6_PINTEREST_BOARD": "colouring pages"}, t, out)
            self.assertEqual(res["channels"], {"pinterest": "c1", "tiktok": "c2"})   # disconnected skipped
            self.assertEqual(res["pinterest_board"], "b1")
            self.assertNotIn("SECRET-KEY-9f3", Path(out).read_text(encoding="utf-8"))


class MediaUrl(unittest.TestCase):
    def test_rules(self):
        ok = F.FakeTransport([(200, {"Content-Type": "image/jpeg"}, b"")])
        P.check_media_url(ok, "https://h/p.jpg", "image")
        for url, resp in (("http://h/p.jpg", None), ("https://h/p.jpg", (404, {}, b"")),
                          ("https://h/p.jpg", (200, {"Content-Type": "text/html"}, b"")),
                          ("https://h/v.mp4", (200, {"Content-Type": "image/jpeg"}, b""))):
            with self.subTest(url=url, resp=resp):
                t = F.FakeTransport([resp] if resp else [])
                with self.assertRaises(P.PublishError) as c:
                    P.check_media_url(t, url, "video" if url.endswith("mp4") else "image")
                self.assertEqual(c.exception.kind, "media")

    def test_path_traversal_refused(self):
        with self.assertRaises(P.PublishError):
            P.media_rel_path("b", "../../etc/passwd")
        self.assertEqual(P.media_rel_path("b", "pins\\p 1.jpg"), "media/b/pins/p-1.jpg")


class YouTube(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.video = Path(self.tmp.name) / "v.mp4"
        self.video.write_bytes(b"fakemp4")

    def tearDown(self):
        self.tmp.cleanup()

    def yt(self, fn):
        return P.YouTubeClient(F.env_live(), F.FakeTransport(fn=fn))

    def test_missing_credentials(self):
        with self.assertRaises(P.PublishError) as c:
            P.YouTubeClient({"YOUTUBE_CLIENT_ID": "x"}, F.FakeTransport())
        self.assertEqual(c.exception.kind, "config")

    def test_upload_sets_schedule_and_labels(self):
        seen = {}

        def fn(method, url, h, body):
            if url == P.GOOGLE_TOKEN:
                return 200, {}, json.dumps({"access_token": "at", "expires_in": 3600}).encode()
            if "uploadType=resumable" in url:
                seen["meta"] = json.loads(body)
                return 200, {"location": ["https://upload.example/s1"]}, b""
            if url == "https://upload.example/s1":
                seen["bytes"] = body
                return 200, {}, json.dumps({"id": "vid1", "status": {"privacyStatus": "private"}}).encode()
            raise AssertionError(url)
        res = self.yt(fn).upload({"title": "T" * 150, "text": "desc", "due_at": "2026-11-10T22:00:00Z",
                                  "hashtags": ["#cozy"]}, str(self.video))
        self.assertEqual(res["id"], "vid1")
        st = seen["meta"]["status"]
        self.assertEqual(st["privacyStatus"], "private")
        self.assertEqual(st["publishAt"], "2026-11-10T22:00:00Z")
        self.assertIs(st["containsSyntheticMedia"], True)
        self.assertIs(st["selfDeclaredMadeForKids"], False)
        self.assertEqual(len(seen["meta"]["snippet"]["title"]), 100)
        self.assertEqual(seen["bytes"], b"fakemp4")

    def test_testing_mode_token_expiry_is_explained(self):
        yt = self.yt(lambda *a: (400, {}, json.dumps({"error": "invalid_grant"}).encode()))
        with self.assertRaises(P.PublishError) as c:
            yt.token()
        self.assertEqual(c.exception.kind, "auth")
        self.assertIn("In production", str(c.exception))

    def test_quota_and_other_errors(self):
        def mk(status, reason):
            def fn(method, url, h, body):
                if url == P.GOOGLE_TOKEN:
                    return 200, {}, json.dumps({"access_token": "at"}).encode()
                return status, {}, json.dumps({"error": {"errors": [{"reason": reason}]}}).encode()
            return fn
        for status, reason, kind in ((403, "quotaExceeded", "limit_reached"),
                                     (403, "uploadLimitExceeded", "limit_reached"),
                                     (403, "forbidden", "auth"), (401, "", "auth"),
                                     (503, "", "transient"), (400, "invalidTitle", "rejected")):
            with self.subTest(reason=reason):
                with self.assertRaises(P.PublishError) as c:
                    self.yt(mk(status, reason)).upload({"title": "t", "text": "d", "due_at": "x"},
                                                       str(self.video))
                self.assertEqual(c.exception.kind, kind)

    def test_missing_file(self):
        with self.assertRaises(P.PublishError) as c:
            self.yt(lambda *a: None).upload({"title": "t", "text": "d", "due_at": "x"}, "nope.mp4")
        self.assertEqual(c.exception.kind, "media")


class Feed(unittest.TestCase):
    def test_valid_rss_escaped_and_https_only(self):
        items = [{"post_id": "b:p:2", "title": "Tea & <cake>", "text": "Cosy \"pages\"",
                  "media_path": "media/b/pins/2.jpg", "released_at": "2026-11-10T12:00:00Z", "book_slug": "b"},
                 {"post_id": "b:p:1", "title": "First", "text": "x",
                  "media_path": "media/b/pins/1.jpg", "released_at": "2026-11-09T12:00:00Z", "book_slug": "b"}]
        x = P.build_feed(items, "https://kdp.pages.dev/")
        root = ET.fromstring(x)
        self.assertEqual(root.tag, "rss")
        self.assertEqual(root.get("version"), "2.0")
        its = root.findall("./channel/item")
        self.assertEqual([i.findtext("guid") for i in its], ["b:p:1", "b:p:2"])   # oldest first
        self.assertEqual(its[1].findtext("title"), "Tea & <cake>")
        self.assertEqual(its[0].find("enclosure").get("url"), "https://kdp.pages.dev/media/b/pins/1.jpg")
        with self.assertRaises(P.PublishError):
            P.build_feed(items, "http://kdp.pages.dev")
        self.assertEqual(ET.fromstring(P.build_feed([], "https://k.pages.dev")).findall(".//item"), [])

    def test_site_build_and_missing_media(self):
        with tempfile.TemporaryDirectory() as d:
            src = Path(d) / "p.jpg"
            src.write_bytes(b"x")
            res = P.build_site(os.path.join(d, "site"), "https://k.pages.dev",
                               {"b": {"title": "Book <1>", "amazon_url": None}},
                               [(str(src), "media/b/p.jpg")], [], verify_meta="abc123")
            self.assertEqual(res["copied"], 1)
            idx = Path(d, "site", "index.html").read_text(encoding="utf-8")
            self.assertIn('p:domain_verify" content="abc123"', idx)
            self.assertIn("Book &lt;1&gt;", idx)
            with self.assertRaises(P.PublishError):
                P.build_site(os.path.join(d, "site"), "https://k.pages.dev", {}, [("nope.jpg", "media/x")], [])

    def test_deploy_needs_env_and_reports_failure(self):
        with self.assertRaises(P.PublishError) as c:
            P.deploy_site("site", {})
        self.assertEqual(c.exception.kind, "config")
        env = {"CLOUDFLARE_API_TOKEN": "t", "CLOUDFLARE_ACCOUNT_ID": "a", "CF_PAGES_PROJECT": "p"}

        class R:
            returncode, stdout, stderr = 1, "", "Authentication error"
        calls = []
        if P.shutil.which("npx") or P.shutil.which("npx.cmd"):
            with self.assertRaises(P.PublishError) as c:
                P.deploy_site("site", env, runner=lambda *a, **k: calls.append(a) or R())
            self.assertIn("Authentication error", str(c.exception))
            self.assertIn("pages", calls[0][0])


class EnvAndNeeds(unittest.TestCase):
    def test_load_env_and_set_value_never_prints(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, ".env")
            open(p, "w").write("# c\nBUFFER_API_KEY=your-buffer-key\nX='q'\nbroken line\n")
            env = P.load_env(p)
            self.assertTrue(P.is_placeholder(env["BUFFER_API_KEY"]))
            self.assertEqual(env["X"], "q")
            P.set_env_value(p, "YOUTUBE_REFRESH_TOKEN", "secret1")
            P.set_env_value(p, "YOUTUBE_REFRESH_TOKEN", "secret2")
            self.assertEqual(Path(p).read_text(encoding="utf-8").count("YOUTUBE_REFRESH_TOKEN="), 1)
            self.assertEqual(P.load_env(p)["YOUTUBE_REFRESH_TOKEN"], "secret2")

    def test_needs_follow_the_contract(self):
        ns = P.needs()
        ids = [n["id"] for n in ns]
        self.assertEqual(len(ids), len(set(ids)))
        for n in ns:
            for k in ("id", "what", "where", "why", "when", "effort", "blocks", "ticket", "kind", "steps"):
                self.assertIn(k, n, n["id"])
            self.assertTrue(n["id"].startswith("g6_publishers-"))
            self.assertIn(n["kind"], ("account", "decision", "money", "approval", "info"))
            self.assertTrue(all(s.split(".")[0].isdigit() for s in n["steps"]), n["id"])
        text = json.dumps(ns).lower()
        for must in ("in production", "free plan", "do not add billing", "desktop app", "feed.xml"):
            self.assertIn(must, text)
        self.assertNotIn("k-test", text)

    def test_state_waits_without_accounts(self):
        with tempfile.TemporaryDirectory() as d:
            st = P.write_state(os.path.join(d, "state"), os.path.join(d, "needs"), {})
            self.assertEqual(st["status"], "WAITING")
            self.assertEqual(st["honesty"], "simulated")
            self.assertEqual(st["metrics"]["platforms_ready"], 0)
            self.assertTrue(json.loads(Path(d, "needs", "g6_publishers.json").read_text(encoding="utf-8")))
            pubs = P.Publishers(F.env_live(), channels=F.CHANNELS)
            self.assertTrue(all(ok for ok, _ in pubs.readiness().values()))
            self.assertEqual(P.Publishers({"G6_PINTEREST_ROUTE": "carrier-pigeon"}).pinterest_route(), "buffer")


if __name__ == "__main__":
    unittest.main()
