#!/usr/bin/env python3
"""G6 colour-bloom video (AK-91): a clearly animated, polished reveal of one real page.

Why (AK-88 destroyer review, the owner 14 Nov): realistic content must never look AI, and the
AI-made hand clips did. Animated is fine if it is polished and plainly animated, so this
format makes no attempt to look like footage. There are no hands and no pencil, and nothing
pretends to be a person. It uses the same "the colour floods in" reveal that colour-by-number apps
and art-reveal edits use (research notes in docs/research/ak-91-format-mix-seasons.md).

What the viewer sees (about 12 s, 9:16):
  * the finished, coloured page on a cream brand card: the payoff is there in frame 1;
  * the colour drains away from the centre outwards, leaving the line art;
  * the colour blooms back region by region, each one spreading from its middle like ink in
    water, in reading order down the page, with the page's own pencil-grain texture;
  * a short hold and a slow push-in on the finished page.

Style stays consistent with the brand kit (tools/brand_kit.py): cream card, sage shadow tint,
no title band, no stickers. Sound (AK-109): a soft marker wash that follows the colour arriving on screen, and at times a thin CC0 bed (tools/video_sound.py).

Each render also makes one Pinterest pin of the finished page on the same card (template
"bloom_pin"), so Pinterest gets a still of the same look.

It is an animation of our own page drawn by code, not footage, and no AI generates it, so it
needs no AI label. It is never described as real footage or a person colouring.

  python tools/agents/g6_bloom_video.py --manifest out/<book>/marketing/manifest.json [--n 3]
      [--seconds 12] [--seed 21] [--design <design_id>]

Idempotent: a bloom asset whose file still exists is kept, not re-rendered.
"""
from __future__ import annotations

import argparse
import hashlib
import os
import sys
import time

AGENTS = os.path.dirname(os.path.abspath(__file__))
TOOLS = os.path.dirname(AGENTS)
sys.path.insert(0, TOOLS)
sys.path.insert(0, AGENTS)
import numpy as np  # noqa: E402
import brand_palette as BP  # noqa: E402  (AK-102 look stamp)
import page_picker as PP  # noqa: E402  (AK-102 page choice)
from PIL import Image, ImageDraw, ImageFilter  # noqa: E402
from scipy import ndimage  # noqa: E402

import marketing_assets as M  # noqa: E402
import g6_copy_common as C  # noqa: E402
import video_sound as VS  # noqa: E402
import stroke_sound as STROKE  # noqa: E402
import g6_hands_video as HV  # noqa: E402  (reused: art lookup that survives renumbered art)

KIND, TEMPLATE = "video_bloom", "colour_bloom"
PIN_TEMPLATE = "bloom_pin"
CREAM = np.array([255, 252, 235], np.float32)        # brand_kit.CREAM
SAGE = np.array([122, 158, 112], np.float32)         # brand_kit.SAGE (shadow tint)
PAPER = np.array([253, 251, 246], np.float32)
HOLD_IN, DRAIN, BLOOM_EDGE = 0.8, 0.9, 0.22           # seconds
HOLD_OUT = 1.6
SS = 1.2                     # scene supersampling, so the close opening stays sharp (kept low: 8 GB laptop)


def card_background(w: int, h: int) -> np.ndarray:
    """Cream with a very soft top-light: the brand's flat, calm look, not a photo."""
    yy = np.linspace(0, 1, h, dtype=np.float32)[:, None, None]
    return np.broadcast_to(CREAM * (1.02 - 0.05 * yy), (h, w, 3)).astype(np.float32).copy()


def bloom_times(comp: np.ndarray, k: int, start: float, span: float, region_s: float, rng) -> np.ndarray:
    """Per pixel: the time colour arrives. Regions start in reading order (top to bottom,
    a little jitter); inside a region the colour spreads out from its middle."""
    h, w = comp.shape
    idx = np.arange(1, k + 1)
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    cy = np.nan_to_num(np.asarray(ndimage.mean(yy, comp, idx), np.float32), nan=0.0)
    cx = np.nan_to_num(np.asarray(ndimage.mean(xx, comp, idx), np.float32), nan=0.0)
    order = np.argsort(cy + rng.uniform(-0.06, 0.06, k).astype(np.float32) * h)
    rank = np.empty(k, np.float32)
    rank[order] = np.arange(k, dtype=np.float32)
    t0 = np.zeros(k + 1, np.float32)
    t0[1:] = start + span * rank / max(1, k - 1)
    cyf = np.zeros(k + 1, np.float32)
    cxf = np.zeros(k + 1, np.float32)
    cyf[1:], cxf[1:] = cy, cx
    c = np.clip(comp, 0, k)
    d = np.hypot(yy - cyf[c], xx - cxf[c])
    del yy, xx
    dmax = np.zeros(k + 1, np.float32)
    dmax[1:] = np.asarray(ndimage.maximum(d, comp, idx), np.float32)
    T = t0[c] + region_s * d / np.maximum(dmax[c], 1.0)
    T[comp <= 0] = np.inf                       # background and lines stay paper
    return T.astype(np.float32)


def rounded_mask(w: int, h: int, r: int) -> np.ndarray:
    im = Image.new("L", (w, h), 0)
    ImageDraw.Draw(im).rounded_rectangle((0, 0, w - 1, h - 1), r, fill=255)
    return np.asarray(im, np.float32) / 255.0


def render(design: "M.Design", out_path: str, seed: int, seconds: float = 12.0,
           variant: int = 0, lib_dir: str = VS.LIB_DIR) -> dict:
    """The camera opens close on the page (it fills the frame, so there is no empty band) and
    pulls back slowly to the whole page on its card while the colour blooms back."""
    rng = np.random.default_rng(seed)
    art = M.load_art(design.path)
    W, H = M.VID_W, M.VID_H
    SW, SH = int(W * SS), int(H * SS)                     # scene, supersampled for the close start
    pw = int(SW * 0.84)
    ph = int(round(pw * art.size[1] / art.size[0]))
    if ph > int(SH * 0.80):
        ph = int(SH * 0.80)
        pw = int(round(ph * art.size[0] / art.size[1]))
    px0, py0 = (SW - pw) // 2, (SH - ph) // 2 - 20
    bloom_start = HOLD_IN + DRAIN + 0.2
    bloom_span = max(2.0, seconds - bloom_start - HOLD_OUT - 0.8)
    plan = M.ColourPlan(art, (pw, ph), seed, bloom_span)
    fill = plan.fill                                           # textured colour, h,w,3 (0..255)
    line = np.clip(plan.line[..., 0] * 0.92 + 0.08, 0, 1).astype(np.float32)
    comp, k = plan.comp, plan.k
    del plan
    T = bloom_times(comp, k, bloom_start, bloom_span, 0.7, rng)
    painted = (comp > 0).astype(np.float32)
    del comp
    # AK-109: the sound follows the colour arriving on screen (and the drain before it)
    activity, speed = STROKE.activity_from_growth(T, seconds, M.FPS, BLOOM_EDGE)
    d0, d1 = int(HOLD_IN * M.FPS), int((HOLD_IN + DRAIN) * M.FPS)
    activity[d0:d1], speed[d0:d1] = 1.0, 8.0
    yy, xx = np.mgrid[0:ph, 0:pw].astype(np.float32)
    r_px = np.hypot(yy - ph / 2, xx - pw / 2)
    r_max = float(r_px.max())
    del yy, xx

    bg = card_background(SW, SH)
    shadow = np.zeros((SH, SW), np.float32)
    shadow[py0 + 18:py0 + ph + 26, px0 + 10:px0 + pw + 10] = 1.0
    shadow = ndimage.gaussian_filter(shadow, 22)[..., None]
    bg = bg * (1 - 0.20 * shadow) + SAGE * 0.07 * shadow
    del shadow
    mask = Image.fromarray((rounded_mask(pw, ph, 18) * 255).astype(np.uint8))
    scene = Image.fromarray(np.clip(bg, 0, 255).astype(np.uint8))
    del bg
    # view: starts as a 9:16 window on the drawing itself (not the page's white margin, which
    # would read as an empty band), ends as the whole scene
    ys, xs = np.nonzero(line < 0.6)
    if len(ys):
        cy0, cy1, cx0, cx1 = ys.min(), ys.max(), xs.min(), xs.max()
    else:
        cy0, cy1, cx0, cx1 = 0, ph - 1, 0, pw - 1
    del ys, xs
    v0h = max(200.0, (cy1 - cy0) * 0.96)
    ccx, ccy = px0 + (cx0 + cx1) / 2, py0 + (cy0 + cy1) / 2
    v0 = (ccx - v0h * W / H / 2, ccy - v0h / 2, v0h * W / H, v0h)
    v1 = (0.0, 0.0, float(SW), float(SH))
    pull_end = seconds - HOLD_OUT

    def page(t: float) -> np.ndarray:
        if t < HOLD_IN:
            a = painted
        elif t < HOLD_IN + DRAIN:                       # colour drains from the centre outward
            front = M.ease((t - HOLD_IN) / DRAIN) * (r_max + 80)
            a = np.clip((r_px - front) / 80.0, 0, 1) * painted
        else:
            a = np.clip((t - T) / BLOOM_EDGE, 0, 1)
        a = a[..., None]
        col = fill - PAPER
        col *= a
        col += PAPER
        col *= line[..., None]
        return col

    n = int(round(seconds * M.FPS))
    tmp = out_path[:-4] + ".noaudio.mp4"
    vw = M.VideoWriter(tmp, audio=False)
    cover = None
    try:
        for i in range(n):
            t = i / M.FPS
            scene.paste(Image.fromarray(np.clip(page(t), 0, 255).astype(np.uint8)), (px0, py0), mask)
            e = M.ease(min(1.0, max(0.0, (t - HOLD_IN) / max(0.1, pull_end - HOLD_IN))))
            x, y, w, h = (a0 + (a1 - a0) * e for a0, a1 in zip(v0, v1))
            out = np.asarray(scene.resize((W, H), Image.BICUBIC, box=(x, y, x + w, y + h)))
            vw.write(out)
            if i == n - 4:
                cover = out
    finally:
        vw.close()
    try:
        os.replace(tmp, out_path)
        wav = out_path[:-4] + ".wash.wav"
        VS.write_wav(wav, STROKE.synth("wash", activity, speed, None, seconds, seed, M.FPS))
        own = {"wash": VS.own_track(wav, "soft marker wash, synthesised from the colour arriving on screen",
                                    "tools/stroke_sound.py")}
        VS.save_strokes(out_path, activity, speed, np.zeros_like(activity), M.FPS)
        side = VS.apply_sound(out_path, KIND, lib_dir=lib_dir, variant=variant, own=own,
                              context={"platforms": ["tiktok", "instagram_reels", "youtube_shorts", "pinterest"]})
    finally:
        for p in (tmp, out_path[:-4] + ".wash.wav"):
            try:
                os.remove(p)
            except OSError:
                pass
    Image.fromarray(cover).save(out_path[:-4] + "_cover.jpg", quality=90)
    finished = Image.fromarray(np.clip(page(seconds + 60), 0, 255).astype(np.uint8))   # for the pin
    return {"finished_page": finished, "regions": int(k), "sound": VS.summary(side), "sound_recipe": (side.get("sound_recipe") or {}).get("key"),
            "first_frame_coloured": True}


def render_pin(finished: Image.Image, out_path: str, seed: int = 0) -> None:
    """AK-140: the video's own finished page (same colours, same marker texture) as a scan of the
    coloured sheet, 1000x1500 (2:3). No cream card, drop shadow or wide margins: the AI editor read
    those as a template mockup."""
    M.scan_pin(finished, seed).save(out_path, quality=92)


# -------------------------------------------------------------- manifest ---
# AK-202: one clip per page at most (pick_designs never repeats a page), so the cap is a book's page count, not 12:
# on 11 Dec a book with 12 clips asked for a 13th and the fallback failed ("--n must be between 0 and 12").
MAX_CLIPS = 60


def pick_designs(manifest: dict, n: int, only: str | None, art_dir_hint: str | None = None) -> list[str]:
    """Pages not yet shown as a bloom; pages without any video first, so the feed shows more
    of the book. Ranked by the selection score."""
    if only:
        return [only]
    assets = [a for a in manifest.get("assets", []) if isinstance(a, dict)]
    mine = {d for a in assets if a.get("type") == KIND and BP.look_ok(a) for d in (a.get("design_ids") or [])}
    vids = {d for a in assets if str(a.get("type", "")).startswith("video_") and BP.look_ok(a)
            for d in (a.get("design_ids") or [])}
    # AK-102: pages from the page picker (composition score + rotation), when the art can be read
    book = manifest.get("book") if isinstance(manifest.get("book"), dict) else {}
    for art in (book.get("art_dir"), art_dir_hint):
        rows = PP.score_book(art) if art else []
        if rows:
            ranked = PP.pick(rows, len(rows), book.get("slug", ""), PP.load_rotation())
            return [r["design_id"] for r in sorted(ranked, key=lambda r: r["design_id"] in vids)
                    if r["design_id"] not in mine]
    sel = manifest.get("selection") if isinstance(manifest.get("selection"), dict) else {}
    cands = [c for c in (sel.get("candidates") or []) if isinstance(c, dict) and c.get("design_id")]
    ranked = sorted(cands, key=lambda c: (c["design_id"] in vids, not c.get("selected"),
                                          -float(c.get("score", 0) or 0)))
    return [c["design_id"] for c in ranked if c["design_id"] not in mine]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--manifest", required=True)
    ap.add_argument("--art-dir", default=None, help="default: manifest book.art_dir, then ../final-art")
    ap.add_argument("--n", type=int, default=3, help="how many bloom videos the book should have")
    ap.add_argument("--seconds", type=float, default=12.0)
    ap.add_argument("--seed", type=int, default=21)
    ap.add_argument("--design", default=None)
    a = ap.parse_args(argv)
    if not 8 <= a.seconds <= 60:
        print("FAILED: --seconds must be between 8 and 60")
        return 2
    if not 0 <= a.n <= MAX_CLIPS:
        print(f"FAILED: --n must be between 0 and {MAX_CLIPS}")
        return 2
    manifest, err = C.load_json(a.manifest, "manifest")
    if err or not isinstance(manifest, dict) or not isinstance(manifest.get("assets"), list):
        print("FAILED:", err or "manifest has no assets list")
        return 2
    base = os.path.dirname(os.path.abspath(a.manifest))
    book = manifest.get("book") if isinstance(manifest.get("book"), dict) else {}
    kept = []
    for x in manifest["assets"]:
        if isinstance(x, dict) and x.get("template") in (TEMPLATE, PIN_TEMPLATE) and not os.path.exists(
                os.path.join(base, str(x.get("path", "")))):
            print("note: bloom asset missing on disk, will re-render:", x.get("path"))
            continue
        kept.append(x)
    manifest["assets"] = kept
    # AK-102: only clips in the brand look count; older pastel blooms stay in the manifest (posts
    # already sent point at them) but are never planned again, so new ones are made
    have = sum(1 for x in kept if isinstance(x, dict) and x.get("type") == KIND and BP.look_ok(x))
    want = max(0, a.n - have) if not a.design else 1
    art_dirs = [d for d in (a.art_dir, book.get("art_dir"), os.path.join(os.path.dirname(base), "final-art"))
                if d and os.path.isdir(d)]
    title = book.get("title") or "Colouring book"
    us = book.get("spelling", "us") == "us"
    slug = book.get("slug", "book")
    colour, colouring = ("color", "coloring") if us else ("colour", "colouring")
    made = 0
    for did in pick_designs(manifest, want, a.design, art_dirs[0] if art_dirs else None):
        if made >= want:
            break
        path = next((p for p in (HV.find_art(d, did) for d in art_dirs) if p), None)
        if not path:
            if a.design:
                print("FAILED: art not found for", did)
                return 2
            print("note: no art file for", did, "- trying the next page")
            continue
        idx = have + made
        os.makedirs(os.path.join(base, "video"), exist_ok=True)
        os.makedirs(os.path.join(base, "pins"), exist_ok=True)
        taken = {os.path.normcase(str(x.get(k) or "")) for x in manifest["assets"] if isinstance(x, dict)
                 for k in ("path", "cover", "finished_page")}
        n = idx + 1
        while True:       # AK-139: never reuse an older clip's file name (it is still in the manifest)
            rel = os.path.join("video", f"bloom_{n:02d}_{did[:40]}.mp4")
            prel = os.path.join("pins", f"pin_bloom_{n:02d}_{did[:40]}.jpg")
            if (os.path.normcase(rel) not in taken and os.path.normcase(prel) not in taken
                    and not os.path.exists(os.path.join(base, rel))):
                break
            n += 1
        t0 = time.time()
        try:
            info = render(M.Design(path, 0), os.path.join(base, rel), a.seed + idx, a.seconds, variant=idx)
            fin = info.pop("finished_page")
            fin.save(os.path.join(base, rel[:-4] + "_finished.png"))     # AK-102: the ending card's page
            render_pin(fin, os.path.join(base, prel), a.seed + idx)
        except Exception as e:  # noqa: BLE001 - one bad page must not lose the manifest
            print(f"FAILED: could not render {did}: {type(e).__name__}: {e}")
            return 2
        pr = M.probe(os.path.join(base, rel))
        h = hashlib.sha1(open(os.path.join(base, rel), "rb").read()).hexdigest()[:8]
        hp = hashlib.sha1(open(os.path.join(base, prel), "rb").read()).hexdigest()[:8]
        prov = ("animation of the book's real page drawn by code (clearly animated: no hands, no "
                "pencil, not footage, no AI)")
        manifest["assets"].append({
            "path": rel, "type": KIND, "template": TEMPLATE,
            "platforms": ["tiktok", "instagram_reels", "youtube_shorts", "pinterest"],
            "width": pr["width"], "height": pr["height"], "duration_s": pr["duration"],
            "has_audio": pr["has_audio"], "codec": pr["codec"], "pix_fmt": pr["pix_fmt"], "fps": M.FPS,
            "cover": rel[:-4] + "_cover.jpg", "finished_page": rel[:-4] + "_finished.png", "design_ids": [did],
            "variant_id": f"{slug}:{KIND}:{TEMPLATE}:{did}:{h}",
            "dedupe_group": f"{slug}:{did}",
            "visual_dhash": f"{M.dhash(Image.open(os.path.join(base, rel[:-4] + '_cover.jpg'))):016x}",
            "suggested_title": f"Watch the {colour} bloom in | {title}",
            "alt_text": (f"Animation: a {colouring} page from '{title}' on a cream card. The {colour} "
                         f"drains to line art, then blooms back in one area at a time."),
            "provenance": prov, "ai_label_needed": False, **BP.look_stamp(KIND),
            "render_seconds": round(time.time() - t0, 1), **info,
        })
        manifest["assets"].append({
            "path": prel, "type": "pinterest_pin", "template": PIN_TEMPLATE, "platforms": ["pinterest"],
            "width": 1000, "height": 1500, "duration_s": None, "design_ids": [did],
            "style": "coloured", "overlay_text": None,
            "variant_id": f"{slug}:pinterest_pin:{PIN_TEMPLATE}:{did}:{hp}",
            "dedupe_group": f"{slug}:{did}",
            "visual_dhash": f"{M.dhash(Image.open(os.path.join(base, prel))):016x}",
            "suggested_title": f"Cozy {colouring} page | {title}" if us else f"Cosy {colouring} page | {title}",
            "suggested_description": f"A finished page from {title}: bold, easy lines and roomy spaces.",
            "alt_text": f"A {colour}ed page from the {colouring} book '{title}', marker on paper.",
            "provenance": "illustration of the book's real page drawn by code (not a photo, no AI)",
            **BP.look_stamp("pinterest_pin"),
        })
        made += 1
        C.atomic_write_json(a.manifest, manifest)    # after every clip: a timeout never loses finished work
        print(f"bloom video: {rel} {pr['duration']}s, {info['regions']} regions, sound "
              f"{info['sound_recipe']} ({info['sound']['status']}); pin {prel}")
    C.atomic_write_json(a.manifest, manifest)
    print(f"bloom videos: {have} kept, {made} rendered")
    return 0


if __name__ == "__main__":
    sys.exit(main())
