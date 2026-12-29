#!/usr/bin/env python3
"""G6 Content Writer (AK-36): turns the creative brief into per-platform copy.

Input   the Creative Director's brief (g6.creative_brief/v1), the asset
        manifest from tools/marketing_assets.py and the book's concept JSON.
Output  posts.json: one g6.post_copy/v1 record per post, each carrying the
        `angle` and `hook_id` the Performance Reader (AK-38) scores, plus
        posts.md, a review sheet for the owner.

The writer decides HOW to say it on each platform, never WHAT angle: it does
not change the director's angle or hook, because that would break scoring.
A post that fails a check is marked "blocked" with the reason, never fixed
silently and never dropped.

Checks on every post (all must pass):
  * no health/medical claims (marketing_assets.medical_claims, reused, plus
    a few extra phrasings), no competitor names, no unprovable claims
    (best-seller, award, hand-drawn: the art is AI-assisted)
  * platform limits: Pinterest title 100 / description 800 / alt 500;
    TikTok caption 2200 (the API limit) and <= 4 hashtags (AK-72: stacks read as a bot); Instagram caption
    2200, <= 4 hashtags, hook inside the first 125 characters; YouTube title
    100, description 5000, <= 3 hashtags
  * TikTok: the word "Amazon" appears nowhere (no overlays, no "available on
    Amazon"), and the commercial-content disclosure is set to "your_brand"
  * no unfilled {placeholders}
  * distinct: no repeated title or hook within a platform, and Pinterest
    descriptions must differ (word-set Jaccard < 0.6) because Pinterest treats
    duplicate content as spam

Usage:
  python tools/agents/g6_content_writer.py --brief <brief.json>
      --manifest <manifest.json> --concept <concept.json> --out-dir <dir>
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import re
import string
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import g6_copy_common as C  # noqa: E402
import g6_creative_intel as I  # noqa: E402  AK-131: the same novelty check Creative Intel scores with
import owner_answers as fa  # noqa: E402  AK-52

AGENT_ID = "g6_content_writer"

LIMITS = {
    # text limits must equal g6_coordinator.RULES (the route's real limits); a test keeps them equal (AK-107)
    "pinterest": {"title": 100, "text": 490, "alt_text": 500, "hashtags": 0},   # Buffer refuses > 500
    "tiktok": {"text": 2200, "hashtags": 4, "on_screen_text": 60},
    "instagram": {"text": 2150, "hashtags": 4, "alt_text": 500, "first_line": 125},
    "youtube_shorts": {"title": 100, "text": 4900, "hashtags": 3},
}
try:  # AK-201: the platform limits live in config/brand_rules.yaml (platforms); the dict above is the fallback
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    import brand_rules as _BR
    LIMITS = {k: dict(v) for k, v in (_BR.platform_limits() or LIMITS).items() if k in LIMITS} or LIMITS
except Exception:  # noqa: BLE001
    pass
PIN_JACCARD_MAX = 0.6
# AK-131: a first draft must already pass the checks it meets later. Creative Intel blocks a same-
# platform post with the same hook, the same asset or text >= 0.8 alike, and the reviewer sends back
# text >= 0.8 alike; the Writer aims under DISTINCT_MAX so a small rewrite can't tip it over.
DISTINCT_MAX = 0.7
VARIANTS = 6               # how many wordings the Writer tries before it reports a repeat
CTA = {"tiktok": ["Search {brand} to find the book.", "Find the book: search {brand}.",
                  "The book is by {brand}; search the name.", "Look up {brand} for the book."],
       "instagram": ["Link in profile.", "The book is linked in our profile.",
                     "Find the book through the link in our profile.", "Book link: our profile."],
       "youtube_shorts": ["{title}: link on our channel page.", "Find {title} through our channel page.",
                          "{title} is linked on our channel page.", "The book, {title}, is on our channel page."]}
PIN_CTAS = ["Save this for your next cosy evening.", "Save it for a slow weekend.",
            "Tap through to see the whole book.", "Save the idea for later."]
# AK-102: the plain phrases people search (YouTube Data API pull, 15 Nov: "color with me" 25 of 25
# top videos over 1M views, "coloring asmr" 24, "satisfying coloring" 24, "cozy coloring" 18, "bold
# and easy coloring book" 1). Titles, captions and pin titles lead with one; written in UK spelling
# and respelled for US books. "Bold and easy" stays, but second.
PLAIN_VIDEO = ["Colour with me", "Colouring ASMR", "Satisfying colouring", "Cosy colouring"]
PLAIN_PIN = ["Cosy colouring", "Satisfying colouring", "Colour with me", "Colouring book"]
PLAIN_RE = re.compile(r"^(colou?r with me|colou?ring asmr|satisfying colou?ring|co[sz]y colou?ring|"
                      r"colou?ring book)\b", re.I)
BRAND = "Kettle & Crayon"
# AK-139: niche-neutral. "cottagecore" used to be here for every book, so Toadstool Hollow's posts
# carried #cottagecore and a rewrite then called it "a cottagecore adult coloring book" (held by the
# book-facts check). A book's own niche tags come from its brief (profile hashtags) per slot.
BASE_TAGS = {"tiktok": ["colorwithme", "coloringbook", "adultcoloring"],
             "instagram": ["adultcoloring", "coloringbook", "coloringpage"],
             "youtube_shorts": ["coloring", "coloringbook"]}

US = {"colour": "color", "colours": "colors", "coloured": "colored", "colouring": "coloring",
      "colourers": "colorers", "cosy": "cozy", "cosiest": "coziest", "cosiness": "coziness",
      "favourite": "favorite"}


def respell(text: str, spelling: str) -> str:
    if spelling != "us":
        return text

    def sub(m):
        w = m.group(0)
        r = US[w.lower()]
        return r.capitalize() if w[0].isupper() else r
    return re.sub(r"\b(" + "|".join(US) + r")\b", sub, text, flags=re.I)


def design_count(concept: dict) -> str:
    if concept.get("design_count"):
        return str(concept["design_count"])
    blob = f"{concept.get('subtitle', '')} {concept.get('description', '')}"
    m = re.search(r"\b(\d{2,3})\s+(?:original\s+)?(?:\w+\s+)?(?:designs|scenes)\b", blob, re.I)
    return m.group(1) if m else "plenty of"


def fill(template: str, v: dict) -> str:
    """Fill {placeholders}; unknown ones are left visible so a check catches them."""
    out = []
    for lit, field, _, _ in string.Formatter().parse(template):
        out.append(lit)
        if field is not None:
            out.append(str(v[field]) if field in v else "{" + field + "}")
    s = "".join(out)
    return s[0].upper() + s[1:] if s else s


def sentence(s: str) -> str:
    s = s.strip()
    return s if s.endswith(("?", "!", ".")) else s + "."


def tags(ht: list[str], n: int) -> list[str]:
    seen, out = set(), []
    for t in ht:
        t = re.sub(r"[^a-z0-9]", "", t.lower())
        if t and t not in seen:
            seen.add(t)
            out.append(t)
    return out[:n]


def title_case(s: str) -> str:
    return " ".join(w if w.isupper() else w.capitalize() for w in s.split())


# ----------------------------------------------------------- per platform --
AI_LABEL = "AI-animated; the last frame is the real page from the book."


def book_phrase(concept: dict) -> str:
    """What the book IS, for "<title> is a ...". Only the concept's own niche line is used.

    AK-72: this used to rotate through the KDP backend keywords. Those are search strings for
    side themes ("herb garden coloring book", "canning and preserving coloring book"), so three
    approved week-1 pins called a cottage-kitchen book a herb garden book. A keyword says what
    people search for, never what the book is.
    """
    nk = concept.get("niche_keyword") if isinstance(concept, dict) else None
    nk = re.sub(r"\s+", " ", nk).strip().lower() if isinstance(nk, str) else ""
    if re.fullmatch(r"[a-z][a-z ,&'-]{2,60}colou?ring book( for [a-z ]{3,30})?", nk):
        return nk
    return "coloring book for adults"


def a_or_an(phrase: str) -> str:
    return "an" if phrase[:1].lower() in "aeiou" else "a"


def plain_phrase(plat: str, asset: dict, i: int) -> str:
    """The plain search phrase this post leads with (AK-102). ASMR only when the clip has sound."""
    if plat == "pinterest" and not str(asset.get("type", "")).startswith("video_"):
        return PLAIN_PIN[i % len(PLAIN_PIN)]
    opts = [p for p in PLAIN_VIDEO if "ASMR" not in p or asset.get("has_audio", True) is not False]
    return opts[i % len(opts)]


def trend_phrase(slot: dict, plat: str, asset: dict, i: int) -> str | None:
    """AK-100: lead with one of this week's top-ranked plain phrases (Trend Scout), only from the same
    plain-phrase set as plain_phrase(), and ASMR only on a video with sound. None = AK-102 rotation."""
    video = str(asset.get("type", "")).startswith("video_")
    ok = [p for p in slot.get("trend_phrases") or [] if isinstance(p, str) and PLAIN_RE.match(p)
          and ("asmr" not in p.lower() or (video and asset.get("has_audio", True) is not False))][:3]
    return (ok[i % len(ok)][:1].upper() + ok[i % len(ok)][1:]) if ok else None


def text_len(s: str) -> int:
    """Same count as g6_coordinator.text_len: UTF-16 code units, as a JavaScript composer (Buffer) counts."""
    return len(str(s).encode("utf-16-le")) // 2


def fit_text(parts: list[str], limit: int, keep: str = "") -> str:
    """AK-107: the longest text from `parts`, in order of importance (hook first), that fits `limit`
    characters with `keep` (e.g. the AI label) always at the end. Whole sentences only; if even the
    first does not fit, it is cut at a word boundary with an ellipsis."""
    tail = (" " + keep) if keep else ""
    n = text_len
    room = limit - n(tail)
    out = ""
    for p in parts:
        cand = f"{out} {p}".strip()
        if n(cand) <= room:
            out = cand
    if not out and parts:
        cut = parts[0]
        while cut and n(cut) > room - 1:
            cut = cut[:-1]
        out = (cut.rsplit(" ", 1)[0] if " " in cut else cut).rstrip(" ,;:") + "…"
    res = (out + tail).strip()
    while n(res) > limit:
        res = res[:-1]
    return res


def write_post(slot: dict, asset: dict, concept: dict, spelling: str, i: int, off: int = 0) -> dict:
    """One draft. `off` picks another wording (search phrase, call to action) for the same slot,
    used when the first wording repeats an earlier post (AK-131); off=0 is the usual draft."""
    title = concept.get("title") or "this book"
    v = {"title": title, "colour": "colour", "colours": "colours", "coloured": "coloured",
         "colouring": "colouring", "scene": slot.get("scene", "a slow evening"),
         "designs": design_count(concept)}
    hook = fill(slot["hook_template"], v)
    bodies = [slot["body_template"]] + [x for x in (slot.get("body_alternates") or []) if isinstance(x, str) and x]
    body = fill(bodies[off % len(bodies)], v)       # AK-131: another wording uses the angle's other body
    plat = slot["platform"]
    copy: dict = {"title": None, "text": "", "hashtags": [], "alt_text": asset.get("alt_text"),
                  "on_screen_text": None, "board": None, "link": None}
    extra: dict = {}
    phrase = trend_phrase(slot, plat, asset, i + off) or plain_phrase(plat, asset, i + off)
    if copy["alt_text"] and not PLAIN_RE.match(copy["alt_text"]):
        copy["alt_text"] = f"{phrase}: {copy['alt_text'][0].lower()}{copy['alt_text'][1:]}"
        cap = LIMITS[plat].get("alt_text")
        if cap and len(copy["alt_text"]) > cap:       # the phrase must not push alt text over its limit
            copy["alt_text"] = copy["alt_text"][:cap - 1].rsplit(" ", 1)[0].rstrip(" ,;:") + "…"

    if plat == "pinterest":
        kw = slot.get("pin_keyword") or ""
        book_kw = book_phrase(concept)
        t = f"{phrase}: {hook}"          # AK-102: the plain phrase in the first 40 characters
        if len(t) > LIMITS["pinterest"]["title"]:
            t = f"{phrase} | {title}"
        copy["title"] = t
        # AK-107 order of importance for the 490-character fit; AK-102: the secondary search keyword
        # (e.g. "bold and easy coloring book") goes last, so it is the first thing dropped
        pin_parts = [sentence(hook), sentence(body), f"{title} is {a_or_an(book_kw)} {book_kw}.",
                     PIN_CTAS[(i + off) % len(PIN_CTAS)]] + ([f"{kw[0].upper()}{kw[1:]}."] if kw else [])
        copy["text"] = " ".join(pin_parts)
        copy["board"] = slot.get("board")
        extra["link_note"] = "publisher sets the landing-page URL (AK-15: free Cloudflare site)"
    elif plat == "tiktok":
        copy["hashtags"] = tags(slot.get("hashtags", []) + BASE_TAGS["tiktok"], LIMITS["tiktok"]["hashtags"])
        # AK-102: TikTok may not show a general account's profile link, so the ask is the brand name
        copy["text"] = (f"{phrase}: {sentence(hook)}\n\n{sentence(body)}\n\n{cta('tiktok', off, title)}\n"
                        + " ".join("#" + t for t in copy["hashtags"]))
        extra["commercial_disclosure"] = "your_brand"
    elif plat == "instagram":
        copy["hashtags"] = tags(slot.get("hashtags", []) + BASE_TAGS["instagram"], LIMITS["instagram"]["hashtags"])
        copy["text"] = (f"{phrase}: {sentence(hook)}\n\n{sentence(body)}\n\n{cta('instagram', off, title)}\n\n"
                        + " ".join("#" + t for t in copy["hashtags"]))
    elif plat == "youtube_shorts":
        copy["hashtags"] = tags(slot.get("hashtags", []) + BASE_TAGS["youtube_shorts"], 3)
        t = f"{phrase} | {hook.rstrip('.')}"
        copy["title"] = t if len(t) <= 100 else phrase
        copy["text"] = (f"{sentence(hook)} {sentence(body)}\n\n{cta('youtube_shorts', off, title)}\n\n"
                        + " ".join("#" + t for t in copy["hashtags"]))
    else:
        raise ValueError(f"unknown platform {plat!r}")

    # AK-102: every video carries a short on-screen line (the hook, or the plain phrase and the
    # page's topic when the hook is too long), never a cut-off sentence: TikTok asks for the topic
    # on screen, and g6_video_finish.py sends back anything empty or over 60 characters.
    if str(asset.get("type", "")).startswith("video_"):
        subj = slot.get("page_subject")
        cands = [hook, f"{phrase}: {subj[0].lower()}{subj[1:]}" if subj else "", phrase]
        copy["on_screen_text"] = next(c for c in cands if c and len(c) <= 60)

    # AK-72 S5: an AI-generated clip always says so in its own words, on every platform. The
    # reviewer's feels-human gate blocks an AI clip whose text doesn't.
    if asset.get("ai_label_needed"):
        label = AI_LABEL
        if AI_LABEL.split(";")[0].lower() not in (copy["text"] or "").lower():
            if plat == "pinterest":
                copy["text"] = f"{copy['text'].rstrip()} {label}"
            else:
                body_, sep, tags_ = copy["text"].rpartition("\n#") if "\n#" in copy["text"] else (copy["text"], "", "")
                copy["text"] = f"{body_.rstrip()}\n\n{label}" + (f"\n#{tags_}" if sep else "")
        extra["ai_generated"] = True

    for k in ("title", "text", "on_screen_text", "alt_text"):
        if copy.get(k):
            copy[k] = respell(copy[k], spelling)
    if plat == "pinterest":     # AK-107: Buffer refuses Pinterest text over 500 chars; never draft one too long
        label = AI_LABEL if asset.get("ai_label_needed") else ""
        copy["text"] = fit_text([respell(x, spelling) for x in pin_parts], LIMITS["pinterest"]["text"],
                                respell(label, spelling) if label else "") \
            if text_len(copy["text"]) > LIMITS["pinterest"]["text"] else copy["text"]
    hook = respell(hook, spelling)
    return {
        "schema": C.POST_COPY_SCHEMA, "post_id": slot["slot_id"],
        "book_id": None, "platform": plat, "date": slot["date"],
        "asset_variant_id": slot["asset_variant_id"], "asset_path": asset.get("path"),
        "angle": slot["angle"], "angle_version": slot.get("angle_version"),
        "hook_id": slot["hook_id"], "hook_type": slot.get("hook_type"),
        "hook": hook, "season": slot.get("season"), "copy": copy, **extra,
        "trend": slot.get("trend"), "trend_source": slot.get("trend_source"),   # AK-100: which trend it followed
        "status": "draft", "checks": {},
    }


def cta(plat: str, off: int, title: str) -> str:
    opts = CTA[plat]
    return opts[off % len(opts)].format(brand=BRAND, title=title)


def feed_history(root: str, now=None, skip_ids: set | None = None) -> list[dict]:
    """AK-131: what Creative Intel and the reviewer compare a new draft with: the Coordinator ledger's
    recent posts plus every book's current drafts (posts.json with the AI writer's rewrites; never a
    withdrawn draft), minus the posts being written now (skip_ids). A damaged file is skipped."""
    skip = skip_ids or set()
    now = now or I.now_utc()
    try:
        hist = {h.get("post_id"): h for h in I.ledger_history(root, now) if h.get("post_id") not in skip}
    except Exception:  # noqa: BLE001 - a broken ledger must not stop the drafts; the checks run later
        hist = {}
    out_dir = os.path.join(root, "out")
    for slug in (sorted(os.listdir(out_dir)) if os.path.isdir(out_dir) else []):
        pdir = os.path.join(out_dir, slug, "marketing", "posts")
        if not os.path.isfile(os.path.join(pdir, "posts.json")):
            continue
        doc, err = C.load_json(os.path.join(pdir, "posts.json"), "posts")
        if err or not isinstance(doc, (dict, list)):
            continue
        cur = I.current_words(doc, os.path.join(pdir, "revisions.json"))
        for p in (cur.get("posts") if isinstance(cur, dict) else cur) or []:
            if isinstance(p, dict) and p.get("post_id") and p["post_id"] not in skip:
                hist[p["post_id"]] = p        # the draft's current words beat the ledger's copy
    return list(hist.values())


def distinct_draft(slot: dict, asset: dict, concept: dict, spelling: str, i: int,
                   history: list[dict]) -> tuple[dict, list[str]]:
    """AK-131: the first wording that Creative Intel's own novelty check (same hook, same asset, or
    text >= 0.8 alike on the platform) would not block, and that stays under DISTINCT_MAX alike to
    every earlier post on the platform. -> (post, problems). The problems name the repeat when no
    wording clears it: a repeated hook or asset is the Director's to change, not the Writer's."""
    same = [h for h in history if isinstance(h, dict) and h.get("platform") == slot["platform"]]
    best, best_key, best_notes = None, None, []
    for off in range(VARIANTS):
        p = write_post(slot, asset, concept, spelling, i, off)
        _, notes, dup = I.novelty(p, same)
        alike = max([jaccard(p["copy"]["text"], str((h.get("copy") or {}).get("text") or h.get("text") or ""))
                     for h in same if h.get("post_id") != p["post_id"]] or [0.0])
        key = (dup, alike >= DISTINCT_MAX, alike)
        if best_key is None or key < best_key:
            best, best_key, best_notes = p, key, notes
        if not dup and alike < DISTINCT_MAX:
            break
    probs = [f"repeats an earlier {slot['platform']} post: " + "; ".join(best_notes[:2])] if best_key[0] else []
    return best, probs


def find_slot(book: dict, post_id: str) -> dict | None:
    """AK-138: the Creative Director's slot a draft was written from (any brief of the book)."""
    # the posts folder: golive's books carry file paths, the AI stage's carry the posts list itself
    pdir = (os.path.dirname(book["revisions"]) if book.get("revisions")
            else os.path.join(book.get("base") or "", "posts"))
    files = sorted(glob.glob(os.path.join(pdir, "brief*.json")))
    files.append(os.path.join(os.path.dirname(os.path.dirname(pdir)), "g6-brief.json"))
    for f in files:
        doc, err = C.load_json(f, "brief") if os.path.isfile(f) else (None, "missing")
        for s in ((doc or {}).get("slots") or []) if isinstance(doc, dict) and not err else []:
            if isinstance(s, dict) and s.get("slot_id") == post_id:
                return s
    return None


CANNOT = "cannot draft: "     # AK-138: a broken book, not a wording problem (the post is kept, not withdrawn)


def fresh_words(book: dict, post: dict, feed: list[dict], check=None) -> tuple[dict | None, list[str]]:
    """AK-138: the template writer's fresh draft for one held post, under the CURRENT rules, for when
    the AI writer is limited or has failed twice. Tries the slot's own hook first, then the angle's
    other hooks and scenes, each in every wording, and keeps the first that passes check_post, the
    novelty check against `feed` and `check` (the AI stage's full text gate). Same picture, same day,
    same angle: only the words change. -> (answer in the AI writer's shape, None) or (None, problems)."""
    import g6_creative_director as D          # local: the Director imports this module lazily too
    base = book.get("base") or os.path.dirname(book.get("manifest") or "")
    man, err = C.load_json(book.get("manifest") or os.path.join(base, "manifest.json"), "manifest")
    concept, err2 = C.load_json(os.path.join(os.path.dirname(base), "concept.json"), "concept")
    if err or err2 or not isinstance(man, dict) or not isinstance(concept, dict):
        return None, [CANNOT + (err or err2 or "manifest or concept unreadable")]
    asset = next((a for a in man.get("assets") or [] if isinstance(a, dict)
                  and a.get("variant_id") == post.get("asset_variant_id")), None)
    if asset is None:
        return None, [CANNOT + "asset not in manifest"]
    plat, angle = post.get("platform"), post.get("angle")
    if plat not in LIMITS:
        return None, [CANNOT + f"unknown platform {plat!r}"]
    lib = D.ANGLES.get(angle) or {}
    slot = find_slot(book, post.get("post_id")) or {}
    season = slot.get("season") or post.get("season") or "winter"
    profile = I.niche_profile(concept)
    nv = D.niche_values(profile, 0)
    subj = slot.get("page_subject")
    if subj:
        nv.update(Subject=subj, subject=subj[0].lower() + subj[1:])
    if slot.get("page_detail"):   # AK-208: spot_the_detail; without it a {detail} hook stays unfilled and is blocked
        nv["detail"] = slot["page_detail"]
    bodies = [D.niche_fill(b, nv) for b in lib.get("bodies") or []]
    base_slot = {"slot_id": post["post_id"], "date": post.get("date"), "platform": plat,
                 "asset_variant_id": post.get("asset_variant_id"), "angle": angle,
                 "angle_version": post.get("angle_version"), "season": season,
                 "body_template": slot.get("body_template") or (bodies[0] if bodies else "{title}."),
                 "body_alternates": (slot.get("body_alternates") or []) + bodies[1:],
                 "pin_keyword": slot.get("pin_keyword") or (lib.get("pin_keywords") or [""])[0],
                 "board": slot.get("board"), "hashtags": slot.get("hashtags") or lib.get("hashtags") or [],
                 "page_subject": subj, "trend_phrases": slot.get("trend_phrases"), "trend": slot.get("trend")}
    hooks = []
    if slot.get("hook_template"):
        hooks.append((slot.get("hook_id"), slot.get("hook_type"), slot["hook_template"]))
    hooks += [(h[0], h[1], D.niche_fill(h[2], nv)) for h in lib.get("hooks") or [] if h[0] != slot.get("hook_id")]
    if not hooks:
        return None, [CANNOT + f"no brief slot and no hook library for angle {angle!r}"]
    scenes = [slot["scene"]] if slot.get("scene") else []
    scenes += [s for s in D.SEASON_SCENES.get(season, D.SEASON_SCENES["winter"]) if s not in scenes]
    # a picture used before is the Director's to change, not the words' (as in the AI stage's gate)
    others = [dict(h, asset_variant_id=None) for h in feed
              if isinstance(h, dict) and h.get("post_id") != post.get("post_id")]
    spelling = (man.get("book") or {}).get("spelling", "us")
    last = ["no hook of this angle"]
    for hid, htype, tmpl in hooks:
        for scene in (scenes if "{scene}" in tmpl else scenes[:1] or ["a slow evening"]):
            s = dict(base_slot, hook_id=hid, hook_type=htype, hook_template=tmpl, scene=scene)
            p, repeat = distinct_draft(s, asset, concept, spelling, 0, others)
            prob, _ = check_post(p)
            c = p["copy"]
            ans = {"what_i_see": f"template draft for {asset.get('alt_text') or subj or 'this page'}"[:600],
                   "hook": p["hook"], "title": c.get("title"), "text": c.get("text") or "",
                   "hashtags": list(c.get("hashtags") or []), "alt_text": c.get("alt_text") or "",
                   "on_screen_text": c.get("on_screen_text"),
                   "changes": [f"AK-138 template redraft: hook {hid}" + (f", scene '{scene}'" if "{scene}" in tmpl else "")]}
            prob += repeat + (list(check(ans)) if check else [])
            if not prob:
                return ans, []
            last = prob
    return None, last[:4]


# ---------------------------------------------------------------- checks ---
def check_post(p: dict) -> tuple[list[str], list[str]]:
    problems, warnings = [], []
    c, plat, lim = p["copy"], p["platform"], LIMITS[p["platform"]]
    fields = {k: c.get(k) or "" for k in ("title", "text", "on_screen_text", "alt_text")}
    blob = " \n".join(fields.values())
    try:
        bad = C.medical_claims(blob)
        if bad:
            problems.append(f"health/medical wording {sorted(set(bad))}")
    except C.GuardUnavailable as e:
        problems.append(f"health-claim guard unavailable, refusing to pass copy: {e}")
    for name, pats in (("competitor name", C.COMPETITORS), ("unprovable claim", C.UNVERIFIABLE)):
        hits = C.pattern_hits(pats, blob)
        if hits:
            problems.append(f"{name} {sorted(set(hits))}")
    if re.search(r"\{[a-z_]+\}", blob):
        problems.append("unfilled placeholder")
    for k in ("title", "text", "alt_text", "on_screen_text"):
        if k in lim and len(fields[k]) > lim[k]:
            problems.append(f"{k} {len(fields[k])} chars > {lim[k]}")
    # count tags written in the text and in the list together (Buffer: <= 5 on TikTok)
    all_tags = {t.lower() for t in re.findall(r"#(\w+)", fields["text"])} | \
               {t.lower() for t in (c.get("hashtags") or [])}
    if len(all_tags) > lim["hashtags"]:
        problems.append(f"{len(all_tags)} hashtags > {lim['hashtags']}")
    if not fields["text"].strip():
        problems.append("empty text")
    if plat in ("pinterest", "youtube_shorts") and not fields["title"].strip():
        problems.append("empty title")
    if plat == "tiktok":
        if re.search(r"amazon|amzn", blob, re.I):
            problems.append("TikTok copy mentions Amazon (no 'available on Amazon' / logo overlays)")
        if p.get("commercial_disclosure") != "your_brand":
            problems.append("TikTok commercial-content disclosure not set to your_brand")
    if plat == "instagram":
        first = fields["text"].split("\n", 1)[0]
        if len(first) > lim["first_line"]:
            warnings.append(f"hook line {len(first)} chars: cut off before 'more'")
    # AK-102: titles (Pinterest, YouTube) and captions (TikTok, Instagram) lead with a plain phrase
    lead = fields["title"] if plat in ("pinterest", "youtube_shorts") else fields["text"]
    if not PLAIN_RE.match(lead.strip()):
        problems.append("does not lead with a plain search phrase (color with me, coloring asmr, "
                        "satisfying coloring, cozy coloring)")
    if plat == "pinterest" and fields["alt_text"] and not PLAIN_RE.match(fields["alt_text"].strip()):
        problems.append("Pinterest alt text does not carry the plain search phrase")
    if plat == "tiktok" and re.search(r"link in (bio|profile)", fields["text"], re.I):
        problems.append("TikTok copy points at a profile link a general account may not show")
    if plat == "pinterest" and len(fields["title"]) > 40:
        warnings.append("Pinterest shows ~40 title chars in feed; keyword is front-loaded")
    if plat == "youtube_shorts" and len(fields["title"]) > 60:
        warnings.append("Shorts title over ~60 chars is truncated in the feed")
    if plat in ("pinterest", "instagram") and not fields["alt_text"]:
        warnings.append("no alt text")
    return problems, warnings


def words(s: str) -> set:
    return set(re.findall(r"[a-z']+", s.lower()))


def jaccard(a: str, b: str) -> float:
    A, B = words(a), words(b)
    return len(A & B) / len(A | B) if A | B else 1.0


def words_repeat(problem) -> bool:
    """AK-202: "repeats an earlier <platform> post: same hook as X; text overlaps 0.60 ..." (words only)."""
    s = str(problem)
    if not s.startswith("repeats an earlier"):
        return False
    parts = [x.strip() for x in s.split(":", 1)[1].split(";") if x.strip()] if ":" in s else []
    return bool(parts) and all(x.startswith(("same hook", "text ")) for x in parts)


def check_distinct(posts: list[dict]) -> dict:
    """post_id -> problems, for repeats within one platform."""
    out: dict = {}
    by_plat: dict = {}
    for p in posts:
        by_plat.setdefault(p["platform"], []).append(p)
    for plat, ps in by_plat.items():
        seen_title, seen_hook, seen_asset = {}, {}, {}
        for p in ps:
            t = (p["copy"].get("title") or "").strip().lower()
            h = p["hook"].strip().lower()
            for key, seen, label in ((t, seen_title, "title"), (h, seen_hook, "hook"),
                                     (p["asset_variant_id"], seen_asset, "asset")):
                if key and key in seen:
                    out.setdefault(p["post_id"], []).append(
                        f"same {label} as {seen[key]} on {plat}")
                elif key:
                    seen[key] = p["post_id"]
        if plat == "pinterest":
            for i, a in enumerate(ps):
                for b in ps[:i]:
                    j = jaccard(a["copy"]["text"], b["copy"]["text"])
                    if j >= PIN_JACCARD_MAX:
                        out.setdefault(a["post_id"], []).append(
                            f"description {j:.2f} similar to {b['post_id']} (max {PIN_JACCARD_MAX})")
    return out


def validate_brief(b) -> list[str]:
    if not isinstance(b, dict):
        return ["brief is not a JSON object"]
    if b.get("schema") != C.BRIEF_SCHEMA:
        return [f"brief schema {b.get('schema')!r}, want {C.BRIEF_SCHEMA}"]
    slots = b.get("slots")
    if not isinstance(slots, list) or not slots:
        return ["brief has no slots"]
    errs = []
    need = ("slot_id", "platform", "date", "asset_variant_id", "angle", "hook_id",
            "hook_template", "body_template")
    for i, s in enumerate(slots):
        if not isinstance(s, dict):
            errs.append(f"slot {i} is not an object")
            continue
        miss = [k for k in need if not s.get(k)]
        if miss:
            errs.append(f"slot {i} missing {miss}")
        elif s["platform"] not in C.PLATFORMS:
            errs.append(f"slot {i} unknown platform {s['platform']!r}")
    return errs


# ------------------------------------------------------------ review sheet --
def review_md(posts: list[dict], title: str, honesty: str) -> str:
    L = [f"# {title}: draft posts for review", "",
         f"{len(posts)} drafts, {sum(p['status'] == 'blocked' for p in posts)} blocked. "
         f"Data: **{honesty}**. Nothing here has been posted.", ""]
    for p in posts:
        c = p["copy"]
        L += [f"## {p['date']} · {p['platform']} · {p['status'].upper()}",
              f"`{p['post_id']}`  angle **{p['angle']}** · hook `{p['hook_id']}` "
              f"({p['hook_type']}) · asset `{p['asset_path']}`", ""]
        if c.get("title"):
            L.append(f"**Title:** {c['title']}  ")
        if c.get("board"):
            L.append(f"**Board:** {c['board']}  ")
        if c.get("on_screen_text"):
            L.append(f"**On-screen text:** {c['on_screen_text']}  ")
        if p.get("commercial_disclosure"):
            L.append(f"**TikTok disclosure:** {p['commercial_disclosure']}  ")
        L += ["", "```text", c["text"], "```"]
        for prob in p["checks"].get("problems", []):
            L.append(f"- BLOCKED: {prob}")
        for w in p["checks"].get("warnings", []):
            L.append(f"- note: {w}")
        L.append("")
    return "\n".join(L)


WEEK_NEED = "g6_content_writer-approve-week-1"


def write_needs_settled(root: str, needs_dir: str, items: list) -> list:
    """Write this agent's asks after acting on the owner's answers (AK-52). The AI stage's own asks
    (ids 'g6_content_writer-ai-*', AK-60) are kept: that stage settles them itself."""
    keep, acted = fa.settle(root, AGENT_ID, items)
    fa.record(root, acted)
    try:
        with open(os.path.join(needs_dir, f"{AGENT_ID}.json"), encoding="utf-8") as f:
            ai_items = [i for i in json.load(f) if isinstance(i, dict)
                        and str(i.get("id", "")).startswith(f"{AGENT_ID}-ai-")]
    except (OSError, ValueError, TypeError):
        ai_items = []
    C.write_needs(needs_dir, AGENT_ID, keep + ai_items)
    return keep


def reviews(root: str, posts: list[dict]) -> dict:
    """AK-51 gallery answers ('[post_id] Approved' / '[post_id] Change: ...') onto each post.
    A post she asked to change is marked so the Coordinator never publishes it as is.
    Answers for post ids not in this batch are ignored (the gallery only offers real posts)."""
    rv = fa.post_reviews(fa.load(root)["rows"], WEEK_NEED)
    week = "*" in rv
    approved, change_list = 0, []
    for p in posts:
        r = rv.get(p["post_id"])
        if r and r.get("stop"):     # AK-57 veto: held, but not a rewrite request
            p["review"] = {"verdict": "stopped", "at": r["at"]}
        elif r and not r["ok"]:
            p["review"] = {"verdict": "change", "text": r["text"], "at": r["at"]}
            change_list.append({"post_id": p["post_id"], "text": r["text"][:300]})
        elif (r and r["ok"]) or week:
            p["review"] = {"verdict": "approved", "at": (r or rv["*"])["at"]}
            approved += 1
        else:
            p["review"] = None
    return {"approved": approved, "changes": len(change_list), "change_list": change_list, "week": week}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--brief", required=True)
    ap.add_argument("--manifest", required=True)
    ap.add_argument("--concept", required=True)
    ap.add_argument("--out-dir", required=True)
    ap.add_argument("--state-dir", default=os.path.join(C.REPO, "data", "state"))
    ap.add_argument("--needs-dir", default=os.path.join(C.REPO, "data", "needs"))
    ap.add_argument("--honesty", default="simulated", choices=["live", "simulated"])
    a = ap.parse_args(argv)

    state = {"agent_id": AGENT_ID, "name": "Content Writer", "group": "G6", "kind": "code",
             "ticket": "AK-36", "last_run": C.now_iso(),
             "inputs": [C.rel(a.brief), C.rel(a.manifest), C.rel(a.concept)],
             "outputs": [], "metrics": {}, "honesty": a.honesty,
             "quality": {"checked_by": "g0_verifier", "score": None,
                         "note": "self-checked against platform rules; not yet independently checked"}}
    root = os.path.dirname(os.path.dirname(os.path.abspath(a.needs_dir)))
    write_needs_settled(root, a.needs_dir, [{
        "id": "g6_content_writer-approve-week-1",
        "what": "Read the first week of draft posts and say yes or what to change",
        "where": "the posts.md review sheet linked on the dashboard",
        "why": "These are the first posts on brand-new accounts; the voice should be yours",
        "when": "before marketing week 1", "effort": "15 min",
        "blocks": ["g6_publishers", "g6_coordinator"], "ticket": "AK-36", "kind": "approval"}])

    def fail(reason: str) -> int:
        state.update(status="PARTLY BUILT", reason=reason, last_result="FAILED",
                     honesty="not yet checked")
        C.write_state(a.state_dir, AGENT_ID, state)
        print("FAILED:", reason)
        return 2

    brief, err = C.load_json(a.brief, "brief")
    if err:
        return fail(err)
    if isinstance(brief, dict) and brief.get("schema") == C.BRIEF_SCHEMA and brief.get("slots") == []:
        # AK-180: a brief with nothing in it is nothing to draft, not a failure (one book's empty brief used
        # to fail the writer's state for every book)
        state.update(status="LIVE", last_result="OK", reason=f"nothing to draft: {C.rel(a.brief)} has no slots",
                     metrics={"drafts": 0})
        C.write_state(a.state_dir, AGENT_ID, state)
        print("nothing to draft: brief has no slots")
        return 0
    errs = validate_brief(brief)
    if errs:
        return fail("bad brief: " + "; ".join(errs[:5]))
    manifest, err = C.load_json(a.manifest, "manifest")
    if err or not isinstance(manifest, dict) or not isinstance(manifest.get("assets"), list):
        return fail(err or "manifest has no assets list")
    concept, err = C.load_json(a.concept, "concept")
    if err or not isinstance(concept, dict):
        return fail(err or "concept is not a JSON object")
    assets = {x.get("variant_id"): x for x in manifest["assets"] if isinstance(x, dict)}
    spelling = (manifest.get("book") or {}).get("spelling", "us")

    posts = []
    counters: dict = {}
    history = feed_history(root, skip_ids={s.get("slot_id") for s in brief["slots"]})
    for s in brief["slots"]:
        asset = assets.get(s["asset_variant_id"])
        i = counters.get(s["platform"], 0)
        counters[s["platform"]] = i + 1
        if asset is None:
            p = {"schema": C.POST_COPY_SCHEMA, "post_id": s["slot_id"], "platform": s["platform"],
                 "date": s["date"], "asset_variant_id": s["asset_variant_id"], "asset_path": None,
                 "angle": s["angle"], "hook_id": s["hook_id"], "hook_type": s.get("hook_type"),
                 "hook": "", "copy": {"text": ""}, "status": "blocked",
                 "checks": {"problems": ["asset not in manifest"], "warnings": []}}
            posts.append(p)
            continue
        p, repeat = distinct_draft(s, asset, concept, spelling, i, history)
        p["book_id"] = brief.get("book_id")
        prob, warn = check_post(p)
        p["checks"] = {"problems": prob + repeat, "warnings": warn}
        posts.append(p)
        history.append(p)          # later drafts in this brief are compared with this one
    for pid, probs in check_distinct([p for p in posts if p["hook"]]).items():
        for p in posts:
            if p["post_id"] == pid:
                p["checks"]["problems"] += probs
    for p in posts:
        probs = p["checks"]["problems"]
        # AK-202: a draft whose only problem is repeated WORDS (an earlier post's hook, or text alike) stays a draft
        # with the problem recorded: Creative Intel blocks it, the reviewer won't pass it, and the AI writer (or
        # the template writer's fresh words) rewrites it (AK-138). Blocked, it was a dead slot: on 11 Dec most new
        # pins were blocked because the hook library ran out. A repeated asset or any other problem still blocks.
        p["status"] = "draft" if probs and all(words_repeat(x) for x in probs) else "blocked" if probs else "draft"
        if p["status"] == "draft" and probs:
            p["needs_new_words"] = list(probs)
        p["checks"]["passed"] = not probs
        # Flat aliases the Coordinator (AK-37) reads; `copy` stays the canonical source.
        p["slot_id"] = p["post_id"]
        for k in ("title", "text", "board", "link", "hashtags"):
            p[k] = p["copy"].get(k)

    os.makedirs(a.out_dir, exist_ok=True)
    out_json = os.path.join(a.out_dir, "posts.json")
    out_md = os.path.join(a.out_dir, "posts.md")
    C.atomic_write_json(out_json, {"schema": C.POST_COPY_SCHEMA + "#list",
                                   "generated_at": C.now_iso(), "book_id": brief.get("book_id"),
                                   "honesty": a.honesty, "posts": posts})
    with open(out_md, "w", encoding="utf-8") as f:
        f.write(review_md(posts, concept.get("title", "Book"), a.honesty))

    rv = reviews(root, posts)
    C.atomic_write_json(out_json, {"schema": C.POST_COPY_SCHEMA + "#list",
                                   "generated_at": C.now_iso(), "book_id": brief.get("book_id"),
                                   "honesty": a.honesty, "posts": posts})
    blocked = [p for p in posts if p["status"] == "blocked"]
    per_plat: dict = {}
    for p in posts:
        per_plat[p["platform"]] = per_plat.get(p["platform"], 0) + 1
    state.update(
        status="LIVE", last_result="FAILED" if blocked else "OK",
        reason=(f"{len(posts) - len(blocked)} of {len(posts)} drafts pass every check"
                + (f"; {len(blocked)} blocked: {blocked[0]['checks']['problems'][0]}" if blocked else "")),
        outputs=[{"label": "Draft posts (review sheet)", "path": C.rel(out_md), "kind": "md"},
                 {"label": "Draft posts (JSON)", "path": C.rel(out_json), "kind": "json"}],
        metrics={"drafts": len(posts), "blocked": len(blocked), **{f"drafts_{k}": v for k, v in per_plat.items()},
                 "warnings": sum(len(p["checks"]["warnings"]) for p in posts),
                 "posts_approved": rv["approved"], "posts_change_asked": rv["changes"]},
        reviews={"approved": rv["approved"], "changes": rv["change_list"][:20], "week_approved": rv["week"]},
        answers=fa.summary(root, AGENT_ID))
    if not rv["changes"] and posts and rv["approved"] == len(posts) and not rv["week"]:
        # every post approved one by one: that answers the week's ask too
        write_needs_settled(root, a.needs_dir, [])
        fa.record(root, [{"need_id": WEEK_NEED, "agent": AGENT_ID, "what": "Approve the first week of drafts",
                          "answer_at": max(str((p.get("review") or {}).get("at") or "") for p in posts),
                          "answer": "every post approved one by one", "verdict": "done", "acted_at": C.now_iso()}])
        state["answers"] = fa.summary(root, AGENT_ID)
    if rv["changes"]:
        state["reason"] += f"; the owner asked for {rv['changes']} change(s): rewrite those posts"
    elif rv["week"] or (posts and rv["approved"] == len(posts)):
        state["reason"] += "; the owner approved the week"
    try:                                         # AK-60: keep the AI stage's fields (it merges them itself)
        with open(os.path.join(a.state_dir, f"{AGENT_ID}.json"), encoding="utf-8") as f:
            prev = json.load(f)
        state.update({k: v for k, v in prev.items() if k in ("uses_ai", "ai_what", "ai_run", "ai_usage")})
        if prev.get("uses_ai"):
            state["kind"] = "AI"
    except (OSError, ValueError, AttributeError):
        pass
    C.write_state(a.state_dir, AGENT_ID, state)
    print(f"{len(posts)} drafts ({len(blocked)} blocked) -> {out_json}")
    for p in blocked:
        print(f"  BLOCKED {p['post_id']}: {p['checks']['problems']}")
    return 3 if blocked else 0


if __name__ == "__main__":
    sys.exit(main())
