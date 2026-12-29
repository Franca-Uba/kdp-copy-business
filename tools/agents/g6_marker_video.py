#!/usr/bin/env python3
"""G6 marker close-up video (AK-102; the no-footage answer to AK-94).

the owner will not film, and real hands are what the top colouring videos show (docs/research/
video_what_works_2026-11-15.md). So this is the nearest honest format: a clearly animated,
polished close-up in which a drawn marker (flat illustration, outlined, no hand, nothing
photoreal) lays saturated brand-palette strokes back and forth along each shape, on the book's
real page.

  * Starts mid-stroke on a part-coloured page: frame one already has colour and motion.
  * Strokes follow the shape: each region is filled in parallel back-and-forth passes along its
    own long axis (the region's principal axis), at a steady marker speed.
  * 25-45 s (colour-along winners run 28-60 s), camera close on the marker, pulling back at the
    end to the whole finished page. The ending card (finished page + real cover + "link in
    profile") is added per platform by g6_video_finish.py.
  * Marker sound: synthesised from the strokes on screen (felt tip on paper), own work, mixed by
    tools/video_sound.py ("video_marker" plan).

AK-144 calm mode (--calm): the relaxation format "calm colour-along". The same drawn marker on the
book's real page, but 50-60 s (the long end of the colour-along winners: "Relax and color ASMR",
"#coloring #asmr #relax" at 28-60 s, docs/research/video_what_works_2026-11-15.md), so every stroke runs
slower, with a softer sound mix that is mostly marker-only ASMR. Asset type video_calm, template
calm_colour_along: its own format in the Creative Director's mix and under the 35% cap.

Usage:
  python tools/agents/g6_marker_video.py --manifest <manifest.json> [--n 2] [--seconds 32]
         [--design <id>] [--scale 1.0] [--calm]
"""
from __future__ import annotations

import argparse
import hashlib
import math
import os
import sys
import time

import numpy as np
from PIL import Image, ImageDraw, ImageFilter
from scipy import ndimage

AGENTS = os.path.dirname(os.path.abspath(__file__))
TOOLS = os.path.dirname(AGENTS)
sys.path.insert(0, AGENTS)
sys.path.insert(0, TOOLS)
import g6_copy_common as C  # noqa: E402
import g6_hands_video as H  # noqa: E402  (find_art, write_wav)
import marketing_assets as M  # noqa: E402
import page_picker as PP  # noqa: E402
import video_sound as VS  # noqa: E402
import brand_palette as BP  # noqa: E402
import stroke_sound as SS  # noqa: E402

KIND = "video_marker"
TEMPLATE = "marker_closeup"
MIN_S, MAX_S = 25.0, 45.0
ZOOM = 1.9                 # how close the camera sits while the marker works
PULL_BACK = 2.6            # seconds to pull back to the whole page
HOLD_END = 1.2             # finished page held before the ending card
PRE_COLOURED = 0.40        # share of the page (in fill order) already coloured at frame one
EDGE = 0.05                # seconds of soft edge on the marker front
DESK = np.array(BP.CREAM, np.float32)
PLATFORMS = ["tiktok", "instagram_reels", "youtube_shorts", "pinterest"]
# AK-144: the two looks this renderer makes. "calm" is the relaxation format (slow, long, mostly ASMR).
MODES = {
    "marker": {"kind": KIND, "template": TEMPLATE, "min_s": MIN_S, "max_s": MAX_S, "seconds": 32.0,
               "file": "marker", "title": "Color with me",
               "alt": "Color with me: an animated close-up of a drawn marker filling a page from '{title}' "
                      "with bright marker colours, stroke by stroke, then the whole finished page."},
    "calm": {"kind": "video_calm", "template": "calm_colour_along", "min_s": 50.0, "max_s": 60.0, "seconds": 56.0,
             "file": "calm", "title": "Relaxing color with me",
             "alt": "Relaxing color with me: a slow animated close-up of a drawn marker filling a page from "
                    "'{title}' stroke by stroke, with only the sound of the marker, then the whole finished page."},
}


class MarkerPlan:
    """Reveal-time map where every region is filled by parallel back-and-forth marker passes."""

    def __init__(self, art: Image.Image, size: tuple[int, int], seed: int, fill_seconds: float,
                 pre: float = PRE_COLOURED):
        base = M.ColourPlan(art, size, seed, 10.0)
        self.line, self.fill, self.colour_of = base.line, base.fill, base.colour_of
        comp, k = base.comp, base.k
        h, w = comp.shape
        self.k = k
        order = np.argsort(base.region_start[1:k + 1]) + 1            # reading order
        idx = np.arange(1, k + 1)
        yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
        ones = np.ones_like(xx)
        area = ndimage.sum(ones, comp, idx)
        mx, my = ndimage.mean(xx, comp, idx), ndimage.mean(yy, comp, idx)
        sxx = ndimage.mean(xx * xx, comp, idx) - mx ** 2
        syy = ndimage.mean(yy * yy, comp, idx) - my ** 2
        sxy = ndimage.mean(xx * yy, comp, idx) - mx * my
        theta = np.zeros(k + 1, np.float32)
        theta[1:] = 0.5 * np.arctan2(2 * sxy, sxx - syy)               # long axis of each region
        cos, sin = np.cos(theta)[comp], np.sin(theta)[comp]
        u = xx * cos + yy * sin
        v = -xx * sin + yy * cos
        del yy, xx
        vmin = np.zeros(k + 1, np.float32)
        vmin[1:] = ndimage.minimum(v, comp, idx)
        self.stroke_w = sw = max(4.0, w / 70.0)                        # marker nib width, px
        # AK-139: the texture follows these same passes (overlap lines one nib apart, along theta)
        self.fill = M.textured_fill(self.colour_of, comp, base.line[..., 0] * 255.0, theta, sw, seed)
        band = np.floor((v - vmin[comp]) / sw).astype(np.int32)
        band[comp <= 0] = 0
        nb = int(band.max()) + 1
        lab = comp.astype(np.int64) * nb + band
        lab[comp <= 0] = 0
        ids = np.unique(lab[lab > 0])
        umin = dict(zip(ids.tolist(), np.atleast_1d(ndimage.minimum(u, lab, ids)).tolist()))
        umax = dict(zip(ids.tolist(), np.atleast_1d(ndimage.maximum(u, lab, ids)).tolist()))
        # per region: band order, length of each pass, cumulative length before it
        regions = {}
        for j in range(1, k + 1):
            bands = sorted(int(i % nb) for i in ids if i // nb == j)
            lens, cum, tot = {}, {}, 0.0
            for b in bands:
                L = max(1.0, umax[j * nb + b] - umin[j * nb + b])
                cum[b], lens[b] = tot, L
                tot += L
            regions[j] = {"bands": bands, "len": lens, "cum": cum, "total": max(tot, 1.0)}
        # timing: pre-coloured regions first, the rest share the fill time by sqrt(length)
        n_pre = int(round(pre * k)) if k > 1 else 0
        animated = [int(j) for j in order[n_pre:]]
        weights = np.array([math.sqrt(regions[j]["total"]) for j in animated]) if animated else np.zeros(0)
        gap = 0.10
        usable = max(1.0, fill_seconds - gap * len(animated))
        durs = (weights / weights.sum() * usable) if len(weights) else weights
        start = np.full(k + 1, -1e6, np.float32)
        dur = np.ones(k + 1, np.float32)
        t = 0.0
        for j, d in zip(animated, durs):
            start[j], dur[j] = t, max(0.15, float(d))
            t += dur[j] + gap
        self.done_at = t
        # pixel time: start + dur * (length before this pass + distance along it) / total
        uniq, inv = np.unique(lab, return_inverse=True)
        inv = inv.reshape(lab.shape)
        lo_a = np.zeros(len(uniq), np.float32)
        hi_a = np.zeros(len(uniq), np.float32)
        cum_a = np.zeros(len(uniq), np.float32)
        tot_a = np.ones(len(uniq), np.float32)
        for q, lid in enumerate(uniq.tolist()):
            if lid <= 0:
                continue
            j, b = lid // nb, lid % nb
            lo_a[q], hi_a[q] = umin[lid], umax[lid]
            cum_a[q], tot_a[q] = regions[j]["cum"][b], regions[j]["total"]
        along = np.where(band % 2 == 0, u - lo_a[inv], hi_a[inv] - u)
        cumv, totv = cum_a[inv], tot_a[inv]
        del inv
        T = start[comp] + dur[comp] * np.clip((cumv + along) / totv, 0, 1)
        T[comp <= 0] = np.inf
        self.T = T.astype(np.float32)
        self.regions, self.animated = regions, animated
        self.start, self.dur, self.theta, self.vmin = start, dur, theta, vmin
        self.umin, self.umax, self.nb = umin, umax, nb
        self.pre_regions = n_pre

    def tip(self, t: float):
        """(x, y, active, colour) of the marker nib in page pixels; None before/after."""
        for j in self.animated:
            s, d = float(self.start[j]), float(self.dur[j])
            if t < s - 0.10:                       # gliding to the next region's first pass
                return self._point(j, 0.0) + (False, self._colour(j))
            if t <= s + d:
                return self._point(j, max(0.0, (t - s) / d)) + (True, self._colour(j))
        return None

    def _colour(self, j: int):
        return tuple(int(c) for c in self.colour_of[j])

    def _point(self, j: int, f: float):
        r = self.regions[j]
        if not r["bands"]:
            return (0.0, 0.0)
        dist = f * r["total"]
        b = r["bands"][-1]
        for bb in r["bands"]:
            if dist <= r["cum"][bb] + r["len"][bb]:
                b = bb
                break
        a = dist - r["cum"][b]
        lo, hi = self.umin[j * self.nb + b], self.umax[j * self.nb + b]
        uu = lo + a if b % 2 == 0 else hi - a
        vv = float(self.vmin[j]) + (b + 0.5) * self.stroke_w
        c, s = math.cos(float(self.theta[j])), math.sin(float(self.theta[j]))
        return (uu * c - vv * s, uu * s + vv * c)

    def page(self, t: float, y0: int, y1: int, x0: int, x1: int) -> np.ndarray:
        a = np.clip((t - self.T[y0:y1, x0:x1]) / EDGE, 0.0, 1.0)[..., None]
        col = 255.0 - a * (255.0 - self.fill[y0:y1, x0:x1])
        return col * self.line[y0:y1, x0:x1]


def marker_sprite(colour, length: int) -> tuple[Image.Image, tuple[int, int]]:
    """A flat, outlined illustration of a marker (clearly drawn, not photoreal). The nib points
    down-left; returns (RGBA sprite with soft shadow, nib position in the sprite)."""
    ss = 3
    L, Wd = length * ss, int(length * 0.17) * ss
    ow = max(2, int(length * 0.012)) * ss
    im = Image.new("RGBA", (L + 4 * Wd, 3 * Wd), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    y0, y1 = Wd, 2 * Wd
    nib_len, cone = int(0.10 * L), int(0.11 * L)
    xb = 2 * Wd + nib_len + cone                              # body starts here
    ink = BP.INK + (255,)
    # body, cap band, end cap
    d.rounded_rectangle((xb, y0, xb + int(0.78 * L), y1), radius=Wd // 3, fill=(250, 246, 236, 255),
                        outline=ink, width=ow)
    d.rectangle((xb + int(0.52 * L), y0 + ow, xb + int(0.60 * L), y1 - ow), fill=tuple(colour) + (255,))
    d.rounded_rectangle((xb + int(0.78 * L) - Wd // 2, y0 - Wd // 10, xb + int(0.78 * L) + Wd // 3,
                         y1 + Wd // 10), radius=Wd // 4, fill=tuple(colour) + (255,), outline=ink, width=ow)
    # cone and chisel nib in the ink colour
    cy = (y0 + y1) // 2
    d.polygon([(xb, y0 + ow), (xb, y1 - ow), (xb - cone, cy + Wd // 4), (xb - cone, cy - Wd // 4)],
              fill=(235, 230, 220, 255), outline=ink)
    d.line([(xb, y0 + ow), (xb - cone, cy - Wd // 4), (xb - cone, cy + Wd // 4), (xb, y1 - ow)], fill=ink, width=ow)
    nx = xb - cone - nib_len
    d.polygon([(xb - cone, cy - Wd // 4), (xb - cone, cy + Wd // 4), (nx, cy + Wd // 9), (nx, cy - Wd // 6)],
              fill=tuple(colour) + (255,), outline=ink)
    d.line([(xb - cone, cy - Wd // 4), (nx, cy - Wd // 6), (nx, cy + Wd // 9), (xb - cone, cy + Wd // 4)],
           fill=ink, width=ow)
    # highlight stripe on the body
    d.line([(xb + Wd // 3, y0 + Wd // 4), (xb + int(0.5 * L), y0 + Wd // 4)], fill=(255, 255, 255, 200),
           width=max(1, Wd // 9))
    nib = (nx, cy)
    ang = -35.0                                              # nib points down-left
    rot = im.rotate(ang, resample=Image.BICUBIC, expand=True, center=nib)
    # find where the nib went: rotate around nib keeps it at the same spot relative to the centre
    cx0, cy0 = im.size[0] / 2, im.size[1] / 2
    a = math.radians(ang)
    dx, dy = nib[0] - cx0, nib[1] - cy0
    rx = cx0 + dx * math.cos(a) + dy * math.sin(a) + (rot.size[0] - im.size[0]) / 2
    ry = cy0 - dx * math.sin(a) + dy * math.cos(a) + (rot.size[1] - im.size[1]) / 2
    rot = rot.resize((rot.size[0] // ss, rot.size[1] // ss), Image.LANCZOS)
    shadow = Image.new("RGBA", rot.size, (0, 0, 0, 0))
    alpha = rot.getchannel("A").point(lambda p: int(p * 0.28))
    shadow.putalpha(alpha.filter(ImageFilter.GaussianBlur(max(2, length // 60))))
    out = Image.new("RGBA", (rot.size[0] + 40, rot.size[1] + 40), (0, 0, 0, 0))
    out.alpha_composite(shadow, (22, 30))
    out.alpha_composite(rot, (0, 0))
    return out, (int(rx / ss), int(ry / ss))


def marker_audio(activity: np.ndarray, speed: np.ndarray, turns: np.ndarray, seconds: float,
                 seed: int) -> np.ndarray:
    """Felt tip on paper, synthesised from the strokes on screen (AK-109: tools/stroke_sound.py):
    soft drag, stick-slip squeaks at the turns, paper tooth, the cap off at the start and back on
    at the end, a small pitch/level/timing change per stroke. Own work."""
    return SS.synth("marker", activity, speed, turns, seconds, seed, M.FPS)


def render(design: "M.Design", out_path: str, seed: int, seconds: float = 32.0, variant: int = 0,
           scale: float = 1.0, lib_dir: str = VS.LIB_DIR, mode: str = "marker") -> dict:
    md = MODES[mode]
    if not md["min_s"] <= seconds <= md["max_s"]:
        raise ValueError(f"seconds must be {md['min_s']:g}-{md['max_s']:g}")
    W, Hh = int(M.VID_W * scale) // 2 * 2, int(M.VID_H * scale) // 2 * 2
    art = M.load_art(design.path)
    small = art.convert("L")
    small.thumbnail((512, 512))
    if M.count_fillable_regions(M.clamp(np.asarray(small))) == 0:
        raise ValueError("page has no enclosed regions to colour")
    pw = int(W * 1.0)
    ph = int(round(pw * art.size[1] / art.size[0]))
    margin = int(0.06 * W)
    sw = pw + 2 * margin
    sh = max(ph + 2 * margin, int(round(sw * Hh / W)))
    px0, py0 = margin, (sh - ph) // 2
    fill_s = seconds - PULL_BACK - HOLD_END
    plan = MarkerPlan(art, (pw, ph), seed, fill_s)
    if not plan.animated:
        raise ValueError("page has no enclosed regions to colour")
    # frame one: 35 % into the first animated region, so a stroke is already under way
    t0 = float(plan.start[plan.animated[0]] + 0.35 * plan.dur[plan.animated[0]])
    speedup = max(1.0, (plan.done_at - t0) / max(1.0, fill_s))
    scene = np.empty((sh, sw, 3), np.float32)
    scene[:] = DESK
    shadow = np.zeros((sh, sw), np.float32)
    shadow[py0 + 8:py0 + ph + 14, px0 + 6:px0 + pw + 10] = 1.0
    scene *= (1.0 - 0.22 * ndimage.gaussian_filter(shadow, 12))[..., None]
    del shadow
    n = int(round(seconds * M.FPS))
    centre = np.array([sw / 2, sh / 2])
    length = int(Hh * 0.30)
    sprites: dict = {}
    activity, speed, turns = np.zeros(n, np.float32), np.zeros(n, np.float32), np.zeros(n, np.float32)
    tmp = out_path[:-4] + ".noaudio.mp4"
    vw = M.VideoWriter(tmp, size=(W, Hh), audio=False)
    first_tp = plan.tip(t0)
    cam = np.array([px0 + first_tp[0], py0 + first_tp[1]]) if first_tp else centre.copy()
    pos, last_dir, colour = None, None, BP.FILLS[0]
    cover = None
    try:
        for i in range(n):
            tv = i / M.FPS
            t = t0 + tv * speedup
            out_t = max(0.0, (tv - (seconds - PULL_BACK - HOLD_END)) / PULL_BACK)
            zoom = ZOOM + (1.0 - ZOOM) * M.ease(out_t)
            tp = plan.tip(t)
            if tp is not None:
                x, y, active, colour = tp
                target = np.array([px0 + x, py0 + y])
                activity[i] = 1.0 if active else 0.0
            else:
                target = (pos if pos is not None else centre) + np.array([60.0, 40.0]) * scale
            if pos is None:
                pos = target.copy()
            step = target - pos
            new = pos + step * (1.0 if activity[i] else 0.35)
            sp = float(np.hypot(*(new - pos)))
            speed[i] = sp / max(scale, 0.1)
            if sp > 0.5:
                d = (new - pos) / sp
                if last_dir is not None and float(d @ last_dir) < -0.3 and activity[i]:
                    turns[i] = 1.0
                last_dir = d
            pos = new
            want = centre if out_t > 0 else pos
            cam = cam + (want - cam) * (0.12 if out_t > 0 else 0.06)
            vwid, vhei = sw / zoom, sh / zoom
            cx = min(max(cam[0], vwid / 2), sw - vwid / 2)
            cy = min(max(cam[1], vhei / 2), sh - vhei / 2)
            X0, Y0 = int(round(cx - vwid / 2)), int(round(cy - vhei / 2))
            X1, Y1 = min(sw, X0 + int(round(vwid))), min(sh, Y0 + int(round(vhei)))
            X0, Y0 = max(0, X0), max(0, Y0)
            view = scene[Y0:Y1, X0:X1].copy()
            ax0, ay0 = max(X0, px0), max(Y0, py0)
            ax1, ay1 = min(X1, px0 + pw), min(Y1, py0 + ph)
            if ax1 > ax0 and ay1 > ay0:
                view[ay0 - Y0:ay1 - Y0, ax0 - X0:ax1 - X0] = plan.page(
                    t, ay0 - py0, ay1 - py0, ax0 - px0, ax1 - px0)
            im = Image.fromarray(np.clip(view, 0, 255).astype(np.uint8)).resize((W, Hh), Image.BILINEAR)
            if tp is not None or out_t < 1.0:
                if colour not in sprites:
                    sprites[colour] = marker_sprite(colour, length)
                spr, nib = sprites[colour]
                sx = (pos[0] - X0) * W / max(1, X1 - X0)
                sy = (pos[1] - Y0) * Hh / max(1, Y1 - Y0)
                lift = 0 if activity[i] else int(8 * scale)
                away = M.ease(out_t) * Hh * 0.9                 # marker leaves during the pull-back
                im = im.convert("RGBA")
                im.alpha_composite(spr, (int(sx - nib[0] + away), int(sy - nib[1] - lift + away)))
                im = im.convert("RGB")
            frame = np.asarray(im)
            vw.write(frame)
            if i == n - 2:
                cover = frame
    finally:
        vw.close()
    wav = out_path[:-4] + ".marker.wav"
    H.write_wav(wav, marker_audio(activity, speed, turns, seconds, seed))
    try:
        os.replace(tmp, out_path)
        own = {"marker": VS.own_track(wav, "felt-tip marker on paper, synthesised from the strokes on screen",
                                      "tools/agents/g6_marker_video.py")}
        VS.save_strokes(out_path, activity, speed, turns, M.FPS)
        side = VS.apply_sound(out_path, md["kind"], lib_dir=lib_dir, variant=variant, own=own,
                              context={"platforms": PLATFORMS})
    finally:
        for p in (tmp, wav):
            try:
                os.remove(p)
            except OSError:
                pass
    Image.fromarray(cover).save(out_path[:-4] + "_cover.jpg", quality=90)
    finished = Image.fromarray(np.clip(plan.page(1e9, 0, ph, 0, pw), 0, 255).astype(np.uint8))
    finished.save(out_path[:-4] + "_finished.png")
    return {"regions_by_marker": len(plan.animated), "regions_pre_coloured": plan.pre_regions,
            "speedup": round(float(speedup), 2), "stroke_seconds": round(float(activity.sum()) / M.FPS, 1),
            "sound": VS.summary(side), "sound_recipe": (side.get("sound_recipe") or {}).get("key"),
            "first_frame": "part-coloured, mid-stroke"}


def plain(x):
    """AK-133: numpy scalars (float32 speedup, int64 counts) as plain Python numbers, so the manifest can be saved.
    From 20 Nov a float32 'speedup' made every marker video render and then lose its manifest entry."""
    if isinstance(x, dict):
        return {k: plain(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [plain(v) for v in x]
    if isinstance(x, np.generic):
        return x.item()
    return x


def asset_entry(base: str, rel: str, did: str, book: dict, info: dict, t0: float, mode: str = "marker") -> dict:
    md = MODES[mode]
    kind, template = md["kind"], md["template"]
    pr = M.probe(os.path.join(base, rel))
    h = hashlib.sha1(open(os.path.join(base, rel), "rb").read()).hexdigest()[:8]
    slug = book.get("slug", "book")
    title = book.get("title") or "this book"
    return {
        "path": rel, "type": kind, "template": template,
        "platforms": PLATFORMS,
        "width": pr["width"], "height": pr["height"], "duration_s": pr["duration"],
        "has_audio": pr["has_audio"], "codec": pr["codec"], "pix_fmt": pr["pix_fmt"], "fps": M.FPS,
        "cover": rel[:-4] + "_cover.jpg", "finished_page": rel[:-4] + "_finished.png", "design_ids": [did],
        "variant_id": f"{slug}:{kind}:{template}:{did}:{h}", "dedupe_group": f"{slug}:{did}",
        "visual_dhash": f"{M.dhash(Image.open(os.path.join(base, rel[:-4] + '_cover.jpg'))):016x}",
        "suggested_title": md["title"],
        "alt_text": md["alt"].format(title=title),
        "provenance": "procedural animation of the book's real page (the marker is a drawn "
                      "illustration; not footage, no AI)",
        "ai_label_needed": False, "opening": "in_motion", **BP.look_stamp(kind),
        "render_seconds": round(time.time() - t0, 1), **plain(info),
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--manifest", required=True)
    ap.add_argument("--art-dir", default=None)
    ap.add_argument("--n", type=int, default=2)
    ap.add_argument("--seconds", type=float, default=None, help="32 by default; 56 with --calm")
    ap.add_argument("--seed", type=int, default=21)
    ap.add_argument("--design", default=None)
    ap.add_argument("--scale", type=float, default=1.0, help="0.5 for quick test renders")
    ap.add_argument("--calm", action="store_true", help="AK-144: the calm colour-along (relaxation) format")
    a = ap.parse_args(argv)
    mode = "calm" if a.calm else "marker"
    md = MODES[mode]
    kind = md["kind"]
    a.seconds = md["seconds"] if a.seconds is None else a.seconds
    if not md["min_s"] <= a.seconds <= md["max_s"]:
        print(f"FAILED: --seconds must be between {md['min_s']:g} and {md['max_s']:g}")
        return 2
    manifest, err = C.load_json(a.manifest, "manifest")
    if err or not isinstance(manifest, dict) or not isinstance(manifest.get("assets"), list):
        print("FAILED:", err or "manifest has no assets list")
        return 2
    base = os.path.dirname(os.path.abspath(a.manifest))
    book = manifest.get("book") if isinstance(manifest.get("book"), dict) else {}
    art_dirs = [d for d in (a.art_dir, book.get("art_dir"), os.path.join(os.path.dirname(base), "final-art"))
                if d and os.path.isdir(d)]
    if not art_dirs:
        print("FAILED: no art directory found")
        return 2
    mine = {d for x in manifest["assets"] if isinstance(x, dict) and x.get("type") == kind
            and os.path.exists(os.path.join(base, str(x.get("path", "")))) for d in (x.get("design_ids") or [])}
    manifest["assets"] = [x for x in manifest["assets"] if not (isinstance(x, dict) and x.get("type") == kind
                          and not os.path.exists(os.path.join(base, str(x.get("path", "")))))]
    if a.design:
        dids = [a.design]
    else:   # AK-102: pages in rotation, best composition first, never one already made
        rows = PP.score_book(art_dirs[0])
        dids = [r["design_id"] for r in PP.pick(rows, a.n + len(mine), book.get("slug", ""), PP.load_rotation())
                if r["design_id"] not in mine][:max(0, a.n)]
    if a.n > 0 and not dids and not mine:
        print(f"FAILED: no page in {art_dirs[0]} is good enough for video (page_picker floor {PP.FLOOR})")
        return 2
    made = 0
    for k, did in enumerate(dids):
        path = next((p for p in (H.find_art(d, did) for d in art_dirs) if p), None)
        if not path:
            print("FAILED: art not found for", did)
            return 2
        os.makedirs(os.path.join(base, "video"), exist_ok=True)
        idx = len(mine) + made
        rel = os.path.join("video", f"{md['file']}_{idx + 1:02d}_{did[:40]}.mp4")
        t0 = time.time()
        try:
            info = render(M.Design(path, 0), os.path.join(base, rel), a.seed + idx, a.seconds,
                          variant=idx, scale=a.scale, mode=mode)
        except Exception as e:  # noqa: BLE001 - one bad page must not lose the manifest
            print(f"FAILED: could not render {did}: {type(e).__name__}: {e}")
            return 2
        manifest["assets"].append(asset_entry(base, rel, did, book, info, t0, mode))
        made += 1
        print(f"{md['file']} video: {rel} {a.seconds:g}s, {info['regions_by_marker']} regions by marker, "
              f"sound {info['sound_recipe']} ({info['sound']['status']})")
    C.atomic_write_json(a.manifest, manifest)
    print(f"{md['file']} videos: {len(mine)} kept, {made} rendered")
    return 0


if __name__ == "__main__":
    sys.exit(main())
