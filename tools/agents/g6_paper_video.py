#!/usr/bin/env python3
"""G6 real-paper close-up video (AK-72 slice S2): a coloured pencil finishes a real page.

Why (docs/research/ak-72-marketing-rethink.md): the colouring videos that win show a
real page, a real tool and real sound, close up. Our time-lapses were a flat digital
fill inside a slide with the book title on top, and read as a template. This renderer
keeps what was good (our real page, an honest procedural animation, $0) and changes
what made it look fake:

  * no title card: the page fills the frame, lying on a wooden table;
  * the page is already mostly coloured in frame 1 (the payoff is visible at once);
  * pencil texture: stroke-direction hatching, uneven pressure, paper tooth showing
    through, and the small gap people leave next to the lines;
  * a close camera that follows the pencil, drifts a little like a phone held by
    hand, then pulls back to the finished page;
  * a pencil that comes in from outside the frame (no illustrated hand);
  * the sound is the pencil itself, synthesised from the strokes on screen, in one of
    three beds so two videos never sound the same.

It is an illustration of our own page, not footage, and no AI generates it, so it
needs no AI label. It is never described as real footage or as a real person colouring.

Usage:
  python tools/agents/g6_paper_video.py --manifest out/<book>/marketing/manifest.json
      [--n 2] [--seconds 16] [--seed 11] [--design <design_id>]

Appends `video_closeup` assets (template "paper_closeup") to the manifest. Idempotent:
an asset whose file still exists is kept, not re-rendered.
"""
from __future__ import annotations

import argparse
import hashlib
import math
import os
import sys
import time

AGENTS = os.path.dirname(os.path.abspath(__file__))
TOOLS = os.path.dirname(AGENTS)
sys.path.insert(0, TOOLS)
sys.path.insert(0, AGENTS)
import numpy as np  # noqa: E402
from PIL import Image, ImageDraw, ImageFilter  # noqa: E402
from scipy import ndimage  # noqa: E402

import marketing_assets as M  # noqa: E402
import g6_copy_common as C  # noqa: E402
import g6_hands_video as H  # noqa: E402  (reused: finish-the-page timing, art lookup, wav)
import video_sound as VS  # noqa: E402
import stroke_sound as SS  # noqa: E402

KIND, TEMPLATE = "video_closeup", "paper_closeup"
PAGE_W = 1300                 # page width in scene pixels (the camera crops into this)
MARGIN_X = 90                 # table visible left and right of the page at full view
PAPER = np.array([251, 248, 240], np.float32)      # warm white paper
WOOD = np.array([186, 146, 104], np.float32)
ZOOM = 1.5                    # how close the camera sits while the pencil works
PULL_BACK = 2.4               # seconds at the end to pull back to the whole page
PENCIL_DIR = np.array([0.5736, 0.8192])            # tip -> body, pointing down-right
# three pencil "voices": (centre Hz, strokes per second, label)
PENCILS = [(3800, 5.5, "medium pencil"), (2700, 4.6, "soft pencil"), (4900, 6.2, "hard pencil")]


# --------------------------------------------------------------- texture ---
def _norm(a: np.ndarray) -> np.ndarray:
    return (a - a.mean()) / (a.std() + 1e-6)


def coverage(plan: "M.ColourPlan", rng) -> np.ndarray:
    """How much pigment sits on each pixel (0..1): what makes a fill look hand-made.

    Stroke-direction hatching, slow changes in pressure, paper tooth showing through as
    pale specks, and a lighter band next to every line (people ease off at the edge).
    """
    comp = plan.comp
    h, w = comp.shape
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    ang = plan.region_ang[comp]
    perp = -xx * np.sin(ang) + yy * np.cos(ang)
    del xx, yy, ang
    phase = ndimage.gaussian_filter(rng.standard_normal((h, w)).astype(np.float32), 9)
    stripes = 0.5 + 0.5 * np.sin(perp * (2 * np.pi / 4.6) + 2.2 * _norm(phase))
    del perp, phase
    pressure = _norm(ndimage.gaussian_filter(rng.standard_normal((h, w)).astype(np.float32), 38))
    tooth = _norm(ndimage.gaussian_filter(rng.standard_normal((h, w)).astype(np.float32), 0.7))
    cov = 0.82 + 0.10 * pressure - 0.26 * (1 - stripes) ** 2 - 0.10 * np.clip(tooth, 0, 3)
    del stripes, pressure, tooth
    line = plan.line[..., 0] < 0.55
    dist = ndimage.distance_transform_edt(~line).astype(np.float32)
    cov *= np.clip(0.35 + dist / 4.5, 0.35, 1.0)
    cov[comp <= 0] = 0.0
    return np.clip(cov, 0.0, 0.96).astype(np.float32)


def paper_texture(h: int, w: int, rng) -> np.ndarray:
    fibre = _norm(ndimage.gaussian_filter(rng.standard_normal((h, w)).astype(np.float32), 1.1))
    slow = _norm(ndimage.gaussian_filter(rng.standard_normal((h, w)).astype(np.float32), 60))
    return (1.0 + 0.012 * fibre + 0.01 * slow).astype(np.float32)


def table(h: int, w: int, rng) -> np.ndarray:
    """A warm wooden table top: long horizontal grain, a few darker streaks."""
    grain = _norm(ndimage.gaussian_filter(rng.standard_normal((h, w)).astype(np.float32), (1.6, 70)))
    streak = _norm(ndimage.gaussian_filter(rng.standard_normal((h, 1)).astype(np.float32), (14, 0)))
    tone = 1.0 + 0.055 * grain + 0.05 * streak
    return np.clip(WOOD[None, None, :] * tone[..., None], 0, 255).astype(np.float32)


def pencil_sprite(colour, length: int = 2300, ss: int = 2):
    """A coloured pencil seen from above, long enough that its far end is always out of
    frame (it reads as held by someone just outside the shot). -> (RGBA image, tip xy)."""
    wd = 46 * ss
    L = length * ss
    im = Image.new("RGBA", (L + 40 * ss, wd + 40 * ss), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    y0, y1 = 20 * ss, 20 * ss + wd
    tipx, cone = 20 * ss, 78 * ss
    mid = (y0 + y1) // 2
    body = tuple(int(c) for c in colour)
    dark = tuple(int(c * 0.72) for c in colour)
    light = tuple(min(255, int(c * 1.12 + 18)) for c in colour)
    d.rectangle([tipx + cone, y0, L, y1], fill=body)
    d.rectangle([tipx + cone, y0, L, y0 + wd // 4], fill=light)
    d.rectangle([tipx + cone, y1 - wd // 4, L, y1], fill=dark)
    d.polygon([(tipx, mid), (tipx + cone, y0), (tipx + cone, y1)], fill=(226, 190, 150))
    d.polygon([(tipx, mid), (tipx + cone // 3, mid - wd // 6), (tipx + cone // 3, mid + wd // 6)],
              fill=dark)
    # scalloped edge where the paint meets the sharpened wood
    for k in range(3):
        cy = y0 + (k + 0.5) * wd / 3
        d.ellipse([tipx + cone - 9 * ss, cy - wd / 6, tipx + cone + 9 * ss, cy + wd / 6], fill=(226, 190, 150))
    deg = math.degrees(math.atan2(PENCIL_DIR[1], PENCIL_DIR[0]))
    rot = im.rotate(-deg, resample=Image.BICUBIC, expand=True)
    # where did the tip go? rotate the tip point about the image centre
    cx, cy = im.width / 2, im.height / 2
    a = math.radians(deg)
    dx, dy = tipx - cx, mid - cy
    tx = rot.width / 2 + dx * math.cos(a) - dy * math.sin(a)
    ty = rot.height / 2 + dx * math.sin(a) + dy * math.cos(a)
    rot = rot.resize((rot.width // ss, rot.height // ss), Image.LANCZOS)
    shadow = Image.new("RGBA", rot.size, (0, 0, 0, 0))
    shadow.putalpha(rot.getchannel("A").point(lambda v: int(v * 0.33)))
    shadow = shadow.filter(ImageFilter.GaussianBlur(7))
    return rot, shadow, (int(tx / ss), int(ty / ss))


def pencil_audio(activity: np.ndarray, speed: np.ndarray, seconds: float, seed: int,
                 centre: float, rate: float) -> np.ndarray:
    """Pencil on paper, synthesised from the strokes on screen (AK-109: tools/stroke_sound.py).
    `centre` sets the hardness (soft 2.7 kHz .. hard 4.9 kHz); each stroke varies a little."""
    return SS.synth("pencil", activity, speed, None, seconds, seed, M.FPS, hardness=centre / 3800.0)


# ---------------------------------------------------------------- render ---
def render(design: "M.Design", out_path: str, seed: int, seconds: float = 16.0,
           variant: int = 0, page_w: int = PAGE_W, lib_dir: str = VS.LIB_DIR) -> dict:
    rng = np.random.default_rng(seed)
    art = M.load_art(design.path)
    pw = page_w
    ph = int(round(pw * art.size[1] / art.size[0]))
    sw = pw + 2 * MARGIN_X
    sh = int(round(sw * M.VID_H / M.VID_W))
    if ph > sh - 40:                       # very tall art: fit by height instead
        ph = sh - 40
        pw = int(round(ph * art.size[0] / art.size[1]))
    px0, py0 = (sw - pw) // 2, (sh - ph) // 2
    hold_in = 0.9
    fill_s = seconds - hold_in - PULL_BACK
    base_plan = M.ColourPlan(art, (pw, ph), seed, fill_s)
    plan = H.HandsPlan(base_plan, fill_s)
    cov = coverage(base_plan, rng)
    pigment = (1.0 - base_plan.colour_of[base_plan.comp] / 255.0).astype(np.float32)   # h,w,3
    paper = paper_texture(ph, pw, rng)
    line = np.clip(base_plan.line[..., 0] * 0.9 + 0.1, 0, 1).astype(np.float32)        # printed ink is not pure black
    T, edge = plan.T, 0.16
    region_ang = base_plan.region_ang
    del base_plan

    scene = table(sh, sw, rng)
    shadow = np.zeros((sh, sw), np.float32)
    shadow[py0 + 10:py0 + ph + 16, px0 + 8:px0 + pw + 14] = 1.0
    shadow = ndimage.gaussian_filter(shadow, 16)
    scene *= (1.0 - 0.42 * shadow)[..., None]
    del shadow

    yy, xx = np.mgrid[0:M.VID_H, 0:M.VID_W].astype(np.float32)
    light = 1.05 - 0.09 * (0.6 * xx / M.VID_W + 0.4 * yy / M.VID_H)
    r2 = ((xx / M.VID_W - 0.5) ** 2 + (yy / M.VID_H - 0.5) ** 2)
    light = ((light - 0.10 * r2)[..., None] * np.array([1.0, 0.985, 0.955], np.float32)).astype(np.float32)
    del yy, xx, r2
    noise = (rng.standard_normal((M.VID_H, M.VID_W)) * 1.3).astype(np.float32)

    def page_pixels(t: float, y0: int, y1: int, x0: int, x1: int) -> np.ndarray:
        a = np.clip((t - T[y0:y1, x0:x1]) / edge, 0.0, 1.0) * cov[y0:y1, x0:x1]
        col = 1.0 - a[..., None] * pigment[y0:y1, x0:x1]
        return (paper[y0:y1, x0:x1] * line[y0:y1, x0:x1])[..., None] * PAPER * col

    n = int(round(seconds * M.FPS))
    sprites: dict = {}
    centre = np.array([sw / 2, sh / 2])
    first = plan.tip(0.0)
    cam = (np.array([px0 + first[0], py0 + first[1]]) if first else centre.copy())
    pos = None
    colour = M.FILL_PALETTE[0]
    activity, speed = np.zeros(n, np.float32), np.zeros(n, np.float32)
    done_at = (plan.regions[-1]["start"] + plan.regions[-1]["dur"]) if plan.regions else 0.0
    tmp_video = out_path[:-4] + ".noaudio.mp4"
    vw = M.VideoWriter(tmp_video, audio=False)
    cover = None
    for i in range(n):
        t = i / M.FPS - hold_in
        tp = plan.tip(t)
        out_t = max(0.0, (i / M.FPS - (seconds - PULL_BACK)) / (PULL_BACK * 0.8))
        zoom = ZOOM + (1.0 - ZOOM) * M.ease(out_t)
        # pencil target in scene coordinates
        if tp is not None:
            x, y, active, reg = tp
            target = np.array([px0 + x, py0 + y])
            if active:
                amp = min(18.0, max(5.0, reg["extent"] / 6))
                ra = float(region_ang[reg["id"]])        # strokes run along the hatching
                target = target + np.array([math.cos(ra), math.sin(ra)]) * amp * math.sin(2 * math.pi * PENCILS[variant % 3][1] * t) \
                    + rng.normal(0, 0.9, 2)
                activity[i] = 1.0
                cyp, cxp = int(min(ph - 1, max(0, y))), int(min(pw - 1, max(0, x)))
                pg = 255.0 * (1.0 - pigment[cyp, cxp])
                colour = min(M.FILL_PALETTE, key=lambda c: sum((float(pg[q]) - c[q]) ** 2 for q in range(3)))
        else:                                   # finished: the pencil lifts away, down-right
            a = M.ease((t - done_at) / 0.8)
            last = pos if pos is not None else centre
            target = last + PENCIL_DIR * 2600 * a * 0.12
        if pos is None:
            pos = target.copy()
        new = pos + (target - pos) * (0.55 if activity[i] else 0.22)
        speed[i] = float(np.hypot(*(new - pos)))
        pos = new
        # camera: follows the pencil smoothly, a little hand-held drift, then pulls back
        want = centre if out_t > 0 else pos
        cam = cam + (want - cam) * (0.10 if out_t > 0 else 0.035)
        drift = np.array([3.0 * math.sin(0.7 * i / M.FPS * 2 * math.pi * 0.31),
                          2.4 * math.sin(0.9 * i / M.FPS * 2 * math.pi * 0.27 + 1.0)])
        vwid, vhei = sw / zoom, sh / zoom
        cx = min(max(cam[0] + drift[0], vwid / 2), sw - vwid / 2)
        cy = min(max(cam[1] + drift[1], vhei / 2), sh - vhei / 2)
        X0, Y0 = int(round(cx - vwid / 2)), int(round(cy - vhei / 2))
        X1, Y1 = min(sw, X0 + int(round(vwid))), min(sh, Y0 + int(round(vhei)))
        X0, Y0 = max(0, X0), max(0, Y0)
        view = scene[Y0:Y1, X0:X1].copy()
        # the part of the page inside the view
        ax0, ay0 = max(X0, px0), max(Y0, py0)
        ax1, ay1 = min(X1, px0 + pw), min(Y1, py0 + ph)
        if ax1 > ax0 and ay1 > ay0:
            view[ay0 - Y0:ay1 - Y0, ax0 - X0:ax1 - X0] = page_pixels(
                t, ay0 - py0, ay1 - py0, ax0 - px0, ax1 - px0)
        im = Image.fromarray(np.clip(view, 0, 255).astype(np.uint8)).resize(
            (M.VID_W, M.VID_H), Image.BILINEAR)
        # pencil, drawn in output space so it keeps one size
        if colour not in sprites:
            sprites[colour] = pencil_sprite(colour)
        spr, shd, tip = sprites[colour]
        sx = (pos[0] - X0) * M.VID_W / (X1 - X0)
        sy = (pos[1] - Y0) * M.VID_H / (Y1 - Y0)
        lift = 0 if activity[i] else 10
        im.paste(shd, (int(sx - tip[0] + 14 + lift), int(sy - tip[1] + 18 + lift)), shd)
        im.paste(spr, (int(sx - tip[0]), int(sy - tip[1] - lift)), spr)
        frame = np.asarray(im, np.float32) * light
        frame += np.roll(noise, (int(rng.integers(0, M.VID_H)), int(rng.integers(0, M.VID_W))),
                         (0, 1))[..., None]
        frame = np.clip(frame, 0, 255).astype(np.uint8)
        vw.write(frame)
        if i == n - 4:
            cover = frame
    vw.close()
    centre_hz, rate, voice = PENCILS[variant % len(PENCILS)]
    wav = out_path[:-4] + ".pencil.wav"
    H.write_wav(wav, pencil_audio(activity, speed, seconds, seed, centre_hz, rate))
    try:
        os.replace(tmp_video, out_path)
        own = {"pencil": VS.own_track(wav, f"pencil on paper ({voice}), synthesised from the strokes on screen",
                                      "tools/agents/g6_paper_video.py")}
        VS.save_strokes(out_path, activity, speed, np.zeros_like(activity), M.FPS)
        side = VS.apply_sound(out_path, KIND, lib_dir=lib_dir, variant=variant, own=own,
                              context={"platforms": ["tiktok", "instagram_reels", "youtube_shorts", "pinterest"]})
    finally:
        for p in (tmp_video, wav):
            try:
                os.remove(p)
            except OSError:
                pass
    Image.fromarray(cover).save(out_path[:-4] + "_cover.jpg", quality=90)
    return {"regions_by_pencil": plan.k, "stroke_seconds": round(float(activity.sum()) / M.FPS, 1),
            "sound": VS.summary(side), "sound_recipe": (side.get("sound_recipe") or {}).get("key"),
            "first_frame_coloured_share": round(float((T < -1e5).sum()) / max(1, int((cov > 0).sum())), 2)}


# -------------------------------------------------------------- manifest ---
def pick_designs(manifest: dict, n: int, only: str | None) -> list[str]:
    if only:
        return [only]
    mine = {d for a in manifest.get("assets", []) if isinstance(a, dict) and a.get("type") == KIND
            for d in (a.get("design_ids") or [])}
    sel = manifest.get("selection") if isinstance(manifest.get("selection"), dict) else {}
    cands = sel.get("candidates") or []
    ranked = sorted((c for c in cands if isinstance(c, dict) and c.get("design_id")),
                    key=lambda c: (not c.get("selected"), -float(c.get("score", 0) or 0)))
    return [c["design_id"] for c in ranked if c["design_id"] not in mine][:n]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--manifest", required=True)
    ap.add_argument("--art-dir", default=None, help="default: manifest book.art_dir")
    ap.add_argument("--n", type=int, default=2, help="how many close-up videos the book should have")
    ap.add_argument("--seconds", type=float, default=16.0)
    ap.add_argument("--seed", type=int, default=11)
    ap.add_argument("--design", default=None)
    a = ap.parse_args(argv)
    if not 8 <= a.seconds <= 60:
        print("FAILED: --seconds must be between 8 and 60")
        return 2
    manifest, err = C.load_json(a.manifest, "manifest")
    if err or not isinstance(manifest, dict) or not isinstance(manifest.get("assets"), list):
        print("FAILED:", err or "manifest has no assets list")
        return 2
    base = os.path.dirname(os.path.abspath(a.manifest))
    book = manifest.get("book") if isinstance(manifest.get("book"), dict) else {}
    kept = []
    for x in manifest["assets"]:
        if isinstance(x, dict) and x.get("type") == KIND and not os.path.exists(
                os.path.join(base, str(x.get("path", "")))):
            print("note: close-up video missing on disk, will re-render:", x.get("path"))
            continue
        kept.append(x)
    manifest["assets"] = kept
    have = sum(1 for x in kept if isinstance(x, dict) and x.get("type") == KIND)
    want = max(0, a.n - have) if not a.design else 1
    art_dirs = [d for d in (a.art_dir, book.get("art_dir"),
                            os.path.join(os.path.dirname(base), "final-art")) if d]
    made = 0
    title = book.get("title") or "Colouring book"
    us = book.get("spelling", "us") == "us"
    for did in pick_designs(manifest, want, a.design):
        path = next((p for p in (H.find_art(d, did) for d in art_dirs) if p), None)
        if not path:
            print("FAILED: art not found for", did)
            return 2
        os.makedirs(os.path.join(base, "video"), exist_ok=True)
        idx = have + made
        rel = os.path.join("video", f"closeup_{idx + 1:02d}_{did[:40]}.mp4")
        t0 = time.time()
        try:
            info = render(M.Design(path, 0), os.path.join(base, rel), a.seed + idx, a.seconds, variant=idx)
        except Exception as e:  # noqa: BLE001 - one bad page must not lose the manifest
            print(f"FAILED: could not render {did}: {type(e).__name__}: {e}")
            return 2
        pr = M.probe(os.path.join(base, rel))
        h = hashlib.sha1(open(os.path.join(base, rel), "rb").read()).hexdigest()[:8]
        slug = book.get("slug", "book")
        manifest["assets"].append({
            "path": rel, "type": KIND, "template": TEMPLATE,
            "platforms": ["tiktok", "instagram_reels", "youtube_shorts", "pinterest"],
            "width": pr["width"], "height": pr["height"], "duration_s": pr["duration"],
            "has_audio": pr["has_audio"], "codec": pr["codec"], "pix_fmt": pr["pix_fmt"], "fps": M.FPS,
            "cover": rel[:-4] + "_cover.jpg", "design_ids": [did],
            "variant_id": f"{slug}:{KIND}:{TEMPLATE}:{did}:{h}",
            "dedupe_group": f"{slug}:{did}",
            "visual_dhash": f"{M.dhash(Image.open(os.path.join(base, rel[:-4] + '_cover.jpg'))):016x}",
            "suggested_title": f"{'Color' if us else 'Colour'} with me | {title}",
            "alt_text": (f"Close-up animation of a coloured pencil finishing a line-art page from "
                         f"'{title}' on a wooden table, then the whole finished page, with pencil sounds."),
            "provenance": "procedural animation of the book's real page (pencil, paper and table are "
                          "drawn by code; not footage, no AI)",
            "ai_label_needed": False,
            "render_seconds": round(time.time() - t0, 1), **info,
        })
        made += 1
        print(f"close-up video: {rel} {pr['duration']}s, {info['regions_by_pencil']} regions, "
              f"sound {info['sound_recipe']} ({info['sound']['status']})")
    C.atomic_write_json(a.manifest, manifest)
    print(f"close-up videos: {have} kept, {made} rendered")
    return 0


if __name__ == "__main__":
    sys.exit(main())
