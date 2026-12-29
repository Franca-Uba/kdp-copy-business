#!/usr/bin/env python3
"""
G4 Art Generator: scene list in, 50-55 borderless 3:4 line-art pages out.

The frame is drawn later by compose_interior.py, never by the generator
(AK-3: generated frames drift). Every page goes through a preflight that
stands in for what a colouring-book illustrator checks by eye:

  shading     grey tones instead of clean line          -> rejected
  fills       solid black areas nobody can colour       -> rejected
  blank/busy  too little or too much ink                -> rejected
  frame       the generator drew its own border         -> rejected
  speckle     noise and hatching specks                 -> rejected
  off-style   line weight far from the book's median    -> rejected
  duplicate   near-copy of a page already accepted     -> rejected

AK-201: after clean() the page is thickened to the bold-easy line weight (as far as its own spaces allow) and
measured again AT PRINT SIZE by tools/line_art_quality.py: line width in mm, scratchy thin line, spaces too
small to colour, stray specks, solid black, grey wash. Clear faults (lines under 0.8 mm even after thickening,
grey wash, solid black, specks) are redrawn like any other reject; softer misses are kept as flags in the
report and in the factory's final-art-quality.json, so the free image quota is not tripled.

A rejected page is regenerated with the next seed, up to --max-attempts. A page
that never passes is reported as FAILED; it is never replaced by a guess.
Every accepted page gets a provenance line (route, model, licence, prompt, seed,
hash), which is what the KDP AI-content disclosure answer is built from.

Usage:
  python tools/agents/g4_art_generator.py run --concept c.json --scenes scenes.txt \
      --book-id cottagecore-kitchen --out out/cottagecore-kitchen/art [--route hf_space] [--limit 4]
  python tools/agents/g4_art_generator.py check <art_dir>     # preflight any art folder
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import math
import os
import re
import sys

import numpy as np
from PIL import Image, ImageDraw, ImageFilter
from scipy import ndimage

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, "..", ".."))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(ROOT, "tools"))
import image_backends as ib  # noqa: E402
import line_art_quality as laq  # noqa: E402  AK-201 print-size line check
from marketing_assets import medical_claims  # noqa: E402  one shared banned-words list

AGENT_ID = "g4_art_generator"
TICKET = "AK-34"

# compose_interior.py: box 2286x3048, frame 12px, pad 60px -> inner 2142x2904.
# 3:4 art fills the width exactly: 2142x2856.
ART_W, ART_H = 2142, 2856
GEN_W, GEN_H = 960, 1280            # 3:4, multiples of 16
ANALYSE_H = 1024                    # all metrics measured at this height

STYLES = {
    # AK-201: thick marker-weight outlines, one large subject, few small details. Measured on the live books:
    # the old wording gave 0.5-0.9 mm lines and ~120 spaces too small to colour per page (bold-easy sells at
    # ~1.5-3 mm). Relative words ("very thick", "marker pen") steer FLUX better than numbers
    # (docs/research/ak-201-line-art.md).
    "bold-easy": {
        "prefix": ("bold and easy colouring book page for adults, black and white line art, "
                   "very thick bold black outlines all the same heavy weight like a thick marker pen, "
                   "one cosy main subject drawn large and filling most of the page, big simple shapes "
                   "with wide open spaces inside them, plain white background with only a few simple shapes, "
                   "no tiny details, no small repeated patterns, no shading, no grey, no solid black areas, "
                   "no hatching, no text, portrait composition. Scene: "),
        "suffix": ". Simple, cosy and uncluttered, lots of open white space to colour.",
    },
    # AK-144: the kids range, ages 4-8. Same preflight limits as bold-easy (the stroke ceiling already allows
    # chunky lines); uncalibrated until the first kids book's proof is checked by hand.
    "kids-bold": {
        "prefix": ("black and white colouring book page for children aged 4 to 8, "
                   "very thick clean black outlines of even width, one big friendly subject filling the page, "
                   "a few large simple shapes, no tiny details, no shading, no grey, no solid black areas, "
                   "no hatching, no text, pure white background, portrait composition. Scene: "),
        "suffix": ". Cheerful and simple, big open spaces that small hands can colour inside the lines.",
    },
}

# Preflight limits, calibrated on 2026-11-07 against real FLUX.1-schnell pages
# (docs/research/g4_art_generator.md, "Calibration"). Revise from printed proofs.
MIN_INK, MAX_INK = 0.025, 0.30      # share of pixels that are ink
MAX_GREY = 0.10                     # share of mid-grey pixels (shading)
MAX_FILL = 0.012                    # share of pixels deep inside solid black
MAX_SPECKS = 120                    # ink islands under 12 px
FRAME_COVER, FRAME_STRIP = 0.85, 0.04
MIN_SIDES_FRAMED = 3
MIN_STROKE_PX, MAX_STROKE_PX = 2.5, 14.0   # at 1024 px high
STYLE_DRIFT = 0.40                  # +/- share of the book's median stroke
DUP_BITS = 30                       # of 256: closer than this is a near-duplicate
ASPECT = 0.75


# ------------------------------------------------------------------ preflight

def to_portrait(im: Image.Image) -> Image.Image:
    """Pad to exactly 3:4 with white. Never crops (letterbox rule, AK-3)."""
    w, h = im.size
    if abs(w / h - ASPECT) < 0.002:
        return im
    if w / h > ASPECT:
        nw, nh = w, round(w / ASPECT)
    else:
        nw, nh = round(h * ASPECT), h
    out = Image.new("L", (nw, nh), 255)
    out.paste(im.convert("L"), ((nw - w) // 2, (nh - h) // 2))
    return out


def analyse_array(im: Image.Image) -> np.ndarray:
    g = to_portrait(im.convert("L"))
    g = g.resize((round(ANALYSE_H * ASPECT), ANALYSE_H), Image.LANCZOS)
    return np.asarray(g)


def preflight(im: Image.Image, strict_aspect: bool = True) -> dict:
    """Measure one page. Returns metrics plus a list of problems (empty = pass).
    strict_aspect=False is for routes that can only return squares (Cloudflare):
    the page is then letterboxed by clean(), and that is a warning, not a fault."""
    problems, warnings = [], []
    w, h = im.size
    if min(w, h) < 512:
        problems.append(f"too small ({w}x{h}); needs at least 512 px on the short side")
    if abs(w / h - ASPECT) > 0.02:
        (problems if strict_aspect else warnings).append(
            f"not 3:4 (shape {w / h:.3f}); letterboxed with white")

    a = analyse_array(im)
    ink = a < 128
    n = ink.size
    ink_ratio = float(ink.mean())
    grey = float(((a > 60) & (a < 200)).mean())

    boundary = ink & ~ndimage.binary_erosion(ink)
    stroke = float(2 * ink.sum() / boundary.sum()) if boundary.sum() else 0.0

    # Capped: on a solid page the "stroke" is the whole page, and an uncapped
    # erosion would erase the very fill we are looking for (test_black_page).
    depth = min(24, max(3, math.ceil(stroke * 1.5))) if stroke else 3
    fill = float(ndimage.binary_erosion(ink, iterations=depth).sum() / n)

    labels, count = ndimage.label(ink)
    sizes = np.bincount(labels.ravel())[1:] if count else np.array([])
    specks = int((sizes < 12).sum())

    hh, ww = ink.shape
    sh, sw = max(1, int(hh * FRAME_STRIP)), max(1, int(ww * FRAME_STRIP))
    sides = {
        "top": ink[:sh].mean(axis=1).max(), "bottom": ink[-sh:].mean(axis=1).max(),
        "left": ink[:, :sw].mean(axis=0).max(), "right": ink[:, -sw:].mean(axis=0).max(),
    }
    framed = [k for k, v in sides.items() if v >= FRAME_COVER]

    if ink_ratio < MIN_INK:
        problems.append(f"almost blank (ink {ink_ratio:.1%})")
    if ink_ratio > MAX_INK:
        problems.append(f"too much ink ({ink_ratio:.1%}); too dark to colour")
    if grey > MAX_GREY:
        problems.append(f"grey shading ({grey:.1%} mid-grey); needs clean line")
    if fill > MAX_FILL:
        problems.append(f"solid black fills ({fill:.1%} of page)")
    if specks > MAX_SPECKS:
        problems.append(f"{specks} specks; noise or hatching")
    if len(framed) >= MIN_SIDES_FRAMED:
        problems.append(f"draws its own frame ({', '.join(framed)}); compose_interior draws the frame")
    if stroke and not (MIN_STROKE_PX <= stroke <= MAX_STROKE_PX):
        problems.append(f"line weight {stroke:.1f}px outside {MIN_STROKE_PX}-{MAX_STROKE_PX}px")

    return {"size": f"{w}x{h}", "ink": round(ink_ratio, 4), "grey": round(grey, 4),
            "fill": round(fill, 4), "specks": specks, "stroke_px": round(stroke, 2),
            "framed_sides": framed, "dhash": dhash(a), "dhash_mirror": dhash(a[:, ::-1]),
            "problems": problems, "warnings": warnings}


def dhash(a: np.ndarray, size: int = 16) -> str:
    g = Image.fromarray(a).resize((size + 1, size), Image.LANCZOS)
    x = np.asarray(g).astype(np.int16)
    bits = (x[:, 1:] > x[:, :-1]).ravel()
    return "".join("1" if b else "0" for b in bits)


def hamming(a: str, b: str) -> int:
    return sum(c1 != c2 for c1, c2 in zip(a, b))


def nearest_duplicate(m: dict, accepted: dict[str, str]) -> tuple[str, int] | None:
    """Closest accepted page, counting a mirror image as a copy."""
    best = None
    for name, other in accepted.items():
        d = min(hamming(m["dhash"], other), hamming(m["dhash_mirror"], other))
        if d < DUP_BITS and (best is None or d < best[1]):
            best = (name, d)
    return best


def clean(im: Image.Image, style: str | None = "bold-easy") -> Image.Image:
    """3:4, enlarged to print size, haze removed, edges kept smooth, specks gone, and (AK-201) lines thickened
    to the style's weight as far as the drawing's spaces allow. style=None skips the thickening."""
    src = np.asarray(to_portrait(im.convert("L"))).copy()
    dark = src < 160                     # specks first, at source size: enlarged they turn grey
    labels, count = ndimage.label(dark)
    if count:
        sizes = np.bincount(labels.ravel())
        tiny = sizes < 6
        tiny[0] = False
        src[tiny[labels]] = 255
    g = Image.fromarray(src).resize((ART_W, ART_H), Image.LANCZOS)
    g = g.filter(ImageFilter.GaussianBlur(1.2))
    a = np.asarray(g).astype(np.float32)
    a = np.clip((a - 95) * 255.0 / (165 - 95), 0, 255)    # soft threshold, keeps anti-aliasing
    ink = a < 128
    labels, count = ndimage.label(ink)
    if count:
        sizes = np.bincount(labels.ravel())
        tiny = sizes < 60
        tiny[0] = False
        a[tiny[labels]] = 255
    out = Image.fromarray(a.astype(np.uint8), "L")
    if style:
        out, _ = laq.thicken(out, style)
    out.info["dpi"] = (300, 300)
    return out


# ------------------------------------------------------------------ scenes

def load_scenes(concept: dict, scenes_path: str | None) -> list[str]:
    if scenes_path:
        with open(scenes_path, encoding="utf-8") as fh:
            scenes = [ln.strip() for ln in fh if ln.strip() and not ln.lstrip().startswith("#")]
    else:
        scenes = [str(s).strip() for s in concept.get("scenes", []) if str(s).strip()]
    if not scenes:
        raise ValueError("no scenes: give --scenes FILE (one per line) or a 'scenes' list in the concept")
    seen, dups = set(), []
    for s in scenes:
        k = re.sub(r"\W+", " ", s.lower()).strip()
        if k in seen:
            dups.append(s)
        seen.add(k)
    if dups:
        raise ValueError(f"duplicate scenes would make duplicate pages: {dups}")
    for s in scenes:
        bad = ib.prompt_problems(s) + medical_claims(s)
        if bad:
            raise ValueError(f"scene {s!r} contains blocked wording {bad}")
    return scenes


def slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")[:40]


# ------------------------------------------------------------------ run

def now() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def contact_sheet(items: list[tuple[str, str]], out: str, cols: int = 6) -> None:
    """items: (image path or None, label). Small grid for the owner to eyeball."""
    tw, th, lab = 240, 320, 34
    rows = max(1, math.ceil(len(items) / cols))
    sheet = Image.new("RGB", (cols * (tw + 12) + 12, rows * (th + lab + 12) + 12), "white")
    d = ImageDraw.Draw(sheet)
    for i, (path, label) in enumerate(items):
        x, y = 12 + (i % cols) * (tw + 12), 12 + (i // cols) * (th + lab + 12)
        if path and os.path.exists(path):
            t = Image.open(path).convert("RGB")
            t.thumbnail((tw, th))
            sheet.paste(t, (x, y))
        d.rectangle([x, y, x + tw, y + th], outline=(170, 170, 170))
        d.text((x + 2, y + th + 4), label[:38], fill=(0, 0, 0))
    sheet.save(out)


# AK-48: Cloudflare's daily refusal reads "HTTP 429 ... you have used up your daily free
# allocation of 10,000 neurons" (seen live 2026-11-08/09). It never says "quota", so g4 used
# to stop as "route keeps failing". The free allocation resets at 00:00 UTC.
QUOTA_MARKERS = ("quota", "http 429", "daily free allocation", "neurons", "rate limit")


def is_quota_error(msg: str) -> bool:
    m = str(msg or "").lower()
    return any(k in m for k in QUOTA_MARKERS)


def quota_wording(now_utc: dt.datetime | None = None) -> str:
    """'quota used up, resumes after 00:00 UTC (19:00 Toronto)', with Toronto's offset for the
    coming midnight (19:00 in winter, 20:00 in summer)."""
    now_utc = now_utc or dt.datetime.now(dt.timezone.utc)
    reset = (now_utc + dt.timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    try:
        from zoneinfo import ZoneInfo
        local = reset.astimezone(ZoneInfo("America/Toronto")).strftime("%H:%M")
    except Exception:   # no tz database on this machine: Toronto is UTC-5 in winter
        local = (reset - dt.timedelta(hours=5)).strftime("%H:%M")
    return f"quota used up, resumes after 00:00 UTC ({local} Toronto)"


def write_state(state_dir: str, status: str, reason: str, result: str | None,
                outputs: list, metrics: dict, honesty: str, inputs: list) -> None:
    ib.write_json_atomic(os.path.join(state_dir, f"{AGENT_ID}.json"), {
        "agent_id": AGENT_ID, "name": "Art Generator", "group": "G4", "kind": "AI", "uses_ai": True, "ai": True, "ai_what": "image model (FLUX) draws the pages; the checks are rules",
        "status": status, "reason": reason, "ticket": TICKET,
        "last_run": now(), "last_result": result, "inputs": inputs, "outputs": outputs,
        "metrics": metrics,
        "quality": {"checked_by": "g0_verifier", "score": None,
                    "note": "preflight passed; the owner has not yet approved the style"},
        "honesty": honesty,
    })


def run(args) -> int:
    with open(args.concept, encoding="utf-8") as fh:
        concept = json.load(fh)
    if not isinstance(concept, dict) or not concept.get("title"):
        raise ValueError("concept JSON needs at least a 'title'")
    scenes = load_scenes(concept, args.scenes)
    if args.limit:
        scenes = scenes[:args.limit]
    style = STYLES[args.style]
    os.makedirs(os.path.join(args.out, "raw"), exist_ok=True)

    env = ib.load_env()
    if args.route == "auto":
        args.route = "cloudflare" if env.get("CF_ACCOUNT_ID") and env.get("CF_API_TOKEN") else "hf_space"
        print(f"  route: {args.route}")
    accepted_hash: dict[str, str] = {}
    strokes: list[float] = []
    lines_mm: list[float] = []
    prov_path = os.path.join(args.out, "provenance.jsonl")
    report, sheet_items = [], []
    failed = 0
    route_errors = 0
    quota_hit = False
    resumed = 0
    strict = args.route != "cloudflare"          # Cloudflare's FLUX returns squares only

    for i, scene in enumerate(scenes, 1):
        prompt = style["prefix"] + scene + style["suffix"]
        name = f"{i:03d}-{slug(scene)}.png"
        page = {"page": i, "scene": scene, "file": None, "attempts": [], "status": "FAILED"}
        done = os.path.join(args.out, name)
        if os.path.exists(done) and not quota_hit:
            # Resume: a page accepted on an earlier run (same scene, same name) is kept.
            m = preflight(Image.open(done))
            accepted_hash[name] = m["dhash"]
            strokes.append(m["stroke_px"])
            page.update(file=done, status="OK", resumed=True)
            resumed += 1
            report.append(page)
            sheet_items.append((done, f"{i:03d} OK {scene}"))
            continue
        for attempt in range(1, args.max_attempts + 1):
            if quota_hit:
                break
            seed = ib.seed_for(args.book_id, scene, attempt)
            try:
                im, prov = ib.generate(args.route, prompt, seed, GEN_W, GEN_H, env=env)
            except ib.BackendError as e:
                page["attempts"].append({"seed": seed, "error": str(e)})
                route_errors += 1
                print(f"  p{i:03d} a{attempt}: route error: {e}")
                if is_quota_error(e):
                    quota_hit = True
                if quota_hit or route_errors >= 3:
                    break
                continue
            raw = os.path.join(args.out, "raw", f"{i:03d}-a{attempt}.png")
            im.save(raw)
            m = preflight(im, strict_aspect=strict)
            problems = list(m["problems"])
            if strokes and len(strokes) >= 3 and m["stroke_px"]:
                med = float(np.median(strokes))
                if abs(m["stroke_px"] - med) / med > STYLE_DRIFT:
                    problems.append(f"line weight {m['stroke_px']}px is off-style "
                                    f"(book median {med:.1f}px)")
            dup = nearest_duplicate(m, accepted_hash)
            if dup:
                problems.append(f"near-duplicate of {dup[0]} ({dup[1]} bits apart)")
            art, pq = None, {}
            if not problems:
                art = clean(im, args.style)                  # AK-201: judge the page as it will print
                pq = laq.measure(art)
                problems += [f"print: {p}" for p in laq.redraw(pq, args.style)]
                pq["flags"] = laq.problems(pq, args.style)  # softer misses: shown, not redrawn
            page["attempts"].append({"seed": seed, "raw": raw, "problems": problems,
                                     **{k: m[k] for k in ("ink", "grey", "fill", "specks", "stroke_px")},
                                     **({"print": pq} if pq else {})})
            print(f"  p{i:03d} a{attempt}: {'OK' if not problems else '; '.join(problems)}")
            if problems:
                continue
            out = os.path.join(args.out, name)
            art.save(out, dpi=(300, 300))
            lines_mm.append(pq["line_mm"])
            accepted_hash[name] = m["dhash"]
            strokes.append(m["stroke_px"])
            page.update(file=out, status="OK")
            with open(prov_path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps({
                    "book_id": args.book_id, "page": i, "file": name, "scene": scene,
                    "generated_at": now(), "attempt": attempt,
                    "sha256": hashlib.sha256(open(out, "rb").read()).hexdigest(),
                    "ai_generated": not prov.get("placeholder"), **prov}) + "\n")
            break
        if page["status"] != "OK":
            failed += 1
        report.append(page)
        sheet_items.append((page["file"], f"{i:03d} {page['status']} {scene}"))
        if page["status"] != "OK" and (quota_hit or route_errors >= 3):
            print("  stopping: " + (quota_wording() + "; run the same command again to resume"
                                    if quota_hit else "the generation route keeps failing"))
            break

    ok = sum(p["status"] == "OK" for p in report)
    placeholder = args.route == "placeholder"
    sheet = os.path.join(args.out, "contact-sheet.png")
    contact_sheet(sheet_items, sheet)
    ib.write_json_atomic(os.path.join(args.out, "report.json"), {
        "book_id": args.book_id, "route": args.route, "style": args.style,
        "generated_at": now(), "requested": len(scenes), "ok": ok, "failed": failed,
        "resumed": resumed, "stopped_by_quota": quota_hit,
        "median_stroke_px": round(float(np.median(strokes)), 2) if strokes else None,
        "median_line_mm": round(float(np.median(lines_mm)), 2) if lines_mm else None,
        "pages": report})

    if ok == len(scenes) and not placeholder:
        status, result, reason = "LIVE", "OK", f"{ok} pages passed preflight via {args.route}"
    elif ok:
        status, result = "PARTLY BUILT", "OK" if not failed else "FAILED"
        reason = f"{ok} of {len(scenes)} pages passed" + (" (placeholder art)" if placeholder else "")
        if quota_hit:
            status, result = "WAITING", "SKIPPED"
            reason += "; " + quota_wording() + " (run the same command again)"
    elif quota_hit:
        status, result, reason = "WAITING", "SKIPPED", quota_wording() + " before any page"
    else:
        status, result, reason = "WAITING", "FAILED", "no page passed; see report.json"
    write_state(args.state_dir, status, reason, result,
                [{"label": f"Art sheet: {concept['title']}", "path": os.path.relpath(sheet, ROOT), "kind": "image"},
                 {"label": "Art report", "path": os.path.relpath(os.path.join(args.out, 'report.json'), ROOT), "kind": "json"}],
                {"pages_requested": len(scenes), "pages_ok": ok, "pages_failed": failed,
                 "attempts": sum(len(p["attempts"]) for p in report),
                 "median_stroke_px": round(float(np.median(strokes)), 2) if strokes else 0,
                 "median_line_mm": round(float(np.median(lines_mm)), 2) if lines_mm else 0},
                "simulated" if placeholder else "live",
                [os.path.relpath(os.path.abspath(args.concept), ROOT)])
    print(f"{ok}/{len(scenes)} pages OK, {failed} failed -> {args.out}")
    return 0 if failed == 0 else 1


def check(args) -> int:
    exts = (".png", ".jpg", ".jpeg", ".webp")
    files = sorted(f for f in os.listdir(args.art_dir) if f.lower().endswith(exts))
    if not files:
        print(f"no artwork in {args.art_dir}")
        return 1
    seen, bad = {}, 0
    for f in files:
        try:
            im = Image.open(os.path.join(args.art_dir, f))
            im.load()
        except Exception as e:
            print(f"FAIL {f}: unreadable ({type(e).__name__})")
            bad += 1
            continue
        m = preflight(im)
        dup = nearest_duplicate(m, seen)
        if dup:
            m["problems"].append(f"near-duplicate of {dup[0]} ({dup[1]} bits apart)")
        pq = {}
        if getattr(args, "print_check", False):           # AK-201: the page as it prints, in mm
            pq = laq.measure(im)
            m["problems"] += [f"print: {p}" for p in laq.problems(pq, args.style)]
        seen[f] = m["dhash"]
        bad += bool(m["problems"])
        print(("FAIL " if m["problems"] else "OK   ") + f +
              f"  ink {m['ink']:.3f} grey {m['grey']:.3f} fill {m['fill']:.4f} "
              f"specks {m['specks']} stroke {m['stroke_px']}" +
              (f" line {pq['line_mm']:.2f}mm tiny {pq['tiny_spaces']}" if pq else "") +
              ("  " + "; ".join(m["problems"]) if m["problems"] else ""))
    print(f"{len(files) - bad}/{len(files)} pass")
    return 1 if bad else 0


def status(args) -> int:
    """AK-48: rewrite g4's state from what is on disk for a book, not from the last run's text.
    A book whose handoff package exists is done: the art pages it actually used are counted
    in final-art/. No image call is made."""
    book = args.book_dir
    rp = os.path.join(book, "art", "report.json")
    try:
        with open(rp, encoding="utf-8") as fh:
            rep = json.load(fh)
        if not isinstance(rep, dict):
            raise ValueError("report.json is not an object")
    except (OSError, ValueError) as e:
        write_state(args.state_dir, "WAITING", f"no readable art report in {book}: {type(e).__name__}",
                    "FAILED", [], {}, "not yet checked", [])
        print(f"REFUSING: no readable art report in {book}")
        return 2
    try:
        with open(os.path.join(book, "concept.json"), encoding="utf-8") as fh:
            title = json.load(fh).get("title") or os.path.basename(book)
    except (OSError, ValueError, AttributeError):
        title = os.path.basename(os.path.abspath(book))
    final_dir = os.path.join(book, "final-art")
    used = len([f for f in os.listdir(final_dir) if f.lower().endswith(".png")]) if os.path.isdir(final_dir) else 0
    handoff = os.path.exists(os.path.join(book, "handoff", "interior.pdf"))
    ok, req = int(rep.get("ok") or 0), int(rep.get("requested") or 0)
    if handoff and used:
        st, res = "LIVE", "OK"
        reason = f"{title}: art done, {used} designs used in the finished book ({ok} of {req} generated pages passed)"
    elif rep.get("stopped_by_quota"):
        st, res, reason = "WAITING", "SKIPPED", f"{title}: {ok} of {req} pages so far; {quota_wording()}"
    elif req and ok == req:
        st, res, reason = "LIVE", "OK", f"{title}: all {ok} pages passed preflight"
    else:
        st, res, reason = "PARTLY BUILT", "FAILED", f"{title}: {ok} of {req} pages passed; see report.json"

    # Paths are stored relative to the checkout that owns out/ (a worktree may read the main
    # checkout's book folder; the dashboard runs from the main checkout).
    base = os.path.dirname(os.path.dirname(os.path.abspath(book)))
    base = ROOT if os.path.abspath(book).startswith(ROOT + os.sep) else base

    def rel(x):
        return os.path.relpath(os.path.abspath(x), base)
    outs = [{"label": f"Art report: {title}", "path": rel(rp), "kind": "json"}]
    sheet = os.path.join(book, "art", "contact-sheet.png")
    if os.path.exists(sheet):
        outs.insert(0, {"label": f"Art sheet: {title}", "path": rel(sheet), "kind": "image"})
    write_state(args.state_dir, st, reason, res, outs,
                {"pages_requested": req, "pages_ok": ok, "pages_failed": int(rep.get("failed") or 0),
                 "pages_used_in_book": used, "median_stroke_px": rep.get("median_stroke_px") or 0},
                "simulated" if rep.get("route") == "placeholder" else "live",
                [rel(os.path.join(book, "concept.json"))])
    print(f"{st}: {reason}")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="G4 Art Generator")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--concept", required=True)
    r.add_argument("--scenes")
    r.add_argument("--book-id", required=True)
    r.add_argument("--out", required=True)
    r.add_argument("--route", default="auto", choices=["auto", "hf_space", "cloudflare", "placeholder"],
                   help="auto = cloudflare when CF_ACCOUNT_ID/CF_API_TOKEN are in .env, else hf_space")
    r.add_argument("--style", default="bold-easy", choices=sorted(STYLES))
    r.add_argument("--limit", type=int, default=0)
    r.add_argument("--max-attempts", type=int, default=3)
    r.add_argument("--state-dir", default=os.path.join(ROOT, "data", "state"))
    c = sub.add_parser("check")
    c.add_argument("art_dir")
    c.add_argument("--print-check", action="store_true",
                   help="AK-201: also measure the page at print size (finished 2142x2856 pages, e.g. final-art)")
    c.add_argument("--style", default="bold-easy", choices=sorted(STYLES))
    s = sub.add_parser("status", help="rewrite the state file from a book folder (no image calls)")
    s.add_argument("--book-dir", required=True)
    s.add_argument("--state-dir", default=os.path.join(ROOT, "data", "state"))
    args = ap.parse_args(argv)
    if args.cmd == "check":
        return check(args)
    if args.cmd == "status":
        return status(args)
    try:
        return run(args)
    except (ValueError, OSError, json.JSONDecodeError) as e:
        print(f"REFUSING: {e}")
        write_state(args.state_dir, "WAITING", str(e)[:200], "FAILED", [], {}, "live", [])
        return 2


if __name__ == "__main__":
    sys.exit(main())
