#!/usr/bin/env python3
"""G6 Brand Site (AK-44): the Kettle & Crayon website and Pinterest RSS feed.

Builds a small static site (home, one page per book, about, contact) on top of the
G6 publishers' site (AK-37): G6 still supplies the post media and the released RSS
pins from its ledger; this agent adds the brand pages, the brand intro pin per book
and the checks. Deploys to Cloudflare Workers static assets on the free
*.workers.dev subdomain (Cloudflare's current recommendation for new static sites).

  python tools/agents/g6_brand_site.py build  [--out out/site] [--base https://...]
  python tools/agents/g6_brand_site.py check  [--out out/site]
  python tools/agents/g6_brand_site.py deploy [--out out/site]     # build + check + wrangler deploy
  python tools/agents/g6_brand_site.py set-amazon-url <slug> <url> # the publish step, once a book is live
  python tools/agents/g6_brand_site.py status
  python tools/agents/g6_brand_site.py sync-cover <slug> out/<slug>/cover/<published>.png   # AK-96
  python tools/agents/g6_brand_site.py pick-samples <slug> <final-art folder> [n]           # AK-96: boldest pages

.env names: CF_ACCOUNT_ID, CF_API_TOKEN (needs Account > Workers Scripts > Edit),
BRAND_SITE_URL (optional; default SITE_DOMAIN, the brand domain bought 2026-11-12, AK-66),
PINTEREST_SITE_VERIFY (the content="..." value of Pinterest's claim tag; shared with G6).
Secrets are read, never printed.
"""
from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

TOOLS_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPO = os.path.dirname(TOOLS_DIR)
sys.path.insert(0, os.path.join(TOOLS_DIR, "agents"))
import g6_publishers as P  # noqa: E402  (reuse: build_feed, atomic writes, env loading)

AGENT_ID = "g6_brand_site"
TICKET = "AK-96"
WORKER_NAME = "www"
# AK-66: the brand domain. www is a Workers custom domain on this Worker; the apex is a tiny
# 'apex-redirect' Worker (301 -> www). www.kettleandcrayon.workers.dev keeps serving the same site,
# so old links (Pinterest claim, YouTube, Google consent screen) still work.
SITE_DOMAIN = "https://www.kettleandcrayon.com"
BRAND = "Kettle & Crayon"
EMAIL = "brand@example.com"
# Pinterest username is kettleandcrayonco (kettleandcrayon was taken). Other platforms stay @kettleandcrayon.
PINTEREST_URL = "https://www.pinterest.com/kettleandcrayonco/"
SITE_SRC = os.path.join(REPO, "site")
COMPAT_DATE = "2026-11-08"
# KDP / brand rule: no medical claims. Checked on every page and the feed.
BANNED = re.compile(r"\b(anxiety|therapeutic|therapy|heal(s|ing)?|cure[sd]?|stress[- ]relie\w*|"
                    r"depression|mental health|reduces? stress|clinically|medical)\b", re.I)
try:  # AK-201: OR-ed with config/brand_rules.yaml claims.health_banned, so no checker is weaker than the file
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    import brand_rules as _BR
    BANNED = _BR.compiled("health_banned", BANNED.pattern)
except Exception:  # noqa: BLE001
    pass


class SiteError(Exception):
    pass


# ------------------------------------------------------------------ env ---
def find_env_path() -> str:
    """This checkout's .env, else the main checkout's (worktrees have none)."""
    here = os.path.join(REPO, ".env")
    if os.path.exists(here):
        return here
    try:
        common = subprocess.run(["git", "-C", REPO, "rev-parse", "--git-common-dir"],
                                capture_output=True, text=True, timeout=20).stdout.strip()
        main = os.path.join(os.path.dirname(os.path.abspath(os.path.join(REPO, common))), ".env")
        if os.path.exists(main):
            return main
    except (OSError, subprocess.SubprocessError):
        pass
    return here


def load_env() -> dict:
    env = P.load_env(find_env_path())
    for k in ("CF_ACCOUNT_ID", "CF_API_TOKEN", "BRAND_SITE_URL", "PINTEREST_SITE_VERIFY"):
        if os.environ.get(k):
            env[k] = os.environ[k]
    if P.is_placeholder(env.get("PINTEREST_SITE_VERIFY")):   # public claim tag, committed in books.json
        with open(os.path.join(SITE_SRC, "books.json"), encoding="utf-8") as fh:
            v = json.load(fh).get("pinterest_verify")
        if v:
            env["PINTEREST_SITE_VERIFY"] = v
    return env


def cf_get(env: dict, path: str, opener=urllib.request.urlopen) -> dict:
    req = urllib.request.Request("https://api.cloudflare.com/client/v4/" + path,
                                 headers={"Authorization": "Bearer " + env["CF_API_TOKEN"]})
    try:
        with opener(req, timeout=30) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:   # type: ignore[attr-defined]
        try:
            return json.loads(e.read().decode())
        except ValueError:
            return {"success": False, "errors": [{"code": e.code, "message": str(e)}]}


def site_base(env: dict, opener=urllib.request.urlopen, workers_dev: bool = False) -> str:
    """BRAND_SITE_URL, else the brand domain; workers_dev=True gives the workers.dev address."""
    if not P.is_placeholder(env.get("BRAND_SITE_URL")):
        return env["BRAND_SITE_URL"].rstrip("/")
    if not workers_dev:
        return SITE_DOMAIN
    for k in ("CF_ACCOUNT_ID", "CF_API_TOKEN"):
        if P.is_placeholder(env.get(k)):
            raise SiteError(f"{k} is not set in .env")
    d = cf_get(env, f"accounts/{env['CF_ACCOUNT_ID']}/workers/subdomain", opener)
    sub = (d.get("result") or {}).get("subdomain") if d.get("success") else None
    if not sub:
        codes = [e.get("code") for e in d.get("errors", [])]
        raise SiteError(f"cannot read the workers.dev subdomain (Cloudflare errors {codes}); "
                        "the API token probably lacks Workers Scripts: Edit, or no subdomain is set yet")
    return f"https://{WORKER_NAME}.{sub}.workers.dev"


# ---------------------------------------------------------------- pages ---
# AK-96: the look is "bold lines", like the books: white paper, black ink outlines, one tomato-red
# buy colour and a sunny yellow highlight. No cream, no serif, no sage (the old look read as AI-made).
LOGO = ('<svg viewBox="0 0 48 48" aria-hidden="true" focusable="false">'
        '<path d="M10 30c0-9 6-15 14-15s14 6 14 15v4H10z" fill="#ffd23f" stroke="#111" stroke-width="3"/>'
        '<path d="M8 34h32v3a4 4 0 0 1-4 4H12a4 4 0 0 1-4-4z" fill="#e8452c" stroke="#111" stroke-width="3"/>'
        '<path d="M38 22c4 0 6 3 6 6l-6 4" fill="none" stroke="#111" stroke-width="3"/>'
        '<path d="M10 24 3 18" stroke="#111" stroke-width="4" stroke-linecap="round"/>'
        '<path d="m30 2 5 2-6 15-4-2z" fill="#2b59c3" stroke="#111" stroke-width="2"/></svg>')
NAV = [("", "Home"), ("books/", "Books"), ("about/", "About us"), ("contact/", "Contact")]
E = html.escape


def page(rel: str, title: str, desc: str, body: str, base: str, verify: str | None,
         og_image: str | None = None) -> str:
    up = "/" if rel == "404" else "../" * rel.count("/")
    canon = f"{base}/{'' if rel == '404' else rel}"
    meta = ""
    if verify and not P.is_placeholder(verify):
        meta += f'<meta name="p:domain_verify" content="{E(verify)}">'
    if og_image:
        meta += (f'<meta property="og:image" content="{E(base + "/" + og_image)}">'
                 '<meta property="og:type" content="product">')
    cur = "books/" if rel.startswith("books/") else rel
    links = "".join(f'<li><a href="{up}{h}"{" aria-current=page" if h == cur else ""}>{n}</a></li>'
                    for h, n in NAV)
    full = title if title == BRAND else f"{title} | {BRAND}"
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{E(full)}</title>
<meta name="description" content="{E(desc)}">
<link rel="canonical" href="{E(canon)}">
<meta property="og:title" content="{E(full)}"><meta property="og:description" content="{E(desc)}">
<meta property="og:url" content="{E(canon)}"><meta property="og:site_name" content="{BRAND}">
{meta}
<meta name="theme-color" content="#ffd23f">
<link rel="alternate" type="application/rss+xml" title="{BRAND}: new coloring pages" href="{base}/feed.xml">
<link rel="icon" href="{up}favicon.svg" type="image/svg+xml">
<link rel="stylesheet" href="{up}style.css">
</head>
<body>
<a class="skip" href="#main">Skip to content</a>
<header class="top"><div class="wrap">
<a class="brand" href="{up}">{LOGO}<span>{BRAND}</span></a>
<nav aria-label="Main"><ul>{links}</ul></nav>
</div></header>
<main id="main" class="wrap">
{body}
</main>
<footer><div class="wrap">
<p><strong>{BRAND}</strong> makes bold, easy coloring books for grown-ups.
Write to us at <a href="mailto:{EMAIL}">{EMAIL}</a>.
Find us on <a href="{PINTEREST_URL}" rel="me noopener">Pinterest</a>.</p>
<p><a href="{up}privacy/">Privacy</a> · <a href="{up}terms/">Terms</a></p>
<p>Our page art is made with an AI image model and checked page by page by a person before it goes in a book.
No cookies, no tracking.</p>
</div></footer>
</body>
</html>
"""


def is_live(b: dict) -> bool:
    url = b.get("amazon_url")
    return bool(url and url.startswith("https://www.amazon."))


def buy_block(b: dict) -> str:
    """The publish step fills amazon_url; until then there is no buy link and no price at all."""
    if is_live(b):
        return (f'<p class="price"><span class="amount">{E(b["price"])}</span> <span>paperback</span></p>'
                f'<p><a class="btn buy-btn" href="{E(b["amazon_url"])}" rel="noopener">Buy on Amazon</a></p>'
                f'<p class="small">{E(b.get("price_note") or "Sold and shipped by Amazon.")}</p>')
    return '<p class="soon">Coming soon to Amazon.</p>'


def buy_hero(b: dict, up: str, heading: str = "h1", link_title: bool = False) -> str:
    """AK-96: the first screen on a phone shows the cover, the price and the buy button side by side.
    check() refuses a book page (or a home page) whose first section is anything else."""
    c = b["cover"]
    title = E(b["title"])
    if link_title:
        title = f'<a href="{up}books/{E(b["slug"])}/">{title}</a>'
    return f"""<section class="buy">
<img class="cover" src="{up}{E(c['src'])}" width="{c['w']}" height="{c['h']}" alt="{E(c['alt'])}" fetchpriority="high">
<div class="buy-text">
<{heading}>{title}</{heading}>
<p class="tag">{E(b.get('tagline') or b['subtitle'])}</p>
{buy_block(b)}
</div>
</section>"""


def free_band(b: dict, up: str) -> str:
    fp = b.get("free_page")
    if not fp:
        return ""
    pv = fp["preview"]
    return f"""<section class="free">
<a class="free-thumb" href="{up}free/{E(b['slug'])}/"><img src="{up}{E(pv['src'])}" width="{pv['w']}" height="{pv['h']}" alt="{E(pv['alt'])}" loading="lazy"></a>
<div><h2>Try a page first. It's free.</h2>
<p>Print one real page from the book at home and color it tonight. No sign-up.</p>
<p><a class="btn alt" href="{up}free/{E(b['slug'])}/">Get the free page</a></p></div>
</section>"""


def samples_block(b: dict, up: str) -> str:
    figs = "".join(
        f'<figure class="page"><img src="{up}{E(s["src"])}" width="{s["w"]}" height="{s["h"]}" '
        f'alt="{E(s["alt"])}" loading="lazy" decoding="async"></figure>'
        for s in b["samples"])
    return f"""<section class="peek"><h2>Real pages from the book</h2>
<p>These are pages from the book at actual line weight: thick outlines and big shapes you can fill without squinting.</p>
<div class="grid samples">{figs}</div></section>"""


def photos_block(b: dict, up: str) -> str:
    """AK-96: real photos of the printed book, shown only once books.json lists them (no card: waits on author copies)."""
    ps = b.get("photos") or []
    if not ps:
        return ""
    figs = "".join(f'<figure class="page"><img src="{up}{E(p["src"])}" width="{p["w"]}" height="{p["h"]}" '
                   f'alt="{E(p["alt"])}" loading="lazy"></figure>' for p in ps)
    return f'<section class="photos"><h2>The printed book</h2><div class="grid samples">{figs}</div></section>'


def reviews_block(b: dict) -> str:
    """Only real reviews, each with the Amazon link it came from (validated in load_books)."""
    rs = b.get("reviews") or []
    if not rs:
        return ""
    items = "".join(f'<blockquote><p>"{E(r["quote"])}"</p><p class="who">{E(r["who"])}, '
                    f'<a href="{E(r["source_url"])}" rel="noopener">review on Amazon</a></p></blockquote>'
                    for r in rs)
    return f'<section class="reviews"><h2>What colorists say</h2>{items}</section>'


def maker_block(cfg: dict, up: str) -> str:
    return f"""<section class="maker"><h2>Who makes these books</h2>
{''.join(f'<p>{E(p)}</p>' for p in cfg['maker'])}
<p><a href="{up}about/">More about how a book is made</a></p></section>"""


def signup_block(cfg: dict) -> str:
    """AK-96 default: Kit's free plan (up to 10,000 subscribers) once its form id is set; until then an
    honest email link that works today. Either way the promise is small: one email per new book."""
    s = cfg["signup"]
    head = ('<section class="signup"><h2>Hear about the next book</h2>'
            '<p>One short email when a new book comes out, with a free page from it. Nothing else.</p>')
    if s.get("provider") == "kit":
        return (head + f'<form action="{E(s["form_action"])}" method="post">'
                '<label for="email">Your email</label>'
                '<input id="email" name="email_address" type="email" autocomplete="email" required>'
                '<button class="btn" type="submit">Sign me up</button></form>'
                '<p class="small">You can unsubscribe from any email in one click.</p></section>')
    subj = "Tell me about the next book"
    return (head + f'<p><a class="btn" href="mailto:{EMAIL}?subject={subj.replace(" ", "%20")}">'
            'Email us to join</a></p><p class="small">Just send the email as it is. We only use your address '
            'for this, and one reply takes you off the list.</p></section>')


def book_page(b: dict, base: str, verify, cfg: dict) -> str:
    facts = "".join(f"<li>{E(x)}</li>" for x in b["details"])
    blurb = "".join(f"<p>{E(p)}</p>" for p in b["blurb"])
    body = f"""{buy_hero(b, '../../')}
{free_band(b, '../../')}
{samples_block(b, '../../')}
{photos_block(b, '../../')}
{reviews_block(b)}
<section class="about-book"><h2>About the book</h2>
<p class="lead">{E(b['subtitle'])}</p>
{blurb}
<ul class="facts">{facts}</ul>
{buy_block(b)}</section>
{maker_block(cfg, '../../')}
<p class="note">{E(b['ai_note'])}</p>
{signup_block(cfg)}
<p><a href="../">All books</a></p>"""
    return page(f"books/{b['slug']}/", b["title"], b["subtitle"], body, base, verify, b["cover"]["src"])


def card(b: dict, up: str) -> str:
    c = b["cover"]
    status = (f'<span class="price"><span class="amount">{E(b["price"])}</span> on Amazon</span>'
              if is_live(b) else '<span class="soon">Coming soon</span>')
    return (f'<a class="book-card" href="{up}books/{b["slug"]}/">'
            f'<img src="{up}{E(c["small"])}" width="480" height="{round(480 * c["h"] / c["w"])}" '
            f'alt="{E(c["alt"])}" loading="lazy">'
            f'<div><h3>{E(b["title"])}</h3><p>{E(b["subtitle"])}</p>{status}</div></a>')


def featured(books: list) -> dict:
    """The book the home page sells: the newest live one, else the first."""
    live = [b for b in books if is_live(b)]
    return live[-1] if live else books[0]


def home(books: list, base: str, verify, cfg: dict) -> str:
    b0 = featured(books)
    others = [b for b in books if b is not b0]
    more = (f'<section><h2>More books</h2><div class="grid cards">{"".join(card(b, "") for b in others)}</div></section>'
            if others else "")
    body = f"""<p class="kicker">Put the phone down. Pick up a crayon.</p>
{buy_hero(b0, '', 'h1', link_title=True)}
{free_band(b0, '')}
{samples_block(b0, '')}
{photos_block(b0, '')}
{reviews_block(b0)}
{more}
{maker_block(cfg, '')}
{signup_block(cfg)}"""
    return page("", BRAND, "Bold and easy coloring books for adults: thick lines, big shapes, cozy scenes. "
                "Print a free page, then get the book on Amazon.", body, base, verify, b0["cover"]["src"])


def books_index(books: list, base: str, verify) -> str:
    body = ("<h1>Books</h1>"
            f'<div class="grid cards">{"".join(card(b, "../") for b in books)}</div>')
    return page("books/", "Books", f"All {BRAND} coloring books.", body, base, verify)


def about(base: str, verify, cfg: dict) -> str:
    body = f"""<h1>Who makes {BRAND} books</h1>
{''.join(f'<p>{E(p)}</p>' for p in cfg['maker'])}
<h2>How a book is made</h2>
<ol class="steps">
<li><strong>One place, one year.</strong> Each book follows one theme through the seasons, so the pages tell a little story.</li>
<li><strong>The art.</strong> The line art is made with an AI image model. We say so plainly because you should know what you are buying.</li>
<li><strong>The check.</strong> A person checks every page for clean, thick lines, open shapes and print quality, and redoes anything that doesn't pass.</li>
<li><strong>The book.</strong> The cover lettering and the layout are set separately, not by AI. Pages are printed on one side only.</li>
</ol>
<p>Our books are printed and shipped by Amazon.</p>
{signup_block(cfg)}"""
    return page("about/", "Who makes them", f"Who makes {BRAND} coloring books, and how.",
                body, base, verify)


def contact(base: str, verify) -> str:
    body = f"""<h1>Contact</h1>
<p class="lead">Questions, ideas for a theme, or a page you loved coloring? We'd like to hear from you.</p>
<p>Email: <a href="mailto:{EMAIL}">{EMAIL}</a></p>
<p>We read every message and usually reply within a few days.</p>"""
    return page("contact/", "Contact", f"How to reach {BRAND}.", body, base, verify)

LEGAL_UPDATED = "16 November 2026"


def privacy(base: str, verify, cfg: dict | None = None) -> str:
    kit = ((cfg or {}).get("signup") or {}).get("provider") == "kit"
    signup = ("<p>If you join our email list with the form on this site, your address is stored by our email "
              "provider, Kit (kit.com), and used only to tell you about new books. Every email has a one-click "
              "unsubscribe link.</p>" if kit else
              "<p>If you email us to join our list, we keep your address only to tell you about new books, "
              "and one reply takes you off the list.</p>")
    body = f"""<h1>Privacy policy</h1>
<p class="note">Last updated: {LEGAL_UPDATED}</p>
<h2>Who we are</h2>
<p>{BRAND} is a small, independent publisher of coloring books. You can reach us at
<a href="mailto:{EMAIL}">{EMAIL}</a>.</p>
<h2>This website</h2>
<p>This website has no comments,
no cookies, no analytics and no advertising trackers.</p>
{signup}
<p>The site is hosted by Cloudflare. Like any web host, Cloudflare processes basic technical
information (such as your IP address and browser type) to deliver pages and protect the site.
See <a href="https://www.cloudflare.com/privacypolicy/">Cloudflare's privacy policy</a>.</p>
<p>If you email us, we use your message and address only to reply, and we don't add you to any list.</p>
<h2>Our YouTube uploader (Google app "KDP uploader")</h2>
<p>We use a small private Google app, "KDP uploader", to upload our own videos to our own
YouTube channel and to read that channel's analytics. Only the owner of {BRAND} signs in to it.</p>
<ul>
<li>It asks Google only for permission to upload videos, view our YouTube account and view our channel's analytics.</li>
<li>It does not access, collect or store data about anyone else.</li>
<li>The sign-in token is stored only on the owner's own computer. It is never shared or uploaded elsewhere.</li>
<li>We do not sell, share or transfer any data obtained through Google's APIs.</li>
</ul>
<p>The app uses YouTube API Services. By using it you agree to the
<a href="https://www.youtube.com/t/terms">YouTube Terms of Service</a>, and
<a href="https://policies.google.com/privacy">Google's Privacy Policy</a> applies.
Access can be removed at any time from
<a href="https://myaccount.google.com/permissions">your Google account permissions page</a>.</p>
<h2>Social media and Amazon</h2>
<p>When you visit our pages on Pinterest, Instagram, TikTok, YouTube or Amazon, those sites'
own privacy policies apply.</p>
<h2>Changes</h2>
<p>If this policy changes, we will update this page and the date at the top.</p>"""
    return page("privacy/", "Privacy policy", f"How {BRAND} handles privacy. This site collects no personal data.",
                body, base, verify)


def terms(base: str, verify) -> str:
    body = f"""<h1>Terms of use</h1>
<p class="note">Last updated: {LEGAL_UPDATED}</p>
<p>These terms cover your use of this website, run by {BRAND}.</p>
<h2>Using the site</h2>
<p>You are welcome to browse the site and share links to it. Please don't misuse it, for example by
trying to break it or overload it.</p>
<h2>Our artwork and text</h2>
<p>The book covers, sample pages and text on this site belong to {BRAND}. Sample pages are shown so
you can preview our books. You may print a sample page to color for your own personal use. Please don't
sell, republish or redistribute them.</p>
<h2>Books and purchases</h2>
<p>Our books are sold and shipped by Amazon. Purchases, prices, delivery and returns are handled by Amazon
under its own terms.</p>
<h2>Links to other sites</h2>
<p>We link to sites such as Amazon, Pinterest and YouTube. We are not responsible for their content or practices.</p>
<h2>No guarantees</h2>
<p>We try to keep the site accurate and available, but it is provided as it is, without guarantees.</p>
<h2>Contact and changes</h2>
<p>Questions? Email <a href="mailto:{EMAIL}">{EMAIL}</a>. If these terms change, we will update this page
and the date at the top. See also our <a href="../privacy/">privacy policy</a>.</p>"""
    return page("terms/", "Terms of use", f"Terms of use for the {BRAND} website.", body, base, verify)


def tiktok_callback(verify) -> str:
    """AK-64's /tiktok/callback/ page (TikTok redirects only to public https). The script comes from
    g6_publishers so the local consent port stays in one place; we add what every page here must have."""
    t = P.tiktok_callback_html()
    t = t.replace("<html>", '<html lang="en">', 1)
    t = t.replace("<meta charset='utf-8'>", "<meta charset='utf-8'><meta name=\"viewport\" content=\"width=device-width,"
                  "initial-scale=1\"><meta name=\"description\" content=\"Finishes connecting the Kettle &amp; Crayon "
                  "TikTok account.\">" + (f'<meta name="p:domain_verify" content="{html.escape(verify)}">'
                                          if verify and not P.is_placeholder(verify) else ""), 1)
    return t.replace("<h2>", '<a href="#main" style="position:absolute;left:-9999px">Skip to content</a>'
                     '<main id="main"><h2>', 1).replace("</script></body>", "</script></main></body>", 1)


def not_found(base: str, verify) -> str:
    return page("404", "Page not found", "This page doesn't exist.",
                '<h1>Page not found</h1><p>That page has wandered off. <a href="/">Back to the kitchen</a>.</p>',
                base, verify)


# ----------------------------------------------------------------- build ---
PRICE_RE = re.compile(r"\$\d{1,3}\.\d\d")
KIT_ACTION_RE = re.compile(r"https://app\.(kit|convertkit)\.com/forms/\d+/subscriptions")
REVIEW_URL_RE = re.compile(r"https://www\.amazon\.[a-z.]+/[^\s\"'<>]+")
DEFAULT_MAKER = [
    "Kettle & Crayon is a tiny independent publisher. We started it because most \"easy\" coloring books "
    "still fill the page with tiny, fiddly detail.",
    "Our pages are the opposite: thick lines, big open shapes and homely scenes you can finish in an evening, "
    "with a small tabby cat hiding in each one.",
    "A person checks every page before a book goes on sale. The line art is made with an AI image model, "
    "and we tell you that up front.",
]


def resolve_repo_path(rel: str) -> str | None:
    """A repo-relative file (e.g. the published cover in out/), here or in the main checkout
    (worktrees have no out/ folder)."""
    if not rel or os.path.isabs(rel) or ".." in rel.replace("\\", "/").split("/"):
        return None
    roots = [REPO]
    env_dir = os.path.dirname(find_env_path())
    if env_dir not in roots:
        roots.append(env_dir)
    for r in roots:
        p = os.path.join(r, *rel.replace("\\", "/").split("/"))
        if os.path.isfile(p):
            return p
    return None


def sha256_file(path: str) -> str:
    import hashlib
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def stroke_width(path: str) -> float:
    """Mean line width in pixels with the page scaled to 1000 px tall (2 x ink area / ink edge).
    AK-96: the site's samples must be the book's boldest pages, not its thinnest."""
    import numpy as np
    from PIL import Image
    try:
        im = Image.open(path).convert("L")
    except Exception as e:  # noqa: BLE001
        raise SiteError(f"can't open {os.path.basename(path)}: {type(e).__name__}") from e
    im = im.resize((max(1, round(im.width * 1000 / im.height)), 1000), Image.LANCZOS)
    a = np.asarray(im) < 128
    core = a[1:-1, 1:-1]
    inner = core & a[:-2, 1:-1] & a[2:, 1:-1] & a[1:-1, :-2] & a[1:-1, 2:]
    area = int(core.sum())
    edge = area - int(inner.sum())
    return round(2 * area / edge, 2) if edge else 0.0


MIN_SAMPLE_STROKE = 3.8   # the chosen samples measure about 4.3-4.9; the old thin-line samples went down to 3.5


def load_site(src: str = SITE_SRC) -> dict:
    """Site-wide settings: the maker story and the sign-up route (AK-96)."""
    with open(os.path.join(src, "books.json"), encoding="utf-8") as f:
        doc = json.load(f)
    signup = doc.get("signup") or {"provider": "mailto"}
    if signup.get("provider") not in ("mailto", "kit"):
        raise SiteError(f"signup.provider must be mailto or kit, not {signup.get('provider')!r}")
    if signup["provider"] == "kit" and not KIT_ACTION_RE.fullmatch(str(signup.get("form_action"))):
        raise SiteError("signup.form_action must be https://app.kit.com/forms/<id>/subscriptions")
    maker = doc.get("maker") or DEFAULT_MAKER
    if not isinstance(maker, list) or not all(isinstance(p, str) and p.strip() for p in maker):
        raise SiteError("maker must be a list of paragraphs")
    if any(BANNED.search(p) for p in maker):
        raise SiteError("the maker story uses a word we never use (health claims)")
    return {"signup": signup, "maker": maker}


def load_books(src: str = SITE_SRC) -> list:
    with open(os.path.join(src, "books.json"), encoding="utf-8") as f:
        books = json.load(f)["books"]
    if not books:
        raise SiteError("books.json lists no books")
    for b in books:
        if not re.fullmatch(r"[a-z0-9-]+", b.get("slug", "")):
            raise SiteError(f"bad slug {b.get('slug')!r}")
        if not b.get("samples"):
            raise SiteError(f"{b['slug']}: no sample pages")
        for img in [b["cover"]] + b["samples"] + list(b.get("photos") or []):
            if not img.get("alt"):
                raise SiteError(f"{b['slug']}: image without alt text: {img.get('src')}")
            if not os.path.isfile(os.path.join(src, "static", img["src"])):
                raise SiteError(f"{b['slug']}: image missing: {img['src']}")
        if is_live(b) and not PRICE_RE.fullmatch(str(b.get("price"))):
            raise SiteError(f"{b['slug']}: a book on sale needs its price, like \"$9.99\"")
        for r in b.get("reviews") or []:     # real reviews only: each names its Amazon source
            if not (isinstance(r, dict) and str(r.get("quote", "")).strip() and str(r.get("who", "")).strip()
                    and len(str(r["quote"])) <= 400 and REVIEW_URL_RE.fullmatch(str(r.get("source_url")))):
                raise SiteError(f"{b['slug']}: each review needs quote, who and its Amazon source_url")
            if BANNED.search(str(r["quote"])):
                raise SiteError(f"{b['slug']}: a review quote makes a health claim; leave it off the site")
        fp = b.get("free_page")
        if fp is not None:      # AK-72: optional free printable page
            if not isinstance(fp, dict) or not isinstance(fp.get("preview"), dict):
                raise SiteError(f"{b['slug']}: free_page must have a pdf and a preview")
            if not re.fullmatch(r"free/[a-z0-9-]+\.pdf", str(fp.get("pdf"))):
                raise SiteError(f"{b['slug']}: free_page.pdf must be free/<name>.pdf")
            if not fp["preview"].get("alt"):
                raise SiteError(f"{b['slug']}: free page preview has no alt text")
            for rel in (fp["pdf"], str(fp["preview"].get("src"))):
                if not os.path.isfile(os.path.join(src, "static", rel)):
                    raise SiteError(f"{b['slug']}: free page file missing: {rel}")
    return books


def _book_doc(slug: str, src: str):
    path = os.path.join(src, "books.json")
    with open(path, encoding="utf-8") as fh:
        doc = json.load(fh)
    hits = [b for b in doc["books"] if b.get("slug") == slug]
    if not hits:
        raise SiteError(f"no book {slug}")
    return path, doc, hits[0]


def sync_cover(slug: str, published: str, src: str = SITE_SRC) -> dict:
    """AK-96: make the site's cover images from the published cover file and record both hashes,
    so check() can prove the site shows the cover that is on Amazon (the old one said "50 designs")."""
    from PIL import Image
    path, doc, b = _book_doc(slug, src)
    full = resolve_repo_path(published)
    if not full:
        raise SiteError(f"published cover not found: {published}")
    try:
        im = Image.open(full).convert("RGB")
    except Exception as e:  # noqa: BLE001
        raise SiteError(f"published cover can't be opened: {type(e).__name__}") from e
    d = os.path.join(src, "static", "img", slug)
    os.makedirs(d, exist_ok=True)
    big = im.resize((1000, round(1000 * im.height / im.width)), Image.LANCZOS)
    big.save(os.path.join(d, "cover.jpg"), quality=88, optimize=True)
    im.resize((480, round(480 * im.height / im.width)), Image.LANCZOS).save(
        os.path.join(d, "cover-small.jpg"), quality=86, optimize=True)
    b["cover"].update({"src": f"img/{slug}/cover.jpg", "small": f"img/{slug}/cover-small.jpg", "w": big.width,
                       "h": big.height, "source": published.replace("\\", "/"), "source_sha256": sha256_file(full),
                       "site_sha256": sha256_file(os.path.join(d, "cover.jpg"))})
    P.atomic_write_json(path, doc)
    return b["cover"]


def scene_text(art_dir: str, fname: str) -> str:
    """The scene a page was drawn from, via the book's scenes.txt; the file name is a cut-down copy."""
    stem = re.sub(r"^\d+-\d+-", "", os.path.splitext(fname)[0]).replace("-", " ")
    scenes = os.path.join(os.path.dirname(os.path.abspath(art_dir)), "scenes.txt")
    if os.path.isfile(scenes):
        with open(scenes, encoding="utf-8") as fh:
            for line in fh:
                if stem and re.sub(r"[^a-z0-9 ]", "", line.lower()).startswith(stem.lower()):
                    return re.sub(r",? with a small tabby cat sitting somewhere in the scene", ", with a tabby cat",
                                  line.strip())
    return stem


def pick_samples(slug: str, art_dir: str, n: int = 4, src: str = SITE_SRC) -> list:
    """AK-96: measure every page's line weight and show the n boldest as the site's samples."""
    from PIL import Image
    if not os.path.isdir(art_dir):
        raise SiteError(f"art folder not found: {art_dir}")
    path, doc, b = _book_doc(slug, src)
    scored = sorted(((stroke_width(os.path.join(art_dir, f)), f) for f in sorted(os.listdir(art_dir))
                     if f.lower().endswith(".png")), reverse=True)
    if len(scored) < n:
        raise SiteError(f"only {len(scored)} pages in {art_dir}")
    out = []
    for i, (_, f) in enumerate(scored[:n], 1):
        im = Image.open(os.path.join(art_dir, f)).convert("L")
        im = im.resize((800, round(800 * im.height / im.width)), Image.LANCZOS)
        rel = f"img/{slug}/page-{i}.jpg"
        os.makedirs(os.path.join(src, "static", "img", slug), exist_ok=True)
        im.save(os.path.join(src, "static", *rel.split("/")), quality=88, optimize=True)
        scene = scene_text(art_dir, f).strip()
        out.append({"src": rel, "w": im.width, "h": im.height,
                    "stroke": stroke_width(os.path.join(src, "static", *rel.split("/"))),
                    "alt": "Line-art page: " + scene[:1].lower() + scene[1:].rstrip(". ") + "."})
    b["samples"] = out
    P.atomic_write_json(path, doc)
    return out


# ------------------------------------------------------ free printable page ---
def review_invite() -> str:
    """AK-201: a neutral invitation to an honest review (tools/review_request.py). Never stops the site."""
    try:
        import review_request as RR
        return f'\n<p class="small review-invite">{E(RR.invite())}</p>'
    except Exception:  # noqa: BLE001  the page is fine without it
        return ""


def free_page(b: dict, base: str, verify) -> str:
    """AK-72: one page of the book as a free printable. Pinterest search pins link here; the
    page then points to the book. No sign-up, no email: the page is simply free."""
    fp = b["free_page"]
    pv = fp["preview"]
    subject = fp.get("subject") or "a page from the book"
    c = b["cover"]
    body = f"""<section class="buy free-top">
<img class="cover sheet" src="../../{E(pv['src'])}" width="{pv['w']}" height="{pv['h']}" alt="{E(pv['alt'])}" fetchpriority="high">
<div class="buy-text">
<h1>Free coloring page</h1>
<p class="tag">{E(subject)}. From {E(b['title'])}.</p>
<p><a class="btn" href="../../{E(fp['pdf'])}" download>Download the free page (PDF)</a></p>
<p class="small">Letter size, 8.5 x 11 in. Free for your own use; please don't resell it.</p>
</div>
</section>
<section class="free-book">
<img src="../../{E(c['small'])}" width="480" height="{round(480 * c['h'] / c['w'])}" alt="{E(c['alt'])}" loading="lazy">
<div><h2>Like this page?</h2>
<p>It is one of the pages in <a href="../../books/{E(b['slug'])}/">{E(b['title'])}</a>.</p>
{buy_block(b)}{review_invite()}</div>
</section>
<p class="note">{E(b['ai_note'])}</p>"""
    return page(f"free/{b['slug']}/", f"Free coloring page: {b['title']}",
                f"A free printable coloring page from {b['title']}: {subject}.", body, base, verify, pv["src"])


def make_free_page(slug: str, art: str, subject: str = "", src: str = SITE_SRC) -> dict:
    """Make the printable PDF and its preview from one page of art, and record it in books.json.
    Nothing is published until the next deploy."""
    from PIL import Image, ImageDraw, ImageFont
    path = os.path.join(src, "books.json")
    with open(path, encoding="utf-8") as fh:
        doc = json.load(fh)
    hits = [b for b in doc["books"] if b.get("slug") == slug]
    if not hits:
        raise SiteError(f"no book {slug}")
    if not os.path.isfile(art):
        raise SiteError(f"art not found: {art}")
    subject = re.sub(r"\s+", " ", subject).strip().rstrip(".")
    if BANNED.search(subject):
        raise SiteError("the page description uses a word we never use (health claims)")
    try:
        im = Image.open(art).convert("L")
    except Exception as e:  # noqa: BLE001
        raise SiteError(f"art can't be opened: {type(e).__name__}") from e
    W, H, margin, foot = 2550, 3300, 150, 170          # US Letter at 300 dpi
    sheet = Image.new("L", (W, H), 255)
    scale = min((W - 2 * margin) / im.width, (H - 2 * margin - foot) / im.height)
    art_im = im.resize((max(1, int(im.width * scale)), max(1, int(im.height * scale))), Image.LANCZOS)
    sheet.paste(art_im, ((W - art_im.width) // 2, margin + (H - 2 * margin - foot - art_im.height) // 2))
    d = ImageDraw.Draw(sheet)
    line = f"A free page from {hits[0]['title']}  |  {SITE_DOMAIN.replace('https://', '')}  |  {BRAND}"
    try:
        f = ImageFont.truetype("arial.ttf", 44)
    except OSError:
        f = ImageFont.load_default()
    tw = d.textlength(line, font=f)
    d.text(((W - tw) / 2, H - margin - 60), line, fill=90, font=f)
    out_dir = os.path.join(src, "static", "free")
    os.makedirs(out_dir, exist_ok=True)
    pdf_rel = f"free/{slug}-free-coloring-page.pdf"
    sheet.convert("RGB").save(os.path.join(src, "static", pdf_rel), "PDF", resolution=300.0)
    pv = sheet.resize((800, 1035), Image.LANCZOS).convert("RGB")
    pv_rel = f"free/{slug}-free-coloring-page.jpg"
    pv.save(os.path.join(src, "static", pv_rel), quality=88)
    hits[0]["free_page"] = {"pdf": pdf_rel, "subject": subject[:1].upper() + subject[1:] if subject else "",
                            "preview": {"src": pv_rel, "w": 800, "h": 1035,
                                        "alt": f"Free printable line-art coloring page from {hits[0]['title']}"
                                               + (f": {subject}" if subject else "")}}
    P.atomic_write_json(path, doc)
    return hits[0]["free_page"]


def media_source(root: str, rec: dict) -> str | None:
    """Where a post's image or video is on disk. Assets live beside the book's manifest, in
    out/<book>/marketing/ (AK-72: this used to look one folder up and never found anything)."""
    rel = str(rec.get("asset_path") or "").replace("\\", "/")
    if not rel or ".." in rel.split("/") or not rec.get("book_slug"):
        return None
    for base in (os.path.join(root, "out", rec["book_slug"], "marketing"),
                 os.path.join(root, "out", rec["book_slug"])):
        p = os.path.join(base, *rel.split("/"))
        if os.path.isfile(p):
            return p
    return None


# AK-180: Cloudflare Workers static assets: "Individual file size 25 MiB" (developers.cloudflare.com/workers/
# platform/limits/#static-assets). From 1 Dec two ~30 MB calm videos made EVERY deploy fail, so every new picture
# and video 404'd and 21 posts expired. A video over the line is re-encoded to fit (the site copy only; the
# book's own file is untouched); anything that still can't fit is left out on its own and named.
MAX_ASSET_BYTES = 24 * 1024 * 1024        # a margin under 25 MiB
FIT_TARGET_BYTES = 21 * 1024 * 1024


def _duration_s(path: str, runner=subprocess.run) -> float | None:
    probe = shutil.which("ffprobe")
    if not probe:
        return None
    try:
        r = runner([probe, "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", path],
                   capture_output=True, text=True, timeout=60)
        return float((r.stdout or "").strip())
    except (ValueError, OSError, subprocess.SubprocessError):
        return None


def fit_asset(path: str, limit: int = MAX_ASSET_BYTES, runner=subprocess.run) -> str | None:
    """Make the site copy at `path` fit Cloudflare's per-file limit. None = it fits (as is or re-encoded);
    otherwise the reason it was removed from the site."""
    if os.path.getsize(path) <= limit:
        return None
    ff = shutil.which("ffmpeg")
    if not path.lower().endswith((".mp4", ".mov", ".m4v", ".webm")) or not ff:
        os.remove(path)
        return "over the 25 MiB per-file limit and not a video ffmpeg can shrink"
    dur = _duration_s(path, runner)
    tmp = path + ".fit.mp4"
    tries = []
    if dur and dur > 0:
        kbps = int(FIT_TARGET_BYTES * 8 / dur / 1000) - 128
        if kbps > 200:
            tries.append(["-c:v", "libx264", "-b:v", f"{kbps}k", "-maxrate", f"{kbps}k", "-bufsize", f"{2 * kbps}k"])
    tries.append(["-c:v", "libx264", "-crf", "30", "-maxrate", "2500k", "-bufsize", "5000k"])
    for v in tries:
        try:
            r = runner([ff, "-nostdin", "-v", "error", "-y", "-i", path, *v, "-preset", "medium",
                        "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", tmp],
                       capture_output=True, text=True, timeout=900)
        except (OSError, subprocess.SubprocessError):
            continue
        if getattr(r, "returncode", 1) == 0 and os.path.isfile(tmp) and 0 < os.path.getsize(tmp) <= limit:
            os.replace(tmp, path)
            return None
    for p in (tmp, path):
        if os.path.exists(p):
            os.remove(p)
    return "over the 25 MiB per-file limit and re-encoding could not bring it under"


def fit_cached(src: str, dst: str, cache_dir: str, runner=subprocess.run) -> str | None:
    """fit_asset, re-encoding each oversize source once: the fitted copy is kept by source size and mtime."""
    if os.path.getsize(dst) <= MAX_ASSET_BYTES:
        return None
    st = os.stat(src)
    import hashlib
    key = hashlib.sha1(f"{os.path.abspath(src)}|{st.st_size}|{int(st.st_mtime)}".encode()).hexdigest()[:16]
    cached = os.path.join(cache_dir, key + os.path.splitext(dst)[1])
    if os.path.isfile(cached) and 0 < os.path.getsize(cached) <= MAX_ASSET_BYTES:
        shutil.copyfile(cached, dst)
        return None
    why = fit_asset(dst, runner=runner)
    if why is None:
        os.makedirs(cache_dir, exist_ok=True)
        shutil.copyfile(dst, cached)
    return why


def g6_rss_items(root: str) -> tuple[list, list]:
    """Released Pinterest-RSS pins and post media from the G6 ledger (AK-37), if any."""
    import g6_coordinator as C
    ledger, bad = C.read_ledger(os.path.join(root, "data", "g6", "post_ledger.jsonl"))
    if bad:
        raise SiteError(f"G6 ledger unreadable ({bad[0]}); site not rebuilt")
    media, rss = [], []
    for pid, r in ledger.items():
        if r.get("status") not in C.LIVE_STATES or not r.get("media_path"):
            continue
        src = media_source(root, r)
        if src:
            media.append((src, r["media_path"]))
        elif r.get("status") in ("planned", "sending", "uncertain") and not (
                r.get("base_asset_path") and media_source(root, {**r, "asset_path": r["base_asset_path"]})):
            # AK-72: a post that is about to go out and whose file we can't find must stop the
            # build loudly. Skipping it silently is how week 1's media never reached the site.
            raise SiteError(f"media file for {pid} not found ({r.get('asset_path')}); site not rebuilt")
        if r.get("base_asset_path") and r.get("base_media_path"):    # AK-202: the base clip, a cut post's fallback
            bsrc = media_source(root, {**r, "asset_path": r["base_asset_path"]})
            if bsrc:
                media.append((bsrc, r["base_media_path"]))
        if r.get("route") == "rss" and r.get("status") == "released":
            rss.append({**r, "post_id": pid})
    return media, rss


def intro_items(books: list) -> list:
    out = []
    for b in books:
        ip = b.get("intro_pin")
        if ip:
            out.append({"post_id": ip["id"], "title": ip["title"], "text": ip["text"],
                        "media_path": b["cover"]["src"], "released_at": ip["released_at"],
                        "book_slug": b["slug"]})
    return out


def build(out: str, base: str, env: dict, root: str = REPO, src: str = SITE_SRC) -> dict:
    if not base.startswith("https://"):
        raise SiteError("site base URL must be https")
    books = load_books(src)
    cfg = load_site(src)
    media, rss = g6_rss_items(root)
    if os.path.isdir(out):
        shutil.rmtree(out)
    shutil.copytree(os.path.join(src, "static"), out)
    skipped, oversize, shrunk = [], [], []
    for s, relp in media:          # G6 post media, so Buffer has public URLs
        dst = os.path.join(out, *relp.split("/"))
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        try:
            shutil.copyfile(s, dst)
        except PermissionError as e:   # AK-130: a file that can't be opened skips, loudly; the Supervisor repairs it
            skipped.append(relp)
            print(f"SKIPPED unreadable media {s}: {e.strerror}; its feed item is left out until it opens", file=sys.stderr)
            continue
        why = fit_cached(s, dst, os.path.join(os.path.dirname(os.path.abspath(out)), "site_fit_cache"))   # AK-180
        if why:
            skipped.append(relp)
            oversize.append({"media_path": relp, "why": why})
            print(f"SKIPPED oversize media {relp}: {why}", file=sys.stderr)
        elif os.path.getsize(dst) != os.path.getsize(s):
            shrunk.append(relp)
    if skipped:
        rss = [r for r in rss if r.get("media_path") not in skipped]
    verify = env.get("PINTEREST_SITE_VERIFY")
    w = lambda rel, text: P.atomic_write_text(os.path.join(out, *rel.split("/")), text)  # noqa: E731
    w("index.html", home(books, base, verify, cfg))
    w("books/index.html", books_index(books, base, verify))
    for b in books:
        w(f"books/{b['slug']}/index.html", book_page(b, base, verify, cfg))
        if b.get("free_page"):
            w(f"free/{b['slug']}/index.html", free_page(b, base, verify))
    w("about/index.html", about(base, verify, cfg))
    w("contact/index.html", contact(base, verify))
    w("privacy/index.html", privacy(base, verify, cfg))
    w("terms/index.html", terms(base, verify))
    w("404.html", not_found(base, verify))
    w("tiktok/callback/index.html", tiktok_callback(verify))
    items = intro_items(books) + rss
    w("feed.xml", P.build_feed(items, base, title=f"{BRAND}: new coloring pages")
      .replace("<description>Pages from our colouring books</description>",
               "<description>Pages from Kettle &amp; Crayon coloring books</description>"))
    urls = ([""] + ["books/"] + [f"books/{b['slug']}/" for b in books]
            + [f"free/{b['slug']}/" for b in books if b.get("free_page")]
            + ["about/", "contact/", "privacy/", "terms/"])
    w("sitemap.xml", '<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
      + "".join(f"<url><loc>{base}/{u}</loc></url>" for u in urls) + "</urlset>\n")
    w("robots.txt", f"User-agent: *\nAllow: /\nSitemap: {base}/sitemap.xml\n")
    w("_headers", "/feed.xml\n  Content-Type: application/rss+xml; charset=utf-8\n  Cache-Control: public, max-age=600\n"
      "/img/*\n  Cache-Control: public, max-age=604800\n")
    return {"pages": len(urls) + 1, "books": len(books), "rss_items": len(items),
            "g6_rss_items": len(rss), "g6_media": len(media) - len(skipped), "skipped_unreadable": skipped, "oversize": oversize, "shrunk": shrunk, "verify_tag": bool(verify and not P.is_placeholder(verify))}


# ----------------------------------------------------------------- check ---
def first_section(t: str) -> str:
    """The first <section> inside <main>: what a phone shows before any scrolling."""
    m = re.search(r'<main[^>]*>\s*(?:<p class="kicker">.*?</p>\s*)?(<section[ >].*?</section>)', t, re.S)
    return m.group(1) if m else ""


def sell_checks(out: str, books: dict) -> list[str]:
    """AK-96: what a buyer needs, checked on the built pages rather than trusted."""
    probs = []
    pages = {f"books/{s}/index.html": b for s, b in books.items()}
    live = [b for b in books.values() if is_live(b)]
    if live:
        pages["index.html"] = live[-1]
    for rel, b in pages.items():
        p = os.path.join(out, *rel.split("/"))
        if not os.path.isfile(p):
            continue
        with open(p, encoding="utf-8") as fh:
            t = fh.read()
        hero = first_section(t)
        if 'class="buy"' not in hero[:40] or b["cover"]["src"] not in hero:
            probs.append(f"{rel}: the first screen must open with the cover")
        if is_live(b):
            if E(b["amazon_url"]) not in hero or "Buy on Amazon" not in hero:
                probs.append(f"{rel}: no buy button on the first screen")
            if E(b["price"]) not in hero:
                probs.append(f"{rel}: no price on the first screen")
        if b.get("free_page"):
            fl, pk = t.find(f'free/{b["slug"]}/"'), t.find('class="peek"')
            if fl < 0 or (pk >= 0 and fl > pk):
                probs.append(f"{rel}: the free page must come before the sample pages")
    for b in books.values():
        for s in b["samples"]:
            sp = os.path.join(out, *s["src"].split("/"))
            if os.path.isfile(sp) and stroke_width(sp) < MIN_SAMPLE_STROKE:
                probs.append(f"{s['src']}: lines too thin for a 'bold' sample (show the book's boldest pages)")
        c = b["cover"]
        cp = os.path.join(out, *c["src"].split("/"))
        if not c.get("source"):
            probs.append(f"{b['slug']}: cover has no published source; run sync-cover")
            continue
        if not os.path.isfile(cp) or sha256_file(cp) != c.get("site_sha256"):
            probs.append(f"{b['slug']}: the site cover was not made from the published cover; run sync-cover")
        pub = resolve_repo_path(c["source"])
        if not pub:
            probs.append(f"{b['slug']}: published cover {c['source']} not found, so the site cover can't be confirmed")
        elif sha256_file(pub) != c.get("source_sha256"):
            probs.append(f"{b['slug']}: the published cover changed since the site copy was made; run sync-cover")
    return probs


def check(out: str, base: str, env: dict | None = None, src: str = SITE_SRC) -> list[str]:
    """Problems found in a built site; [] means it passes."""
    probs = []
    env = env or {}
    books = {b["slug"]: b for b in load_books(src)}
    load_site(src)
    host = base.rstrip("/")
    pages = []
    for d, _, fs in os.walk(out):
        pages += [os.path.join(d, f) for f in fs if f.endswith(".html")]
    for p in pages:
        rel = os.path.relpath(p, out).replace("\\", "/")
        with open(p, encoding="utf-8") as fh:
            t = fh.read()
        visible = re.sub(r"<[^>]+>", " ", t)
        for need, why in (('<html lang="en">', "lang"), ('name="viewport"', "viewport"),
                          ("<title>", "title"), ('name="description"', "meta description"),
                          ('href="#main"', "skip link")):
            if need not in t:
                probs.append(f"{rel}: missing {why}")
        for m in re.finditer(r"<img\b[^>]*>", t):
            if not re.search(r'\balt="[^"]+"', m.group()):
                probs.append(f"{rel}: <img> without alt")
        if BANNED.search(visible):
            probs.append(f"{rel}: medical wording '{BANNED.search(visible).group()}'")
        if re.search(r'href="[^"]*amazon\.', t, re.I):
            # a buy link may sit on a book's own page or on its free-page (AK-72), nowhere else
            slug = (rel.split("/")[1] if rel.startswith(("books/", "free/")) and rel.count("/") == 2
                    else None)
            if rel == "index.html":       # AK-96: the home page sells the featured live book
                slug = featured(list(books.values()))["slug"]
            if not slug or not books.get(slug, {}).get("amazon_url"):
                probs.append(f"{rel}: Amazon link but the book has no amazon_url")
        v = env.get("PINTEREST_SITE_VERIFY")
        if v and not P.is_placeholder(v) and rel == "index.html" and f'content="{v}"' not in t.split("</head>")[0]:
            probs.append("index.html: Pinterest claim tag missing from <head>")
    for slug in books:
        if not os.path.isfile(os.path.join(out, "books", slug, "index.html")):
            probs.append(f"no page for book {slug}")
    probs += sell_checks(out, books)
    try:
        root = ET.parse(os.path.join(out, "feed.xml")).getroot()
    except (ET.ParseError, OSError) as e:
        return probs + [f"feed.xml: not valid XML ({e})"]
    if root.tag != "rss" or root.get("version") != "2.0":
        probs.append("feed.xml: not RSS 2.0")
    items = root.findall("./channel/item")
    if not items:
        probs.append("feed.xml: no items")
    guids = set()
    for it in items:
        g = it.findtext("guid")
        if g in guids:
            probs.append(f"feed.xml: duplicate guid {g}")
        guids.add(g)
        link = it.findtext("link") or ""
        if not link.startswith(host + "/"):
            probs.append(f"feed.xml: link not on the claimed site: {link}")
        elif not os.path.isfile(os.path.join(out, *link[len(host) + 1:].split("/"), "index.html")):
            probs.append(f"feed.xml: link has no page: {link}")
        enc = it.find("enclosure")
        url = enc.get("url") if enc is not None else ""
        if not url.startswith(host + "/") or not os.path.isfile(os.path.join(out, *url[len(host) + 1:].split("/"))):
            probs.append(f"feed.xml: image not in the site: {url}")
        if not (it.findtext("title") or "").strip() or not (it.findtext("description") or "").strip():
            probs.append(f"feed.xml: item {g} lacks title or description")
        if BANNED.search((it.findtext("title") or "") + " " + (it.findtext("description") or "")):
            probs.append(f"feed.xml: medical wording in item {g}")
    return probs


# ---------------------------------------------------------------- deploy ---
def deploy(out: str, env: dict, runner=subprocess.run) -> str:
    for k in ("CF_ACCOUNT_ID", "CF_API_TOKEN"):
        if P.is_placeholder(env.get(k)):
            raise SiteError(f"{k} is not set in .env")
    npx = shutil.which("npx") or shutil.which("npx.cmd")
    if not npx:
        raise SiteError("npx (Node.js) not found")
    child = {**os.environ, "CLOUDFLARE_API_TOKEN": env["CF_API_TOKEN"],
             "CLOUDFLARE_ACCOUNT_ID": env["CF_ACCOUNT_ID"], "WRANGLER_SEND_METRICS": "false"}
    # Config file (not just CLI flags) so unknown URLs get our 404.html instead of a blank 404.
    cfg = os.path.join(os.path.dirname(os.path.abspath(out)), "wrangler.brand-site.json")
    P.atomic_write_json(cfg, {"name": WORKER_NAME, "compatibility_date": COMPAT_DATE,
                              "workers_dev": True, "preview_urls": False,
                              # keep the AK-66 custom domain attached on every deploy
                              "routes": [{"pattern": SITE_DOMAIN.split("//", 1)[1], "custom_domain": True}],
                              "assets": {"directory": os.path.abspath(out), "not_found_handling": "404-page"}})
    r = runner([npx, "--yes", "wrangler@4", "deploy", "--config", cfg], env=child, capture_output=True,
               text=True, encoding="utf-8", errors="replace", timeout=600, cwd=os.path.dirname(cfg))
    text = (r.stdout or "") + (r.stderr or "")
    if r.returncode != 0:
        tok = env["CF_API_TOKEN"]
        raise SiteError("wrangler deploy failed: " + text.replace(tok, "[REDACTED]")[-600:])
    m = re.search(r"https://[\w.-]+\.workers\.dev", text)
    return m.group(0) if m else "deployed"


def set_amazon_url(slug: str, url: str, src: str = SITE_SRC) -> None:
    if not re.fullmatch(r"https://www\.amazon\.[a-z.]+/[^\s\"'<>]+", url):
        raise SiteError("amazon url must look like https://www.amazon.<tld>/...")
    path = os.path.join(src, "books.json")
    with open(path, encoding="utf-8") as fh:
        doc = json.load(fh)
    hits = [b for b in doc["books"] if b["slug"] == slug]
    if not hits:
        raise SiteError(f"no book {slug}")
    hits[0]["amazon_url"] = url
    P.atomic_write_json(path, doc)


# ------------------------------------------------------- live book (AK-114) ---
AI_NOTE = ("Cover and page art were made with an AI image model and checked by a person before going in the book.")
PRICE_NOTE = "US list price on Amazon.com; Amazon may show a different price. Sold and shipped by Amazon."


def _book_files(root: str, slug: str) -> dict:
    """What the factory left for a book, read only: title, words, price, published cover, final art."""
    d = os.path.join(root, "out", slug)
    if not os.path.isdir(d):
        raise SiteError(f"no book folder out/{slug}")

    def rd(*parts):
        try:
            with open(os.path.join(d, *parts), encoding="utf-8") as fh:
                return fh.read()
        except OSError:
            return None
    man = {}
    try:
        man = (json.loads(rd("marketing", "manifest.json") or "{}").get("book") or {})
    except (ValueError, AttributeError):
        man = {}
    checklist = rd("handoff", "00-CHECKLIST.md") or ""

    def row(label):
        m = re.search(rf"^\|\s*{re.escape(label)}\s*\|\s*(.+?)\s*\|\s*$", checklist, re.M)
        return m.group(1).strip().strip("`*").strip() if m else None
    title = (man.get("title") or row("Title") or "").strip()
    price = row("List price (US)")
    desc = (rd("handoff", "description.txt") or "").strip()
    paras = [p.strip() for p in re.split(r"\n\s*\n", desc) if p.strip()]
    blurb = [p for p in paras if not p.startswith("- ")]
    details = [ln[2:].strip() for p in paras if p.startswith("- ") for ln in p.splitlines() if ln.startswith("- ")]
    cover = None
    try:
        cover = (json.loads(rd("factory.json") or "{}").get("checkpoints") or {}).get("cover")
    except (ValueError, AttributeError):
        cover = None
    return {"title": title, "subtitle": row("Subtitle"), "tagline": (man.get("tagline") or "").strip() or None,
            "price": price, "blurb": blurb, "details": details[:5],
            "cover": f"out/{slug}/cover/{cover}" if cover and re.fullmatch(r"[\w.-]+\.png", cover) else None,
            "art_dir": os.path.join(d, "final-art")}


def add_book(slug: str, url: str, root: str = REPO, src: str = SITE_SRC) -> str:
    """AK-114: a live book always appears on the website. If books.json already lists it, only its Amazon link
    is set. Otherwise its entry is made from the book's own files (title, subtitle, description, US list price,
    the published cover, the 4 boldest pages) and checked like every other entry; on any problem books.json is
    left exactly as it was. -> "added" | "link set"."""
    if not re.fullmatch(r"[a-z0-9-]+", slug or ""):
        raise SiteError(f"bad slug {slug!r}")
    if not re.fullmatch(r"https://www\.amazon\.[a-z.]+/[^\s\"'<>]+", url or ""):
        raise SiteError("amazon url must look like https://www.amazon.<tld>/...")
    path = os.path.join(src, "books.json")
    with open(path, encoding="utf-8") as fh:
        before = fh.read()
    doc = json.loads(before)
    if any(b.get("slug") == slug for b in doc["books"]):
        set_amazon_url(slug, url, src)
        return "link set"
    f = _book_files(root, slug)
    missing = [k for k in ("title", "subtitle", "price", "cover") if not f.get(k)] + ([] if f["blurb"] else ["description"])
    if missing:
        raise SiteError(f"{slug}: can't make its page, missing {', '.join(missing)} in out/{slug}")
    if not PRICE_RE.fullmatch(f["price"]):
        raise SiteError(f"{slug}: list price {f['price']!r} doesn't look like $9.99")
    words = " ".join([f["title"], f["subtitle"], f["tagline"] or ""] + f["blurb"] + f["details"])
    if BANNED.search(words):
        raise SiteError(f"{slug}: its description uses a word we never use (health claims); not added")
    entry = {"slug": slug, "title": f["title"], "subtitle": f["subtitle"], "blurb": f["blurb"],
             "details": f["details"] or ["8.5 x 11 in paperback", "Single-sided pages"],
             "cover": {"alt": f"Cover of {f['title']}" + (f": {f['tagline']}." if f["tagline"] else ".")},
             "samples": [], "amazon_url": url, "ai_note": AI_NOTE, "price": f["price"], "price_note": PRICE_NOTE,
             "added_by": "g6_golive at go-live (AK-114)"}
    if f["tagline"]:
        entry["tagline"] = f["tagline"]
    doc["books"].append(entry)
    P.atomic_write_json(path, doc)
    try:
        sync_cover(slug, f["cover"], src)
        pick_samples(slug, f["art_dir"], 4, src)
        load_books(src)                        # the same checks as every build: images, alt text, price
    except Exception:
        P.atomic_write_text(path, before)      # never leave a half-made entry behind
        raise
    return "added"


def verify_live(base: str, slug: str, url: str, opener=urllib.request.urlopen, tries: int = 3, wait_s: float = 20,
                sleep=None) -> str | None:
    """AK-114: fetch the book's page on the live site: HTTP 200, its Amazon link on it, and its cover image 200.
    A fresh deploy can take a moment to show, so it is tried a few times. -> None if fine, else the problem."""
    import time as _t
    sleep = sleep or _t.sleep
    page_url = f"{base}/books/{slug}/"
    why = "not checked"
    for i in range(max(1, tries)):
        if i:
            sleep(wait_s)
        try:
            with opener(urllib.request.Request(page_url, headers={"User-Agent": "kdp-brand-site-check"}), timeout=20) as r:
                status, body = r.status, r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            why = f"{page_url} answered HTTP {e.code}"
            continue
        except Exception as e:  # noqa: BLE001
            why = f"{page_url} could not be reached ({type(e).__name__})"
            continue
        if status != 200:
            why = f"{page_url} answered HTTP {status}"
            continue
        if html.escape(url) not in body and url not in body:
            why = f"{page_url} is up but has no Buy on Amazon link to {url}"
            continue
        m = re.search(rf'src="([^"]*img/{re.escape(slug)}/cover[^"]*)"', body)
        if not m:
            why = f"{page_url} is up but shows no cover"
            continue
        img = urllib.parse.urljoin(page_url, html.unescape(m.group(1)))
        try:
            with opener(urllib.request.Request(img, method="HEAD", headers={"User-Agent": "kdp-brand-site-check"}),
                        timeout=20) as r2:
                if r2.status == 200:
                    return None
                why = f"cover {img} answered HTTP {r2.status}"
        except urllib.error.HTTPError as e:
            why = f"cover {img} answered HTTP {e.code}"
        except Exception as e:  # noqa: BLE001
            why = f"cover {img} could not be reached ({type(e).__name__})"
    return why


# ----------------------------------------------------------------- state ---
def write_state(status: str, reason: str, result: str | None, base: str | None, stats: dict | None,
                honesty: str, root: str = REPO) -> None:
    outputs = [{"label": "Site source (books.json)", "path": "site/books.json", "kind": "json"}]
    if base:
        outputs.insert(0, {"label": "Live site", "path": base + "/", "kind": "url"})
        outputs.insert(1, {"label": "Pinterest RSS feed", "path": base + "/feed.xml", "kind": "url"})
    P.atomic_write_json(os.path.join(root, "data", "state", f"{AGENT_ID}.json"), {
        "agent_id": AGENT_ID, "name": "Brand Site", "group": "G6", "kind": "code",
        "status": status, "reason": reason, "ticket": TICKET,
        "last_run": P.now_iso(), "last_result": result,
        "inputs": ["site/books.json", "data/g6/post_ledger.jsonl"],
        "outputs": outputs, "metrics": stats or {},
        "quality": {"checked_by": AGENT_ID, "score": None,
                    "note": "self-check: pages, alt text, no medical wording, no early buy link, feed links on site"},
        "honesty": honesty})


def main(argv=None) -> int:
    for st in (sys.stdout, sys.stderr):      # AK-180: wrangler prints emoji; a cp1252 pipe hid its real error
        try:
            st.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("cmd", choices=["build", "check", "deploy", "set-amazon-url", "add-book", "verify-book", "status",
                                    "free-page", "sync-cover", "pick-samples"])
    ap.add_argument("args", nargs="*")
    ap.add_argument("--out", default=os.path.join(REPO, "out", "site"))
    ap.add_argument("--base", help="override the site URL (e.g. for a local preview)")
    ap.add_argument("--no-state", action="store_true")
    ap.add_argument("--root", default=REPO, help="checkout whose data/ and out/ supply post media (a worktree has none)")
    a = ap.parse_args(argv)
    env = load_env()
    try:
        if a.cmd == "set-amazon-url":
            set_amazon_url(*a.args)
            print(f"amazon_url set for {a.args[0]}; run deploy to publish it")
            return 0
        if a.cmd == "add-book":       # AK-114: add-book <slug> <amazon url>; a live book always gets its page
            if len(a.args) != 2:
                raise SiteError("usage: add-book <slug> <amazon url>")
            print(f"{add_book(a.args[0], a.args[1], root=a.root)}: {a.args[0]}; run deploy to publish it")
            return 0
        if a.cmd == "verify-book":    # AK-114: verify-book <slug> <amazon url>: a real fetch of the live page
            if len(a.args) != 2:
                raise SiteError("usage: verify-book <slug> <amazon url>")
            why = verify_live(a.base or site_base(env), a.args[0], a.args[1])
            print("live: OK" if not why else f"not live yet: {why}")
            return 0 if not why else 3
        if a.cmd == "free-page":      # free-page <slug> <art.png> ["what the page shows"]
            if len(a.args) < 2:
                raise SiteError('usage: free-page <slug> <art.png> ["what the page shows"]')
            fp = make_free_page(a.args[0], a.args[1], a.args[2] if len(a.args) > 2 else "")
            print(f"free page made: {fp['pdf']}; run deploy to publish it")
            return 0
        if a.cmd == "sync-cover":     # sync-cover <slug> <out/<slug>/cover/published.png>
            if len(a.args) != 2:
                raise SiteError("usage: sync-cover <slug> <published cover png, repo-relative>")
            c = sync_cover(*a.args)
            print(f"cover synced from {c['source']}; run deploy to publish it")
            return 0
        if a.cmd == "pick-samples":   # pick-samples <slug> <final-art folder> [n]
            if len(a.args) not in (2, 3):
                raise SiteError("usage: pick-samples <slug> <final-art folder> [n]")
            got = pick_samples(a.args[0], a.args[1], int(a.args[2]) if len(a.args) == 3 else 4)
            print("samples:", ", ".join(f"{s['src']} ({s['stroke']})" for s in got))
            return 0
        base = a.base or site_base(env)
        if a.cmd == "status":
            print(f"site: {base}/  feed: {base}/feed.xml")
            return 0
        if a.cmd in ("build", "deploy"):
            print("built:", build(a.out, base, env, root=a.root))
        probs = check(a.out, base, env)
        if probs:
            print("CHECK FAILED:\n  " + "\n  ".join(probs))
            if not a.no_state:
                write_state("PARTLY BUILT", "site check failed", "FAILED", None, None, "live")
            return 3
        print("check: OK")
        if a.cmd == "deploy":
            url = deploy(a.out, env)
            print("deployed:", url)
            if not a.no_state:
                write_state("LIVE", "brand site and Pinterest feed are live", "OK", base,
                            {"pages": 8, "rss_items": len(ET.parse(os.path.join(a.out, "feed.xml"))
                                                          .getroot().findall("./channel/item"))}, "live")
    except (SiteError, P.PublishError) as e:
        print(f"{a.cmd}: {e}")
        if not a.no_state:
            why = ("waiting for the owner: the Cloudflare token needs Workers Scripts: Edit (see Needs you)"
                   if "token" in str(e) or "No access" in str(e) else str(e)[:160])
            write_state("WAITING", why, "FAILED", None, None, "live")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
