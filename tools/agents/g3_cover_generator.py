#!/usr/bin/env python3
"""
G3 Cover Generator: concept in, 2-4 front-cover options at 2550x3300 out.

How it splits the work (docs/research/g4_art_generator.md, "Covers"):
  - The AI makes only the picture: a coloured-in scene in the same bold
    line style as the interior. Bestselling bold-and-easy covers show a
    finished page, so the buyer sees what they will colour.
  - The title, subtitle and badge are set here, locally, with a real font.
    Image models misspell words, and text drawn at 300 DPI keeps the cover sharp.
  - Every option then goes through Gate 2 (cover_gate.measure) and onto a
    contact sheet. the owner picks one, or rejects all. Nothing here picks for her.

The front is 8.5x11 at trim. cover_wrap.py adds the bleed, spine and back.

Usage:
  python tools/agents/g3_cover_generator.py run --concept c.json --book-id cottagecore-kitchen \
      --out out/cottagecore-kitchen/covers [--options 2] [--route hf_space] [--scenes cover_scenes.txt]
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import sys

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, "..", ".."))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(ROOT, "tools"))
import image_backends as ib  # noqa: E402
from marketing_assets import medical_claims  # noqa: E402
from cover_gate import measure, contact_sheet  # noqa: E402
import flat_colour  # noqa: E402  AK-8 fix: colour art the model left uncoloured
from cover_wrap import font  # noqa: E402  same fonts as the wrap's spine and back
import owner_answers as fa  # noqa: E402  AK-52

AGENT_ID = "g3_cover_generator"
TICKET = "AK-33"
W, H = 2550, 3300                   # 8.5 x 11 in at 300 DPI, trim size
MARGIN = 150                        # 0.5 in: double KDP's 0.25 in safe zone
GEN_W, GEN_H = 1536, 1984           # ~8.5x11 shape, so little is cropped

PROMPT = ("finished page of an adult colouring book, coloured in with soft warm colours, "
          "bold clean black outlines of even width, flat colour, cosy hand-drawn look, "
          "no text, no letters, no words, portrait composition. Scene: {scene}")
DEFAULT_SCENES = [
    "a cottage kitchen table with a loaf of fresh bread, a teapot and a jar of jam, flowers on the windowsill",
    "shelves of preserves and hanging herbs above an old range cooker with a kettle",
    "a wooden dresser with patterned plates, a basket of eggs and a pie cooling",
    "a cosy kitchen window with potted herbs, a cat asleep and teacups",
]
PALETTES = [
    {"band": (247, 238, 222), "ink": (74, 52, 36), "accent": (176, 92, 62)},
    {"band": (233, 240, 226), "ink": (46, 66, 48), "accent": (196, 120, 70)},
    {"band": (250, 236, 230), "ink": (88, 46, 50), "accent": (110, 140, 96)},
]


# ---- "liked" look (AK-42): matches the two claude.ai thumbnails the owner liked
# (examples/covers/thumbnails-149px/sheet.png, A and B) plus a coloured-line-art
# option that shows what the buyer will colour. Mood words only: no artist,
# publisher or brand names (image_backends blocks those anyway).
WIN_FONTS = "C:/Windows/Fonts/"
DISPLAY_FONTS = {
    "cosy": [WIN_FONTS + "COOPBL.TTF"],          # soft rounded heavy serif
    "slab": [WIN_FONTS + "ROCKEB.TTF", WIN_FONTS + "ROCKB.TTF"],
    "rounded": [WIN_FONTS + "BRLNSDB.TTF", WIN_FONTS + "BRLNSB.TTF"],
}
LIKED = [
    {"key": "sage-flat", "size": (1472, 1904), "layout": "title_over_art",
     "font": "cosy", "ink": (250, 243, 226), "shadow": (38, 62, 44), "sub": (250, 243, 226),
     "prompt": ("flat vector-style illustration with soft paper grain, deep muted sage green background (dark green-grey, like dried sage leaves), "
                "cream, terracotta, honey and warm brown accents. Cosy cottage kitchen still life on a "
                "wooden table in the lower half: {scene}. The whole upper third is plain empty deep sage green "
                "with nothing in it. Simple rounded shapes, gentle shading, no text, no letters, no words"),
     "scene": ("a white teapot with a green leaf pattern, a round loaf of crusty bread on a board, "
               "a jar of strawberry jam, a jug of white daisies, a green gingham tea towel, a bunch of dried herbs"),
     "alt_scene": ("a white teapot with a leaf pattern, a sourdough loaf on a cutting board, a jam jar, "
                   "a little jug of daisies and a checked green cloth")},
    {"key": "painted-window", "size": (1536, 1472), "layout": "art_over_band", "sharpen": False,
     "font": "slab", "band": (247, 240, 224), "ink": (36, 76, 52), "sub": (150, 84, 52),
     "prompt": ("warm painted storybook illustration, gouache texture, golden morning light. "
                "{scene}. Rich warm colours, sage green, honey, terracotta and cream, inviting and cosy, "
                "no people, no text, no letters, no words"),
     "scene": ("inside a cottage kitchen looking at an open window with green rolling hills outside, "
               "a ginger tabby cat sitting on the windowsill, a fresh round loaf of bread on a wooden board, "
               "a pottery jug of daisies, bunches of herbs hanging from a beam, a checked curtain"),
     "alt_scene": ("a cottage kitchen window with countryside view, a sleepy orange cat on the sill, "
                   "a baked loaf on a breadboard, flowers in a jug, dried herbs hanging above")},
    {"key": "coloured-lineart", "size": (1536, 1408), "layout": "band_over_art", "band_from_art": True,
     "font": "rounded", "band": (251, 246, 234), "ink": (40, 88, 60), "sub": (176, 92, 62),
     "prompt": ("a finished page of a bold and easy colouring book, coloured in with soft flat colours "
                "like felt-tip markers, thick clean black outlines of even width, large simple shapes, "
                "plain cream background. {scene}. Centred composition, no text, no letters, no words"),
     "scene": ("a big round teapot with a heart and leaf pattern, steam curling up, a loaf of bread, "
               "a jar of jam, sprigs of lavender and daisies either side"),
     "alt_scene": ("a large teapot decorated with leaves and a heart, a bread loaf, a jam jar, "
                   "lavender and daisy sprigs on each side")},
]

# AK-53: the Kettle & Crayon series look is Book #1's picked cover C (coloured line art, cream band,
# green rounded title, terracotta badge). Later books reuse its prompt and layout with their own scenes.
SERIES = LIKED[2]


def display_font(kind: str, size: int):
    for p in DISPLAY_FONTS.get(kind, []):
        if os.path.exists(p):
            return ImageFont.truetype(p, size)
    return font("serif-bold", size)     # Georgia fallback, same as the wrap


def _fit(draw, text, kind, max_w, start, min_size=80):
    size = start
    while size > min_size and draw.textlength(text, font=display_font(kind, size)) > max_w:
        size -= 6
    return display_font(kind, size)


def _sprig(d, cx, cy, flip, col, scale=1.0):
    """Little leaf sprig ornament either side of a subtitle."""
    sgn = -1 if flip else 1
    L = int(70 * scale)
    d.line([(cx, cy), (cx + sgn * L, cy)], fill=col, width=max(4, int(7 * scale)))
    for k in range(3):
        x = cx + sgn * int((18 + k * 20) * scale)
        for dy in (-1, 1):
            yy = cy + dy * int(14 * scale)
            d.ellipse([x - int(9 * scale), yy - int(7 * scale), x + int(9 * scale), yy + int(7 * scale)], fill=col)


def _title_block(d, lines, kind, ink, top, max_w, shadow=None, start=330):
    size = min(_fit(d, ln, kind, max_w, start).size for ln in lines)
    f = display_font(kind, size)
    y = top
    for ln in lines:
        if shadow:
            off = max(6, f.size // 30)
            d.text((W // 2 + off, y + off), ln, font=f, fill=shadow, anchor="mt")
        d.text((W // 2, y), ln, font=f, fill=ink, anchor="mt")
        y += int(f.size * 1.04)
    return y


def _subtitle(d, text, ink, y, max_w, size=112):
    sf = fit_font(d, text, "serif-bold", max_w - 260, size, 60)
    tw = d.textlength(text, font=sf)
    d.text((W // 2, y), text, font=sf, fill=ink, anchor="mt")
    mid = y + sf.size // 2 + 6
    _sprig(d, int(W // 2 - tw / 2 - 40), mid, True, ink)
    _sprig(d, int(W // 2 + tw / 2 + 40), mid, False, ink)
    return y + int(sf.size * 1.3)


def _sharp(im: Image.Image) -> Image.Image:
    return im.filter(ImageFilter.UnsharpMask(2, 60, 2))


def liked_layout(art: Image.Image, title: str, subtitle: str, badge: str, style: dict) -> Image.Image:
    words = title.upper().split()
    lines = words if len(words) == 2 else [title.upper()]
    sub = badge.replace(" Designs", " Bold & Easy Designs") if badge else "Bold & Easy Designs"
    max_w = W - 2 * MARGIN
    art = art.convert("RGB")
    kind = style["layout"]
    if kind == "title_over_art":
        canvas = _sharp(cover_fill(art, W, H))
        # Wash the top behind the title with the art's own top colour, so the
        # title always reads even if the model put something up there.
        top_rgb = tuple(int(v) for v in np.median(np.asarray(canvas.crop((0, 0, W, 120))).reshape(-1, 3), axis=0))
        fade_h = int(H * 0.36)
        grad = Image.new("L", (1, fade_h))
        grad.putdata([int(255 * min(1.0, 1.25 * (1 - i / fade_h))) for i in range(fade_h)])
        canvas.paste(Image.new("RGB", (W, fade_h), top_rgb), (0, 0), grad.resize((W, fade_h)))
        d = ImageDraw.Draw(canvas)
        y = _title_block(d, lines, style["font"], style["ink"], MARGIN, max_w, style["shadow"])
        _subtitle(d, sub, style["sub"], y + 30, max_w)
        return canvas
    band = style["band"]
    if style.get("band_from_art"):  # match the art's own background, so there is no seam
        band = tuple(int(v) for v in np.median(np.asarray(art.crop((0, 0, art.width, 24))).reshape(-1, 3), axis=0))
    sharp = _sharp if style.get("sharpen", True) else (lambda im: im)  # sharpening adds grid "busyness"
    canvas = Image.new("RGB", (W, H), band)
    d = ImageDraw.Draw(canvas)
    if kind == "art_over_band":
        band_h = int(H * 0.30)  # 0.25 left the grid thumbnail just over the busyness limit
        canvas.paste(sharp(cover_fill(art, W, H - band_h)), (0, 0))
        d.rectangle([0, H - band_h - 16, W, H - band_h], fill=style["ink"])
        y = _title_block(d, lines, style["font"], style["ink"], H - band_h + 70, max_w, start=300)
        tag = "A Bold & Easy Coloring Book"
        sf = fit_font(d, tag, "serif", max_w, 104, 60)
        d.text((W // 2, y + 10), tag, font=sf, fill=style["sub"], anchor="mt")
        return canvas
    # band_over_art: title on cream at the top, coloured page below
    band_h = int(H * 0.29)
    canvas.paste(sharp(cover_fill(art, W, H - band_h)), (0, band_h))
    y = _title_block(d, lines, style["font"], style["ink"], MARGIN - 20, max_w, start=340)
    _subtitle(d, sub, style["sub"], y + 20, max_w)
    return canvas


def now() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def cover_fill(im: Image.Image, w: int, h: int) -> Image.Image:
    """Scale to cover the box; crops only the overflow of a near-identical shape."""
    s = max(w / im.width, h / im.height)
    r = im.resize((round(im.width * s), round(im.height * s)), Image.LANCZOS)
    x, y = (r.width - w) // 2, (r.height - h) // 2
    return r.crop((x, y, x + w, y + h))


def fit_font(draw, text, kind, max_w, start, min_size):
    size = start
    while size > min_size:
        f = font(kind, size)
        if draw.textlength(text, font=f) <= max_w:
            return f
        size -= 4
    return font(kind, min_size)


def split_title(draw, title, kind, max_w, size):
    """One line if it fits at size, else two balanced lines."""
    f = font(kind, size)
    if draw.textlength(title, font=f) <= max_w or " " not in title:
        return [title]
    words = title.split()
    best = min(range(1, len(words)), key=lambda i: abs(len(" ".join(words[:i])) - len(" ".join(words[i:]))))
    return [" ".join(words[:best]), " ".join(words[best:])]


def layout(art: Image.Image, title: str, subtitle: str, badge: str, variant: int) -> Image.Image:
    pal = PALETTES[variant % len(PALETTES)]
    canvas = Image.new("RGB", (W, H), pal["band"])
    d = ImageDraw.Draw(canvas)
    band_h = int(H * (0.30 if variant % 2 == 0 else 0.27))
    if variant % 2 == 0:            # title band on top, art below
        canvas.paste(cover_fill(art, W, H - band_h), (0, band_h))
        top = MARGIN
    else:                           # art fills the page, title on a panel
        canvas.paste(cover_fill(art, W, H), (0, 0))
        d.rounded_rectangle([MARGIN - 40, MARGIN - 40, W - MARGIN + 40, MARGIN + band_h - 40],
                            radius=60, fill=pal["band"], outline=pal["ink"], width=10)
        top = MARGIN + 10
    max_w = W - 2 * MARGIN - 40
    lines = split_title(d, title, "serif-bold", max_w, 300)
    tsize = 300
    for ln in lines:
        tsize = min(tsize, fit_font(d, ln, "serif-bold", max_w, 300, 120).size)
    tf = font("serif-bold", tsize)
    y = top
    for ln in lines:
        d.text((W // 2, y), ln, font=tf, fill=pal["ink"], anchor="mt")
        y += int(tsize * 1.08)
    if subtitle:
        sf = fit_font(d, subtitle, "serif", max_w, 110, 60)
        d.text((W // 2, y + 20), subtitle, font=sf, fill=pal["accent"], anchor="mt")
    if badge:                       # round badge, lower right, inside the safe zone
        r = 260
        cx, cy = W - MARGIN - r, H - MARGIN - r
        d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=pal["accent"], outline="white", width=14)
        words = badge.split()
        bf = font("serif-bold", 120 if len(badge) < 14 else 92)
        mid = len(words) // 2 or 1
        for j, part in enumerate([" ".join(words[:mid]), " ".join(words[mid:])]):
            if part:
                d.text((cx, cy - 70 + j * 140), part, font=bf, fill="white", anchor="mm")
    return canvas


def cover_text(concept: dict) -> tuple[str, str, str]:
    title = (concept.get("title") or "").strip()
    if not title:
        raise ValueError("concept has no title")
    sub = (concept.get("subtitle") or "").strip()
    first, _, rest = sub.partition(" - ")
    badge = ""
    for tok in rest.split():
        if tok.isdigit():           # "50 Cosy Scenes ..." -> "50 Designs"
            badge = f"{tok} Designs"
            break
    bad = medical_claims(" ".join([title, sub]))
    if bad:
        raise ValueError(f"cover text has health-claim wording {bad} (CLAUDE.md)")
    return title, first.strip(), badge


def rel(path: str) -> str:
    """Repo-relative path with forward slashes, the same on Windows and Linux."""
    return os.path.relpath(path, ROOT).replace(os.sep, "/")


def write_state(state_dir, status, reason, result, outputs, metrics, honesty, inputs):
    ib.write_json_atomic(os.path.join(state_dir, f"{AGENT_ID}.json"), {
        "agent_id": AGENT_ID, "name": "Cover Generator", "group": "G3", "kind": "AI", "uses_ai": True, "ai": True, "ai_what": "image model (FLUX) draws the covers; the choices around it are rules",
        "status": status, "reason": reason, "ticket": TICKET,
        "last_run": now(), "last_result": result, "inputs": inputs, "outputs": outputs,
        "metrics": metrics,
        "quality": {"checked_by": "cover_gate", "score": None,
                    "note": "Gate 2 screens; the owner picks the cover"},
        "honesty": honesty,
    })


def run(args) -> int:
    with open(args.concept, encoding="utf-8") as fh:
        concept = json.load(fh)
    if not isinstance(concept, dict):
        raise ValueError("concept JSON must be an object")
    title, subtitle, badge = cover_text(concept)
    if args.scenes:
        with open(args.scenes, encoding="utf-8") as fh:
            scenes = [ln.strip() for ln in fh if ln.strip()]
    else:
        scenes = concept.get("cover_scenes") or DEFAULT_SCENES
    if not 1 <= args.options <= 6:
        raise ValueError("--options must be 1-6")
    for s in scenes:
        if ib.prompt_problems(s) or medical_claims(s):
            raise ValueError(f"cover scene {s!r} has blocked wording")
    os.makedirs(os.path.join(args.out, "raw"), exist_ok=True)
    env = ib.load_env()

    made, results, errors = [], [], []
    liked = args.look == "liked"
    series = args.look == "series"
    if series:   # AK-53: the series look needs this book's own scenes, never the kitchen defaults
        scenes = (concept.get("cover_scenes") if not args.scenes else scenes) or                  [p.get("subject") for p in concept.get("page_plan") or [] if isinstance(p, dict)][:args.options]
        if not scenes:
            raise ValueError("--look series needs cover_scenes in the concept (or --scenes)")
    old_prov = {}
    if args.from_raw:   # keep each reused image's original provenance
        try:
            with open(os.path.join(args.out, "covers.json"), encoding="utf-8") as fh:
                for j, o in enumerate(json.load(fh).get("options", [])):
                    old_prov[j] = {k: v for k, v in o.get("prov", {}).items()
                                   if k not in ("sha256", "ai_generated", "text")}
        except (OSError, ValueError):
            pass
    for i in range(args.options):
        style = LIKED[i % len(LIKED)] if liked else (SERIES if series else None)
        seed = ib.seed_for(args.book_id, "cover", i)
        if series:
            attempts = [style["prompt"].format(scene=scenes[(i + k) % len(scenes)]) for k in (0, 1)]
            gw, gh = style["size"]
        elif liked:
            attempts = [style["prompt"].format(scene=sc) for sc in (style["scene"], style["alt_scene"])]
            gw, gh = style["size"]
        else:
            attempts = [PROMPT.format(scene=scenes[i % len(scenes)])]
            gw, gh = args.gen_width, round(args.gen_width * GEN_H / GEN_W)
        art = None
        raw_path = os.path.join(args.out, "raw", f"cover-{i + 1}.png")
        if args.from_raw and os.path.exists(raw_path):
            art = Image.open(raw_path).convert("RGB")
            prov = old_prov.get(i) or {"route": "reused raw art", "prompt": None, "placeholder": False}
            attempts = []
        for prompt in attempts:
            try:
                art, prov = ib.generate(args.route, prompt, seed, gw, gh, colour=True, env=env,
                                        cf_model=args.cf_model)
                break
            except ib.BackendError as e:
                # Cloudflare's safety filter has flagged a harmless bread prompt as NSFW;
                # the reworded scene is tried once before giving up on this option.
                errors.append(str(e))
                print(f"  option {i + 1}: route error: {e}")
                if "nsfw" not in str(e).lower():
                    break
        if art is None:
            continue
        art.save(os.path.join(args.out, "raw", f"cover-{i + 1}.png"))
        cover = (liked_layout(art, title, subtitle, badge, style) if (liked or series)
                 else layout(art, title, subtitle, badge, i))
        path = os.path.join(args.out, f"cover-option-{chr(65 + i)}.png")
        cover.save(path, dpi=(300, 300))
        m = measure(path)
        if m["auto_verdict"] == "NO-COLOUR":
            # AK-8 fix: the prompt asked for colour and the model drew plain line art (Love Letters, all three
            # options). Flat-colour the same art rather than spend quota on a retry that can fail the same way.
            before = m["colourfulness"]
            art = flat_colour.flat_colour(art, palette=flat_colour.COSY)
            art.save(os.path.join(args.out, "raw", f"cover-{i + 1}-coloured.png"))
            cover = (liked_layout(art, title, subtitle, badge, style) if (liked or series)
                     else layout(art, title, subtitle, badge, i))
            cover.save(path, dpi=(300, 300))
            m = measure(path)
            m["recoloured"] = f"model returned no colour ({before}); flat-coloured locally to {m['colourfulness']}"
            print(f"  option {chr(65 + i)}: came back uncoloured ({before}); flat-coloured -> {m['colourfulness']}")
        m["style"] = style["key"] if (liked or series) else f"classic-{i}"
        m["prov"] = {**prov, "ai_generated": not prov.get("placeholder"),
                     "text": "set locally, not AI", "sha256":
                     hashlib.sha256(open(path, "rb").read()).hexdigest()}
        made.append(path)
        results.append(m)
        print(f"  option {chr(65 + i)}: {m['auto_verdict']} {m['auto_flags'] or ''} "
              f"(enlarged ~{m['upscale_factor']}x)")

    sheet = os.path.join(args.out, "cover-sheet.png")
    if made:
        contact_sheet(made, results, sheet)
    ib.write_json_atomic(os.path.join(args.out, "covers.json"), {
        "book_id": args.book_id, "title": title, "generated_at": now(), "route": args.route,
        "options": results, "errors": errors,
        "note": "Gate 2 numbers only screen out obvious failures. the owner picks."})

    placeholder = args.route == "placeholder"
    passed = [r for r in results if r["auto_verdict"] == "REVIEW"]
    if not made:
        status, result, reason = "WAITING", "FAILED", f"no cover generated: {errors[:1]}"
    elif placeholder:
        status, result, reason = "PARTLY BUILT", "OK", "pipeline tested with placeholder art"
    else:
        status, result = "LIVE", "OK"
        reason = f"{len(made)} options, {len(passed)} cleared Gate 2; waiting for the owner's pick"
    write_state(args.state_dir, status, reason, result,
                ([{"label": f"Cover options: {title}", "path": rel(sheet), "kind": "image"}]
                 + [{"label": f"Option {chr(65 + i)}", "path": rel(p), "kind": "image"}
                    for i, p in enumerate(made)]) if made else [],
                {"options_made": len(made), "gate2_review": len(passed),
                 "gate2_weak": sum(r["auto_verdict"] == "WEAK" for r in results),
                 "route_errors": len(errors)},
                "simulated" if placeholder else "live",
                [rel(os.path.abspath(args.concept))])
    print(f"{len(made)} cover options -> {args.out}  (sheet: {sheet if made else 'none'})")
    return 0 if len(made) == args.options else 1


PICK_NEED = f"{AGENT_ID}-pick-cover"


def status(args) -> int:
    """Offline (no image calls): act on the owner's answers to this agent's asks and refresh the state text.
    Her cover pick closes the 'pick a cover' ask; a 'change'/'no' answer is kept and shown."""
    root = args.root
    st_p = os.path.join(args.state_dir, f"{AGENT_ID}.json")
    nd_p = os.path.join(args.needs_dir, f"{AGENT_ID}.json")
    try:
        with open(st_p, encoding="utf-8") as fh:
            st = json.load(fh)
        assert isinstance(st, dict)
    except (OSError, ValueError, AssertionError):
        st = {}
    try:
        with open(nd_p, encoding="utf-8") as fh:
            items = json.load(fh)
        assert isinstance(items, list)
    except (OSError, ValueError, AssertionError):
        items = []
    keep, acted = fa.settle(root, AGENT_ID, items)
    ib.write_json_atomic(nd_p, keep)
    fa.record(root, acted)
    pick = next((a for a in acted if a["need_id"] == PICK_NEED and a["verdict"] in ("done", "confirmed")), None)         or fa.latest_acted(root, PICK_NEED)
    still = next((k for k in keep if isinstance(k, dict) and k.get("id") == PICK_NEED), None)
    m = st.get("metrics") or {}
    if still and (still.get("answer") or {}).get("verdict") in ("change", "no", "note"):
        reason = f"the owner answered the cover pick with '{still['answer']['text'][:80]}'; new options needed"
        status_ = "WAITING"
    elif pick and pick.get("verdict") in ("done", "confirmed"):
        opt = re.search(r"option\s+([A-Z])\b", pick.get("answer") or "", re.I)
        reason = (f"the owner picked option {opt.group(1).upper() if opt else '(see her answer)'} on "
                  f"{str(pick.get('answer_at') or '')[:10]}; {m.get('options_made', '?')} options made, "
                  f"{m.get('gate2_review', '?')} cleared Gate 2")
        status_ = st.get("status") or "LIVE"
    elif still:
        reason = st.get("reason") or "waiting for the owner's cover pick"
        status_ = st.get("status") or "WAITING"
    else:
        reason = st.get("reason") or "no cover asks open"
        status_ = st.get("status") or "WAITING"
    st.update({"agent_id": AGENT_ID, "name": "Cover Generator", "group": "G3", "kind": "AI", "uses_ai": True, "ai": True, "ai_what": "image model (FLUX) draws the covers; the choices around it are rules",
               "status": status_, "reason": reason, "ticket": TICKET, "last_run": now(),
               "last_result": "OK", "answers": fa.summary(root, AGENT_ID)})
    st.setdefault("honesty", "live")
    ib.write_json_atomic(st_p, st)
    print(f"{AGENT_ID}: {status_} - {reason} ({len(acted)} answer(s) acted on)")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="G3 Cover Generator")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--concept", required=True)
    r.add_argument("--book-id", required=True)
    r.add_argument("--out", required=True)
    r.add_argument("--options", type=int, default=2)
    r.add_argument("--scenes")
    r.add_argument("--route", default="hf_space", choices=["hf_space", "cloudflare", "placeholder"])
    r.add_argument("--gen-width", type=int, default=GEN_W)
    r.add_argument("--from-raw", action="store_true",
                   help="reuse out/raw/cover-N.png where it exists; generate only the missing ones")
    r.add_argument("--look", default="classic", choices=["classic", "liked", "series"],
                   help="liked = the three AK-42 styles matched to the owner's chosen thumbnails; "
                        "series = every option in Book #1's cover-C style (coloured line art) with this "
                        "book's cover_scenes, so the books look like one series (AK-53)")
    r.add_argument("--cf-model", default="schnell", choices=["schnell", "klein"],
                   help="Cloudflare model; klein makes portrait art natively (FLUX.2 klein 4B)")
    r.add_argument("--state-dir", default=os.path.join(ROOT, "data", "state"))
    s = sub.add_parser("status", help="offline: act on the owner's answers, refresh state (AK-52)")
    s.add_argument("--root", default=ROOT)
    s.add_argument("--state-dir")
    s.add_argument("--needs-dir")
    args = ap.parse_args(argv)
    if args.cmd == "status":
        args.state_dir = args.state_dir or os.path.join(args.root, "data", "state")
        args.needs_dir = args.needs_dir or os.path.join(args.root, "data", "needs")
        return status(args)
    try:
        return run(args)
    except (ValueError, OSError, json.JSONDecodeError) as e:
        print(f"REFUSING: {e}")
        write_state(args.state_dir, "WAITING", str(e)[:200], "FAILED", [], {}, "live", [])
        return 2


if __name__ == "__main__":
    sys.exit(main())
