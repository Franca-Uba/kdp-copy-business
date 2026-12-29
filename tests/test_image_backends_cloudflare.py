"""Regression test for the Cloudflare route (AK-34 follow-up, 2026-11-08).

Live finding: Cloudflare's flux-1-schnell rejects a "seed" field with HTTP 400,
so every page failed, and the old error said only "HTTPError". These tests pin
both fixes without calling the network.
"""
import base64
import io
import json
import os
import sys
import unittest
import urllib.error
from unittest import mock

from PIL import Image

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools", "agents"))
import image_backends as ib  # noqa: E402

ENV = {"CF_ACCOUNT_ID": "acct", "CF_API_TOKEN": "secret-token-value"}


def _png_b64():
    buf = io.BytesIO()
    Image.new("RGB", (64, 64), "white").save(buf, "PNG")
    return base64.b64encode(buf.getvalue()).decode()


class _Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class CloudflareRoute(unittest.TestCase):
    def test_request_body_has_no_seed(self):
        sent = {}

        def fake(req, timeout=0):
            sent["body"] = json.loads(req.data)
            return _Resp(json.dumps({"result": {"image": _png_b64()}}).encode())

        with mock.patch.object(ib.urllib.request, "urlopen", fake):
            im, prov = ib.generate("cloudflare", "a teacup", 12345, 512, 512, env=ENV)
        self.assertNotIn("seed", sent["body"])
        self.assertEqual(sent["body"]["prompt"], "a teacup")
        self.assertIsNone(prov["seed"])          # provenance doesn't claim a reproducible seed
        self.assertIn("12345", prov["seed_note"])
        self.assertEqual(im.size, (64, 64))

    def test_http_error_says_why_and_hides_token(self):
        body = json.dumps({"errors": [{"message": "AiError: Bad input: '/seed' not allowed", "code": 5006}]}).encode()

        def fake(req, timeout=0):
            raise urllib.error.HTTPError(req.full_url, 400, "Bad Request", {}, io.BytesIO(body))

        with mock.patch.object(ib.urllib.request, "urlopen", fake):
            with self.assertRaises(ib.BackendError) as cm:
                ib.generate("cloudflare", "a teacup", 1, 512, 512, env=ENV)
        msg = str(cm.exception)
        self.assertIn("HTTP 400", msg)
        self.assertIn("not allowed", msg)
        self.assertNotIn("secret-token-value", msg)

    def test_http_error_with_garbage_body(self):
        def fake(req, timeout=0):
            raise urllib.error.HTTPError(req.full_url, 502, "Bad Gateway", {}, io.BytesIO(b"<html>oops"))

        with mock.patch.object(ib.urllib.request, "urlopen", fake):
            with self.assertRaises(ib.BackendError) as cm:
                ib.generate("cloudflare", "a teacup", 1, 512, 512, env=ENV)
        self.assertIn("HTTP 502", str(cm.exception))

    def test_missing_credentials(self):
        # Blank values, not {}: an empty dict falls back to the real .env.
        def fake(req, timeout=0):
            raise AssertionError("must not call the network without credentials")

        with mock.patch.object(ib.urllib.request, "urlopen", fake):
            with self.assertRaises(ib.BackendError) as cm:
                ib.generate("cloudflare", "a teacup", 1, 512, 512, env={"CF_ACCOUNT_ID": "", "CF_API_TOKEN": ""})
        self.assertIn("needs CF_ACCOUNT_ID", str(cm.exception))


if __name__ == "__main__":
    unittest.main()
