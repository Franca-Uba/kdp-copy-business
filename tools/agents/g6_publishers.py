#!/usr/bin/env python3
"""G6 Platform Publishers (AK-37): the only code that talks to a social platform.

Routes (decided in AK-15, HANDOVER §7):
  pinterest       Buffer API (createPost), or Pinterest RSS auto-publish from our site
  tiktok          TikTok API for Business (own Business account, AK-64) once connected;
                  until then Buffer API as a phone reminder
  instagram       Buffer API (reels)
  youtube_shorts  our own YouTube Data API project (videos.insert)

Official APIs only. No scraping, no UI automation. Research and sources:
docs/research/g6_publishers.md.

Everything that talks HTTP goes through one injectable `transport`, so the
tests and `--mock` runs use fakes. The real transport is plain urllib. Secrets
come only from .env or the environment and are never printed or logged.

CLI:
  python tools/agents/g6_publishers.py status            # write state + needs files
  python tools/agents/g6_publishers.py buffer-discover   # save channel + board ids
  python tools/agents/g6_publishers.py youtube-consent   # one-time browser consent
  python tools/agents/g6_publishers.py tiktok-consent    # one-time Allow for TikTok API for Business
  python tools/agents/g6_publishers.py build-site --out out/site [--deploy]
"""
from __future__ import annotations

import base64
import datetime as dt
import email.utils
import hashlib
import html
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

AGENTS_DIR = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(AGENTS_DIR))
AGENT_ID = "g6_publishers"
TICKET = "AK-37"
PLATFORMS = ("pinterest", "tiktok", "instagram", "youtube_shorts")
BUFFER_URL = "https://api.buffer.com"
YT_UPLOAD = "https://www.googleapis.com/upload/youtube/v3/videos"
YT_API = "https://www.googleapis.com/youtube/v3"
GOOGLE_TOKEN = "https://oauth2.googleapis.com/token"
GOOGLE_AUTH = "https://accounts.google.com/o/oauth2/v2/auth"
YT_SCOPES = ("https://www.googleapis.com/auth/youtube.upload "
             "https://www.googleapis.com/auth/youtube.readonly "
             "https://www.googleapis.com/auth/yt-analytics.readonly")
CHANNELS_FILE = os.path.join(REPO, "data", "g6", "buffer_channels.json")

ENV_NAMES = ("BUFFER_API_KEY", "G6_PINTEREST_BOARD", "G6_PINTEREST_ROUTE", "G6_TIKTOK_MODE", "G6_SKIP_PLATFORMS",
             "YOUTUBE_CLIENT_ID", "YOUTUBE_CLIENT_SECRET", "YOUTUBE_REFRESH_TOKEN",
             "G6_SITE_BASE_URL", "CLOUDFLARE_API_TOKEN", "CLOUDFLARE_ACCOUNT_ID",
             "CF_PAGES_PROJECT", "PINTEREST_SITE_VERIFY",
             # AK-64: TikTok API for Business (own Business account; sets "Your brand" + AI label)
             "TIKTOK_BIZ_APP_ID", "TIKTOK_BIZ_SECRET", "TIKTOK_BIZ_AUTH_URL", "TIKTOK_BIZ_REDIRECT_URI",
             "TIKTOK_BIZ_REFRESH_TOKEN", "TIKTOK_BIZ_OPEN_ID", "G6_TIKTOK_ROUTE")
TT_BIZ = "https://business-api.tiktok.com/open_api/v1.3"
TT_BIZ_KEYS = ("TIKTOK_BIZ_APP_ID", "TIKTOK_BIZ_SECRET", "TIKTOK_BIZ_REFRESH_TOKEN", "TIKTOK_BIZ_OPEN_ID")
TT_CONSENT_PORT = 8597   # the site's /tiktok/callback/ page forwards the code here


# ------------------------------------------------------------- errors ----
class PublishError(Exception):
    """kind decides what the Coordinator does next:
    auth / limit_reached / spam  -> halt that platform until the owner clears it
    rate_limit / transient       -> stop this run, retry next run
    rejected / media             -> this post failed; do not retry it blindly
    config                       -> route not set up yet (account boundary)
    """
    HALT = ("auth", "limit_reached", "spam")

    def __init__(self, kind: str, message: str, retry_after: float | None = None):
        super().__init__(message)
        self.kind, self.retry_after = kind, retry_after


# --------------------------------------------------------------- env -----
def load_env(path: str | None = None) -> dict:
    """os.environ overlaid on .env. Values are returned, never printed."""
    path = path or os.path.join(REPO, ".env")
    env: dict = {}
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip().strip('"').strip("'")
    for k in ENV_NAMES:
        if os.environ.get(k):
            env[k] = os.environ[k]
    return env


def set_env_value(path: str, key: str, value: str) -> None:
    """Replace or append KEY=value in .env without echoing it."""
    lines = []
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            lines = [l for l in f.read().splitlines() if not l.startswith(key + "=")]
    lines.append(f"{key}={value}")
    atomic_write_text(path, "\n".join(lines) + "\n")


def is_placeholder(v: str | None) -> bool:
    return not v or v.lower().startswith(("your-", "your_", "<", "changeme", "xxx"))


# ------------------------------------------------------------ files ------
def atomic_write_text(path: str, text: str) -> None:
    d = os.path.dirname(os.path.abspath(path))
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.remove(tmp)
        raise


def atomic_write_json(path: str, obj) -> None:
    atomic_write_text(path, json.dumps(obj, indent=2, ensure_ascii=False) + "\n")


def now_iso(now: dt.datetime | None = None) -> str:
    now = now or dt.datetime.now(dt.timezone.utc)
    return now.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# --------------------------------------------------------- transport -----
class UrllibTransport:
    """request(method, url, headers, body) -> (status, headers{lower: [values]}, body)."""

    def __init__(self, timeout: float = 60):
        self.timeout = timeout

    def request(self, method, url, headers=None, body=None):
        req = urllib.request.Request(url, data=body, method=method, headers=headers or {})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                return r.status, _hdrs(r.headers), r.read()
        except urllib.error.HTTPError as e:
            return e.code, _hdrs(e.headers), e.read()
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise PublishError("transient", f"network error: {e.__class__.__name__}") from None


def _hdrs(h) -> dict:
    out: dict = {}
    for k, v in h.items():
        out.setdefault(k.lower(), []).append(v)
    return out


def check_media_url(transport, url: str, want: str) -> None:
    """Buffer fetches media itself, at publish time, from a public URL [V]."""
    if not url.startswith("https://"):
        raise PublishError("media", f"media URL is not https: {url}")
    st, h, _ = transport.request("HEAD", url, {"User-Agent": "kdp-g6-publisher"})
    ctype = (h.get("content-type") or [""])[0]
    if st != 200:
        raise PublishError("media", f"media URL returned {st}: {url}")
    if not ctype.startswith(want + "/"):
        raise PublishError("media", f"media URL is {ctype or 'untyped'}, want {want}/*: {url}")


# ------------------------------------------------------------ Buffer -----
CREATE_POST = """mutation CreatePost($input: CreatePostInput!) {
  createPost(input: $input) {
    ... on PostActionSuccess { post { id dueAt status } }
    ... on LimitReachedError { message }
    ... on InvalidInputError { message }
    ... on MutationError { message }
    __typename
  }
}"""
ORGS = "query { account { organizations { id name } } }"
CHANNELS = """query Channels($org: OrganizationId!) {
  channels(input: { organizationId: $org }) { id name service isDisconnected }
}"""
BOARDS = """query Boards($id: ChannelId!) {
  channel(input: { id: $id }) { metadata { ... on PinterestMetadata { boards { serviceId name } } } }
}"""
POSTS = """query Posts($org: OrganizationId!, $ch: [ChannelId!], $st: [PostStatus!], $after: String) {
  posts(first: 50, after: $after, input: { organizationId: $org,
        filter: { channelIds: $ch, status: $st } }) {
    edges { node { id text dueAt status channelId } }
    pageInfo { hasNextPage endCursor }
  }
}"""


# AK-72: what became of each post (a separate query, so a schema surprise here can never break sending)
POST_OUTCOMES = """query Outcomes($org: OrganizationId!, $ch: [ChannelId!], $st: [PostStatus!], $after: String) {
  posts(first: 50, after: $after, input: { organizationId: $org,
        filter: { channelIds: $ch, status: $st } }) {
    edges { node { id dueAt status channelId sentAt error { message } } }
    pageInfo { hasNextPage endCursor }
  }
}"""


class BufferClient:
    def __init__(self, api_key: str, transport):
        if is_placeholder(api_key):
            raise PublishError("config", "BUFFER_API_KEY is not set in .env")
        self.key, self.t = api_key, transport
        self.requests = 0
        self.remaining = {}  # window seconds -> remaining requests, from RateLimit headers

    def gql(self, query: str, variables: dict | None = None) -> dict:
        body = json.dumps({"query": query, "variables": variables or {}}).encode()
        st, h, raw = self.t.request("POST", BUFFER_URL, {
            "Authorization": f"Bearer {self.key}", "Content-Type": "application/json"}, body)
        self.requests += 1
        self._read_limits(h)
        if st == 429:
            ra = (h.get("retry-after") or ["900"])[0]
            raise PublishError("rate_limit", "Buffer rate limit (429)", float(ra) if ra.isdigit() else 900)
        if st == 401:
            raise PublishError("auth", "Buffer rejected the API key (401)")
        if st >= 500:
            raise PublishError("transient", f"Buffer server error {st}")
        try:
            doc = json.loads(raw)
        except ValueError:
            raise PublishError("transient", f"Buffer returned non-JSON (HTTP {st})") from None
        if not isinstance(doc, dict):
            raise PublishError("transient", "Buffer returned an unexpected body")
        for e in doc.get("errors") or []:
            code = ((e or {}).get("extensions") or {}).get("code", "")
            msg = (e or {}).get("message", "")
            if code in ("UNAUTHORIZED", "FORBIDDEN"):
                raise PublishError("auth", f"Buffer {code}: {msg}")
            if code == "RATE_LIMIT_EXCEEDED":
                raise PublishError("rate_limit", f"Buffer rate limit: {msg}", 900)
            if code == "NOT_FOUND":
                raise PublishError("config", f"Buffer NOT_FOUND: {msg}")
            raise PublishError("transient", f"Buffer {code or 'error'}: {msg}")
        if not isinstance(doc.get("data"), dict):
            raise PublishError("transient", "Buffer response has no data")
        return doc["data"]

    def _read_limits(self, h: dict) -> None:
        for p in h.get("ratelimit") or []:
            for part in re.split(r",\s*(?=\")", p):
                m_r = re.search(r"r=(\d+)", part)
                m_name = re.search(r'"(\d+)-in-([^"]+)"', part)
                if m_r and m_name:
                    self.remaining[m_name.group(2)] = int(m_r.group(1))

    def organizations(self) -> list:
        return self.gql(ORGS)["account"]["organizations"]

    def channels(self, org_id: str) -> list:
        return self.gql(CHANNELS, {"org": org_id})["channels"]

    def boards(self, channel_id: str) -> list:
        md = (self.gql(BOARDS, {"id": channel_id}).get("channel") or {}).get("metadata") or {}
        return md.get("boards") or []

    def create_post(self, post_input: dict) -> dict:
        r = self.gql(CREATE_POST, {"input": post_input}).get("createPost") or {}
        if r.get("post", {}).get("id"):
            return r["post"]
        msg = r.get("message") or "no post id in response"
        tn = r.get("__typename", "")
        low = msg.lower()
        if tn == "LimitReachedError" or "limit" in low:
            raise PublishError("limit_reached", f"Buffer: {msg}")
        if "spam" in low or "suspend" in low or "blocked" in low:
            raise PublishError("spam", f"Buffer: {msg}")
        if "fetch" in low or "media" in low or "image" in low or "video" in low:
            raise PublishError("media", f"Buffer: {msg}")
        if "disconnect" in low or "reconnect" in low:
            raise PublishError("auth", f"Buffer: {msg}")
        raise PublishError("rejected", f"Buffer: {msg}")

    def posts(self, org_id: str, channel_ids: list, statuses: list, max_pages: int = 4) -> list:
        out, after = [], None
        for _ in range(max_pages):
            d = self.gql(POSTS, {"org": org_id, "ch": channel_ids, "st": statuses, "after": after})
            conn = d.get("posts") or {}
            out += [e["node"] for e in conn.get("edges") or [] if e.get("node")]
            pi = conn.get("pageInfo") or {}
            if not pi.get("hasNextPage"):
                break
            after = pi.get("endCursor")
        return out

    def outcomes(self, org_id: str, channel_ids: list, max_pages: int = 4) -> list:
        """Every scheduled, sending, sent or errored post: id, status, sentAt, error message, and
        the public link (externalLink) when Buffer's API offers that field. If it doesn't, the
        same query runs without it, so a schema difference can never break the sync."""
        query = POST_OUTCOMES.replace("error { message }", "error { message } externalLink")
        out, after = [], None
        for _ in range(max_pages):
            vars_ = {"org": org_id, "ch": channel_ids,
                     "st": ["scheduled", "sending", "sent", "error"], "after": after}
            try:
                d = self.gql(query, vars_)
            except PublishError:
                if query is POST_OUTCOMES:
                    raise
                query, out, after = POST_OUTCOMES, [], None
                d = self.gql(query, {**vars_, "after": None})
            conn = d.get("posts") or {}
            out += [e["node"] for e in conn.get("edges") or [] if e.get("node")]
            pi = conn.get("pageInfo") or {}
            if not pi.get("hasNextPage"):
                break
            after = pi.get("endCursor")
        return out

    def find_post(self, org_id: str, channel_id: str, text: str, due_at: str) -> str | None:
        """Reconcile an `uncertain` send: did Buffer get it after all?"""
        want = _ts(due_at)
        for p in self.posts(org_id, [channel_id], ["scheduled", "sent", "error"]):
            if (p.get("text") or "").strip() == text.strip() and abs(_ts(p.get("dueAt")) - want) < 120:
                return p["id"]
        return None


def _ts(s) -> float:
    try:
        return dt.datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


AMAZON_DP = re.compile(r"^https://www\.amazon\.(com|ca|co\.uk|de|fr|it|es|com\.au)/dp/[A-Z0-9]{10}/?$")


def link_arm(post_id: str) -> str:
    """AK-131 link test: which destination a PICTURE pin gets. Fixed per post (a hash of its id, so a
    re-send never changes arm), about half each: "site" = the book's page on our site (cover, price,
    free page, Buy button), "amazon" = straight to the book's Amazon page (Pinterest allows merchant
    links in the destination field; link to the specific product). Pinterest's own clicks count
    (post_metrics raw.clicks) is the measure; g7_growth_lead reports clicks per arm."""
    return "amazon" if int(hashlib.sha256(str(post_id).encode()).hexdigest(), 16) % 2 else "site"


def pin_link(entry: dict, site_base: str | None, amazon_url: str | None,
             video_link_env: str | None = None) -> tuple[str | None, str]:
    """The destination for one pin -> (url or None, variant). A pin is never sent without a link
    when one exists (AK-131, Destroyer row 14: video pins carried none, so the gift pin had no path).

    Video pins go straight to Amazon: on 13 Nov Pinterest refused a video pin carrying OUR site's
    link ("this site doesn't allow pins to be saved"), and Amazon is an approved merchant domain. A
    video pin without an Amazon link (book not live yet) takes the site link only when
    G6_PINTEREST_VIDEO_LINK=on, the old switch; otherwise none. Picture pins follow link_arm(). A
    link already chosen upstream (entry["link"]) is kept as "given"."""
    amazon = amazon_url if isinstance(amazon_url, str) and AMAZON_DP.match(amazon_url.strip()) else None
    video_on = str(video_link_env or "").strip().lower() in ("1", "on", "yes")
    given = entry.get("link")
    if given and (not str(entry.get("asset_type") or "").startswith("video") or video_on
                  or AMAZON_DP.match(str(given).strip())):
        return given, "given"        # a video pin keeps an upstream link only if it is Amazon (AK-72 rule)
    slug = str(entry.get("book_slug") or "")
    site = f"{site_base.rstrip('/')}/books/{slug}/" if site_base and re.fullmatch(r"[a-z0-9-]+", slug) else None
    if str(entry.get("asset_type") or "").startswith("video"):
        if amazon:
            return amazon, "amazon"
        if site and video_on:
            return site, "site"
        return None, "none"
    arm = link_arm(entry.get("post_id"))
    if arm == "amazon" and amazon:
        return amazon, "amazon"
    if site:
        return site, "site"
    return (amazon, "amazon") if amazon else (None, "none")


def buffer_input(entry: dict, channel_id: str, media_url: str, board_id: str | None,
                 tiktok_mode: str = "notify") -> dict:
    """createPost input for one ledger entry. Field names from developers.buffer.com [V].

    TikTok: posts promoting our own book need TikTok's "Your brand" commercial-content
    disclosure, which Buffer's TikTokPostMetadataInput cannot set (only isAiGenerated and
    title [V]). So TikTok goes as schedulingType=notification: Buffer reminds the owner's phone
    and she switches the disclosure (and the AI label) on in the TikTok app. Automatic is
    only used when the post has no commercial_disclosure AND G6_TIKTOK_MODE=auto.
    """
    plat, kind = entry["platform"], entry["asset_type"]
    video = kind.startswith("video")
    asset = ({"video": {"url": media_url, "metadata": {"thumbnailOffset": 1500}}} if video
             else {"image": {"url": media_url}})
    notify = plat == "tiktok" and bool(entry.get("commercial_disclosure") or tiktok_mode != "auto")
    inp = {"text": entry["text"], "channelId": channel_id,
           "schedulingType": "notification" if notify else "automatic",
           "mode": "customScheduled", "dueAt": entry["due_at"], "assets": [asset]}
    if plat == "pinterest":
        if not board_id:
            raise PublishError("config", "no Pinterest board id (run buffer-discover)")
        inp["metadata"] = {"pinterest": {"boardServiceId": board_id,
                                         "title": entry.get("title", "")[:100],
                                         **({"url": entry["link"]} if entry.get("link") else {})}}
    elif plat == "tiktok":
        if not video:
            raise PublishError("rejected", "TikTok route only takes video assets")
        if not notify:   # Buffer can't pass the AI flag on reminder posts [V Buffer help]
            inp["metadata"] = {"tiktok": {"isAiGenerated": True}}
    elif plat == "instagram":
        inp["metadata"] = {"instagram": {"type": "reel" if video else "post",
                                         "shouldShareToFeed": True, "isAiGenerated": True}}
    else:
        raise PublishError("config", f"{plat} does not go through Buffer")
    return inp


# ------------------------------------------------- TikTok (AK-64) --------
# TikTok API for Business, Accounts API: "Publish a public video to an owned TikTok account"
# (/business/video/publish/). It is built for a brand posting to its OWN Business account,
# which TikTok's Content Posting API audit forbids ("a utility tool to help upload contents to
# the account(s) you or your team manages" is not acceptable). Fields [V business-api docs]:
# is_brand_organic = "Your brand" (label "Promotional content"), is_ai_generated = AI label.
# No scheduling on TikTok's side, so the Coordinator sends a post when its slot is due.
# Research and sources: docs/research/g6_tiktok_business.md.
TT_AUTH_CODES = (40104, 40105, 40106, 40107)   # [I] token invalid/expired family; message checked too
TT_RATE_CODES = (40100, 40133)                 # [I] "too many requests"


def tiktok_business_input(entry: dict, business_id: str, video_url: str, settings: dict) -> dict:
    """Body for /business/video/publish/. Every TikTok post of ours promotes our own book, so
    'Your brand' is always on unless the writer explicitly marked the post non-commercial."""
    if not entry["asset_type"].startswith("video"):
        raise PublishError("rejected", "TikTok route only takes video assets")
    disclosure = entry.get("commercial_disclosure", "your_brand")
    if disclosure not in (None, "your_brand", "none"):
        # "branded_content" = paid partnership with a third party: we never do that, so refuse.
        raise PublishError("rejected", f"unsupported commercial_disclosure: {disclosure!r}")
    dur, cap = entry.get("duration_s"), settings.get("max_video_post_duration_sec")
    if dur and cap and float(dur) > float(cap):
        raise PublishError("rejected", f"video is {dur}s; this account may post at most {cap}s")
    return {"business_id": business_id, "video_url": video_url,
            "post_info": {"caption": entry["text"][:2200],
                          "is_brand_organic": disclosure != "none",
                          "is_branded_content": False,
                          "is_ai_generated": True,          # honest-label rule, HANDOVER §7
                          # honour the account's own interaction settings (creator_info analogue)
                          "disable_comment": bool(settings.get("comment_disabled")),
                          "disable_duet": bool(settings.get("duet_disabled")),
                          "disable_stitch": bool(settings.get("stitch_disabled")),
                          "thumbnail_offset": 1500}}


class TikTokBusinessClient:
    """Access token lasts 1 day, refresh token 1 year [V Accounts API Authentication]."""

    def __init__(self, env: dict, transport, save_env=None):
        missing = [k for k in TT_BIZ_KEYS if is_placeholder(env.get(k))]
        if missing:
            raise PublishError("config", f"missing {', '.join(missing)} in .env")
        self.env, self.t, self.save_env = env, transport, save_env
        self._token = None
        self.requests = 0

    def _call(self, method, path, body=None, params=None, token=True):
        url = TT_BIZ + path + ("?" + urllib.parse.urlencode(params) if params else "")
        h = {"Content-Type": "application/json"}
        if token:
            h["Access-Token"] = self.access_token()
        self.requests += 1
        st, hd, raw = self.t.request(method, url, h, json.dumps(body).encode() if body is not None else None)
        if st == 429:
            try:
                ra = float((hd.get("retry-after") or ["900"])[0])
            except ValueError:
                ra = 900.0
            raise PublishError("rate_limit", "TikTok: HTTP 429", ra)
        if st >= 500 or st == 0:
            raise PublishError("transient", f"TikTok: HTTP {st}")
        doc = _json(raw)
        code, msg = doc.get("code"), str(doc.get("message") or "")
        if st == 200 and code == 0:
            return doc.get("data") or {}
        low = msg.lower()
        if st in (401, 403) or code in TT_AUTH_CODES or "token" in low or "authoriz" in low:
            raise PublishError("auth", f"TikTok: {code} {msg[:160]}")
        if code in TT_RATE_CODES or "too many" in low or "rate limit" in low or "frequen" in low:
            raise PublishError("rate_limit", f"TikTok: {code} {msg[:160]}")
        if "ownership" in low or "url property" in low or "verif" in low:
            raise PublishError("config", f"TikTok: video URL is not a verified URL property ({msg[:120]})")
        if "spam" in low or "banned" in low:
            raise PublishError("spam", f"TikTok: {code} {msg[:160]}")
        raise PublishError("rejected", f"TikTok: {code} {msg[:160]}")

    def access_token(self) -> str:
        if self._token:
            return self._token
        d = self._call("POST", "/tt_user/oauth2/refresh_token/", token=False, body={
            "client_id": self.env["TIKTOK_BIZ_APP_ID"], "client_secret": self.env["TIKTOK_BIZ_SECRET"],
            "grant_type": "refresh_token", "refresh_token": self.env["TIKTOK_BIZ_REFRESH_TOKEN"]})
        if not d.get("access_token"):
            raise PublishError("auth", "TikTok returned no access token (consent again: tiktok-consent)")
        self._token = d["access_token"]
        new_rt = d.get("refresh_token")
        if new_rt and new_rt != self.env["TIKTOK_BIZ_REFRESH_TOKEN"]:
            self.env["TIKTOK_BIZ_REFRESH_TOKEN"] = new_rt
            if self.save_env:   # keep the rotated token, or the next run is locked out
                self.save_env("TIKTOK_BIZ_REFRESH_TOKEN", new_rt)
        return self._token

    def settings(self) -> dict:
        return self._call("GET", "/business/video/settings/",
                          params={"business_id": self.env["TIKTOK_BIZ_OPEN_ID"]})

    def publish(self, entry: dict, video_url: str) -> dict:
        body = tiktok_business_input(entry, self.env["TIKTOK_BIZ_OPEN_ID"], video_url, self.settings())
        d = self._call("POST", "/business/video/publish/", body=body)
        pid = d.get("share_id") or d.get("publish_id")
        if not pid:
            raise PublishError("transient", "TikTok accepted the request but returned no share_id")
        return {"id": pid}

    def find_post(self, text: str):
        """After a crash: is a post with this caption already on the account?"""
        d = self._call("GET", "/business/video/list/", params={
            "business_id": self.env["TIKTOK_BIZ_OPEN_ID"], "max_count": 20,
            "fields": json.dumps(["item_id", "caption"])})
        for v in d.get("videos") or []:
            if (v.get("caption") or "").strip() == text[:2200].strip():
                return v.get("item_id")
        return None


def tiktok_callback_html() -> str:
    """Static page for the brand site at /tiktok/callback/. TikTok only redirects to a public
    https address, so this page hands the one-time code to the consent command on this PC
    (127.0.0.1, never the internet). It shows nothing secret and stores nothing."""
    return ("<!doctype html><html><head><meta charset='utf-8'><title>Connecting TikTok</title>"
            "<meta name='robots' content='noindex'></head><body style='font-family:Georgia,serif;"
            "max-width:560px;margin:40px auto;padding:0 16px'><h2>Connecting TikTok…</h2>"
            "<p id='m'>Handing over to the Kettle &amp; Crayon app on this computer.</p><script>"
            "var q=location.search;if(/[?&](code|error)=/.test(q)){location.replace("
            f"'http://127.0.0.1:{TT_CONSENT_PORT}/'+q)}}else{{document.getElementById('m')"
            ".textContent='Nothing to do here.'}</script></body></html>\n")


def tiktok_consent(env_path: str, transport=None, open_browser=None, wait_s: float = 300) -> int:
    """One-time: the owner clicks Allow for the brand TikTok; refresh token + open_id go to .env.

    The authorization URL is the one TikTok shows in the developer portal (My Apps > App Detail >
    'TikTok account holder authorization URL'), saved as TIKTOK_BIZ_AUTH_URL. We add a CSRF
    state and disable_auto_auth=1 so the Allow page always shows [V Accounts API Authorization].
    """
    import http.server
    import threading
    import webbrowser
    env = load_env(env_path)
    need = [k for k in ("TIKTOK_BIZ_APP_ID", "TIKTOK_BIZ_SECRET", "TIKTOK_BIZ_AUTH_URL",
                        "TIKTOK_BIZ_REDIRECT_URI") if is_placeholder(env.get(k))]
    if need:
        print(f"Missing in .env: {', '.join(need)}. The TikTok developer app must exist first "
              "(needs item g6_publishers-tiktok-dev-signin).")
        return 2
    redirect = env["TIKTOK_BIZ_REDIRECT_URI"]
    rp = urllib.parse.urlparse(redirect)
    port = rp.port if rp.hostname in ("127.0.0.1", "localhost") else TT_CONSENT_PORT
    state = secrets.token_urlsafe(16)
    got: dict = {}

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            if "code" in q or "error" in q:
                got.update({k: v[0] for k, v in q.items()})
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(b"<h2>Done. You can close this tab.</h2>")

        def log_message(self, *a):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", port), H)
    sep = "&" if "?" in env["TIKTOK_BIZ_AUTH_URL"] else "?"
    url = f"{env['TIKTOK_BIZ_AUTH_URL']}{sep}state={state}&disable_auto_auth=1"
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    print("Opening the browser. Log in as the BRAND TikTok account (kettleandcrayon), then click Allow.")
    print("If nothing opens, paste this into the browser:\n" + url)
    (open_browser or webbrowser.open)(url)
    for _ in range(int(wait_s * 2)):
        if got:
            break
        time.sleep(0.5)
    srv.shutdown()
    srv.server_close()
    if got.get("state") != state or "code" not in got:
        why = got.get("error") or ("the reply did not match this request" if got else "timed out")
        print(f"Consent did not complete ({why}). Run it again.")
        return 3
    t = transport or UrllibTransport()
    st, _, raw = t.request("POST", TT_BIZ + "/tt_user/oauth2/token/", {"Content-Type": "application/json"},
                           json.dumps({"client_id": env["TIKTOK_BIZ_APP_ID"],
                                       "client_secret": env["TIKTOK_BIZ_SECRET"],
                                       "grant_type": "authorization_code", "auth_code": got["code"],
                                       "redirect_uri": redirect}).encode())
    doc = _json(raw)
    d = doc.get("data") or {}
    if st != 200 or doc.get("code") != 0 or not d.get("refresh_token") or not d.get("open_id"):
        print(f"TikTok did not return a login ({doc.get('code', st)} {str(doc.get('message', ''))[:120]}).")
        return 4
    scope = str(d.get("scope") or "")
    set_env_value(env_path, "TIKTOK_BIZ_REFRESH_TOKEN", d["refresh_token"])
    set_env_value(env_path, "TIKTOK_BIZ_OPEN_ID", d["open_id"])
    print("Saved TIKTOK_BIZ_REFRESH_TOKEN and TIKTOK_BIZ_OPEN_ID to .env (values not shown). TikTok is connected.")
    if scope and "publish" not in scope:
        print("Warning: the granted scopes don't mention publishing; check the app's 'TikTok Accounts' permission.")
    return 0


# ----------------------------------------------------------- YouTube -----
class YouTubeClient:
    def __init__(self, env: dict, transport):
        for k in ("YOUTUBE_CLIENT_ID", "YOUTUBE_CLIENT_SECRET", "YOUTUBE_REFRESH_TOKEN"):
            if is_placeholder(env.get(k)):
                raise PublishError("config", f"{k} is not set in .env")
        self.env, self.t, self._tok, self._exp = env, transport, None, 0.0

    def token(self) -> str:
        if self._tok and time.time() < self._exp - 60:
            return self._tok
        body = urllib.parse.urlencode({
            "client_id": self.env["YOUTUBE_CLIENT_ID"],
            "client_secret": self.env["YOUTUBE_CLIENT_SECRET"],
            "refresh_token": self.env["YOUTUBE_REFRESH_TOKEN"],
            "grant_type": "refresh_token"}).encode()
        st, _, raw = self.t.request("POST", GOOGLE_TOKEN,
                                    {"Content-Type": "application/x-www-form-urlencoded"}, body)
        doc = _json(raw)
        if st != 200 or not doc.get("access_token"):
            err = doc.get("error", f"HTTP {st}")
            if err == "invalid_grant":
                raise PublishError("auth", "YouTube refresh token expired or revoked (invalid_grant). "
                                   "If the consent screen is still in 'Testing', tokens die after "
                                   "7 days: publish it to 'In production', then re-run youtube-consent.")
            raise PublishError("auth" if st in (400, 401) else "transient", f"YouTube token: {err}")
        self._tok, self._exp = doc["access_token"], time.time() + float(doc.get("expires_in", 3600))
        return self._tok

    def _api(self, method, url, body=None, headers=None):
        h = {"Authorization": f"Bearer {self.token()}", **(headers or {})}
        st, rh, raw = self.t.request(method, url, h, body)
        if st in (200, 201):
            return rh, raw
        doc = _json(raw)
        reasons = [e.get("reason", "") for e in (doc.get("error") or {}).get("errors") or []]
        if st == 401:
            raise PublishError("auth", "YouTube 401: re-run youtube-consent")
        if st == 403 and any(r in ("quotaExceeded", "uploadLimitExceeded", "rateLimitExceeded",
                                   "dailyLimitExceeded") for r in reasons):
            raise PublishError("limit_reached", f"YouTube quota: {reasons}")
        if st == 403:
            raise PublishError("auth", f"YouTube 403: {reasons or 'forbidden'}")
        if st >= 500 or st == 429:
            raise PublishError("transient", f"YouTube {st}")
        raise PublishError("rejected", f"YouTube {st}: {reasons or raw[:200]!r}")

    def upload(self, entry: dict, file_path: str) -> dict:
        if not os.path.isfile(file_path):
            raise PublishError("media", f"video file missing: {file_path}")
        meta = {"snippet": {"title": entry["title"][:100],
                            # AK-107: the API limit is 5000 bytes, not characters: trim on a whole character
                            "description": (entry["text"] + "\n\n#Shorts").encode("utf-8")[:5000]
                            .decode("utf-8", "ignore"),
                            "tags": [t.lstrip("#") for t in entry.get("hashtags", [])][:15],
                            "categoryId": "26"},  # Howto & Style
                "status": {"privacyStatus": "private", "publishAt": entry["due_at"],
                           "selfDeclaredMadeForKids": False, "containsSyntheticMedia": True,
                           "embeddable": True}}
        size = os.path.getsize(file_path)
        rh, _ = self._api("POST", f"{YT_UPLOAD}?uploadType=resumable&part=snippet,status",
                          json.dumps(meta).encode(),
                          {"Content-Type": "application/json; charset=UTF-8",
                           "X-Upload-Content-Type": "video/mp4",
                           "X-Upload-Content-Length": str(size)})
        loc = (rh.get("location") or [None])[0]
        if not loc:
            raise PublishError("transient", "YouTube gave no upload URL")
        with open(file_path, "rb") as f:
            _, raw = self._api("PUT", loc, f.read(), {"Content-Type": "video/mp4"})
        doc = _json(raw)
        if not doc.get("id"):
            raise PublishError("transient", "YouTube upload returned no video id")
        return {"id": doc["id"], "privacyStatus": (doc.get("status") or {}).get("privacyStatus")}

    def uploads_playlist(self) -> str:
        _, raw = self._api("GET", f"{YT_API}/channels?part=contentDetails&mine=true")
        items = _json(raw).get("items") or []
        if not items:
            raise PublishError("config", "no YouTube channel on this Google account")
        return items[0]["contentDetails"]["relatedPlaylists"]["uploads"]

    def find_upload(self, title: str) -> str | None:
        pl = self.uploads_playlist()
        _, raw = self._api("GET", f"{YT_API}/playlistItems?part=snippet&maxResults=50&playlistId={pl}")
        for it in _json(raw).get("items") or []:
            sn = it.get("snippet") or {}
            if sn.get("title") == title[:100]:
                return (sn.get("resourceId") or {}).get("videoId")
        return None


def _json(raw) -> dict:
    try:
        d = json.loads(raw or b"{}")
        return d if isinstance(d, dict) else {}
    except ValueError:
        return {}


def youtube_consent(env_path: str) -> int:
    """One-time: the owner approves access in her browser; the refresh token goes to .env.

    Installed-app loopback flow with PKCE (Google's recommended desktop flow).
    """
    import http.server
    import threading
    import webbrowser
    env = load_env(env_path)
    for k in ("YOUTUBE_CLIENT_ID", "YOUTUBE_CLIENT_SECRET"):
        if is_placeholder(env.get(k)):
            print(f"{k} is missing from .env. Do the Google Cloud steps first (needs item "
                  "g6_publishers-youtube-cloud-project).")
            return 2
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    state = secrets.token_urlsafe(16)
    got: dict = {}

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            got.update({k: v[0] for k, v in q.items()})
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(b"<h2>Done. You can close this tab and go back to Claude.</h2>")

        def log_message(self, *a):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    redirect = f"http://127.0.0.1:{srv.server_port}"
    url = GOOGLE_AUTH + "?" + urllib.parse.urlencode({
        "client_id": env["YOUTUBE_CLIENT_ID"], "redirect_uri": redirect, "response_type": "code",
        "scope": YT_SCOPES, "access_type": "offline", "prompt": "consent", "state": state,
        "code_challenge": challenge, "code_challenge_method": "S256"})
    threading.Thread(target=srv.handle_request, daemon=True).start()
    print("Opening your browser. Sign in with the BRAND Google account, then click Allow.")
    print("If nothing opens, paste this into the browser:\n" + url)
    webbrowser.open(url)
    for _ in range(600):
        if got:
            break
        time.sleep(0.5)
    srv.server_close()
    if got.get("state") != state or "code" not in got:
        print(f"Consent did not complete ({got.get('error', 'timed out')}). Run it again.")
        return 3
    body = urllib.parse.urlencode({
        "code": got["code"], "client_id": env["YOUTUBE_CLIENT_ID"],
        "client_secret": env["YOUTUBE_CLIENT_SECRET"], "redirect_uri": redirect,
        "grant_type": "authorization_code", "code_verifier": verifier}).encode()
    st, _, raw = UrllibTransport().request("POST", GOOGLE_TOKEN,
                                           {"Content-Type": "application/x-www-form-urlencoded"}, body)
    doc = _json(raw)
    if st != 200 or not doc.get("refresh_token"):
        print(f"Google did not return a refresh token ({doc.get('error', st)}).")
        return 4
    set_env_value(env_path, "YOUTUBE_REFRESH_TOKEN", doc["refresh_token"])
    print("Saved YOUTUBE_REFRESH_TOKEN to .env (value not shown). YouTube is connected.")
    return 0


# ------------------------------------------------------ RSS + site -------
def build_feed(items: list[dict], site_base: str, title: str = "New colouring pages") -> str:
    """RSS 2.0 for Pinterest auto-publish [V: RSS 2.x/1.x only, links on the claimed domain].

    items: released RSS ledger entries (post_id, title, text, media_path, released_at, book_slug).
    Pinterest posts everything new in the feed within 24h, so the Coordinator only
    passes items whose release time has come. That is the pacing.
    """
    base = site_base.rstrip("/")
    if not base.startswith("https://"):
        raise PublishError("config", "G6_SITE_BASE_URL must be an https URL")
    out = ['<?xml version="1.0" encoding="UTF-8"?>',
           '<rss version="2.0" xmlns:media="http://search.yahoo.com/mrss/">', "<channel>",
           f"<title>{html.escape(title)}</title>", f"<link>{base}/</link>",
           "<description>Pages from our colouring books</description>"]
    for it in sorted(items, key=lambda i: i["released_at"]):
        link = f"{base}/books/{it['book_slug']}/"
        img = f"{base}/{it['media_path']}"
        when = email.utils.format_datetime(
            dt.datetime.fromisoformat(it["released_at"].replace("Z", "+00:00")))
        out += ["<item>", f"<title>{html.escape(it['title'][:100])}</title>",
                f"<link>{html.escape(link)}</link>",
                f"<description>{html.escape(it['text'][:500])}</description>",
                f'<guid isPermaLink="false">{html.escape(it["post_id"])}</guid>',
                f"<pubDate>{when}</pubDate>",
                f'<enclosure url="{html.escape(img)}" type="image/jpeg" length="0"/>',
                f'<media:content url="{html.escape(img)}" medium="image" type="image/jpeg"/>',
                "</item>"]
    out += ["</channel>", "</rss>"]
    return "\n".join(out) + "\n"


def media_rel_path(book_slug: str, asset_path: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9._/-]", "-", asset_path.replace("\\", "/")).lstrip("/")
    if ".." in safe.split("/"):
        raise PublishError("media", f"refusing path with '..': {asset_path}")
    return f"media/{book_slug}/{safe}"


def build_site(site_dir: str, site_base: str, books: dict, media: list[tuple[str, str]],
               rss_items: list[dict], verify_meta: str | None = None) -> dict:
    """Static site for Cloudflare Pages: hosts media for Buffer, the RSS feed and a
    page per book (Pinterest RSS links must point at the claimed domain).

    books: slug -> {"title", "amazon_url"|None}; media: [(src_file, rel_path)].
    """
    os.makedirs(site_dir, exist_ok=True)
    copied = 0
    for src, relp in media:
        if not os.path.isfile(src):
            raise PublishError("media", f"media file missing: {src}")
        dst = os.path.join(site_dir, *relp.split("/"))
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        if not os.path.exists(dst) or os.path.getsize(dst) != os.path.getsize(src):
            shutil.copyfile(src, dst)
            copied += 1
    meta = (f'<meta name="p:domain_verify" content="{html.escape(verify_meta)}"/>'
            if verify_meta and not is_placeholder(verify_meta) else "")
    style = ("<style>body{font-family:Georgia,serif;max-width:640px;margin:40px auto;padding:0 16px;"
             "background:#fbf6ec;color:#26221e}a{color:#7a4b2a}</style>")
    links = "".join(f'<li><a href="books/{s}/">{html.escape(b["title"])}</a></li>'
                    for s, b in sorted(books.items()))
    atomic_write_text(os.path.join(site_dir, "index.html"),
                      f"<!doctype html><html><head><meta charset='utf-8'><meta name='viewport' "
                      f"content='width=device-width,initial-scale=1'>{meta}<title>Colouring books"
                      f"</title>{style}</head><body><h1>Colouring books</h1><ul>{links}</ul></body></html>\n")
    for slug, b in books.items():
        buy = (f'<p><a href="{html.escape(b["amazon_url"])}">See it on Amazon</a></p>'
               if b.get("amazon_url") else "<p>Coming soon.</p>")
        atomic_write_text(os.path.join(site_dir, "books", slug, "index.html"),
                          f"<!doctype html><html><head><meta charset='utf-8'><meta name='viewport' "
                          f"content='width=device-width,initial-scale=1'><title>{html.escape(b['title'])}"
                          f"</title>{style}</head><body><h1>{html.escape(b['title'])}</h1>{buy}"
                          f"<p><a href='../../'>All books</a></p></body></html>\n")
    atomic_write_text(os.path.join(site_dir, "feed.xml"), build_feed(rss_items, site_base))
    return {"copied": copied, "media": len(media), "rss_items": len(rss_items)}


def deploy_site(site_dir: str, env: dict, runner=subprocess.run) -> str:
    """Cloudflare Pages direct upload with wrangler (Cloudflare's own CLI)."""
    for k in ("CLOUDFLARE_API_TOKEN", "CLOUDFLARE_ACCOUNT_ID", "CF_PAGES_PROJECT"):
        if is_placeholder(env.get(k)):
            raise PublishError("config", f"{k} is not set in .env")
    npx = shutil.which("npx") or shutil.which("npx.cmd")
    if not npx:
        raise PublishError("config", "npx (Node.js) not found")
    child_env = {**os.environ, "CLOUDFLARE_API_TOKEN": env["CLOUDFLARE_API_TOKEN"],
                 "CLOUDFLARE_ACCOUNT_ID": env["CLOUDFLARE_ACCOUNT_ID"]}
    r = runner([npx, "--yes", "wrangler@3", "pages", "deploy", site_dir,
                "--project-name", env["CF_PAGES_PROJECT"], "--branch", "main"],
               env=child_env, capture_output=True, text=True, timeout=600)
    if r.returncode != 0:
        tail = (r.stderr or r.stdout or "")[-400:]
        raise PublishError("transient", f"wrangler deploy failed: {tail}")
    return "deployed"


# ------------------------------------------------------------- mocks -----
class MockBuffer:
    """Same surface as BufferClient, in memory. Used by --mock runs and tests."""

    def __init__(self, fail: dict | None = None):
        self.posts_made: list = []
        self.requests = 0
        self.remaining = {}
        self.fail = fail or {}  # platform -> PublishError to raise

    def create_post(self, inp: dict) -> dict:
        self.requests += 1
        md = inp.get("metadata") or {}
        plat = next((p for p in ("pinterest", "tiktok", "instagram") if p in md), None)
        if plat is None and inp.get("schedulingType") == "notification":
            plat = "tiktok"   # only TikTok goes as a reminder, and reminders carry no metadata
        if plat in self.fail:
            raise self.fail[plat]
        pid = f"mock{len(self.posts_made) + 1:020d}"
        self.posts_made.append({**inp, "id": pid})
        return {"id": pid, "dueAt": inp["dueAt"], "status": "scheduled"}

    def gql(self, query, variables=None):
        """Only the metrics read (AK-38). Mock posts never carry numbers: nothing is invented."""
        self.requests += 1
        return {"posts": {"edges": [{"node": {"id": p["id"], "status": "scheduled", "dueAt": p["dueAt"],
                                              "channelId": p["channelId"], "metrics": [],
                                              "metricsUpdatedAt": None}} for p in self.posts_made],
                          "pageInfo": {"hasNextPage": False}}}

    def find_post(self, org_id, channel_id, text, due_at):
        self.requests += 1
        for p in self.posts_made:
            if p["channelId"] == channel_id and p["text"] == text and p["dueAt"] == due_at:
                return p["id"]
        return None


class MockTikTokBusiness:
    """Same surface as TikTokBusinessClient, in memory. Records the exact request bodies."""

    def __init__(self, fail: PublishError | None = None, settings: dict | None = None):
        self.posts_made: list = []
        self.requests = 0
        self.fail = fail
        self._settings = settings or {"comment_disabled": False, "duet_disabled": False,
                                      "stitch_disabled": False, "max_video_post_duration_sec": 600}

    def publish(self, entry, video_url):
        self.requests += 1
        if self.fail:
            raise self.fail
        body = tiktok_business_input(entry, "mock-open-id", video_url, self._settings)
        pid = f"mocktt{len(self.posts_made) + 1:05d}"
        self.posts_made.append({**body, "id": pid})
        return {"id": pid}

    def find_post(self, text):
        for p in self.posts_made:
            if p["post_info"]["caption"].strip() == text[:2200].strip():
                return p["id"]
        return None


class MockYouTube:
    def __init__(self, fail: PublishError | None = None):
        self.uploads: list = []
        self.fail = fail

    def upload(self, entry, file_path):
        if self.fail:
            raise self.fail
        if not os.path.isfile(file_path):
            raise PublishError("media", f"video file missing: {file_path}")
        vid = f"mockyt{len(self.uploads) + 1:05d}"
        self.uploads.append({"id": vid, "title": entry["title"], "publishAt": entry["due_at"]})
        return {"id": vid, "privacyStatus": "private"}

    def _api(self, method, url, body=None, headers=None):
        """Only the metrics read (AK-38): ids come back with status and no statistics."""
        return {}, json.dumps({"items": [{"id": u["id"], "status": {"privacyStatus": "private"},
                                          "statistics": {}} for u in self.uploads]}).encode()

    def find_upload(self, title):
        for u in self.uploads:
            if u["title"] == title[:100]:
                return u["id"]
        return None


# --------------------------------------------------------- facade --------
class Publishers:
    """What the Coordinator calls. One place decides route and readiness."""

    def __init__(self, env: dict, transport=None, mock: bool = False, buffer=None, youtube=None,
                 channels: dict | None = None, tiktok=None, env_path: str | None = None):
        self.env, self.mock = env, mock
        self.t = transport or UrllibTransport()
        self.channels = channels if channels is not None else _load_json(CHANNELS_FILE) or {}
        self._buffer, self._youtube, self._tiktok = buffer, youtube, tiktok
        self.env_path = env_path or os.path.join(REPO, ".env")
        self.books_dir = os.path.join(REPO, "out")     # AK-131: out/<slug>/marketing/manifest.json
        self.events: list = []

    # route
    def pinterest_route(self) -> str:
        r = (self.env.get("G6_PINTEREST_ROUTE") or "buffer").strip().lower()
        return r if r in ("buffer", "rss") else "buffer"

    def tiktok_route(self) -> str:
        """AK-64: TikTok's own Business API once it is connected (sets 'Your brand' and the AI
        label, no phone tap); the Buffer reminder flow until then, or if G6_TIKTOK_ROUTE=buffer."""
        forced = (self.env.get("G6_TIKTOK_ROUTE") or "").strip().lower()
        if forced == "buffer":
            return "buffer"
        connected = not any(is_placeholder(self.env.get(k)) for k in TT_BIZ_KEYS)
        return "tiktok_api" if (connected or forced == "tiktok_api" or
                                (self.mock and forced != "buffer" and self._tiktok is not None)) else "buffer"

    def route(self, platform: str) -> str:
        return {"pinterest": self.pinterest_route(), "tiktok": self.tiktok_route(), "instagram": "buffer",
                "youtube_shorts": "youtube"}[platform]

    def site_base(self) -> str | None:
        b = self.env.get("G6_SITE_BASE_URL")
        return None if is_placeholder(b) else b.rstrip("/")

    def buffer(self):
        if self._buffer is None:
            self._buffer = MockBuffer() if self.mock else BufferClient(self.env.get("BUFFER_API_KEY"), self.t)
        return self._buffer

    def tiktok(self):
        if self._tiktok is None:
            if self.mock:
                self._tiktok = MockTikTokBusiness()
            else:
                path = self.env_path
                self._tiktok = TikTokBusinessClient(self.env, self.t,
                                                    save_env=lambda k, v: set_env_value(path, k, v))
        return self._tiktok

    def youtube(self):
        if self._youtube is None:
            self._youtube = MockYouTube() if self.mock else YouTubeClient(self.env, self.t)
        return self._youtube

    def readiness(self) -> dict:
        """platform -> (ready, reason). Checks config only; never calls a platform."""
        out = {}
        site = self.site_base()
        for plat in PLATFORMS:
            r = self.route(plat)
            if self.mock:
                out[plat] = (True, f"mock {r} (simulated, nothing is posted)")
                continue
            if r == "buffer":
                ch = (self.channels.get("channels") or {}).get(plat)
                if is_placeholder(self.env.get("BUFFER_API_KEY")):
                    out[plat] = (False, "no BUFFER_API_KEY in .env")
                elif not ch:
                    out[plat] = (False, f"no Buffer {plat} channel saved (connect it, then buffer-discover)")
                elif not site:
                    out[plat] = (False, "no G6_SITE_BASE_URL: Buffer needs public media URLs")
                elif plat == "pinterest" and not self.channels.get("pinterest_board"):
                    out[plat] = (False, "no Pinterest board saved (buffer-discover)")
                else:
                    out[plat] = (True, "Buffer")
            elif r == "rss":
                out[plat] = (bool(site), "RSS feed on our site" if site else "no G6_SITE_BASE_URL")
            elif r == "tiktok_api":
                missing = [k for k in TT_BIZ_KEYS if is_placeholder(self.env.get(k))]
                out[plat] = ((False, f"missing {', '.join(missing)}") if missing else
                             (False, "no G6_SITE_BASE_URL: TikTok pulls the video from our site") if not site
                             else (True, "TikTok API for Business ('Your brand' + AI label set automatically)"))
            else:
                missing = [k for k in ("YOUTUBE_CLIENT_ID", "YOUTUBE_CLIENT_SECRET",
                                       "YOUTUBE_REFRESH_TOKEN") if is_placeholder(self.env.get(k))]
                out[plat] = (not missing, "YouTube Data API" if not missing else f"missing {', '.join(missing)}")
        return out

    def amazon_url(self, slug: str | None) -> str | None:
        """The book's Amazon page from its marketing manifest (book.amazon_url, set at go-live).
        None when the book is not live, the slug is odd, or the file is missing or damaged."""
        if not slug or not re.fullmatch(r"[a-z0-9-]+", str(slug)):
            return None
        m = _load_json(os.path.join(self.books_dir, slug, "marketing", "manifest.json"))
        url = ((m or {}).get("book") or {}).get("amazon_url") if isinstance(m, dict) else None
        return url.strip() if isinstance(url, str) and AMAZON_DP.match(url.strip()) else None

    def media_url(self, entry: dict) -> str:
        base = self.site_base() or ("https://mock.invalid" if self.mock else None)
        if not base:
            raise PublishError("config", "no G6_SITE_BASE_URL")
        return f"{base}/{entry['media_path']}"

    def publish(self, entry: dict) -> dict:
        """Schedule one entry on its platform. Returns {"remote_id", ...}. Raises PublishError."""
        r = entry["route"]
        if r == "youtube":
            res = self.youtube().upload(entry, entry["file_path"])
            return {"remote_id": res["id"], "privacy": res.get("privacyStatus")}
        if r == "tiktok_api":
            url = self.media_url(entry)
            if not self.mock:
                check_media_url(self.t, url, "video")
            res = self.tiktok().publish(entry, url)
            return {"remote_id": res["id"], "disclosure": "your_brand", "ai_label": True}
        if r == "buffer":
            ch = (self.channels.get("channels") or {}).get(entry["platform"]) or (
                f"mockchannel-{entry['platform']}" if self.mock else None)
            if not ch:
                raise PublishError("config", f"no Buffer channel for {entry['platform']}")
            url = self.media_url(entry)
            if not self.mock:
                check_media_url(self.t, url, "video" if entry["asset_type"].startswith("video") else "image")
            board = self.board_id(entry.get("board"))
            extra: dict = {}
            if entry["platform"] == "pinterest":
                link, variant = pin_link(entry, self.site_base() or ("https://mock.invalid" if self.mock else None),
                                         self.amazon_url(entry.get("book_slug")),
                                         self.env.get("G6_PINTEREST_VIDEO_LINK"))
                entry = {**{k: v for k, v in entry.items() if k != "link"}, **({"link": link} if link else {})}
                extra = {"link": link, "link_variant": variant}
            mode = (self.env.get("G6_TIKTOK_MODE") or "notify").strip().lower()
            try:
                post = self.buffer().create_post(buffer_input(entry, ch, url, board, mode))
            except PublishError as e:
                # AK-131: a pin refused while it carries a link is never lost over its destination
                # (AK-72: on 13 Nov our own site's link was refused on a video pin). A picture pin sent
                # to Amazon tries our book page once; otherwise it goes once more without a link. The
                # ledger records which link was refused and what went out instead.
                if not (entry["platform"] == "pinterest" and entry.get("link") and e.kind == "rejected"):
                    raise
                tried = entry["link"]
                site = self.site_base()
                alt = (f"{site}/books/{entry['book_slug']}/" if site and extra.get("link_variant") == "amazon"
                       and not entry["asset_type"].startswith("video") else None)
                entry = {**{k: v for k, v in entry.items() if k != "link"}, **({"link": alt} if alt else {})}
                post = self.buffer().create_post(buffer_input(entry, ch, url, board, mode))
                extra = {"link": alt, "link_variant": "site_after_refusal" if alt else "dropped",
                         "link_refused": str(e)[:200], "link_tried": tried}
            return {"remote_id": post["id"], "channel_id": ch, **extra}
        raise PublishError("config", f"route {r} is not a push route")

    def board_id(self, name: str | None) -> str | None:
        """Board named by the Content Writer, else the default saved by buffer-discover."""
        if name:
            for b in self.channels.get("pinterest_boards") or []:
                if (b.get("name") or "").strip().lower() == name.strip().lower():
                    return b["id"]
        return self.channels.get("pinterest_board") or ("mockboard" if self.mock else None)

    def reconcile(self, entry: dict) -> str | None:
        """Look for a post we may have sent before a crash. None = safe to resend."""
        if entry["route"] == "youtube":
            return self.youtube().find_upload(entry["title"])
        if entry["route"] == "tiktok_api":
            return self.tiktok().find_post(entry["text"])
        if entry["route"] == "buffer":
            ch = (self.channels.get("channels") or {}).get(entry["platform"]) or f"mockchannel-{entry['platform']}"
            return self.buffer().find_post(self.channels.get("organization_id"), ch, entry["text"], entry["due_at"])
        return None


def _load_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else None
    except (OSError, ValueError):
        return None


def buffer_discover(env: dict, transport=None, out_path: str = CHANNELS_FILE) -> dict:
    """Save Buffer org/channel/board ids (ids, not secrets) for the daily run."""
    b = BufferClient(env.get("BUFFER_API_KEY"), transport or UrllibTransport())
    orgs = b.organizations()
    if not orgs:
        raise PublishError("config", "this Buffer account has no organization")
    org = orgs[0]
    chans = {}
    for c in b.channels(org["id"]):
        svc = (c.get("service") or "").lower()
        plat = {"pinterest": "pinterest", "tiktok": "tiktok", "instagram": "instagram"}.get(svc)
        if plat and not c.get("isDisconnected") and plat not in chans:
            chans[plat] = c["id"]
    out = {"organization_id": org["id"], "channels": chans, "pinterest_board": None,
           "pinterest_boards": [], "saved_at": now_iso()}
    if "pinterest" in chans:
        boards = b.boards(chans["pinterest"])
        out["pinterest_boards"] = [{"id": x["serviceId"], "name": x.get("name")} for x in boards]
        want = (env.get("G6_PINTEREST_BOARD") or "").strip().lower()
        pick = [x for x in boards if (x.get("name") or "").strip().lower() == want] or boards[:1]
        out["pinterest_board"] = pick[0]["serviceId"] if pick else None
    atomic_write_json(out_path, out)
    return out


# ------------------------------------------------- needs (account side) --
def needs() -> list[dict]:
    """Every step only the owner can do, in order. Exact enough to do without asking."""
    def n(id_, what, where, steps, why, effort, blocks, kind="account", when="before marketing week 1"):
        return {"id": f"{AGENT_ID}-{id_}", "what": what, "where": where, "steps": steps, "why": why,
                "when": when, "effort": effort, "blocks": blocks, "ticket": TICKET, "kind": kind}
    return [
        n("brand-email", "Make one brand email for all the marketing accounts",
          "gmail.com on your desktop",
          ["1. Open https://accounts.google.com/signup in a desktop browser (not the phone).",
           "2. Create a NEW Google account for the brand, e.g. <brandname>colouring@gmail.com. "
           "Use a strong password and save it in your password manager.",
           "3. Add your phone for recovery and turn on 2-Step Verification "
           "(myaccount.google.com → Security).",
           "4. Reply here with ONLY the email address (never the password)."],
          "Every platform account below hangs off this one address, and the YouTube channel must "
          "live on its own Google account", "10 min",
          ["g6_publishers"]),
        n("pinterest-business", "Create a Pinterest business account",
          "pinterest.com/business/create (desktop)",
          ["1. Go to https://www.pinterest.com/business/create while signed out of any personal Pinterest.",
           "2. Sign up with the brand email. Business name = the brand name. "
           "Focus: 'Art' / 'Crafts'. Country: Canada.",
           "3. Verify the email Pinterest sends.",
           "4. Create one board named exactly: Colouring Pages (Profile → + → Board). "
           "Leave it public.",
           "5. Skip the ads offers. Do not add a payment method."],
          "Pins can't be posted without it. Buffer and RSS both need it", "15 min",
          ["g6_publishers", "g6_coordinator"]),
        n("instagram-professional", "Create an Instagram professional (creator) account",
          "instagram.com (desktop) then the Instagram app",
          ["1. Go to https://www.instagram.com/accounts/emailsignup/ and sign up with the brand email.",
           "2. In the app: Settings → Account type and tools → Switch to professional account → "
           "Creator → category 'Artist'.",
           "3. Buffer can post to a creator account directly. You don't need a Facebook page.",
           "4. Don't post anything yet; the Coordinator will."],
          "Buffer can only auto-publish to professional (business/creator) accounts [Buffer docs]", "10 min",
          ["g6_publishers"]),
        n("tiktok-business", "Create a TikTok account and switch it to a Business account",
          "tiktok.com/signup (desktop) then the TikTok app",
          ["1. Go to https://www.tiktok.com/signup and use 'Use phone or email' → the brand email.",
           "2. In the app: Profile → ☰ → Settings and privacy → Account → "
           "Switch to Business Account → category 'Art & Crafts'.",
           "3. Don't post anything yet."],
          "Buffer and TikTok's own API for Business (AK-64) both post to a Business account", "10 min",
          ["g6_publishers"]),
        n("youtube-channel", "Create the YouTube channel on the brand Google account",
          "youtube.com (desktop), signed in as the brand account",
          ["1. Sign in to https://www.youtube.com with the brand Google account.",
           "2. Click the profile picture → Create a channel → use the brand name.",
           "3. Go to https://www.youtube.com/verify and verify with your phone. "
           "This allows videos over 15 minutes and custom thumbnails; it's free."],
          "Shorts are uploaded to this channel", "10 min", ["g6_publishers"]),
        n("buffer-signup", "Sign up for Buffer FREE and connect Pinterest, TikTok and Instagram",
          "buffer.com (desktop)",
          ["1. Go to https://buffer.com and click 'Get started now'. Sign up with the brand email and "
           "choose the FREE plan. Do NOT start a trial and do NOT enter a card.",
           "2. Verify the email.",
           "3. Channels → Connect channel → Pinterest → log in as the brand Pinterest → Allow.",
           "4. Connect channel → TikTok → log in as the brand TikTok → Authorize.",
           "5. Connect channel → Instagram → 'Instagram professional account' → log in → Allow.",
           "6. That uses all 3 free channels. Don't add YouTube to Buffer; we upload it ourselves."],
          "Buffer posts for us on all three platforms with no app review of our own (AK-15)", "15 min",
          ["g6_publishers", "g6_coordinator"]),
        n("buffer-api-key", "Create the Buffer API key and put it in .env",
          "publish.buffer.com → Settings → API",
          ["1. In Buffer, open Settings → API (https://publish.buffer.com/settings/api).",
           "2. Click 'Create API key', name it 'kdp-coordinator', copy the key (it is shown once).",
           "3. Open C:\\Users\\you\\kdp-business\\.env in Notepad and add a line: BUFFER_API_KEY=<paste>",
           "4. Also add: G6_PINTEREST_BOARD=Colouring Pages",
           "5. Save. Don't paste the key anywhere else, including chat or Jira.",
           "6. Reply 'Buffer key in'. Claude then runs buffer-discover to save the channel and board IDs."],
          "The daily run schedules posts through the API with this key", "3 min",
          ["g6_publishers"], kind="info"),
        n("buffer-mcp", "Connect Buffer's MCP to Claude (optional, for checking the queue by chat)",
          "Claude settings → Connectors",
          ["1. In Claude: Settings → Connectors → Add custom connector.",
           "2. URL: https://mcp.buffer.com/mcp. Name: Buffer.",
           "3. Click Connect, sign in to Buffer, click Allow."],
          "Lets Claude look at or fix the Buffer queue by hand; the daily run doesn't need it",
          "3 min", [], kind="account", when="any time"),
        n("cloudflare-account", "Create a free Cloudflare account and an API token for Pages",
          "dash.cloudflare.com (desktop)",
          ["1. Go to https://dash.cloudflare.com/sign-up and sign up with the brand email. Free plan, "
           "no card.",
           "2. Verify the email.",
           "3. Top right → profile → My Profile → API Tokens → Create Token → 'Create Custom Token'.",
           "4. Name: kdp-pages. Permissions: Account → Cloudflare Pages → Edit. Account Resources: "
           "Include → your account. Continue → Create Token. Copy it.",
           "5. In .env add: CLOUDFLARE_API_TOKEN=<paste>",
           "6. Go back to the dashboard home. Your Account ID is on the right under 'Account details'. "
           "Copy it.",
           "7. In .env add: CLOUDFLARE_ACCOUNT_ID=<paste>",
           "8. In .env add: CF_PAGES_PROJECT=<brandname>-colouring (lower case, dashes only).",
           "9. Reply 'Cloudflare in'. Claude deploys the site and tells you its address."],
          "Buffer needs our images and videos at public URLs, and Pinterest's RSS route needs a "
          "website we own", "15 min", ["g6_publishers"]),
        n("site-url", "Paste the site address into .env",
          ".env",
          ["1. After Claude deploys, it will say the address, e.g. https://<project>.pages.dev",
           "2. In .env add: G6_SITE_BASE_URL=https://<project>.pages.dev"],
          "The publishers build media URLs from it", "1 min", ["g6_publishers"], kind="info",
          when="after Claude deploys the site"),
        n("pinterest-claim-site", "Claim the website on Pinterest, then connect the RSS feed",
          "pinterest.com → Settings (desktop, brand account)",
          ["1. Pinterest → top-right chevron → Settings → Claimed accounts → Websites → Claim.",
           "2. Enter the site address (from the site-url item). Choose 'Add HTML tag'. Copy ONLY the "
           "long content=\"...\" value.",
           "3. In .env add: PINTEREST_SITE_VERIFY=<that value>. Reply 'tag in'. Claude redeploys the site.",
           "4. Back on Pinterest, click Verify. It can take up to 24 hours.",
           "5. Once it's claimed: Settings → Create Pins in bulk → Auto-publish → Connect RSS feed → "
           "paste https://<project>.pages.dev/feed.xml → Save Pins to: Colouring Pages → Save.",
           "6. Leave .env without G6_PINTEREST_ROUTE (Buffer stays the main route). Claude switches it "
           "to rss only if Buffer stops working. One route at a time, never both, so nothing is pinned twice."],
          "This is the second, Buffer-free route to Pinterest from AK-15. It's also the fallback if "
          "Buffer's free plan changes", "10 min + up to 24 h wait", ["g6_publishers"],
          when="after the site is deployed"),
        n("tiktok-dev-signin", "TikTok: sign in once to TikTok's developer site (so posts can go out with no tap)",
          "business-api.tiktok.com/portal on your PC (Claude's browser pane is fine)",
          ["1. Open https://business-api.tiktok.com/portal and click Log in.",
           "2. Log in with the BRAND TikTok account (kettleandcrayon), not your personal one.",
           "3. Reply 'TikTok dev signed in'. Claude fills in the free developer form and the app form "
           "(text already written in docs/research/g6_tiktok_business.md) and asks your yes before it "
           "presses Submit. TikTok reviews the app in about 2-3 working days."],
          "TikTok's own API for Business can switch on 'Your brand' and the AI label by itself. It is "
          "free and made for a business posting to its own account. Until it is approved, TikTok posts "
          "keep coming to your phone as reminders", "3 min", ["g6_publishers"],
          when="when you have 3 minutes; TikTok's review starts after this"),
        n("tiktok-allow", "TikTok: click Allow once (connects the approved app to the brand account)",
          "a browser tab Claude opens on your PC",
          ["1. Claude starts the connection after TikTok approves the app, and a TikTok page opens.",
           "2. Check it says kettleandcrayon at the top, then click Allow.",
           "3. The page says 'Done'. Close it. From then on TikTok posts go out on their own with "
           "'Your brand' and the AI label switched on."],
          "Saves a 1-year login to .env (never shown) so the daily run can post", "1 min", ["g6_publishers"],
          when="after TikTok approves the app (Claude will tell you)"),
        n("tiktok-disclosure", "TikTok, until the app is approved: one tap per post (turns on 'Your brand')",
          "the Buffer app and the TikTok app on your phone",
          ["1. Why: TikTok says any video promoting your own product must have 'Disclose commercial "
           "content > Your brand' switched on. Buffer can't switch it on, so until TikTok approves our "
           "own app (the two cards above), TikTok posts come to your phone as a Buffer reminder.",
           "2. Install the Buffer app (App Store or Google Play), log in with the brand email and allow "
           "notifications.",
           "3. When a reminder arrives (about once a day, at 7 pm): tap it, then 'Open in TikTok'. The video "
           "and caption are already filled in.",
           "4. In TikTok, before posting: More options > 'Disclose commercial content' ON > tick 'Your "
           "brand'. Also switch ON 'AI-generated content'. Then tap Post.",
           "5. Reply 'TikTok reminders OK' to accept about 2 minutes a day for now, or reply 'skip TikTok' "
           "and the Coordinator stops planning TikTok until the app is connected."],
          "Posting without the disclosure breaks TikTok's rules. This card goes away by itself once the "
          "app is connected", "1 min to decide, then about 2 min per TikTok post", ["g6_publishers"],
          kind="decision", when="before the first TikTok post"),
        n("youtube-cloud-project", "Set up the Google Cloud project for YouTube uploads",
          "console.cloud.google.com (desktop, signed in as the BRAND Google account)",
          ["1. Go to https://console.cloud.google.com as the brand account. Accept the terms. "
           "Do NOT start the free trial and do NOT add billing; the YouTube API doesn't need it.",
           "2. Top bar project picker → New project → name 'kdp-youtube' → Create, then select it.",
           "3. ☰ → APIs & Services → Library → search 'YouTube Data API v3' → Enable. Back in Library, "
           "also enable 'YouTube Analytics API'.",
           "4. ☰ → APIs & Services → OAuth consent screen (Google Auth Platform) → Get started. "
           "App name 'KDP uploader', support email = brand email, Audience: External, "
           "contact email = brand email → Create.",
           "5. Data access → Add or remove scopes → tick .../auth/youtube.upload, .../auth/youtube.readonly "
           "and .../auth/yt-analytics.readonly → Update → Save.",
           "6. Audience → Publishing status → click 'Publish app' → Confirm, so it says 'In production'. "
           "This is the important one: in 'Testing' the login dies every 7 days and uploads silently stop.",
           "7. Clients → Create client → Application type: Desktop app → name 'kdp-desktop' → Create.",
           "8. Copy the Client ID into .env as YOUTUBE_CLIENT_ID=<paste> and the Client secret as "
           "YOUTUBE_CLIENT_SECRET=<paste>. Save.",
           "9. Reply 'Google in'. You don't need Google's app verification: the app is only used by you."],
          "Shorts upload through our own YouTube Data API project (AK-15)", "20 min", ["g6_publishers"]),
        n("youtube-consent", "Approve YouTube access once (one click-through)",
          "your PC, in a terminal in C:\\Users\\you\\kdp-business",
          ["1. Open the KDP folder, click the address bar, type: cmd  and press Enter.",
           "2. Run: python tools\\agents\\g6_publishers.py youtube-consent",
           "3. A browser opens. Choose the BRAND Google account. Google warns that it 'hasn't verified "
           "this app'; that's expected for your own app. Click Advanced → Go to KDP uploader → tick "
           "every box → Continue.",
           "4. The terminal says 'YouTube is connected'. Close it."],
          "Saves the long-lived YouTube login into .env so the daily run can upload", "3 min",
          ["g6_publishers"], when="after the Google Cloud project"),
    ]


def write_state(state_dir: str, needs_dir: str, env: dict, mock: bool = False,
                last_run=None, last_result=None, extra_metrics=None) -> dict:
    pubs = Publishers(env, mock=mock)
    ready = pubs.readiness()
    n_ready = sum(1 for ok, _ in ready.values() if ok)
    status = ("LIVE" if n_ready == len(PLATFORMS) and not mock else
              "PARTLY BUILT" if n_ready else "WAITING")
    reason = ("Built and tested against mocks; waiting on your accounts (see Needs)."
              if not n_ready else f"{n_ready} of {len(PLATFORMS)} platforms ready.")
    if mock:
        status, reason = "WAITING", "Built and tested; this run used mocks (simulated, nothing posted)."
    state = {
        "agent_id": AGENT_ID, "name": "Platform Publishers", "group": "G6", "kind": "code",
        "status": status, "reason": reason, "ticket": TICKET,
        "last_run": last_run, "last_result": last_result,
        "inputs": [".env (names only)", "data/g6/buffer_channels.json"],
        "outputs": [{"label": "Research and rules", "path": "docs/research/g6_publishers.md", "kind": "md"}],
        "metrics": {"platforms_ready": n_ready, "platforms_total": len(PLATFORMS), **(extra_metrics or {})},
        "routes": {p: {"route": pubs.route(p), "ready": ok, "why": why} for p, (ok, why) in ready.items()},
        "quality": {"checked_by": "g0_verifier", "score": None, "note": "not yet checked"},
        "honesty": "simulated" if (mock or not n_ready) else "live",
    }
    # AK-52: act on the owner's answers before (re)writing the asks, so answered ones don't come back
    sys.path.insert(0, AGENTS_DIR)
    import owner_answers as fa
    root = os.path.dirname(os.path.dirname(os.path.abspath(needs_dir)))
    asks = needs()
    for it in asks:
        if it["id"] == f"{AGENT_ID}-tiktok-allow":
            it["check"] = {"env": ["TIKTOK_BIZ_REFRESH_TOKEN"]}
            # AK-77: not possible until TikTok approves the app (its keys land in .env then); dashboard shows "coming later"
            it["after"] = {"env": ["TIKTOK_BIZ_APP_ID", "TIKTOK_BIZ_AUTH_URL"],
                           "why": "Only possible after TikTok approves the app (about 2-3 working days); Claude will tell you"}
    if pubs.route("tiktok") == "tiktok_api" and not mock:   # AK-64: connected, so no TikTok asks left
        asks = [it for it in asks if it["id"] not in (f"{AGENT_ID}-tiktok-dev-signin",
                                                      f"{AGENT_ID}-tiktok-allow", f"{AGENT_ID}-tiktok-disclosure")]
    items, acted = fa.settle(root, AGENT_ID, asks)
    fa.record(root, acted)
    state["answers"] = fa.summary(root, AGENT_ID)
    atomic_write_json(os.path.join(state_dir, f"{AGENT_ID}.json"), state)
    atomic_write_json(os.path.join(needs_dir, f"{AGENT_ID}.json"), items)
    return state


# ---------------------------------------------------------------- CLI ----
def main(argv=None) -> int:
    import argparse
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["status", "buffer-discover", "youtube-consent", "tiktok-consent",
                                    "tiktok-callback-page", "build-site"])
    ap.add_argument("--root", default=REPO)
    ap.add_argument("--out", default=os.path.join(REPO, "out", "site"))
    ap.add_argument("--deploy", action="store_true")
    a = ap.parse_args(argv)
    global CHANNELS_FILE  # AK-52: --root must mean the whole repo (it used to read channels from this checkout)
    CHANNELS_FILE = os.path.join(a.root, "data", "g6", "buffer_channels.json")
    env_path = os.path.join(a.root, ".env")
    env = load_env(env_path)
    sd, nd = os.path.join(a.root, "data", "state"), os.path.join(a.root, "data", "needs")
    try:
        if a.cmd == "status":
            s = write_state(sd, nd, env, last_run=now_iso(), last_result="OK")
            for p, r in s["routes"].items():
                print(f"{p:<15} {r['route']:<8} {'ready' if r['ready'] else 'not ready'}: {r['why']}")
            return 0
        if a.cmd == "youtube-consent":
            return youtube_consent(env_path)
        if a.cmd == "tiktok-consent":
            return tiktok_consent(env_path)
        if a.cmd == "tiktok-callback-page":   # the brand site serves this at /tiktok/callback/
            sys.stdout.write(tiktok_callback_html())
            return 0
        if a.cmd == "buffer-discover":
            out = buffer_discover(env, out_path=CHANNELS_FILE)
            print(f"saved {len(out['channels'])} channels: {', '.join(out['channels'])}; "
                  f"pinterest board: {'yes' if out['pinterest_board'] else 'none'}")
            return 0
        if a.cmd == "build-site":
            sys.path.insert(0, AGENTS_DIR)
            import g6_coordinator as co
            res = co.build_site_from_ledger(a.root, a.out, env)
            print(f"site: {res}")
            if a.deploy:
                print(deploy_site(a.out, env))
            return 0
    except PublishError as e:
        print(f"{e.kind}: {e}")
        return 2
    return 1


if __name__ == "__main__":
    sys.exit(main())
