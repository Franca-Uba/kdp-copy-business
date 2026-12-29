"""Shared fixtures for the G6 distribution tests (AK-37 / AK-38)."""
import json
import os
import sys
from pathlib import Path

AGENTS = Path(__file__).resolve().parent.parent / "tools" / "agents"
sys.path.insert(0, str(AGENTS))
sys.path.insert(0, str(AGENTS.parent))

# 6 pins with clearly different hashes, 4 videos.
PIN_HASHES = ["0000000000000000", "ffffffffffffffff", "00000000ffffffff",
              "ffffffff00000000", "0f0f0f0f0f0f0f0f", "f0f0f0f0f0f0f0f0"]
VIDEO_HASHES = ["3333333333333333", "cccccccccccccccc", "5555555555555555", "aaaaaaaaaaaaaaaa"]
SHORT = ["instagram_reels", "youtube_shorts", "tiktok", "pinterest"]


def make_book(root: Path, slug="cottage-kitchen", hashes=None) -> Path:
    d = root / "out" / slug
    (d / "pins").mkdir(parents=True, exist_ok=True)
    (d / "video").mkdir(parents=True, exist_ok=True)
    assets = []
    for i, h in enumerate(hashes or PIN_HASHES):
        p = f"pins/pin_{i + 1:02d}_t{i}_d{i}.jpg"
        (d / p).write_bytes(b"\xff\xd8fakejpeg" + bytes([i]))
        assets.append({"path": p, "type": "pinterest_pin", "platforms": ["pinterest"],
                       "width": 1000, "height": 1500, "duration_s": None,
                       "suggested_title": f"Cozy page {i} from Cottage Kitchen",
                       "suggested_description": f"A relaxing, cozy page {i} with bold lines.",
                       "alt_text": "x", "design_ids": [f"d{i}"], "template": f"t{i}",
                       "variant_id": f"{slug}:pinterest_pin:t{i}:d{i}:abc{i}",
                       "dedupe_group": f"{slug}:d{i}", "visual_dhash": h})
    kinds = [("video_timelapse", "d0"), ("video_timelapse", "d1"), ("video_flipthrough", "multi"),
             ("video_kenburns", "d2")]
    for i, (k, dg) in enumerate(kinds):
        p = f"video/{k}_{i}.mp4"
        (d / p).write_bytes(b"fakemp4" + bytes([i]))
        assets.append({"path": p, "type": k, "platforms": SHORT, "width": 1080, "height": 1920,
                       "duration_s": 12.0, "suggested_title": f"Watch this page get colored in {i}",
                       "suggested_description": f"Satisfying coloring time-lapse {i}. #coloringbook",
                       "alt_text": "x", "design_ids": [dg], "template": k,
                       "variant_id": f"{slug}:{k}:{i}", "dedupe_group": f"{slug}:{dg}v{i}",
                       "visual_dhash": VIDEO_HASHES[i], "cover": p.replace(".mp4", "_cover.jpg")})
    m = {"book": {"title": "Cottage Kitchen", "tagline": "Bold and easy", "slug": slug},
         "assets": assets}
    (d / "manifest.json").write_text(json.dumps(m), encoding="utf-8")
    return d / "manifest.json"


def copy_doc(manifest_path: Path, **override) -> dict:
    m = json.loads(manifest_path.read_text(encoding="utf-8"))
    posts = []
    for a in m["assets"]:
        for plat, key in (("pinterest", "pinterest"), ("tiktok", "tiktok"),
                          ("instagram", "instagram_reels"), ("youtube_shorts", "youtube_shorts")):
            if key in a["platforms"]:
                posts.append({"schema": "g6.post_copy/v1",
                              "slot_id": f"{m['book']['slug']}:{plat}:{a['variant_id']}",
                              "platform": plat, "asset_variant_id": a["variant_id"],
                              "angle": "slow_evening", "hook_id": "h1",
                              "title": a["suggested_title"], "text": a["suggested_description"],
                              **override})
    return {"posts": posts}


class FakeTransport:
    """Scripted responses: list of (status, headers, body) or a callable(method, url, headers, body)."""

    def __init__(self, responses=None, fn=None):
        self.responses = list(responses or [])
        self.fn = fn
        self.calls = []

    def request(self, method, url, headers=None, body=None):
        self.calls.append((method, url, headers or {}, body))
        if self.fn:
            return self.fn(method, url, headers or {}, body)
        st, h, b = self.responses.pop(0)
        return st, {k.lower(): (v if isinstance(v, list) else [v]) for k, v in (h or {}).items()}, \
            (b if isinstance(b, bytes) else json.dumps(b).encode())


def env_live():
    return {"BUFFER_API_KEY": "k-test", "G6_SITE_BASE_URL": "https://kdp-test.pages.dev",
            "YOUTUBE_CLIENT_ID": "cid", "YOUTUBE_CLIENT_SECRET": "cs", "YOUTUBE_REFRESH_TOKEN": "rt"}


CHANNELS = {"organization_id": "org1",
            "channels": {"pinterest": "chP", "tiktok": "chT", "instagram": "chI"},
            "pinterest_board": "board1"}


# AK-114: the coordinator's media waits (a 404 retried once after a wait; re-checks after a deploy) are real
# seconds in production; tests never sleep through them.
import g6_coordinator as _C  # noqa: E402
import g6_golive as _G  # noqa: E402
_C.MEDIA_RETRY_WAIT_S = 0
_G.MEDIA_SETTLE_S = (0, 0)
