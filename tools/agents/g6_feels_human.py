#!/usr/bin/env python3
"""G6 "feels human" checks (AK-72 slice S3): would a colourer scroll past this as AI or a template?

Used by the Content Reviewer (g6_content_reviewer.py). It only measures; the reviewer decides.

Why these checks (docs/research/ak-72-marketing-rethink.md, section 2d): people can't reliably
tell AI images from real ones, but they do react to specific tells, and those can be measured.
Each check below is one tell, with a plain reason the owner can read on the post's decision card.
A detector's "AI score" is deliberately NOT used: tuning to beat a detector teaches evasion,
not authenticity.

What it is not: a promise that a post will perform, or proof that it "is human". It blocks the
tells we know about. The AI editor (docs/agents/g6_content_reviewer.md) judges the rest.

Checks (id: what fails it)
  words
    hashtag_stack   more than 4 hashtags
    emoji_stack     3 or more emoji, or two in a row
    buzzwords       stock AI/marketing phrases ("unleash your creativity", "elevate", ...)
    shouting        2+ exclamation marks, or a hard-sell line ("shop now", "don't miss")
  video
    title_band      a flat slide-style band across the top of the first frame
    blank_start     the first frame shows an uncoloured page (the payoff is not visible at once)
    flat_fill       the colour is a pure bucket-fill (no texture at all)
    ai_label        an AI-generated clip whose words don't say so
  feed
    same_format_run the last two posts on this platform used the same format (advisory)

Run by hand:
  python tools/agents/g6_feels_human.py <video-or-image> ["caption text"]
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys

VERSION = "feels-human/1"
FFMPEG = shutil.which("ffmpeg") or "ffmpeg"
VID_EXT = (".mp4", ".mov", ".webm", ".m4v")
W, H = 270, 480                    # frames are read small: fast and light on memory

MAX_HASHTAGS = 4
BUZZ = [r"\bunleash\b", r"\belevate your\b", r"\bdive into\b", r"\bdelve\b", r"\bembark\b",
        r"\blook no further\b", r"\bwhether you(?:'|’)re\b", r"\btransform your\b",
        r"\bunlock\b", r"\bimmerse yourself\b", r"\bdiscover the joy\b", r"\bperfect for anyone\b",
        r"\btake your \w+ to the next level\b", r"\bgame[- ]changer\b", r"\bin today(?:'|’)s fast[- ]paced\b",
        r"\ba testament to\b", r"\btapestry\b", r"\bindulge in\b", r"\bsay goodbye to\b"]
HARD_SELL = [r"\bshop now\b", r"\bbuy now\b", r"\border (?:yours )?(?:now|today)\b", r"\bdon(?:'|’)t miss\b",
             r"\blimited time\b", r"\bget yours\b", r"\bhurry\b"]
try:  # AK-201: one list for every agent, in config/brand_rules.yaml (banned_hooks); the lists above are the fallback
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    import brand_rules as _BR
    BUZZ = _BR.patterns("ai_filler") or BUZZ
    HARD_SELL = _BR.patterns("hard_sell") or HARD_SELL
except Exception:  # noqa: BLE001
    pass
EMOJI = re.compile("[\U0001F300-\U0001FAFF\U00002600-\U000027BF\U0001F000-\U0001F2FF]")
AI_SAID = re.compile(r"\bAI[- ](?:animated|generated|made|assisted|video)\b|\bmade with AI\b", re.I)

# thresholds, measured on our own files on 2026-11-12 (see docs/agents/feels-human-checklist.md)
# Our old slide-style videos measure 0.91 on the top band and open at 0.003-0.01 colour against
# 0.06-0.15 at the end; the real-paper close-up measures 0.20 and opens at 0.38 against 0.58.
FLAT_BAND = 0.80          # share of top-band pixels within a few levels of the band's median
BLANK_START = 0.35        # first frame must show at least this share of the final frame's colour
# Texture did NOT separate old from new (old 2.0-2.3, new 1.2: both have hatching), so this only
# catches a true bucket-fill, which measures about 0.3 after video compression.
FLAT_FILL = 0.60          # median fine texture inside coloured areas, in 8-bit levels
# AK-139: a finished cut ends on the V5 ending card (flat ask pill, the book's own cover), so the
# finished-page checks read the frame just BEFORE that card. Must equal g6_video_finish.END_SECONDS.
ENDING_S = 1.5


def _ck(cid: str, ok: bool, why: str, level: str = "block", **extra) -> dict:
    return {"id": cid, "ok": bool(ok), "level": level, "why": why, **extra}


# ----------------------------------------------------------------- words ---
def word_checks(text: str, hashtags: list | None = None) -> list[dict]:
    text = text if isinstance(text, str) else ""
    tags = set(re.findall(r"#\w+", text)) | {f"#{str(t).lstrip('#')}" for t in (hashtags or []) if t}
    emo = EMOJI.findall(text)
    run = bool(re.search(f"(?:{EMOJI.pattern}\\s?){{2,}}", text))
    buzz = [m.group(0) for p in BUZZ for m in [re.search(p, text, re.I)] if m]
    sell = [m.group(0) for p in HARD_SELL for m in [re.search(p, text, re.I)] if m]
    bangs = text.count("!")
    return [
        _ck("hashtag_stack", len(tags) <= MAX_HASHTAGS,
            f"{len(tags)} hashtags; more than {MAX_HASHTAGS} reads as a bot" if len(tags) > MAX_HASHTAGS
            else f"{len(tags)} hashtags"),
        _ck("emoji_stack", len(emo) < 3 and not run,
            f"{len(emo)} emoji" + (", some in a row" if run else "") + "; reads as auto-written"
            if (len(emo) >= 3 or run) else f"{len(emo)} emoji"),
        _ck("buzzwords", not buzz, ("stock phrase: " + ", ".join(f'"{b}"' for b in buzz[:3])) if buzz
            else "no stock phrases"),
        _ck("shouting", bangs < 2 and not sell,
            (f"{bangs} exclamation marks" if bangs >= 2 else "hard sell: " + ", ".join(f'"{s}"' for s in sell[:2]))
            if (bangs >= 2 or sell) else "calm voice"),
    ]


# ----------------------------------------------------------------- video ---
def _frame(path: str, at: float):
    """One small RGB frame as a numpy array, or None if it can't be read."""
    import numpy as np
    try:
        r = subprocess.run([FFMPEG, "-nostdin", "-v", "error", "-ss", f"{max(0.0, at):.2f}", "-i", path,
                            "-frames:v", "1", "-vf", f"scale={W}:{H}", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
                           capture_output=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode or len(r.stdout) != W * H * 3:
        return None
    return np.frombuffer(r.stdout, np.uint8).reshape(H, W, 3).astype("float32")


def _full_frame(path: str, at: float, size=(540, 960)):
    import numpy as np
    w, h = size
    try:
        r = subprocess.run([FFMPEG, "-nostdin", "-v", "error", "-ss", f"{max(0.0, at):.2f}", "-i", path,
                            "-frames:v", "1", "-vf", f"scale={w}:{h}", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
                           capture_output=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode or len(r.stdout) != w * h * 3:
        return None
    return np.frombuffer(r.stdout, np.uint8).reshape(h, w, 3).astype("float32")


def _duration(path: str) -> float | None:
    try:
        r = subprocess.run([shutil.which("ffprobe") or "ffprobe", "-v", "error", "-show_entries",
                            "format=duration", "-of", "csv=p=0", path], capture_output=True, text=True, timeout=30)
        return float(r.stdout.strip())
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def _colour_share(a) -> float:
    """Share of pixels that are clearly coloured (not white paper, black line or grey)."""
    sat = a.max(-1) - a.min(-1)
    return float((sat > 22).mean())


MEASURE_SIDECAR = ".measure.json"


def cached(path: str, kind: str, fn):
    """AK-202: a video's measurements, kept beside it in <video>.measure.json and reused while the file
    is unchanged (same size and modified time) and the measuring code's version is the same. On 12 Dec
    the reviewer re-measured every video with ffmpeg on each run: 16 minutes, which used up the AI
    writer's time budget before its first call. A missing, broken or stale cache just measures again;
    a measurement that failed (None) is never cached. Never raises on the cache itself."""
    try:
        st = os.stat(path)
        key = [st.st_size, st.st_mtime_ns, kind]
    except OSError:
        return fn()
    side = path + MEASURE_SIDECAR
    try:
        with open(side, encoding="utf-8") as fh:
            doc = json.load(fh)
        doc = doc if isinstance(doc, dict) else {}
    except (OSError, ValueError):
        doc = {}
    hit = doc.get(kind)
    if isinstance(hit, dict) and hit.get("key") == key and "value" in hit:
        return hit["value"]
    val = fn()
    if val is None:
        return val
    doc[kind] = {"key": key, "value": val}
    tmp = f"{side}.{os.getpid()}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(doc, fh)
        os.replace(tmp, side)
    except (OSError, TypeError, ValueError):
        try:
            os.remove(tmp)
        except OSError:
            pass
    return val


def measure_video(path: str, ending_s: float = 0.0) -> dict | None:
    """The raw numbers behind the video checks, or None when the file can't be read.
    ending_s: seconds of ending card at the end of the clip; the finished page is read before it.
    AK-202: cached per file (see cached())."""
    return cached(path, f"{VERSION}:measure:{float(ending_s):.2f}", lambda: _measure_video(path, ending_s))


def _measure_video(path: str, ending_s: float = 0.0) -> dict | None:
    import numpy as np
    from scipy import ndimage
    dur = _duration(path)
    if not dur or dur <= 0:
        return None
    at = max(0.0, dur - max(0.0, ending_s) - 0.4)
    first, last = _frame(path, 0.0), _frame(path, at)
    big = _full_frame(path, at, (1080, 1920))
    if first is None or last is None or big is None:
        return None
    band = first[: int(H * 0.2)]
    med = np.median(band.reshape(-1, 3), 0)
    flat = float((np.abs(band - med).max(-1) < 7).mean())
    c0, c1 = _colour_share(first), _colour_share(last)
    lum = big.mean(-1)
    sat = big.max(-1) - big.min(-1)
    local = np.abs(lum - ndimage.gaussian_filter(lum, 1.0))
    edges = ndimage.maximum_filter((lum < 110).astype("uint8"), 9) > 0     # stay off the black lines
    inside = (sat > 22) & ~edges
    tex = float(np.median(local[inside])) if int(inside.sum()) > 500 else None
    return {"duration_s": round(dur, 2), "top_band_flat_share": round(flat, 3),
            "first_frame_colour": round(c0, 3), "last_frame_colour": round(c1, 3),
            "fill_texture": None if tex is None else round(tex, 3)}


# A title band blocks only where the feed is full-screen video made by people (TikTok, Reels).
# On Pinterest and YouTube a "look inside" video with its title is search content: advice only.
BAND_BLOCKS_ON = {"tiktok", "instagram"}


def video_checks(path: str, text: str = "", ai_generated: bool = False,
                 platform: str | None = None, ending_s: float = 0.0) -> list[dict]:
    m = measure_video(path, ending_s)
    if m is None:
        # can't look, so can't pass: the reviewer treats this as "not judged", never as fine
        return [_ck("video_readable", False, "the video could not be opened, so it was not checked", "unknown")]
    out = [_ck("title_band", m["top_band_flat_share"] < FLAT_BAND,
               "a flat slide-style band sits across the top of the first frame"
               if m["top_band_flat_share"] >= FLAT_BAND else "the picture fills the frame",
               "block" if platform is None or platform in BAND_BLOCKS_ON else "advise",
               value=m["top_band_flat_share"])]
    need = BLANK_START * m["last_frame_colour"]
    blank = m["last_frame_colour"] > 0.02 and m["first_frame_colour"] < need
    out.append(_ck("blank_start", not blank,
                   "opens on an uncoloured page; the finished look is not visible in the first frame"
                   if blank else "colour is visible from the first frame",
                   value=m["first_frame_colour"]))
    tex = m["fill_texture"]
    if tex is None:   # a line-art-only video (e.g. a flip-through) has no fill to judge
        out.append(_ck("flat_fill", True, "too little colour on screen to judge the texture", value=None))
    else:
        out.append(_ck("flat_fill", tex >= FLAT_FILL,
                       "the colour is a pure flat fill, with no pencil or paper texture at all"
                       if tex < FLAT_FILL else "the colour has pencil and paper texture", value=tex))
    if ai_generated:
        said = bool(AI_SAID.search(text or ""))
        out.append(_ck("ai_label", said, "AI-generated clip, and the words say so" if said
                       else "AI-generated clip, but the words don't say it is AI"))
    return out


# ------------------------------------------------------------------ feed ---
def feed_checks(post: dict, recent: list[dict]) -> list[dict]:
    """recent: earlier posts on the same platform, oldest first, each with asset_type."""
    mine = post.get("asset_template") or post.get("asset_type")
    last2 = [r.get("asset_template") or r.get("asset_type") for r in (recent or [])[-2:]
             if isinstance(r, dict)]
    run = bool(mine) and len(last2) == 2 and all(x == mine for x in last2)
    return [_ck("same_format_run", not run,
                f"third {mine} in a row on this platform" if run else "format varies", "advise")]


# ----------------------------------------------------------------- whole ---
def check(post: dict, asset_path: str | None, recent: list[dict] | None = None,
          ai_generated: bool = False) -> dict:
    """-> {"by", "verdict": pass|blocked|not_judged, "failed": [...], "advice": [...], "checks": [...]}"""
    post = post if isinstance(post, dict) else {}
    text = "\n".join(str(post.get(k) or "") for k in ("title", "text"))
    checks = word_checks(text, post.get("hashtags") if isinstance(post.get("hashtags"), list) else None)
    if asset_path and os.path.splitext(asset_path)[1].lower() in VID_EXT:
        try:
            fin = post.get("finish") if isinstance(post.get("finish"), dict) else {}
            checks += video_checks(asset_path, text, ai_generated, post.get("platform"),
                                   ENDING_S if fin.get("ending") else 0.0)
        except Exception as e:  # noqa: BLE001 - a measuring failure is "not judged", never a pass
            checks.append(_ck("video_readable", False, f"video check failed ({type(e).__name__})", "unknown"))
    checks += feed_checks(post, recent or [])
    failed = [c for c in checks if not c["ok"] and c["level"] == "block"]
    unknown = [c for c in checks if not c["ok"] and c["level"] == "unknown"]
    advice = [c for c in checks if not c["ok"] and c["level"] == "advise"]
    verdict = "blocked" if failed else "not_judged" if unknown else "pass"
    return {"by": VERSION, "verdict": verdict, "failed": [c["why"] for c in failed],
            "not_judged": [c["why"] for c in unknown], "advice": [c["why"] for c in advice],
            "checks": checks}


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(2)
    p = sys.argv[1]
    res = check({"text": sys.argv[2] if len(sys.argv) > 2 else ""}, p)
    if os.path.splitext(p)[1].lower() in VID_EXT:
        res["measured"] = measure_video(p)
    print(json.dumps(res, indent=1, ensure_ascii=False))
    sys.exit(0 if res["verdict"] == "pass" else 1)
