"""Tests for the AK-64 TikTok API for Business route in tools/agents/g6_publishers.py.
TikTok is faked at the HTTP layer; nothing touches the network. Broken input on purpose.

    python -m unittest discover -s tests -p "test_g6_tiktok_business.py" -v
"""
import json
import os
import tempfile
import unittest
import urllib.parse
from pathlib import Path

import g6_fixtures as F
import g6_publishers as P

TT_ENV = {"TIKTOK_BIZ_APP_ID": "app1", "TIKTOK_BIZ_SECRET": "sec-test", "TIKTOK_BIZ_REFRESH_TOKEN": "rt-old",
          "TIKTOK_BIZ_OPEN_ID": "open1"}


def tt_entry(**kw):
    e = {"post_id": "b:tiktok:1", "platform": "tiktok", "asset_type": "video_timelapse",
         "text": "Cosy kitchen page #colouring", "due_at": "2026-11-12T00:00:00Z", "route": "tiktok_api",
         "media_path": "media/b/v.mp4", "commercial_disclosure": "your_brand", "hashtags": []}
    e.update(kw)
    return e


def ok(data):
    return 200, {}, {"code": 0, "message": "OK", "data": data}


SETTINGS = {"comment_disabled": True, "duet_disabled": False, "stitch_disabled": False,
            "max_video_post_duration_sec": 60}


class Body(unittest.TestCase):
    def test_sets_your_brand_and_ai_label_and_honours_settings(self):
        b = P.tiktok_business_input(tt_entry(), "open1", "https://s/v.mp4", SETTINGS)
        pi = b["post_info"]
        self.assertIs(pi["is_brand_organic"], True)
        self.assertIs(pi["is_branded_content"], False)
        self.assertIs(pi["is_ai_generated"], True)
        self.assertIs(pi["disable_comment"], True)       # account has comments off: must follow it
        self.assertEqual(b["business_id"], "open1")
        self.assertEqual(b["video_url"], "https://s/v.mp4")

    def test_missing_disclosure_still_discloses(self):
        e = tt_entry()
        del e["commercial_disclosure"]
        self.assertIs(P.tiktok_business_input(e, "o", "u", {})["post_info"]["is_brand_organic"], True)

    def test_refuses_bad_input(self):
        for bad in (tt_entry(asset_type="pinterest_pin"),                 # image
                    tt_entry(commercial_disclosure="branded_content"),    # paid partnership: never ours
                    tt_entry(commercial_disclosure="yes please"),
                    tt_entry(duration_s=90)):                             # over the account's 60 s cap
            with self.assertRaises(P.PublishError) as c:
                P.tiktok_business_input(bad, "o", "u", SETTINGS)
            self.assertEqual(c.exception.kind, "rejected")

    def test_caption_capped(self):
        b = P.tiktok_business_input(tt_entry(text="x" * 3000), "o", "u", {})
        self.assertEqual(len(b["post_info"]["caption"]), 2200)


class Client(unittest.TestCase):
    def test_refresh_settings_publish_and_rotated_token_saved(self):
        saved = {}
        t = F.FakeTransport([ok({"access_token": "at1", "refresh_token": "rt-new"}),
                             ok(SETTINGS), ok({"share_id": "v_pub_1"})])
        c = P.TikTokBusinessClient(dict(TT_ENV), t, save_env=lambda k, v: saved.update({k: v}))
        self.assertEqual(c.publish(tt_entry(), "https://s/v.mp4"), {"id": "v_pub_1"})
        self.assertEqual(saved, {"TIKTOK_BIZ_REFRESH_TOKEN": "rt-new"})
        (m0, u0, h0, b0), (m1, u1, h1, _), (m2, u2, h2, b2) = t.calls
        self.assertTrue(u0.endswith("/tt_user/oauth2/refresh_token/"))
        self.assertNotIn("Access-Token", h0)
        self.assertEqual(json.loads(b0)["grant_type"], "refresh_token")
        self.assertEqual(urllib.parse.parse_qs(urllib.parse.urlparse(u1).query)["business_id"], ["open1"])
        self.assertEqual(h2["Access-Token"], "at1")
        self.assertTrue(u2.endswith("/business/video/publish/"))
        self.assertIs(json.loads(b2)["post_info"]["is_brand_organic"], True)

    def test_errors_map_to_coordinator_kinds(self):
        cases = [((401, {}, {"code": 40105, "message": "Access token is invalid"}), "auth"),
                 ((429, {"Retry-After": "60"}, b""), "rate_limit"),
                 ((200, {}, {"code": 40100, "message": "Too many requests"}), "rate_limit"),
                 ((200, {}, {"code": 40002, "message": "URL ownership verification failed"}), "config"),
                 ((200, {}, {"code": 40001, "message": "Invalid param caption"}), "rejected"),
                 ((503, {}, b"oops"), "transient"),
                 ((200, {}, b"<html>not json"), "rejected")]
        for resp, kind in cases:
            c = P.TikTokBusinessClient(dict(TT_ENV), F.FakeTransport([resp]))
            c._token = "at"   # skip refresh; the error comes from the settings call
            with self.assertRaises(P.PublishError) as e:
                c.publish(tt_entry(), "https://s/v.mp4")
            self.assertEqual(e.exception.kind, kind, resp)

    def test_no_access_token_is_auth(self):
        c = P.TikTokBusinessClient(dict(TT_ENV), F.FakeTransport([ok({})]))
        with self.assertRaises(P.PublishError) as e:
            c.access_token()
        self.assertEqual(e.exception.kind, "auth")

    def test_missing_share_id_is_uncertain_not_success(self):
        c = P.TikTokBusinessClient(dict(TT_ENV), F.FakeTransport([ok({}), ok({})]))
        c._token = "at"
        with self.assertRaises(P.PublishError) as e:
            c.publish(tt_entry(), "u")
        self.assertEqual(e.exception.kind, "transient")

    def test_placeholder_keys_refused(self):
        with self.assertRaises(P.PublishError) as e:
            P.TikTokBusinessClient({**TT_ENV, "TIKTOK_BIZ_SECRET": "your-secret"}, F.FakeTransport())
        self.assertEqual(e.exception.kind, "config")

    def test_find_post_by_caption(self):
        c = P.TikTokBusinessClient(dict(TT_ENV), F.FakeTransport(
            [ok({"videos": [{"item_id": "1", "caption": "other"}, {"item_id": "2", "caption": "Cosy kitchen page #colouring"}]})]))
        c._token = "at"
        self.assertEqual(c.find_post("Cosy kitchen page #colouring"), "2")


class Routing(unittest.TestCase):
    def test_buffer_until_connected_then_tiktok_api(self):
        env = F.env_live()
        self.assertEqual(P.Publishers(env, channels=F.CHANNELS).route("tiktok"), "buffer")
        self.assertEqual(P.Publishers({**env, **TT_ENV}, channels=F.CHANNELS).route("tiktok"), "tiktok_api")
        self.assertEqual(P.Publishers({**env, **TT_ENV, "G6_TIKTOK_ROUTE": "buffer"},
                                      channels=F.CHANNELS).route("tiktok"), "buffer")   # fallback switch
        half = {**env, **TT_ENV, "TIKTOK_BIZ_REFRESH_TOKEN": ""}                       # app made, no Allow yet
        self.assertEqual(P.Publishers(half, channels=F.CHANNELS).route("tiktok"), "buffer")

    def test_readiness_needs_site(self):
        p = P.Publishers({**TT_ENV}, channels=F.CHANNELS)
        ok_, why = p.readiness()["tiktok"]
        self.assertFalse(ok_)
        self.assertIn("G6_SITE_BASE_URL", why)

    def test_publish_and_reconcile_through_facade(self):
        mock = P.MockTikTokBusiness()
        p = P.Publishers({**F.env_live(), **TT_ENV}, mock=True, tiktok=mock, channels=F.CHANNELS)
        res = p.publish(tt_entry())
        self.assertEqual(res["disclosure"], "your_brand")
        self.assertEqual(mock.posts_made[0]["video_url"], "https://kdp-test.pages.dev/media/b/v.mp4")
        self.assertEqual(p.reconcile(tt_entry()), res["remote_id"])
        self.assertIsNone(p.reconcile(tt_entry(text="never sent")))

    def test_coordinator_has_a_send_window_for_the_route(self):
        import g6_coordinator as co
        self.assertIn("tiktok_api", co.SEND_AHEAD_H)
        self.assertLessEqual(co.SEND_AHEAD_H["tiktok_api"], 2)   # TikTok posts at once: send near the slot


class NeedsAndPage(unittest.TestCase):
    def test_tiktok_cards_present_until_connected_then_gone(self):
        ids = [n["id"] for n in P.needs()]
        for i in ("tiktok-dev-signin", "tiktok-allow", "tiktok-disclosure"):
            self.assertIn(f"g6_publishers-{i}", ids)
        with tempfile.TemporaryDirectory() as d:
            P.write_state(os.path.join(d, "state"), os.path.join(d, "needs"), {**F.env_live(), **TT_ENV})
            left = [n["id"] for n in json.loads(Path(d, "needs", "g6_publishers.json").read_text(encoding="utf-8"))]
            self.assertFalse([i for i in left if "tiktok-" in i and "business" not in i], left)
            P.write_state(os.path.join(d, "state"), os.path.join(d, "needs"), F.env_live())
            items = json.loads(Path(d, "needs", "g6_publishers.json").read_text(encoding="utf-8"))
            allow = [n for n in items if n["id"] == "g6_publishers-tiktok-allow"][0]
            self.assertEqual(allow["check"], {"env": ["TIKTOK_BIZ_REFRESH_TOKEN"]})

    def test_callback_page_only_forwards_to_this_pc(self):
        h = P.tiktok_callback_html()
        self.assertIn(f"http://127.0.0.1:{P.TT_CONSENT_PORT}/", h)
        self.assertNotIn("{", h.split("<script>")[0])
        self.assertNotIn("sec-test", h)


class Consent(unittest.TestCase):
    def test_missing_app_keys_stop_early(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, ".env")
            Path(p).write_text("TIKTOK_BIZ_APP_ID=app1\n", encoding="utf-8")
            self.assertEqual(P.tiktok_consent(p, open_browser=lambda u: None, wait_s=0), 2)

    def test_full_flow_saves_tokens_and_rejects_wrong_state(self):
        import threading
        import urllib.request
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, ".env")
            Path(p).write_text("TIKTOK_BIZ_APP_ID=app1\nTIKTOK_BIZ_SECRET=sec-test\n"
                               "TIKTOK_BIZ_AUTH_URL=https://www.tiktok.com/v2/auth/authorize?client_key=app1\n"
                               "TIKTOK_BIZ_REDIRECT_URI=http://127.0.0.1:8597/cb\n", encoding="utf-8")
            t = F.FakeTransport([ok({"access_token": "at", "refresh_token": "rt-1", "open_id": "op-1",
                                     "scope": "user.info.basic,video.publish"})])

            def browser(url, state_override=None):
                st = state_override or urllib.parse.parse_qs(urllib.parse.urlparse(url).query)["state"][0]
                self.assertIn("disable_auto_auth=1", url)
                threading.Timer(0.3, lambda: urllib.request.urlopen(
                    f"http://127.0.0.1:8597/cb?code=c1&state={st}", timeout=5).read()).start()

            self.assertEqual(P.tiktok_consent(p, transport=t, open_browser=browser, wait_s=10), 0)
            env = P.load_env(p)
            self.assertEqual((env["TIKTOK_BIZ_REFRESH_TOKEN"], env["TIKTOK_BIZ_OPEN_ID"]), ("rt-1", "op-1"))
            self.assertEqual(json.loads(t.calls[0][3])["auth_code"], "c1")
            # forged callback (wrong state): nothing exchanged, nothing saved
            t2 = F.FakeTransport([])
            rc = P.tiktok_consent(p, transport=t2, open_browser=lambda u: browser(u, "forged"), wait_s=10)
            self.assertEqual(rc, 3)
            self.assertEqual(t2.calls, [])


if __name__ == "__main__":
    unittest.main()
