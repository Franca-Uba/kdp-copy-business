#!/usr/bin/env python3
"""G6 Content Reviewer (AK-57): an independent checker for social posts, plus the owner's veto window.

Maker-checker: the Creative Director and the Content Writer make posts; this agent never writes or
edits a word. It only judges. AK-59: the judgement is an independent AI editor (headless Claude via
ai_runtime.py, a fresh context per post, the image or video frames in front of it, the rubric in
docs/agents/g6_content_reviewer.md). The writers are templates, not a model, so the self-preference
bias of an LLM grading its own family's text (Panickssery et al., NeurIPS 2024) does not apply.
The rules below stay as guardrails: a hard fail is final and the AI is never asked; the AK-57
escalations still apply. If the AI is on but can't answer (CLI missing, timeout, bad output twice,
daily cap, visual missing), the post fails closed: AK-107 holds it in the AI editor's own queue
(rec["ai_pending"], never released, NOT on the owner's card); once judged she is asked only for what
still needs a person. AI checks are spent by need: live books only, real dates, no draft the writer
is about to rewrite, soonest first, nothing past `ai_horizon_days` while a sooner post waits. The
state's `ai_queue` says how many checks a day that needs against the shared daily cap.
AI off (data/ai_config.json missing or enabled=false) = the AK-57 rules alone, labelled as such.

Per post, after the text is final (revisions applied):
  1. hard checks (reuse, never copy): the Coordinator's platform rules (caption and title
     limits, no "Amazon" on TikTok, competitor names), which carry AK-15's health-claim list;
     plus IP trademarks, "hand-drawn" claims on AI art, hashtag caps, and exact asset reuse
     on a platform (Pinterest anti-duplicate)                         -> reject
  2. near-duplicate text vs recent posts, a weak hook, an unreadable thumbnail at feed size,
     and a weak AK-55 quality score                                    -> revise (the reasons go to
     data/g6/review_requests.json for the Content Writer side; the rewrite is reviewed again)
  3. otherwise                                                         -> approve
  Escalate (an approve that needs the owner's explicit "[post_id] Approved"): the first post on a
  platform, a new angle or format on a platform, a borderline score, near-miss wellness wording,
  art-supply brands, @mentions, a missing quality score, too little notice, or the circuit
  breaker tripped.

Approval by exception: a reviewer-approved post (no escalation) goes into the veto window
for its date D. If the owner says nothing by the deadline (default 19:00 on D-1, set in
data/g6/reviewer_config.json) and the post was on the list for at least `min_notice_h` before
the deadline, it may go out. "[post_id] Stop" holds it at any time before it is sent. A Stop
after the post is already in Buffer is logged as too late and becomes a needs item.
Every Stop on a reviewer-approved post is a disagreement. If she stops `calibration_max_stops`
of the reviewer's last `calibration_window` decided posts, the breaker trips and everything is
escalated until she approves enough of its picks herself.

  python tools/agents/g6_content_reviewer.py run    [--root R] [--dry-run]
  python tools/agents/g6_content_reviewer.py status [--root R]

g6_golive.daily (the 07:30 "KDP Marketing coordinator" task) calls `review` and uses `release`
as its alternative to an explicit approval. The live gate, PAUSE and halts are unchanged.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import time as _time
import os
import re
import sys

AGENTS_DIR = os.path.dirname(os.path.abspath(__file__))
TOOLS_DIR = os.path.dirname(AGENTS_DIR)
REPO = os.path.dirname(TOOLS_DIR)
for _p in (AGENTS_DIR, TOOLS_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)
import owner_answers as fa  # noqa: E402
import g6_coordinator as C  # noqa: E402

AGENT_ID = "g6_content_reviewer"
TICKET = "AK-57"
VERSION = "reviewer/1"
WEEK_NEED = "g6_content_writer-approve-week-1"      # the AK-51 gallery's ask
ESCALATE_NEED = f"{AGENT_ID}-explicit-ok"            # posts that need her explicit Approve
VETO_NEED = f"{AGENT_ID}-veto"                       # the evening "goes out unless you stop it" card
REPLY_NEEDS = (WEEK_NEED, ESCALATE_NEED, VETO_NEED)  # "[post_id] Approved|Change:|Stop" on any of them

DEFAULTS = {
    "veto_deadline": "19:00",       # local time on the evening before the post's date
    "min_notice_h": 4,              # silence counts only if the post was listed this long before
    "borderline_low": 50,           # AK-55 score below this -> revise
    "borderline_high": 60,          # [low, high) -> escalate as borderline
    "weak_component": 0.4,          # hook / legibility component below this -> revise
    "near_dup": 0.8,                # word overlap with a recent same-platform post -> revise
    "calibration_window": 10,
    "calibration_max_stops": 2,
    "cold_start_n": 10,             # fewer decided posts than this = "cold start"
    "novelty_needs_ok": False,      # AK-88: True = first post / new angle / new format always need her OK
    "ai_horizon_days": 7,           # AK-107: no AI check for a post due later than this while a sooner one waits
    "ai_live_days": None,              # AK-200: optional: new AI checks only for posts due within this many days
    # AK-107 (the owner, 16 Nov: "nothing should wait for my approval"): False = no post ever waits for her
    # OK. Risky wording goes back to the writer; novelty, borderline and late notice are waived (logged);
    # a post the AI editor could not judge goes out on the code checks through the veto window, unless
    # the calibration breaker is on. True = the old behaviour (escalations wait for her explicit OK).
    "owner_ok_gate": False,
}
# AK-107: escalations that mean "these words need changing", not "the owner must look": a rewrite fixes them
# ("AI editor asks you" is not here: the editor found no fault, it wanted a person. With nobody to ask, it is
# waived and logged and the post goes through the veto window; on 17 Nov two of three asks were novelty only.)
REWRITE_ESC = ("near-miss on health wording", "names a brand", "mentions @", "TikTok commercial disclosure")
# AK-107: a code check that did not run has not passed: the post is held (logged, re-checked next run), not
# waived and not sent to the owner. An unknown sound source is a licence risk; silence is not.
HOLD_ESC = ("sound not checked", "video has sound but no track", "feels-human check not done")

# Franchise / character / celebrity marks: never in our copy.
IP_MARKS = [r"\bdisney\b", r"\bpixar\b", r"\bmarvel\b", r"\bharry\s*potter\b", r"\bhogwarts\b",
            r"\bpok[eé]mon\b", r"\bhello\s*kitty\b", r"\bsanrio\b", r"\bbarbie\b", r"\bghibli\b",
            r"\btotoro\b", r"\bstar\s*wars\b", r"\blego\b", r"\bminecraft\b", r"\bbluey\b",
            r"\bpeppa\s*pig\b", r"\bsnoopy\b", r"\bsesame\s*street\b", r"\btaylor\s*swift\b"]
# Art-supply brands: mentioning one may be fine, but the owner decides.
SUPPLY_MARKS = [r"\bcrayola\b", r"\bprismacolor\b", r"\bfaber[- ]?castell\b", r"\bcopic\b",
                r"\bstaedtler\b", r"\bposca\b", r"\bohuhu\b", r"\barteza\b", r"\bsharpie\b",
                r"\bderwent\b", r"\bcaran\s*d'?ache\b", r"\btombow\b"]
# The art is AI-made (KDP disclosure, YouTube containsSyntheticMedia, TikTok isAiGenerated):
# copy must never claim it is hand-made.
HAND_CLAIMS = [r"\bhand[- ]?drawn\b", r"\bhand[- ]?illustrated\b", r"\bi\s+drew\b",
               r"\bdrawn\s+by\s+(me|hand)\b", r"\billustrated\s+by\s+me\b", r"\bno\s+ai\b",
               r"\bnot\s+ai\b", r"\bhuman[- ]made\b", r"\bai[- ]free\b"]
# Near-misses on health claims: allowed words that sit next to a claim. the owner decides.
NEAR_MISS = [r"\bstress\b", r"\bcalm(s|ing)?\s+(your|the)\s+(mind|nerves)\b", r"\bmindful(ness)?\b",
             r"\bwell[- ]?being\b", r"\bwellness\b", r"\bself[- ]care\b", r"\bsoothing\b",
             r"\bsleep\b", r"\bheal", r"\bmental\b", r"\bworr(y|ies)\b", r"\bburn[- ]?out\b"]
# AK-201: config/brand_rules.yaml settles these lists for every agent (the constants above are the fallback).
# Settled 11 Dec: "stress", "self-care", "mindful" are banned in all copy (claims.health_banned), so they are a
# rewrite, not a near-miss question for the owner.
try:
    import brand_rules as _BR
    IP_MARKS = _BR.patterns("ip_marks") or IP_MARKS
    SUPPLY_MARKS = _BR.patterns("supply_marks") or SUPPLY_MARKS
    HAND_CLAIMS = _BR.patterns("hand_made") or HAND_CLAIMS
    NEAR_MISS = _BR.patterns("health_near_miss") or NEAR_MISS
except Exception:  # noqa: BLE001
    _BR = None
MENTION = re.compile(r"(?<![\w.])@[A-Za-z0-9_.]{2,}")
STOP = set("a an and the of to in on for with by at from is are be this that it its your our you".split())


# ---------------------------------------------------------------- basics ----
def _now_iso(now: dt.datetime) -> str:
    return now.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse(s) -> dt.datetime | None:
    try:
        t = dt.datetime.fromisoformat(str(s).replace("Z", "+00:00"))
        return t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)
    except (TypeError, ValueError):
        return None


def _read(path: str, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _write(path: str, obj) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=2, ensure_ascii=False)
    os.replace(tmp, path)


def g6(root: str, name: str) -> str:
    return os.path.join(root, "data", "g6", name)


def config(root: str) -> tuple[dict, list[str]]:
    """DEFAULTS overridden by data/g6/reviewer_config.json: the one place to change the deadline."""
    cfg, notes = dict(DEFAULTS), []
    path = g6(root, "reviewer_config.json")
    if not os.path.exists(path):
        return cfg, notes
    raw = _read(path)
    if not isinstance(raw, dict):
        return cfg, ["reviewer_config.json is unreadable; defaults used"]
    for k, v in raw.items():
        if k not in DEFAULTS:
            continue
        if k == "veto_deadline":
            if isinstance(v, str) and re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", v):
                cfg[k] = v
            else:
                notes.append(f"veto_deadline {v!r} is not HH:MM; kept {DEFAULTS[k]}")
        elif k in ("novelty_needs_ok", "owner_ok_gate"):
            if isinstance(v, bool):
                cfg[k] = v
            else:
                notes.append(f"{k} {v!r} is not true/false; kept {DEFAULTS[k]}")
        elif isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0:
            cfg[k] = v
        else:
            notes.append(f"{k} {v!r} ignored")
    return cfg, notes


def post_sha(p: dict) -> str:
    """Same fields as the go-live approval pin: a verdict is tied to the words it judged."""
    blob = json.dumps([p.get("title") or "", p.get("text") or "", sorted(p.get("hashtags") or [])],
                      ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def _words(s: str) -> set:
    return {w for w in re.findall(r"[a-z0-9']+", (s or "").lower()) if w not in STOP and not w.startswith("#")}


def overlap(a: str, b: str) -> float:
    A, B = _words(a), _words(b)
    return len(A & B) / len(A | B) if A | B else 0.0


def fmt(p: dict) -> str | None:
    """Asset format: the field when present, else from the variant id ('<book>:<type>:...')."""
    if p.get("asset_type"):
        return p["asset_type"]
    parts = str(p.get("asset_variant_id") or "").split(":")
    return parts[1] if len(parts) > 1 and parts[1] else None


def _hits(pats: list[str], text: str) -> list[str]:
    return [m.group(0) for p in pats for m in re.finditer(p, text, re.I)]


def deadline_for(date_s: str, cfg: dict) -> dt.datetime | None:
    try:
        d = dt.date.fromisoformat(str(date_s)) - dt.timedelta(days=1)
    except ValueError:
        return None
    hh, mm = map(int, cfg["veto_deadline"].split(":"))
    return dt.datetime(d.year, d.month, d.day, hh, mm, tzinfo=C.TZ)


def post_answers(rows: list[dict]) -> dict[str, dict]:
    """the owner's per-post answers from every card that offers them; the latest per post wins.
    The whole-week approval ('*') only comes from the AK-51 week card."""
    out: dict[str, dict] = {}
    for need in REPLY_NEEDS:
        for pid, v in fa.post_reviews(rows, need).items():
            if pid == "*" and need != WEEK_NEED:
                continue
            if pid not in out or str(v.get("at") or "") >= str(out[pid].get("at") or ""):
                out[pid] = v
    return out


# ------------------------------------------------------------- judgement ----
def wording_only(blocked) -> bool:
    """AK-138: True when every Creative Intel block is about the words (a repeated hook or text alike
    to an earlier post), which a rewrite fixes. A repeated asset, a missing file or a wrong format is
    not, so a block that names one of those (or names nothing) is not wording-only."""
    items = [str(b) for b in (blocked or [])]
    if not items:
        return False
    for b in items:
        if not b.startswith("duplicate-looking post:"):
            return False
        parts = [x.strip() for x in b.split(":", 1)[1].split(";") if x.strip()]
        if not parts or not all(x.startswith(("text ", "same hook")) for x in parts):
            return False
    return True


def fresh_score(score, post: dict, scored_at) -> dict | None:
    """AK-138: Creative Intel's score, minus a block on words that have since been rewritten (the
    rewrite met the same novelty check before it was stored; Creative Intel rescores it next run)."""
    if (isinstance(score, dict) and str(score.get("verdict", "")).upper() == "BLOCKED"
            and wording_only(score.get("blocked"))
            and str(post.get("revised_at") or "") > str(scored_at or "~")):
        return {**score, "verdict": "rescore pending", "blocked": []}
    return score


def judge(post: dict, score: dict | None, history: list[dict], ctx: dict, cfg: dict) -> dict:
    """One post -> {"verdict": approve|revise|reject, "reasons": [...], "escalate": [...]}.
    history: earlier posts (ledger + this batch), each with platform/text/asset_variant_id/status."""
    plat = post.get("platform") or "?"
    title, text = str(post.get("title") or ""), str(post.get("text") or "")
    blob = f"{title}\n{text}"
    reject, revise, esc = [], [], []
    if plat not in C.RULES:
        reject.append(f"unknown platform {plat!r}")
    else:
        try:
            probs = C.copy_problems(plat, title, text)
            # AK-107: too long is fixable: send it back for a shorter rewrite (a reject is never redrafted,
            # so the slot was lost; on 16 Nov Buffer refused a 500+ char pin at the last step)
            revise += [x for x in probs if x.startswith(("text over", "title over"))]
            reject += [x for x in probs if not x.startswith(("text over", "title over"))]
        except C.GuardUnavailable as e:
            reject.append(f"{e} (fails closed)")
        mx = C.RULES[plat].get("max_hashtags")
        tags = post.get("hashtags") or re.findall(r"#\w+", text)
        if mx and len(tags) > mx:
            revise.append(f"{len(tags)} hashtags; {plat} allows {mx}")
    reject += [f"trademark: {h!r}" for h in _hits(IP_MARKS, blob)]
    reject += [f"says the AI art is hand-made: {h!r}" for h in _hits(HAND_CLAIMS, blob)]
    if plat == "tiktok" and post.get("commercial_disclosure") not in (None, "your_brand"):
        esc.append("TikTok commercial disclosure is not 'your_brand'")

    # duplicates: exact asset reuse on a platform is out; near-same words need a rewrite
    for o in history:
        if o.get("post_id") == post.get("post_id") or o.get("platform") != plat:
            continue
        if (post.get("asset_variant_id")
                and (o.get("asset_variant_id") or o.get("variant_id")) == post.get("asset_variant_id")
                and o.get("status") in C.FINAL):
            reject.append(f"same asset already posted on {plat} ({o.get('post_id')})")
        j = overlap(text, o.get("text") or "")
        if j >= cfg["near_dup"]:
            revise.append(f"near-duplicate of {o.get('post_id')} ({j:.2f} word overlap)")

    # AK-55 quality score (its own scorer; our thresholds)
    sc = score.get("score") if isinstance(score, dict) else None
    if not isinstance(score, dict) or not isinstance(sc, (int, float)):
        esc.append("no quality score yet (AK-55)")
    else:
        if str(score.get("verdict", "")).upper() == "BLOCKED":
            reject += [f"quality check: {b}" for b in (score.get("blocked") or ["blocked"])]
        comps = score.get("components") or {}
        if isinstance(comps.get("hook"), (int, float)) and comps["hook"] < cfg["weak_component"]:
            revise.append(f"weak hook ({comps['hook']:.2f}): lead with a question, a number or the "
                          "finished page")
        if isinstance(comps.get("legibility"), (int, float)) and comps["legibility"] < cfg["weak_component"]:
            revise.append(f"thumbnail hard to read at feed size ({comps['legibility']:.2f})")
        if sc < cfg["borderline_low"]:
            revise.append(f"quality score {sc} is weak (< {cfg['borderline_low']})")
        elif sc < cfg["borderline_high"]:
            esc.append(f"borderline quality score {sc}")

    # escalate: things the owner should see once herself
    esc += [f"near-miss on health wording: {h!r}" for h in _hits(NEAR_MISS, blob)]
    esc += [f"names a brand: {h!r}" for h in _hits(SUPPLY_MARKS, blob)]
    esc += [f"mentions {h}" for h in MENTION.findall(blob)]
    # AK-88: "new here" is not a risk in itself. On a young account every post is a first post, a new
    # angle or a new format, so these three used to send every post to the owner. They are kept apart:
    # when the independent AI editor has looked at the post and approved it, they no longer need her
    # explicit OK and the post goes through the veto window instead (ai_review). No AI verdict, or
    # "novelty_needs_ok": true in reviewer_config.json = the old behaviour.
    novel = []
    seen = ctx.get("seen", {}).get(plat)
    if not seen:
        novel.append(f"first post on {plat}")
    else:
        if post.get("angle") and post["angle"] not in seen["angles"]:
            novel.append(f"new angle on {plat}: {post['angle']}")
        at = fmt(post)
        if at and at not in seen["formats"]:
            novel.append(f"new format on {plat}: {at}")
    esc += novel
    if ctx.get("breaker"):
        esc.append(ctx["breaker"])

    verdict = "reject" if reject else "revise" if revise else "approve"
    return {"verdict": verdict, "reasons": reject + revise if (reject or revise) else ["passes every check"],
            "escalate": esc if verdict == "approve" else [], "score": sc, "_esc_all": esc,
            "_novel": [] if cfg.get("novelty_needs_ok") else novel}


# ------------------------------------------------------------ AI editor ----
# AK-59: an independent AI editor (headless Claude, fresh context per post) judges what rules
# can't: hook, the visual at feed size, voice, platform and trend fit, novelty, honesty. The
# rules above stay as guardrails: a hard fail is final and the AI is never asked; the AK-57
# escalations still apply; the platform hashtag cap still forces a rewrite.
RUBRIC = ["hook", "visual", "voice", "platform_fit", "trend_fit", "novelty", "honesty", "no_medical"]
AI_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["what_i_saw", "scores", "verdict", "reasons", "fixes", "escalate_why"],
    "properties": {
        "what_i_saw": {"type": "string", "minLength": 10, "maxLength": 600},
        "scores": {"type": "object", "additionalProperties": False, "required": RUBRIC,
                   "properties": {k: {"type": "integer", "minimum": 1, "maximum": 5} for k in RUBRIC}},
        "verdict": {"type": "string", "enum": ["approve", "revise", "reject", "escalate"]},
        "reasons": {"type": "array", "minItems": 1, "maxItems": 5, "items": {"type": "string", "maxLength": 300}},
        "fixes": {"type": "array", "maxItems": 5, "items": {"type": "string", "maxLength": 300}},
        "escalate_why": {"type": "string", "maxLength": 300},
    },
}
AI_BRIEF = os.path.join(REPO, "docs", "agents", f"{AGENT_ID}.md")
AI_VERSION = "ai-editor/1"
SOFT_RULES = ("weak hook", "thumbnail hard to read", "quality score", "near-duplicate")   # the AI decides these
IMG_EXT = (".jpg", ".jpeg", ".png", ".webp")
VID_EXT = (".mp4", ".mov", ".webm", ".m4v")


def ai_check(a: dict) -> list[str]:
    """Consistency on top of the schema: an answer that contradicts itself is retried."""
    errs = []
    sc = a.get("scores") or {}
    if a.get("verdict") == "approve":
        if any(v < 3 for v in sc.values()):
            errs.append("approve with a rubric score below 3")
        if sc.get("no_medical") != 5 or sc.get("honesty") != 5:
            errs.append("approve needs honesty 5 and no_medical 5")
    if a.get("verdict") == "revise" and not [f for f in a.get("fixes") or [] if f.strip()]:
        errs.append("revise without a fix")
    if a.get("verdict") == "escalate" and not str(a.get("escalate_why") or "").strip():
        errs.append("escalate without escalate_why")
    return errs


def _file_sha(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()[:16]


def visual_files(asset: str, out_dir: str) -> tuple[dict, str]:
    """Feed-sized copies of the visual the editor will look at: the image, or the first, middle and
    last frame of a video. -> ({name: path}, problem)."""
    if not asset or not os.path.isfile(asset):
        return {}, "the image or video file is missing"
    ext = os.path.splitext(asset)[1].lower()
    try:
        from PIL import Image
    except ImportError:
        return {}, "no image library (Pillow) on this machine"
    if ext in IMG_EXT:
        try:
            im = Image.open(asset).convert("RGB")
            im.thumbnail((1024, 1024))
            p = os.path.join(out_dir, "visual_1.jpg")
            im.save(p, "JPEG", quality=85)
            return {"visual_1.jpg": p}, ""
        except (OSError, ValueError) as e:
            return {}, f"the image can't be opened: {e}"
    if ext in VID_EXT:
        try:
            import cv2
        except ImportError:
            return {}, "no video library (opencv) on this machine"
        cap = cv2.VideoCapture(asset)
        n = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        out = {}
        for i, at in enumerate((0.03, 0.5, 0.95), 1):
            cap.set(cv2.CAP_PROP_POS_FRAMES, max(0, int(n * at)))
            ok, fr = cap.read()
            if not ok:
                continue
            im = Image.fromarray(cv2.cvtColor(fr, cv2.COLOR_BGR2RGB))
            im.thumbnail((720, 720))
            p = os.path.join(out_dir, f"visual_{i}.jpg")
            im.save(p, "JPEG", quality=85)
            out[f"visual_{i}.jpg"] = p
        cap.release()
        return (out, "") if out else ({}, "the video has no readable frames")
    return {}, f"unknown visual type {ext!r}"


def _ai_cache(root: str) -> dict:
    out = {}
    path = g6(root, "ai_reviews.jsonl")
    if not os.path.exists(path):
        return out
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            try:
                r = json.loads(line)
                if r.get("by") == AI_VERSION and validate_ai(r.get("answer")):
                    out[r["key"]] = r
            except (ValueError, KeyError, TypeError, AttributeError):
                continue
    return out


def validate_ai(a) -> bool:
    import ai_runtime as AI
    return isinstance(a, dict) and not AI.validate(a, AI_SCHEMA) and not ai_check(a)


def audio_facts(asset: str | None) -> dict | None:
    """AK-61: what the video's sound is (track, licence, mood, loudness), from its .sound.json
    sidecar. None for images. The AI can't hear; it judges these facts."""
    if not asset or os.path.splitext(asset)[1].lower() not in VID_EXT:
        return None
    import video_sound as VS
    return VS.audio_facts(asset)


def _video_format(asset: str | None) -> dict | None:
    if not asset or os.path.splitext(asset)[1].lower() not in VID_EXT:
        return None
    import video_sound as VS
    return VS.video_format(asset)


def apply_audio(j: dict, facts: dict | None) -> dict:
    """AK-61 guardrail: a missing or unknown sound licence never approves. Unlicensed -> reject;
    unknown, stale or silent -> the owner sees it (escalate)."""
    if facts is None:
        return j
    import video_sound as VS
    rej, esc = VS.licence_findings(facts)
    if rej:
        prior = [r for r in j["reasons"] if r != "passes every check"]
        j.update(verdict="reject", reasons=rej + prior, escalate=[])
    j["_esc_all"] = list(j.get("_esc_all") or []) + esc
    if j["verdict"] == "approve":
        j["escalate"] = list(j["escalate"]) + esc
    return j


SOUND_GATE_FROM = "2026-11-20"   # AK-109: posts dated earlier were approved before the sound gate


def apply_sound_gate(j: dict, post: dict, facts: dict | None) -> dict:
    """AK-109: a video whose sound sidecar fails its measured checks (loudness, true peak, clipping,
    dead air, first second, range, spectral balance, loop, repeat this week), or that has no sound,
    is sent back (revise) with the reason, never approved and never posted silent."""
    if facts is None or str(post.get("date") or "") < SOUND_GATE_FROM:
        return j
    import video_sound as VS
    why = VS.gate_findings(facts)
    j["sound_gate"] = why or (["ok"] if facts.get("gate") else ["not measured (made before AK-109)"])
    if why and j["verdict"] != "reject":
        prior = [r for r in j["reasons"] if r != "passes every check"]
        j.update(verdict="revise", escalate=[], reasons=why + prior)
    return j


# ----------------------------------------------------------- book facts (AK-72) ----
def book_facts(base: str | None) -> dict | None:
    """The book's own identity (title, subtitle, niche line, description) and backend keywords,
    from out/<book>/concept.json. None when it can't be read."""
    if not base:
        return None
    try:
        import g6_book_facts as BF
        return BF.facts_from_concept(_read(os.path.join(os.path.dirname(base), "concept.json"), None))
    except Exception:  # noqa: BLE001
        return None


def apply_facts(j: dict, post: dict, facts: dict | None) -> dict:
    """AK-72 hard check: a post that says the book is something the book doesn't say it is
    (e.g. a backend search keyword used as a description) is rejected. It applies to every
    post, approved or not, and no date exempts it. If the facts can't be read, a post that
    makes such a claim goes to the owner; it is never waved through."""
    try:
        import g6_book_facts as BF
        res = BF.check("\n".join(str(post.get(k) or "") for k in ("title", "text")), facts)
    except Exception as e:  # noqa: BLE001
        res = {"by": "book-facts/unavailable", "ok": None, "claims": [],
               "problems": [f"the book-facts check could not run ({type(e).__name__})"]}
    j["facts"] = res
    if res["ok"] is False:
        prior = [r for r in j["reasons"] if r != "passes every check"]
        j.update(verdict="reject", escalate=[],
                 reasons=[f"wrong fact about the book: {p}" for p in res["problems"]] + prior)
    elif res["ok"] is None:
        esc = [f"book facts not checked: {p}" for p in res["problems"]]
        j["_esc_all"] = list(j.get("_esc_all") or []) + esc
        if j["verdict"] == "approve":
            j["escalate"] = list(j["escalate"]) + esc
    return j


# --------------------------------------------------------- feels human (AK-72) ----
FH_FROM = "2026-11-20"     # posts dated earlier were approved by the owner before this check existed
DECISION_SCHEMA = "g6.post_decision/v1"


def feels_human(post: dict, asset: str | None, recent: list[dict], ai_generated: bool = False) -> dict:
    """AK-72: the measurable "reads as AI or a template" tells (g6_feels_human). Never raises:
    a check that can't run is "not_judged", which is never treated as a pass."""
    try:
        import g6_feels_human as FH
        rec = [{"asset_type": fmt(r)} for r in recent if isinstance(r, dict)]
        return FH.check(dict(post, asset_type=fmt(post)), asset, rec, ai_generated)
    except Exception as e:  # noqa: BLE001
        return {"by": "feels-human/unavailable", "verdict": "not_judged", "failed": [], "advice": [],
                "not_judged": [f"the feels-human check could not run ({type(e).__name__})"], "checks": []}


def apply_feels_human(j: dict, fh: dict, post: dict) -> dict:
    """Blocked -> the post goes back for a rewrite or a new asset, and the AI editor can't wave it
    through. Not judged -> the owner sees it. Posts dated before FH_FROM are only recorded."""
    applied = str(post.get("date") or "") >= FH_FROM
    j["feels_human"] = {"verdict": fh.get("verdict"), "applied": applied, "by": fh.get("by"),
                        "failed": list(fh.get("failed") or []), "advice": list(fh.get("advice") or []),
                        "not_judged": list(fh.get("not_judged") or []),
                        "checks": [{k: c.get(k) for k in ("id", "ok", "level", "why")}
                                   for c in fh.get("checks") or [] if isinstance(c, dict)]}
    if not applied:
        j["feels_human"]["note"] = f"recorded only: dated before {FH_FROM}, already approved"
        return j
    if fh.get("verdict") == "blocked" and j["verdict"] != "reject":
        prior = [r for r in j["reasons"] if r != "passes every check"]
        j.update(verdict="revise", escalate=[],
                 reasons=[f"feels like AI or a template: {w}" for w in fh["failed"]] + prior)
    elif fh.get("verdict") == "not_judged":
        esc = [f"feels-human check not done: {w}" for w in fh.get("not_judged") or ["unknown"]]
        j["_esc_all"] = list(j.get("_esc_all") or []) + esc
        if j["verdict"] == "approve":
            j["escalate"] = list(j["escalate"]) + esc
    return j


VIDEO_SHAPE_FROM = "2026-11-20"   # AK-102: posts dated earlier were approved before these rules


def video_shape(post: dict, asset: str | None) -> list[str]:
    """AK-102 hard rules for a video post: what a viewer sees first and last. -> reasons to send
    it back ([] = fine). Measured on the real file: a still and uncoloured opening, a bordered or
    mostly-text first frame (one flat colour over most of it), or no ending card."""
    if not asset or os.path.splitext(asset)[1].lower() not in VID_EXT:
        return []
    if not os.path.isfile(asset):
        return ["V1: the video file is missing, so its opening can't be checked"]
    import g6_video_finish as F
    import g6_feels_human as FH
    try:            # AK-202: measured once per file, not on every run (FH.cached)
        op = FH.cached(asset, "opening_report/1", lambda: F.opening_report(asset))
    except (F.FinishError, OSError, ValueError) as e:
        return [f"V1: the video can't be read ({e})"]
    out = []
    if not op["has_colour"] or not (op["in_motion"] or op["coloured"]):
        out.append("V1: opens on a still or uncoloured frame; motion and colour must start in the first half second")
    if op["mostly_flat"]:
        out.append("V1: the first frame is mostly one flat colour (a bordered or mostly-text card); "
                   "open on the page itself")
    fin = post.get("finish") if isinstance(post.get("finish"), dict) else {}
    if not fin.get("ending"):
        out.append("V5: no ending; the last 1.5 s must show the finished page, the real cover and the ask "
                   "(run g6_video_finish.py)")
    return out


def apply_video_shape(j: dict, post: dict, asset: str | None) -> dict:
    if str(post.get("date") or "") < VIDEO_SHAPE_FROM:
        return j
    why = video_shape(post, asset)
    j["video_shape"] = why or ["ok"]
    if why and j["verdict"] != "reject":
        prior = [r for r in j["reasons"] if r != "passes every check"]
        j.update(verdict="revise", escalate=[], reasons=why + prior)
    return j


def _ai_generated(base: str | None) -> dict:
    """variant_id -> True for assets the manifest marks as needing an AI label."""
    m = _read(os.path.join(base, "manifest.json"), {}) if base else {}
    if not isinstance(m, dict) or not isinstance(m.get("assets"), list):
        return {}
    return {a.get("variant_id"): True for a in m["assets"]
            if isinstance(a, dict) and a.get("ai_label_needed")}


def decisions_doc(slug: str, records: list[dict], scores: dict, now: dt.datetime) -> dict:
    """The per-post "decision card" (docs/tickets/ak-72-decision-card-dashboard-request.md)."""
    posts = []
    for r in sorted(records, key=lambda r: (str(r.get("date")), r["post_id"])):
        fh = r.get("feels_human") or {}
        hard = [x for x in r.get("reasons") or [] if r.get("verdict") == "reject"]
        sc = scores.get(r["post_id"]) if isinstance(scores, dict) else None
        s = sc.get("score") if isinstance(sc, dict) else None
        level = None if not isinstance(s, (int, float)) else "high" if s >= 70 else "medium" if s >= 50 else "low"
        rel = r.get("release") or {}
        ai = r.get("ai") or {}
        posts.append({
            "post_id": r["post_id"], "platform": r.get("platform"), "date": r.get("date"),
            "format": r.get("asset_type"), "angle": r.get("angle"),
            "checks": {"verdict": "blocked" if r.get("verdict") == "reject" else "pass",
                       "by": AGENT_ID, "failed": hard},
            "feels_human": {"verdict": fh.get("verdict") or "not_judged", "applied": bool(fh.get("applied")),
                            "by": AGENT_ID, "failed": fh.get("failed") or [], "advice": fh.get("advice") or [],
                            "code": fh.get("checks") or [],
                            "ai": ({"judged": True, "verdict": ai.get("verdict"),
                                    "why": (ai.get("reasons") or [None])[0]}
                                   if ai.get("verdict") else {"judged": False})},
            "guess": {"by": "g6_creative_intel", "level": level, "score": s,
                      "label": "a guess, not a promise"},
            "result": None,
            "reviewer_verdict": r.get("verdict"), "needs_owner": bool(r.get("escalate")),
            "owner": (r.get("owner") or {}).get("verdict"),
            "released": bool(rel.get("ok")), "released_why": rel.get("why") or "",
        })
    return {"schema": DECISION_SCHEMA, "generated_at": _now_iso(now), "book_slug": slug, "posts": posts}


def ai_task(post: dict, rules: dict, score: dict | None, recent: list[dict], names: list[str],
            audio: dict | None = None, video_format: dict | None = None) -> str:
    c = post.get("copy") or {}
    job = {
        "post": {k: post.get(k) for k in ("platform", "date", "angle", "hook", "hook_type", "season", "title",
                                         "text", "hashtags")}
        | {"alt_text": c.get("alt_text"), "on_screen_text": c.get("on_screen_text"), "board": post.get("board"),
           "asset_type": fmt(post)},
        "visual_files": names,
        "rules_checker": {"soft_findings": [r for r in rules["reasons"] if r != "passes every check"],
                          "would_escalate": rules["escalate"]},
        "ak55_quality_score": ({k: score.get(k) for k in ("score", "verdict", "components", "reasons", "suggestions",
                                                          "excluded")} if isinstance(score, dict) else None),
        "recent_posts_same_platform": [{"date": r.get("date"), "hook": r.get("hook"),
                                        "text": str(r.get("text") or "")[:200]} for r in recent[-6:]],
    }
    if audio is not None:
        job["audio"] = audio
    if video_format is not None:      # AK-61 checklist V4: length and shape per platform
        job["video_format"] = video_format
    return ("Review this post. First open each file in visual_files with the Read tool "
            f"({', '.join(names)}), then judge it against your rubric.\n\n"
            + json.dumps(job, ensure_ascii=False, indent=1))


URGENT_DAYS = 2      # AK-196: only the check of a post due within this many days is posting-critical (P1)


def review_priority(post: dict, now: dt.datetime) -> int:
    """AK-196: posting first. A check of a post due within URGENT_DAYS runs at P1 and may use the reserve past
    the day's cap; a check of a later post is P2 and stops at the cap. On 10 Dec every check ran at P1, so
    far-ahead checks (and their rewrites) used up the reserve and the posts due that day were never judged."""
    d = _due(post.get("date"))
    if d is None:
        return 2
    return 1 if (d - now.astimezone(C.TZ).date()).days <= URGENT_DAYS else 2


def ai_key(post: dict, base: str | None) -> tuple[str | None, str | None, dict | None, dict | None]:
    """The cache key of this exact version (words, media, brief, sound) -> (key, asset, audio, problem)."""
    asset = os.path.join(base, post["asset_path"]) if base and post.get("asset_path") else None
    if asset and os.path.isfile(asset):
        try:
            vis = _file_sha(asset)
        except OSError as e:          # AK-107: a file still being written/locked must not stop the whole run
            return None, asset, None, {"status": "unavailable",
                                       "why": f"the media file can't be read yet ({type(e).__name__})"}
    else:
        return None, asset, None, {"status": "unavailable",
                                   "why": "the image or video file is missing; the AI can't judge it"}
    try:          # text hash, line endings normalised: git may check the brief out as CRLF
        with open(AI_BRIEF, encoding="utf-8") as f:
            brief = hashlib.sha256(f.read().replace("\r\n", "\n").encode("utf-8")).hexdigest()[:16]
    except OSError:
        brief = "missing"
    key = f"{post['post_id']}|{post_sha(post)}|{vis}|{brief}"
    audio = audio_facts(asset)
    if audio is not None:      # a changed sound record (e.g. licence) is a new version to judge
        key += "|snd:" + hashlib.sha256(json.dumps(audio, sort_keys=True).encode()).hexdigest()[:12]
    return key, asset, audio, None


# ------------------------------------------------------ AK-200: batched checks ----
# One AI call judges up to BATCH_SIZE posts (soonest due first; AK-107 horizon rule per call). Before AK-200
# every post was its own call against a run-count cap (40 a day, 24 per agent), so at most ~24 posts a day could
# be judged and the posts due soon waited behind the queue (11 Dec: 61 held, the reviewer capped at 25/24).
# Each post keeps its own verdict, its own cache key and the same rubric and guardrails; a post whose part of the
# answer is inconsistent is simply left unjudged (asked again next run), never guessed.
BATCH_SIZE = 5


def contact_sheet(asset: str, out_path: str) -> str:
    """The post's visual as ONE image (a video's start, middle and end frames side by side, left to right), so a
    batch needs one Read per post. -> problem ("" = written)."""
    import tempfile
    import shutil
    tmp = tempfile.mkdtemp(prefix="ai_cs_")
    try:
        files, prob = visual_files(asset, tmp)
        if prob:
            return prob
        from PIL import Image
        ims = [Image.open(files[k]).convert("RGB") for k in sorted(files)]
        h = min(max(im.height for im in ims), 720)
        ims = [im.resize((max(1, int(im.width * h / im.height)), h)) for im in ims]
        gap = 12 if len(ims) > 1 else 0
        sheet = Image.new("RGB", (sum(im.width for im in ims) + gap * (len(ims) - 1), h), "white")
        x = 0
        for im in ims:
            sheet.paste(im, (x, 0))
            x += im.width + gap
        sheet.save(out_path, "JPEG", quality=85)
        return ""
    except (OSError, ValueError) as e:
        return f"the visual can't be prepared: {e}"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def batch_schema(pids: list[str]) -> dict:
    item = dict(AI_SCHEMA)
    item["required"] = ["post_id"] + list(AI_SCHEMA["required"])
    item["properties"] = {"post_id": {"type": "string", "enum": list(pids)}} | AI_SCHEMA["properties"]
    return {"type": "object", "additionalProperties": False, "required": ["reviews"],
            "properties": {"reviews": {"type": "array", "minItems": len(pids), "maxItems": len(pids),
                                       "items": item}}}


def batch_check(pids: list[str]):
    """Structure only: every post answered exactly once. A post whose own answer contradicts itself (ai_check) is
    dropped from the batch afterwards and judged next run, so one bad item never costs the other posts a retry."""
    def check(a: dict) -> list[str]:
        got = [r.get("post_id") for r in a.get("reviews") or [] if isinstance(r, dict)]
        miss = [p for p in pids if p not in got]
        dup = sorted({p for p in got if got.count(p) > 1})
        return ([f"no review for {', '.join(miss[:3])}"] if miss else []) + (
            [f"reviewed twice: {', '.join(dup[:3])}"] if dup else [])
    return check


def ai_review_batch(root: str, its: list[dict], now: dt.datetime, cache: dict, runner=None) -> dict:
    """its: [{"p", "j" (rules verdict), "score", "recent", "base"}] -> {post_id: result shaped like ai_review's}.
    Cached versions are answered from the cache; the rest go out together in one call."""
    import tempfile
    import shutil
    import ai_runtime as AI
    out: dict = {}
    cfg, _ = AI.config(root)
    live = []
    for it in its:
        p = it["p"]
        if it["j"]["verdict"] == "reject":
            out[p["post_id"]] = {"status": "skipped", "why": "a hard rule failed; the AI is not asked"}
            continue
        if not cfg["enabled"]:
            out[p["post_id"]] = {"status": "off", "why": "AI editor switched off (data/ai_config.json)"}
            continue
        key, asset, audio, prob = ai_key(p, it.get("base"))
        if prob:
            out[p["post_id"]] = prob
        elif key in cache:
            r = cache[key]
            out[p["post_id"]] = {"status": "cached", "answer": r["answer"], "why": "", "cost_usd": 0.0,
                                 "model": r.get("model"), "at": r.get("at")}
        else:
            live.append(dict(it, key=key, asset=asset, audio=audio))
    if not live:
        return out
    tmp = tempfile.mkdtemp(prefix="ai_vis_")
    try:
        files, parts, ready = {}, [], []
        for it in live:
            p = it["p"]
            name = f"post_{len(ready) + 1}.jpg"
            prob = contact_sheet(it["asset"], os.path.join(tmp, name))
            if prob:
                out[p["post_id"]] = {"status": "unavailable", "why": prob}
                continue
            files[name] = os.path.join(tmp, name)
            job = json.loads(ai_task(p, it["j"], it.get("score"), it.get("recent") or [], [name], it["audio"],
                                     _video_format(it["asset"])).split("\n\n", 1)[1])
            parts.append(f"### Post {len(ready) + 1}: post_id {p['post_id']}\n"
                         + json.dumps(job, ensure_ascii=False, indent=1))
            ready.append(it)
        if not ready:
            return out
        pids = [it["p"]["post_id"] for it in ready]
        task = (f"This job holds {len(ready)} separate posts. Judge EACH one on its own, exactly as you would "
                "judge a single post: same rubric, same rules, nothing carried from one post to another. For "
                "each post first open its image with the Read tool (a video's start, middle and end frames sit "
                "side by side in that image, left to right; the left one is what shows in the feed). Answer "
                "with one review per post in `reviews`, each carrying its post_id.\n\n" + "\n\n".join(parts))
        kw = {"runner": runner} if runner else {}
        prio = min(review_priority(it["p"], now) for it in ready)
        res = AI.run_job(root, AGENT_ID, f"batch{len(ready)}:" + pids[0], AI_BRIEF, task, batch_schema(pids),
                         files=files, check=batch_check(pids), now=now, priority=prio,
                         max_turns=len(ready) + 3, **kw)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    share = round(float(res.get("cost_usd") or 0) / len(ready), 6)
    if not res["ok"]:
        for it in ready:
            out[it["p"]["post_id"]] = {"status": res["status"], "why": res["why"], "cost_usd": share,
                                       "model": res.get("model"), "attempts": res.get("attempts")}
        return out
    by_id = {r["post_id"]: {k: v for k, v in r.items() if k != "post_id"} for r in res["answer"]["reviews"]}
    os.makedirs(g6(root, ""), exist_ok=True)
    with open(g6(root, "ai_reviews.jsonl"), "a", encoding="utf-8") as f:
        for it in ready:
            pid, ans = it["p"]["post_id"], by_id[it["p"]["post_id"]]
            errs = ai_check(ans)
            if errs:
                out[pid] = {"status": "invalid", "why": "; ".join(errs), "cost_usd": share, "model": res["model"],
                            "attempts": res.get("attempts")}
                continue
            row = {"key": it["key"], "post_id": pid, "by": AI_VERSION, "model": res["model"], "at": _now_iso(now),
                   "cost_usd": share, "duration_ms": res["duration_ms"], "answer": ans, "batch": len(ready)}
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
            cache[it["key"]] = row
            out[pid] = {"status": "ok", "answer": ans, "why": "", "cost_usd": share, "model": res["model"],
                        "at": row["at"], "attempts": res.get("attempts")}
    return out


def ai_review(root: str, post: dict, rules: dict, score: dict | None, recent: list[dict], base: str | None,
              now: dt.datetime, cache: dict, mode: str, runner=None) -> dict:
    """-> {"status": ok|cached|unavailable|capped|off|skipped, "answer", "why", "cost_usd", "model"}.
    mode: "live" may call the model; "cache" only reuses earlier verdicts (dry runs)."""
    import tempfile
    import shutil
    import ai_runtime as AI
    if rules["verdict"] == "reject":
        return {"status": "skipped", "why": "a hard rule failed; the AI is not asked"}
    cfg, _ = AI.config(root)
    if not cfg["enabled"]:
        return {"status": "off", "why": "AI editor switched off (data/ai_config.json)"}
    key, asset, audio, prob = ai_key(post, base)
    if prob:
        return prob
    if key in cache:
        r = cache[key]
        return {"status": "cached", "answer": r["answer"], "why": "", "cost_usd": 0.0, "model": r.get("model"),
                "at": r.get("at")}
    if mode != "live":
        return {"status": "unavailable", "why": "no AI verdict for this version yet (dry run or this run's "
                                                "AI limit); judged on the next run"}
    tmp = tempfile.mkdtemp(prefix="ai_vis_")
    try:
        files, prob = visual_files(asset, tmp)
        if prob:
            return {"status": "unavailable", "why": prob}
        kw = {"runner": runner} if runner else {}
        kw["priority"] = review_priority(post, now)
        res = AI.run_job(root, AGENT_ID, post["post_id"], AI_BRIEF, ai_task(post, rules, score, recent, list(files), audio,
                                 _video_format(asset)),
                         AI_SCHEMA, files=files, check=ai_check, now=now, **kw)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    if not res["ok"]:
        return {"status": res["status"], "why": res["why"], "cost_usd": res["cost_usd"], "model": res["model"],
                "attempts": res["attempts"]}
    row = {"key": key, "post_id": post["post_id"], "by": AI_VERSION, "model": res["model"], "at": _now_iso(now),
           "cost_usd": res["cost_usd"], "duration_ms": res["duration_ms"], "answer": res["answer"]}
    os.makedirs(g6(root, ""), exist_ok=True)
    with open(g6(root, "ai_reviews.jsonl"), "a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")
    cache[key] = row
    return {"status": "ok", "answer": res["answer"], "why": "", "cost_usd": res["cost_usd"], "model": res["model"],
            "at": row["at"], "attempts": res["attempts"]}


def combine(rules: dict, ai: dict) -> dict:
    """Rules verdict + AI editor -> the reviewer's verdict. Guardrails win; AI failure fails closed."""
    j = dict(rules)
    j["rules_verdict"] = rules["verdict"]
    j["ai"] = {k: ai.get(k) for k in ("status", "why", "model", "cost_usd")} | (
        {"verdict": ai["answer"]["verdict"], "scores": ai["answer"]["scores"],
         "what_i_saw": ai["answer"]["what_i_saw"], "reasons": ai["answer"]["reasons"],
         "fixes": ai["answer"]["fixes"], "escalate_why": ai["answer"]["escalate_why"]}
        if ai.get("answer") else {})
    if rules["verdict"] == "reject":
        return j                                    # guardrail: final, the AI never overrides it
    rules_esc = list(rules.get("_esc_all") or rules["escalate"])
    if ai["status"] == "off":
        return j                                    # AI not switched on: AK-57 rules behaviour, labelled
    if ai["status"] not in ("ok", "cached"):        # wanted the AI, didn't get it: never auto-release
        if j["verdict"] == "approve":
            # AK-107: "not judged yet" is the AI editor's queue, not the owner's. It is never released
            # (release() checks ai_pending); she is asked only once the AI has judged it, and only for
            # what still needs a person then (novelty is waived by an AI approval, so it is left out).
            novel = set(rules.get("_novel") or [])
            j["ai_pending"] = f"waiting for the AI editor ({ai.get('why') or ai['status']})"
            j["after_ai"] = [e for e in rules_esc if e not in novel]
            j["escalate"] = []
        return j
    a = ai["answer"]
    hard_revise = [r for r in rules["reasons"] if rules["verdict"] == "revise"
                   and not r.startswith(SOFT_RULES)]
    notes = [x for x in (a["fixes"] or a["reasons"]) if str(x).strip()] if a["verdict"] in ("revise", "reject") else []
    advice = [x for x in notes if look_only(x)]
    if advice:
        j["ai_advice"] = [f"AI editor (advice, not a hold): {x}" for x in advice]
    held = [x for x in notes if x not in advice]
    if a["verdict"] == "reject" and held:
        j.update(verdict="reject", reasons=[f"AI editor: {x}" for x in a["reasons"]], escalate=[])
    elif (a["verdict"] in ("revise", "reject") and held) or hard_revise:
        fixes = [f"AI editor: {x}" for x in held]
        j.update(verdict="revise", reasons=hard_revise + fixes, escalate=[])
    elif a["verdict"] in ("revise", "reject"):
        j["verdict"] = "approve"                   # look notes only: advice, logged, never a hold
        j["reasons"] = list(j["ai_advice"])
        j["escalate"] = [e for e in rules_esc if e not in set(rules.get("_novel") or [])]
    else:
        j["verdict"] = "approve"
        j["reasons"] = [f"AI editor: {x}" for x in a["reasons"]]
        ai_esc = [f"AI editor asks you: {a['escalate_why']}"] if a["verdict"] == "escalate" else []
        # AK-88: the AI editor saw this post and approved it outright, so novelty alone no longer needs
        # the owner. Every other escalation (health near-miss, brands, @mentions, borderline, breaker) stays.
        novel = set() if ai_esc else set(rules.get("_novel") or [])
        j["escalate"] = [e for e in rules_esc if e not in novel] + ai_esc
        if novel:
            j["novelty_waived"] = sorted(novel)
    return j


# AK-88 lead ruling, 24 Nov: the AI editor's notes on colour, crop and look are advice, not a hold. The bold
# marker palette is the brand look chosen in AK-102 ("style stays consistent"); the editor kept asking for the
# opposite ("restrained autumn palette", "re-crop", "drop the rainbow"), words can't fix a picture, so every
# rewrite failed and the posts were withdrawn. Look notes are logged (record["ai_advice"]) for the Performance
# Reader and Creative Intel. A note that also names a hard matter (looks real or AI-made, health, brand,
# wrong book, missing file) is never treated as look-only.
LOOK_NOTE = re.compile(r"\b(colou?r|recolou?r|palette|saturat|pastel|rainbow|stripe|hue|tone|warm|muted|texture|"
                       r"crop|re-crop|margin|drop[- ]shadow|card|frame|zoom|fill(s|ed)? the|composition|layout|"
                       r"opening|open with|first frame|on-screen|overlay|band)\b", re.I)
HARD_NOTE = re.compile(r"\b(real(istic)?|photo|footage|human hand|ai[- ]made|ai[- ]generated|looks? ai|health|anxiety|"
                       r"therap|cure|medical|trademark|brand name|disney|@|wrong book|not in (its|the) title|missing|"
                       r"unreadable|can'?t be (opened|read)|caption|word|text says|title|hashtag|claim)\b", re.I)


def look_only(note: str) -> bool:
    """True when an AI editor note is about the picture's look only (advice since 24 Nov; config/brand_rules.yaml
    look.ai_look_notes settles it for good, AK-201)."""
    if _BR is not None and not _BR.look_notes_are_advice():
        return False
    n = str(note or "")
    return bool(LOOK_NOTE.search(n)) and not HARD_NOTE.search(n)


# ------------------------------------------------------------ history ----
def _ledger(root: str) -> tuple[dict, list[str]]:
    return C.read_ledger(g6(root, "post_ledger.jsonl"))


def seen_on_platform(ledger: dict, answers: dict, posts_by_id: dict) -> dict:
    """platform -> {"angles", "formats"} of posts already sent, or explicitly approved by the owner."""
    out: dict[str, dict] = {}

    def add(p):
        s = out.setdefault(p.get("platform"), {"angles": set(), "formats": set()})
        if p.get("angle"):
            s["angles"].add(p["angle"])
        if fmt(p):
            s["formats"].add(fmt(p))
    for r in ledger.values():
        if r.get("status") in C.FINAL:
            add(r)
    for pid, a in answers.items():
        if a.get("ok") and pid in posts_by_id:
            add(posts_by_id[pid])
    return out


# ---------------------------------------------------------- calibration ----
def calibration(root: str, cfg: dict, records: list[dict], answers: dict, now: dt.datetime) -> dict:
    """Agreement between the reviewer's approvals and the owner. Events are kept once per post."""
    path = g6(root, "reviewer_calibration.json")
    cal = _read(path, None)
    notes = []
    if not isinstance(cal, dict) or not isinstance(cal.get("events"), dict):
        if cal is not None:
            notes.append("reviewer_calibration.json was unreadable; restarted")
        cal = {"events": {}}
    ev = cal["events"]
    for r in records:
        if r["verdict"] != "approve" or r["escalate"]:
            continue
        a, pid = answers.get(r["post_id"]), r["post_id"]
        a_at = _parse((a or {}).get("at"))
        rev_at = _parse(r.get("queued_at"))
        if a and a_at and rev_at and a_at >= rev_at:
            kind = "stopped" if a.get("stop") else "agreed" if a.get("ok") else "changed"
            if ev.get(pid, {}).get("kind") != kind:
                ev[pid] = {"kind": kind, "at": a.get("at"), "text": str(a.get("text") or "")[:200]}
        elif r["release"]["ok"] and pid not in ev:
            ev[pid] = {"kind": "cleared", "at": _now_iso(now)}
    decided = sorted(ev.items(), key=lambda kv: str(kv[1].get("at")))
    last = [k for _, k in decided][-int(cfg["calibration_window"]):]
    stops = sum(1 for e in last if e["kind"] in ("stopped", "changed"))
    n = len(decided)
    agree = sum(1 for _, e in decided if e["kind"] in ("cleared", "agreed"))
    breaker = None
    if stops >= cfg["calibration_max_stops"]:
        breaker = (f"reviewer paused itself: you stopped or changed {stops} of its last {len(last)} "
                   "picks, so it asks you about every post until you approve more of its picks")
    cal.update({"updated": _now_iso(now), "decided": n, "agreed": agree, "disagreed": n - agree,
                "agreement_rate": round(agree / n, 3) if n else None,
                "cold_start": n < cfg["cold_start_n"], "last_window_stops": stops, "breaker": breaker,
                "disagreements": [{"post_id": k, **e} for k, e in decided if e["kind"] in ("stopped", "changed")][-20:]})
    cal["notes"] = notes
    return cal


# --------------------------------------------------------------- review ----
def _reviews_log(root: str) -> tuple[dict, int]:
    """(post_id, sha) -> first approve time + latest record; bad lines counted, never trusted."""
    out, bad = {}, 0
    path = g6(root, "reviews.jsonl")
    if not os.path.exists(path):
        return out, bad
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            if not line.strip():
                continue
            try:
                r = json.loads(line)
                key = (r["post_id"], r["sha"])
            except (ValueError, KeyError, TypeError):
                bad += 1
                continue
            cur = out.setdefault(key, {"first_approve": None, "last": None})
            if r.get("verdict") == "approve" and not r.get("escalate") and not cur["first_approve"]:
                cur["first_approve"] = r.get("at")
            cur["last"] = r
    return out, bad


def _week_approvals(root: str) -> dict:
    """data/g6/approvals.json ("book|post_id" -> {sha, approved_at, via}); {} if missing or unreadable."""
    try:
        with open(g6(root, "approvals.json"), encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def release(rec: dict, cfg: dict, now: dt.datetime, paused: bool) -> dict:
    """May this post go out without the owner's explicit approval? Fails closed."""
    if paused:
        return {"ok": False, "why": "PAUSE is on"}
    if rec["verdict"] != "approve":
        return {"ok": False, "why": f"reviewer said {rec['verdict']}: " + "; ".join(rec["reasons"][:2])}
    # AK-107: an unjudged post is held unless the owner-OK gate is off and the breaker is not on
    # (then the code checks alone release it, through the veto window). ai_required defaults to held.
    if rec.get("ai_pending") and rec.get("ai_required", True):
        return {"ok": False, "why": rec["ai_pending"]}
    if rec.get("held"):                 # AK-107: a code check did not run; re-checked next run, not her job
        return {"ok": False, "why": "held: a code check did not run: " + "; ".join(rec["held"][:2])}
    if rec["escalate"]:
        return {"ok": False, "why": "needs your explicit OK: " + "; ".join(rec["escalate"][:2])}
    dl, q = _parse(rec.get("deadline")), _parse(rec.get("queued_at"))
    if not dl or not q:
        return {"ok": False, "why": "no veto deadline (bad date)"}
    if cfg.get("owner_ok_gate", True) and q > dl - dt.timedelta(hours=cfg["min_notice_h"]):
        return {"ok": False, "why": f"listed too late for the veto window (less than "
                                    f"{cfg['min_notice_h']} h before the deadline); needs your OK"}
    if now < dl:
        return {"ok": False, "why": f"in the veto window until {dl.astimezone(C.TZ):%a %H:%M}"}
    return {"ok": True, "why": ""}


def no_owner_gate(j: dict, breaker: bool) -> dict:
    """AK-107, owner_ok_gate off: nothing waits for the owner. Wording risks go back to the writer;
    every other escalation is waived and logged; an unjudged post may go out on the code checks
    (veto window still applies) unless the calibration breaker is on."""
    if j["verdict"] != "approve":
        return j
    j = dict(j)
    esc = list(j.get("escalate") or []) + list(j.get("after_ai") or [])
    fix = [e for e in esc if e.startswith(REWRITE_ESC)]
    if fix:
        return j | {"verdict": "revise", "escalate": [], "reasons": [f"rewrite needed: {e}" for e in fix],
                    "after_ai": [], "ai_required": True}
    hold = sorted({e for e in esc if e.startswith(HOLD_ESC)})
    if hold:
        j["held"] = hold
    esc = [e for e in esc if not e.startswith(HOLD_ESC)]
    if esc:
        j["waived"] = sorted(set(esc))
    j["escalate"], j["after_ai"] = [], []
    j["ai_required"] = breaker
    if j.get("ai_pending") and not breaker:
        j["released_without_ai"] = "not judged by the AI editor yet; goes out on the code checks if still unjudged at its slot"
    return j


# ------------------------------------------------- AI editor queue (AK-107) ----
def _due(date_s) -> dt.date | None:
    try:
        return dt.date.fromisoformat(str(date_s))
    except ValueError:
        return None


def ai_skip_why(j: dict, book_open: bool, due: dt.date | None, gate_off: bool = False) -> str | None:
    """Why this post gets no new AI check now (None = it should get one). A saved verdict is still used."""
    if not book_open:
        return "book not live yet; judged once its Amazon link is in"
    if due is None:
        return "no usable post date, so it can't be scheduled"
    if j["verdict"] == "revise" and any(not r.startswith(SOFT_RULES) for r in j["reasons"]):
        return "the writer rewrites it first; the new version is judged"
    if gate_off and j["verdict"] == "approve" and any(e.startswith(REWRITE_ESC) for e in j.get("escalate") or []):
        return "the writer rewrites its wording first; the new version is judged"
    return None


def ai_queue(records: dict, now: dt.datetime, horizon: int, root: str) -> dict:
    """The AI editor's own queue: unjudged posts that can go out, soonest first, and how many checks a
    day that needs against the shared daily cap. Earliest-deadline-first: the posts due within k days
    need ceil(n_k / k) checks a day; the busiest k sets the need. New drafts keep arriving, so the
    steady flow (posts due in the window / days, plus one more check for each rewrite) counts too."""
    import ai_runtime as AI
    import math
    today = now.astimezone(C.TZ).date()
    wanted = [r for r in records.values() if r.get("ai_wanted")]
    pend = sorted((r for r in wanted if r.get("ai_pending")), key=lambda r: (str(r.get("date")), r["post_id"]))
    days = {r["post_id"]: max(0, ((_due(r.get("date")) or today) - today).days) for r in wanted}
    soon = [r for r in pend if days[r["post_id"]] <= horizon]
    edf = max([math.ceil(sum(1 for r in soon if days[r["post_id"]] < k) / k) for k in range(1, horizon + 1)] or [0])
    flow = [r for r in wanted if days[r["post_id"]] < horizon]
    judged = [r for r in wanted if (r.get("ai") or {}).get("status") in ("ok", "cached")]
    redo = (sum(1 for r in judged if r["verdict"] == "revise") / len(judged)) if judged else 0.5
    steady = math.ceil(len(flow) / max(1, horizon) * (1 + redo))
    need = max(edf, steady)
    cfg, _ = AI.config(root)
    s = AI.summary(root, now)
    others = sum(int(v.get("runs") or 0) for k, v in (s.get("by_agent_today") or {}).items() if k != AGENT_ID)
    cap = int(cfg["daily_cap_runs"])
    recommended = math.ceil((need + others) * 1.25)
    return {"count": len(pend), "due_soon": len(soon), "horizon_days": horizon,
            "not_needed_now": sum(1 for r in records.values() if r.get("ai_pending") and not r.get("ai_wanted")),
            "need_per_day": need, "need_edf": edf, "need_steady": steady, "rewrite_share": round(redo, 2),
            "other_agents_runs_today": others, "cap_runs": cap, "cap_enabled": bool(cfg["enabled"]),
            "enough": (need + others) <= cap, "recommended_cap_runs": recommended,
            "items": [{"post_id": r["post_id"], "book": r["book"], "platform": r["platform"], "date": r["date"],
                       "why": r["ai_pending"]} for r in pend]}


def review(root: str, books: list[dict], rows: list[dict], now: dt.datetime, write: bool = True,
           ai_mode: str | None = None, ai_runner=None, ai_deadline: float | None = None) -> dict:
    """books: [{"slug", "title", "posts" (revisions applied), "scores" (scores.json doc),
    "base" (marketing dir)}]. Returns {"records": {post_id: rec}, ...}; writes the log, queue,
    requests, calibration, state and needs when `write`.
    ai_mode: "live" (may call the AI editor; the default when writing), "cache" (reuse earlier AI
    verdicts only; the default for dry runs). The AI is used only if data/ai_config.json enables it."""
    ai_mode = ai_mode or ("live" if write else "cache")
    ai_cache = _ai_cache(root)
    import ai_runtime as AI
    ai_live, ai_max = 0, int(AI.config(root)[0]["max_jobs_per_run"])
    ai_stats = {"ok": 0, "cached": 0, "unavailable": 0, "capped": 0, "off": 0, "skipped": 0, "cost_usd": 0.0}
    cfg, cfg_notes = config(root)
    answers = post_answers(rows)
    ledger, ledger_bad = _ledger(root)
    log, log_bad = _reviews_log(root)
    paused = os.path.exists(g6(root, "PAUSE"))
    posts_by_id = {p["post_id"]: p for b in books for p in b["posts"] if isinstance(p, dict) and p.get("post_id")}
    seen = seen_on_platform(ledger, answers, posts_by_id)
    prev_cal = _read(g6(root, "reviewer_calibration.json"), {}) or {}
    ctx = {"seen": seen, "breaker": prev_cal.get("breaker") if isinstance(prev_cal, dict) else None}
    cut = now - dt.timedelta(days=30)
    history = [r for r in ledger.values() if (_parse(r.get("due_at")) or now) >= cut]
    records, new_log = {}, []
    ai_made: dict = {}
    facts_by: dict = {}
    first_flagged: set = set()
    # Pass 1 (AK-107): the rules, in the same order as always (near-duplicate checks read the drafts
    # judged before), so the AI checks below can be spent by need instead of in file order.
    items: list[dict] = []
    for b in books:
        scores = {x.get("post_id"): x for x in ((b.get("scores") or {}).get("posts") or [])
                  if isinstance(x, dict)} if isinstance(b.get("scores"), dict) else {}
        book_open = b.get("live", True) is True     # golive / load_books say; a caller that doesn't = open
        for p in sorted((p for p in b["posts"] if isinstance(p, dict) and p.get("post_id")),
                        key=lambda p: (str(p.get("date")), p["post_id"])):
            pid, sha = p["post_id"], post_sha(p)
            if ledger.get(pid, {}).get("status") in C.FINAL:
                continue                       # already sent: nothing left to judge
            j = judge(p, fresh_score(scores.get(pid), p, (b.get("scores") or {}).get("generated_at")
                                     if isinstance(b.get("scores"), dict) else None), history, ctx, cfg)
            if b["slug"] not in facts_by:
                facts_by[b["slug"]] = book_facts(b.get("base"))
            j = apply_facts(j, p, facts_by[b["slug"]])
            asset_abs = (os.path.join(b["base"], str(p["asset_path"]).replace(chr(92), "/"))
                         if b.get("base") and p.get("asset_path") else None)
            af = audio_facts(asset_abs)
            j = apply_audio(j, af)
            j = apply_sound_gate(j, p, af)                    # AK-109: sound measured, not heard
            j = apply_video_shape(j, p, asset_abs)            # AK-102: opening and ending, measured
            recent = [h for h in history if h.get("platform") == p.get("platform")]
            if b["slug"] not in ai_made:
                ai_made[b["slug"]] = _ai_generated(b.get("base"))
            j = apply_feels_human(j, feels_human(p, asset_abs, recent,
                                                 bool(ai_made[b["slug"]].get(p.get("asset_variant_id")))), p)
            history.append({"post_id": pid, "platform": p.get("platform"), "text": p.get("text"),
                            "hook": p.get("hook"), "date": p.get("date"),
                            "asset_variant_id": p.get("asset_variant_id"), "status": "draft"})
            items.append({"b": b, "p": p, "pid": pid, "sha": sha, "j": j, "recent": recent,
                          "score": scores.get(pid), "due": _due(p.get("date")),
                          "skip": ai_skip_why(j, book_open, _due(p.get("date")), not cfg["owner_ok_gate"])})

    # Pass 2: AI checks by need. Only posts that can go out (live book, a real date, not about to be
    # rewritten), soonest first; nothing beyond the horizon while a sooner post is still unjudged.
    # Every post still reuses a saved verdict for its exact version.
    today, horizon = now.astimezone(C.TZ).date(), int(cfg["ai_horizon_days"])
    order = sorted(items, key=lambda it: (it["skip"] is not None, it["due"] or dt.date.max, it["pid"]))
    # AK-200: every post first gets its saved verdict (cache); the posts still unjudged that can go out are then
    # checked live, BATCH_SIZE to a call (the day's cap counts calls), soonest first. AK-107's rule holds per call:
    # a post past the horizon is tried only once every sooner post has a verdict. `ai_live_days` (optional) keeps
    # live checks to posts due that soon.
    for it in order:
        it["ai"] = ai_review(root, it["p"], it["j"], it["score"], it["recent"], it["b"].get("base"), now, ai_cache,
                             "cache", ai_runner)
    stop_live = None                           # capped / plan limit / governor: later calls would be too
    live_days = cfg.get("ai_live_days")
    want = [it for it in order if it["skip"] is None and it["ai"]["status"] == "unavailable"
            and str(it["ai"].get("why", "")).startswith("no AI verdict")
            and (live_days is None or (it["due"] is not None and (it["due"] - today).days <= int(live_days)))]

    def is_far(it):
        return it["due"] is not None and (it["due"] - today).days > horizon
    for group in ([it for it in want if not is_far(it)], [it for it in want if is_far(it)]):
        if group and is_far(group[0]) and any(it["skip"] is None and it["ai"]["status"] not in
                                              ("ok", "cached", "off", "skipped") and not is_far(it) for it in order):
            break                              # AK-107: a sooner post is still unjudged
        for k in range(0, len(group) if ai_mode == "live" else 0, BATCH_SIZE):
            timed_out = ai_deadline is not None and _time.monotonic() >= ai_deadline
            if stop_live or timed_out or ai_live >= ai_max:
                break
            chunk = group[k:k + BATCH_SIZE]
            if len(chunk) == 1:                # one post: the single-post call, as before AK-200
                it = chunk[0]
                ai = ai_review(root, it["p"], it["j"], it["score"], it["recent"], it["b"].get("base"), now,
                               ai_cache, "live", ai_runner)
                ai_live += "attempts" in ai
                it["ai"] = ai
                if ai["status"] in ("capped", "usage_limit", "deferred"):
                    stop_live = ai["status"]
                continue
            got = ai_review_batch(root, [{"p": it["p"], "j": it["j"], "score": it["score"], "recent": it["recent"],
                                          "base": it["b"].get("base")} for it in chunk], now, ai_cache, ai_runner)
            ai_live += any("attempts" in g for g in got.values())
            for it in chunk:
                it["ai"] = got.get(it["pid"], it["ai"])
                if it["ai"]["status"] in ("capped", "usage_limit", "deferred"):
                    stop_live = it["ai"]["status"]
    for it in order:
        ai = it["ai"]
        if ai["status"] not in ("ok", "cached", "off", "skipped") and it["skip"] is not None:
            ai = it["ai"] = {**ai, "status": "queued", "why": it["skip"]}
        st_ = "unavailable" if ai["status"] in ("timeout", "invalid") else ai["status"]
        ai_stats[st_] = ai_stats.get(st_, 0) + 1
        ai_stats["cost_usd"] += float(ai.get("cost_usd") or 0)
    ai_stats["batches"] = ai_live

    # Pass 3: combine and record, in the original order.
    for it in items:
        b, p, pid, sha = it["b"], it["p"], it["pid"], it["sha"]
        j = combine(it["j"], it["ai"])
        j.pop("_esc_all", None)
        plat = p.get("platform")
        if j["verdict"] == "approve" and not seen.get(plat) and not j.get("ai_pending"):
            if plat in first_flagged:      # only the earliest is escalated; the rest wait for it
                j["escalate"] = [x for x in j["escalate"] if not x.startswith("first post")] + \
                    [f"waits for your OK on the first {plat} post"]
            first_flagged.add(plat)
        if not cfg["owner_ok_gate"]:
            j = no_owner_gate(j, bool(ctx["breaker"]))
            if str(it["skip"] or "").startswith("book not live") and j.get("ai_pending"):
                j["ai_required"] = True        # can't post yet anyway: wait for the AI check once it is live
                j.pop("released_without_ai", None)
        dl = deadline_for(p.get("date"), cfg)
        prev = log.get((pid, sha), {})
        last = prev.get("last") or {}
        changed = (last.get("verdict"), last.get("escalate"), last.get("reasons")) != \
            (j["verdict"], j["escalate"], j["reasons"])
        at = _now_iso(now)
        held_for_ai = (j.get("ai_pending") and j.get("ai_required", True)) or j.get("held")
        queued = prev.get("first_approve") or (at if j["verdict"] == "approve" and not j["escalate"]
                                               and not held_for_ai else None)
        rec = {"post_id": pid, "book": b["slug"], "platform": plat, "date": p.get("date"), "sha": sha,
               **j, "at": at if changed else last.get("at", at), "queued_at": queued,
               "deadline": dl.isoformat() if dl else None, "hook": p.get("hook"),
               "angle": p.get("angle"), "asset_type": fmt(p),
               "asset_path": os.path.relpath(os.path.join(b.get("base") or "", p["asset_path"]), root)
               .replace("\\", "/") if p.get("asset_path") and b.get("base") else None,
               "text_excerpt": str(p.get("text") or "")[:160], "ai_wanted": it["skip"] is None}
        rec["release"] = release(rec, cfg, now, paused)
        a = answers.get(pid)
        rec["owner"] = ({"verdict": "stop" if a.get("stop") else "approved" if a.get("ok") else "change",
                          "at": a.get("at")} if a else None)
        if rec["owner"] is None:
            # Her gallery "approve the whole week" is stored in approvals.json per post, pinned to the
            # content hash. It counts as her explicit OK for this exact text (12 Nov: she approved all
            # 22, yet was asked again for the 4 first posts). Changed text (other sha) asks again.
            wk = _week_approvals(root).get(f"{b['slug']}|{pid}") or {}
            if wk.get("approved_at") and wk.get("sha") == sha:
                rec["owner"] = {"verdict": "approved", "at": wk["approved_at"], "via": wk.get("via", "week")}
        records[pid] = rec
        if changed:
            new_log.append({k: rec[k] for k in ("post_id", "book", "platform", "sha", "verdict",
                                                "reasons", "escalate", "score", "at", "rules_verdict")}
                           | {"by": VERSION, "ai": {k: rec["ai"].get(k) for k in ("status", "verdict", "model")}})
    cal = calibration(root, cfg, list(records.values()), answers, now)
    if cal.get("breaker") and not ctx["breaker"]:      # tripped by this run's stops: applies now
        for rec in records.values():
            if not cfg["owner_ok_gate"]:                # AK-107: the breaker makes the AI editor required
                if rec.get("ai_pending"):
                    rec["ai_required"] = True
                    rec["release"] = release(rec, cfg, now, paused)
            elif rec["verdict"] == "approve" and not rec["escalate"] and not rec.get("ai_pending"):
                rec["escalate"] = [cal["breaker"]]
                rec["release"] = release(rec, cfg, now, paused)
    late = late_stops(ledger, answers, now)
    ai_stats["cost_usd"] = round(ai_stats["cost_usd"], 4)
    out = {"records": records, "cfg": cfg, "ai_stats": ai_stats, "ai_mode": ai_mode, "cfg_notes": cfg_notes, "calibration": cal, "late_stops": late,
           "paused": paused, "errors": ([f"reviews.jsonl: {log_bad} unreadable line(s) ignored"] if log_bad else [])
           + ([f"post ledger: {len(ledger_bad)} corrupt line(s)"] if ledger_bad else [])}
    out["ai_queue"] = ai_queue(records, now, horizon, root)
    if write:
        if new_log:
            os.makedirs(g6(root, ""), exist_ok=True)
            with open(g6(root, "reviews.jsonl"), "a", encoding="utf-8") as f:
                for r in new_log:
                    f.write(json.dumps(r, ensure_ascii=False) + "\n")
        _write(g6(root, "reviewer_calibration.json"), cal)
        queue_err = _check_queue(root)
        if queue_err:
            out["errors"].append(queue_err)
        _write(g6(root, "veto_queue.json"), veto_doc(records, cfg, cal, now, paused, late)
               | {"ai_queue": out["ai_queue"]})
        _write(g6(root, "review_requests.json"), requests_doc(records, now))
        for b in books:      # AK-72: one decision card per post, beside the posts it describes
            if not b.get("base"):
                continue
            sc = {x.get("post_id"): x for x in ((b.get("scores") or {}).get("posts") or [])
                  if isinstance(x, dict)} if isinstance(b.get("scores"), dict) else {}
            try:
                _write(os.path.join(b["base"], "posts", "decisions.json"),
                       decisions_doc(b["slug"], [r for r in records.values() if r["book"] == b["slug"]], sc, now))
            except OSError as e:
                out["errors"].append(f"decision cards for {b['slug']} not written: {e}")
        write_state(root, out, now)
    out["logged"] = len(new_log)
    return out


def late_stops(ledger: dict, answers: dict, now: dt.datetime) -> list[dict]:
    """A Stop that arrived after the post was already handed to Buffer / YouTube."""
    out = []
    for pid, a in answers.items():
        r = ledger.get(pid)
        if not a.get("stop") or not r or r.get("status") not in C.FINAL:
            continue
        sent_at = _parse(r.get("status_at"))
        due = _parse(r.get("due_at"))
        if sent_at and _parse(a.get("at")) and _parse(a["at"]) >= sent_at:
            out.append({"post_id": pid, "platform": r.get("platform"), "stop_at": a["at"], "sent_at": r.get("status_at"),
                        "due_at": r.get("due_at"), "already_out": bool(due and due <= now)})
    return out


def _check_queue(root: str) -> str | None:
    """The queue file is derived (rebuilt every run); a corrupt one is reported, never trusted."""
    p = g6(root, "veto_queue.json")
    if os.path.exists(p) and not isinstance(_read(p), dict):
        return "veto_queue.json was corrupt; rebuilt from the review log"
    return None


# --------------------------------------------------------------- outputs ----
def veto_doc(records: dict, cfg: dict, cal: dict, now: dt.datetime, paused: bool, late: list) -> dict:
    """The dashboard's evening card: per post date, what goes out unless the owner stops it."""
    windows: dict[str, dict] = {}
    escalated = []
    for r in records.values():
        if r["verdict"] != "approve":
            continue
        if r["escalate"] or (r["owner"] or {}).get("verdict") == "approved":
            if not r["owner"] or r["owner"]["verdict"] != "approved":
                escalated.append({k: r[k] for k in ("post_id", "book", "platform", "date", "hook", "asset_path",
                                                    "text_excerpt", "score")} | {"why": r["escalate"],
                                                                                 "reply": f"[{r['post_id']}] Approved"})
            continue
        dl = r["deadline"]
        w = windows.setdefault(r["date"], {"for_date": r["date"], "deadline": dl,
                                           "open": bool(dl and now < _parse(dl)), "posts": []})
        st = ("stopped" if (r["owner"] or {}).get("verdict") == "stop"
              else "changed" if (r["owner"] or {}).get("verdict") == "change"
              else "cleared" if r["release"]["ok"] else "goes_unless_stopped"
              if "veto window" in r["release"]["why"] else "held")
        w["posts"].append({k: r[k] for k in ("post_id", "book", "platform", "hook", "asset_path", "text_excerpt",
                                             "score", "asset_type")}
                          | {"state": st, "why": r["release"]["why"], "stop_reply": f"[{r['post_id']}] Stop"})
    ws = sorted(windows.values(), key=lambda w: w["for_date"])
    for w in ws:
        w["count"] = sum(1 for p in w["posts"] if p["state"] in ("goes_unless_stopped", "cleared"))
        w["headline"] = (f"These {w['count']} posts go out on {w['for_date']} unless you stop them "
                         f"(deadline {_parse(w['deadline']).astimezone(C.TZ):%a %H:%M})" if w["deadline"] else "")
    tomorrow = (now.astimezone(C.TZ).date() + dt.timedelta(days=1)).isoformat()
    return {"schema": "g6.veto_queue/v1", "updated": _now_iso(now), "ticket": TICKET,
            "deadline_local": cfg["veto_deadline"], "min_notice_h": cfg["min_notice_h"], "tz": "America/Toronto",
            "reply_need_id": VETO_NEED, "paused": paused,
            "tonight": next((w for w in ws if w["for_date"] == tomorrow), None),
            "windows": ws, "escalated": escalated, "late_stops": late,
            "agreement": {k: cal.get(k) for k in ("agreement_rate", "decided", "agreed", "disagreed",
                                                  "cold_start", "breaker")}}


def requests_doc(records: dict, now: dt.datetime) -> dict:
    reqs = [{"book": r["book"], "post_id": r["post_id"], "verdict": r["verdict"], "reasons": r["reasons"],
             "reviewed_at": r["at"]} for r in records.values() if r["verdict"] in ("revise", "reject")]
    return {"schema": "g6.review_requests/v1", "updated": _now_iso(now),
            "note": "Content Reviewer verdicts for the Content Writer side. Redraft a 'revise' with "
                    "python tools/agents/g6_golive.py revise <book> <post_id> --text-file f.txt; "
                    "the new words are reviewed again on the next run. A 'reject' is not redrafted, "
                    "except 'wrong fact about the book' (AK-72): correct the sentence and it is reviewed again.",
            "requests": reqs}


def needs_items(out: dict) -> list[dict]:
    recs = out["records"].values()
    esc = [r for r in recs if r["verdict"] == "approve" and r["escalate"]
           and not ((r["owner"] or {}).get("verdict") in ("approved", "stop"))
           and not any(x.startswith("waits for your OK") for x in r["escalate"])]
    items = []
    if esc:
        items.append({"id": ESCALATE_NEED,
                      "what": f"Look at {len(esc)} post(s) the reviewer won't send without your OK",
                      "where": "Dashboard > Marketing gallery: reply '[post_id] Approved' (or Change: / Stop)",
                      "why": "; ".join(sorted({x for r in esc for x in r["escalate"]}))[:300],
                      "when": "before " + min(r["date"] or "?" for r in esc), "effort": f"{max(1, len(esc))} min",
                      "blocks": [AGENT_ID, C.AGENT_ID], "ticket": TICKET, "kind": "approval",
                      "task": "marketing-review", "post_ids": [r["post_id"] for r in esc][:30]})
    for s in out["late_stops"]:
        items.append({"id": f"{AGENT_ID}-late-stop-{s['post_id']}",
                      "what": f"Delete {s['post_id']} in Buffer: your Stop came after it was scheduled",
                      "where": "Buffer > Queue (or the YouTube Studio for Shorts)",
                      "why": "It was already handed to the platform when your Stop arrived",
                      "when": f"before {s['due_at']}", "effort": "1 min", "blocks": [AGENT_ID],
                      "ticket": TICKET, "kind": "approval"})
    return items


def _fh_reasons(recs: list[dict]) -> dict:
    """reason -> how many posts it blocked this run (for the dashboard's reviewer card)."""
    out: dict = {}
    for r in recs:
        fh = r.get("feels_human") or {}
        if fh.get("applied") and fh.get("verdict") == "blocked":
            for w in fh.get("failed") or []:
                out[w] = out.get(w, 0) + 1
    return dict(sorted(out.items(), key=lambda kv: -kv[1]))


def write_state(root: str, out: dict, now: dt.datetime) -> None:
    recs = list(out["records"].values())
    cnt = {k: sum(1 for r in recs if r["verdict"] == k) for k in ("approve", "revise", "reject")}
    # AK-107: posts she already approved (or stopped) are not "waiting for your OK"
    esc = sum(1 for r in recs if r["verdict"] == "approve" and r["escalate"]
              and (r.get("owner") or {}).get("verdict") not in ("approved", "stop"))
    cleared = sum(1 for r in recs if r["release"]["ok"])
    waiting = sum(1 for r in recs if "veto window" in r["release"]["why"])
    cal = out["calibration"]
    items, acted = fa.settle(root, AGENT_ID, needs_items(out))
    fa.record(root, acted)
    _write(os.path.join(root, "data", "needs", f"{AGENT_ID}.json"), items)
    if out["paused"]:
        status, reason = "WAITING", "PAUSE is on: the reviewer still judges, but nothing is released."
    elif not recs:
        status, reason = "WAITING", "No unsent drafts to review."
    else:
        status = "LIVE"
        reason = (f"Reviewed {len(recs)} drafts: {cnt['approve']} approved ({esc} need your OK), "
                  f"{cnt['revise']} sent back for a rewrite, {cnt['reject']} rejected; {waiting} in your "
                  f"veto window, {cleared} cleared to post.")
        if cal.get("breaker"):
            reason += " Breaker on: every post needs your OK."
    ai_s = out.get("ai_stats") or {}
    q = out.get("ai_queue") or {}
    judged = ai_s.get("ok", 0) + ai_s.get("cached", 0)
    failed = ai_s.get("unavailable", 0) + ai_s.get("capped", 0)
    if recs:
        reason += (f" AI editor judged {judged} ({ai_s.get('ok', 0)} new)." if judged else
                   " AI editor off: rules only." if not failed else "")
        if q.get("count"):      # AK-107: its own queue, never her card; nothing in it is sent
            reason += (f" AI editor queue: {q['count']} not judged yet ({q['due_soon']} due within "
                       f"{q['horizon_days']} days), held until judged, not sent to you.")
        if q.get("cap_enabled") and q.get("need_per_day") is not None:
            reason += (f" Demand: about {q['need_per_day']} checks a day for live books' posts, plus "
                       f"{q['other_agents_runs_today']} by other agents today, against a cap of {q['cap_runs']}"
                       + (" (enough)." if q["enough"] else
                          f": NOT enough; raise daily_cap_runs to {q['recommended_cap_runs']}."))
    import ai_runtime as AI
    usage = AI.write_summary(root, now)
    rate = cal.get("agreement_rate")
    _write(os.path.join(root, "data", "state", f"{AGENT_ID}.json"), {
        "agent_id": AGENT_ID, "name": "Content Reviewer", "group": "G6", "kind": "AI" if judged else "code",
        "uses_ai": bool(judged), "ai": bool(judged), "ai_what": ("language model (Claude, headless) judges each post; rules are guardrails"
                                        if judged else "code (rules): AI editor did not judge any post this run"),
        "ai_run": {"mode": out.get("ai_mode"), **ai_s, "brief": "docs/agents/g6_content_reviewer.md",
                   "version": AI_VERSION},
        "ai_usage": {k: usage[k] for k in ("today", "cap", "by_agent_today", "billing")},
        "status": status, "reason": reason, "ticket": f"{TICKET}, AK-59", "last_run": _now_iso(now),
        "last_result": "FAILED" if out["errors"] and not recs else "OK",
        "inputs": ["out/*/marketing/posts/posts.json", "out/*/marketing/posts/scores.json",
                   "data/g6/post_ledger.jsonl", "data/inbox/replies.jsonl", "data/g6/reviewer_config.json"],
        "outputs": [{"label": "Veto queue (tonight's card)", "path": "data/g6/veto_queue.json", "kind": "json"},
                    {"label": "Review log (audit trail)", "path": "data/g6/reviews.jsonl", "kind": "jsonl"},
                    {"label": "Rewrite requests", "path": "data/g6/review_requests.json", "kind": "json"},
                    {"label": "Agreement with the owner", "path": "data/g6/reviewer_calibration.json", "kind": "json"},
                    {"label": "AI editor verdicts", "path": "data/g6/ai_reviews.jsonl", "kind": "jsonl"},
                    {"label": "AI usage (all agents)", "path": "data/ai_usage_summary.json", "kind": "json"}],
        "metrics": {"reviewed": len(recs), "approved": cnt["approve"], "revise": cnt["revise"],
                    "rejected": cnt["reject"], "escalated": esc, "in_veto_window": waiting, "cleared": cleared,
                    # AK-107: unjudged posts that can go out wait here (held, never on her card)
                    "ai_queue": q.get("count", 0), "ai_queue_due_soon": q.get("due_soon", 0),
                    "ai_not_needed_now": q.get("not_needed_now", 0), "ai_need_per_day": q.get("need_per_day"),
                    "ai_cap_runs": q.get("cap_runs"), "ai_cap_enough": q.get("enough"),
                    "held_checks_not_run": sum(1 for r in recs if r.get("held")),
                    "waived_not_asked": sum(1 for r in recs if r.get("waived")),
                    "agreement_rate": rate, "agreement_decided": cal.get("decided"),
                    "agreement_cold_start": cal.get("cold_start"), "late_stops": len(out["late_stops"]),
                    # AK-72: posts sent back because they read as AI or a template
                    "feels_human_blocked": sum(1 for r in recs if (r.get("feels_human") or {}).get("applied")
                                               and (r.get("feels_human") or {}).get("verdict") == "blocked"),
                    "feels_human_recorded_only": sum(1 for r in recs
                                                     if not (r.get("feels_human") or {}).get("applied", True))},
        "feels_human_reasons": _fh_reasons(recs),
        "ai_queue": {k: v for k, v in q.items() if k != "items"} | {"next": (q.get("items") or [])[:10]},
        "quality": {"checked_by": "owner", "score": None if rate is None else round(100 * rate),
                    "note": ("cold start: fewer than %d decided posts" % out["cfg"]["calibration_window"])
                    if cal.get("cold_start") else "agreement with the owner's stops"},
        "honesty": "live" if recs else "not yet checked",
        "errors": out["errors"] + out["cfg_notes"],
        "answers": fa.summary(root, AGENT_ID),
    })


# ------------------------------------------------------------------ CLI ----
def load_books(root: str, rows: list[dict] | None = None) -> list[dict]:
    import g6_golive as G
    if rows is None:
        try:
            rows = fa.load(root)["rows"]
        except Exception:  # noqa: BLE001  unreadable answers: live.json alone decides
            rows = []
    out = []
    for b in G.find_books(root):
        try:
            live = G.live_gate(root, b, rows).get("live") is True
        except Exception:  # noqa: BLE001  can't tell: no AI checks spent on it (it can't post either)
            live = False
        doc = _read(b["posts"], {}) or {}
        posts = [p for p in (doc.get("posts") or []) if isinstance(p, dict)] if isinstance(doc, dict) else []
        G.apply_revisions(posts, _read(b["revisions"], {}) or {})
        base = os.path.dirname(b["manifest"])
        out.append({"slug": b["slug"], "title": b["title"], "posts": posts, "base": base, "live": live,
                    "scores": _read(os.path.join(os.path.dirname(b["posts"]), "scores.json"), {})})
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("cmd", choices=["run", "status"])
    ap.add_argument("--root", default=REPO)
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)
    now = dt.datetime.now(dt.timezone.utc)
    rows = fa.load(a.root)["rows"]
    out = review(a.root, load_books(a.root, rows), rows, now,
                 write=(a.cmd == "run" and not a.dry_run))
    for r in out["records"].values():
        print(f"{r['verdict']:7} {'ESC ' if r['escalate'] else '    '}{r['post_id']}: "
              f"{(r['escalate'] or r['reasons'])[0]} | {r['release']['why'] or 'cleared'}")
    for e in out["errors"]:
        print("ERROR:", e)
    return 0


if __name__ == "__main__":
    sys.exit(main())
