#!/usr/bin/env python3
"""G6 hands-colouring video (AK-55): a hand with a pencil colours a real page.

Why: AK-13 found that real hands colouring is what sells colouring books, and
the owner shouldn't have to film. The research (docs/research/g6_creative_intel.md)
compared the options: free AI video tiers forbid commercial use or watermark;
Pexels/Pixabay have almost no top-down adult colouring footage and can't show
OUR page; so the best free route is procedural. We animate our own page being
coloured the way a person finishes one: the page starts part-coloured and an
illustrated hand works through the last regions one at a time, the pencil
following the actual fill front, with a synthesised pencil-scratch soundtrack.

It is an illustration, not footage, and no AI generates it, so it needs no AI
label (YouTube/TikTok/Meta label realistic synthetic people/scenes). It is
honest: the manifest marks it "procedural animation (illustrated hand)", and
the Creative Director never calls it real hands.

Usage:
  python tools/agents/g6_hands_video.py --manifest out/<book>/marketing/manifest.json
      [--n 1] [--seconds 14] [--seed 7] [--design <design_id>]

Appends one `video_hands` asset per render to the manifest (idempotent: an
asset whose file still exists for the same design is kept, not re-rendered).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import subprocess
import sys
import time
import wave

AGENTS = os.path.dirname(os.path.abspath(__file__))
TOOLS = os.path.dirname(AGENTS)
sys.path.insert(0, TOOLS)
sys.path.insert(0, AGENTS)
import numpy as np  # noqa: E402
from PIL import Image, ImageDraw, ImageFilter  # noqa: E402

import marketing_assets as M  # noqa: E402
import g6_copy_common as C  # noqa: E402

SKIN = (222, 170, 138)
SKIN_DARK = (190, 134, 104)
SLEEVE = (96, 120, 112)
WOOD = (236, 204, 160)
SR = 48000
HATCH = np.array([0.7071, -0.7071])      # the fill texture's stroke direction


# ------------------------------------------------------------ the sprite ---
def _capsule(d: ImageDraw.ImageDraw, p0, p1, r: float, fill) -> None:
    (x0, y0), (x1, y1) = p0, p1
    dx, dy = x1 - x0, y1 - y0
    L = math.hypot(dx, dy) or 1.0
    nx, ny = -dy / L * r, dx / L * r
    d.polygon([(x0 + nx, y0 + ny), (x1 + nx, y1 + ny), (x1 - nx, y1 - ny), (x0 - nx, y0 - ny)],
              fill=fill)
    d.ellipse([x0 - r, y0 - r, x0 + r, y0 + r], fill=fill)
    d.ellipse([x1 - r, y1 - r, x1 + r, y1 + r], fill=fill)


def hand_sprite(colour, ss: int = 2) -> tuple[Image.Image, tuple[int, int]]:
    """RGBA sprite of a hand holding a pencil of `colour`; returns (sprite, tip_xy).

    Drawn at ss x then downsampled for anti-aliasing. The tip is near the top
    left; the forearm runs off to the lower right, as seen from above a
    right-handed person colouring.
    """
    W, H = 900 * ss, 1100 * ss
    tip = np.array([70.0, 60.0]) * ss
    u = np.array([0.42, 0.91])
    u /= np.linalg.norm(u)
    v = np.array([u[1], -u[0]])            # perpendicular, toward the thumb side
    P = lambda a, b=0.0: tuple(tip + u * a * ss + v * b * ss)  # noqa: E731
    im = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    # forearm + sleeve (behind everything)
    _capsule(d, P(330, -40), P(1150, 60), 95 * ss, SKIN_DARK)
    _capsule(d, P(560, -30), P(1250, 70), 118 * ss, SLEEVE)
    # pencil: lead, wooden cone, hex body with a lighter facet, end cap
    dark = tuple(int(c * 0.55) for c in colour)
    d.polygon([P(0), P(16, -5), P(16, 5)], fill=dark)
    d.polygon([P(16, -5), P(56, -14), P(56, 14), P(16, 5)], fill=WOOD)
    d.polygon([P(0), P(16, -5), P(16, 5)], fill=dark)
    body = tuple(int(c * 0.82) for c in colour)
    _capsule(d, P(70), P(380), 14 * ss, body)
    d.polygon([P(56, -14), P(380, -14), P(380, 14), P(56, 14)], fill=body)
    d.polygon([P(56, -4), P(380, -4), P(380, 5), P(56, 5)],
              fill=tuple(min(255, int(c * 1.05) + 18) for c in colour))
    d.polygon([P(380, -14), P(410, -14), P(410, 14), P(380, 14)], fill=(200, 196, 188))
    # hand: palm, curled fingers under the pencil, index along it, thumb across
    _capsule(d, P(260, 30), P(380, 70), 92 * ss, SKIN)
    for off, a0, a1, r in ((95, 210, 300, 30), (120, 250, 330, 28), (140, 290, 360, 26)):
        _capsule(d, P(a0, off), P(a1, off - 10), r * ss, SKIN_DARK)
    _capsule(d, P(150, 12), P(300, 20), 27 * ss, SKIN)            # index finger on top
    d.ellipse([*(np.array(P(150, 12)) - 22 * ss), *(np.array(P(150, 12)) + 22 * ss)],
              fill=(240, 205, 186))                               # fingernail-ish tip
    _capsule(d, P(175, -48), P(300, -70), 30 * ss, SKIN)           # thumb
    im = im.resize((W // ss, H // ss), Image.LANCZOS)
    # soft drop shadow so it sits above the page
    alpha = im.split()[3]
    sh = Image.new("RGBA", im.size, (40, 30, 20, 0))
    sh.putalpha(alpha.point(lambda a: int(a * 0.28)).filter(ImageFilter.GaussianBlur(14)))
    out = Image.new("RGBA", (im.size[0] + 40, im.size[1] + 40), (0, 0, 0, 0))
    out.alpha_composite(sh, (34, 40))
    out.alpha_composite(im, (0, 0))
    return out, (int(tip[0] / ss), int(tip[1] / ss))


# ------------------------------------------------------------- the plan ---
class HandsPlan:
    """Finish-the-page timing: most regions already coloured, the hand does the rest."""

    def __init__(self, plan: "M.ColourPlan", fill_seconds: float, max_regions: int = 12):
        h, w = plan.comp.shape
        k = len(plan.region_area)
        total = float(h * w)
        ids = np.arange(1, k + 1)
        order = ids[np.argsort(plan.region_start[1:])]
        frac = {int(j): float(plan.region_area[j - 1]) / total for j in ids}
        big = [int(j) for j in order if frac[int(j)] >= 0.004]
        chosen, used = [], 0.0
        for j in reversed(big):                 # the last regions a person would reach
            d = float(np.clip(0.7 + 30.0 * frac[j], 0.8, 2.0))
            if used + d + 0.15 > fill_seconds or len(chosen) >= max_regions:
                continue
            chosen.append((j, d))
            used += d + 0.15
        chosen.reverse()
        if not chosen and k:
            j = int(order[-1])
            chosen = [(j, fill_seconds * 0.8)]
            used = fill_seconds * 0.8
        lead = max(0.0, (fill_seconds - used) / 2)
        T = np.full(plan.comp.shape, -1e6, np.float32)       # pre-coloured
        T[plan.comp <= 0] = np.inf                            # background/lines: left white
        self.regions = []
        t = lead
        yy, xx = np.mgrid[0:h:3, 0:w:3]
        sub_comp, sub_local = plan.comp[::3, ::3], plan.local[::3, ::3]
        for j, d in chosen:
            m = plan.comp == j
            T[m] = t + d * plan.local[m]
            sm = sub_comp == j
            pts = np.stack([xx[sm], yy[sm]], 1).astype(np.float32)
            self.regions.append({"id": j, "start": t, "dur": d, "pts": pts,
                                 "local": sub_local[sm],
                                 "extent": float(np.ptp(pts, 0).max()) if len(pts) else 0.0})
            t += d + 0.15
        self.T = T
        self.fill = plan.fill
        self.line = plan.line
        self.edge = 0.12
        self.k = len(chosen)

    def frame(self, t: float) -> np.ndarray:
        alpha = np.clip((t - self.T) / self.edge, 0.0, 1.0)[..., None]
        col = 255.0 - alpha * (255.0 - self.fill)
        return (col * self.line).astype(np.uint8)

    def tip(self, t: float):
        """(x, y, active, region) in plan pixels, or None between regions."""
        for r in self.regions:
            if r["start"] <= t <= r["start"] + r["dur"] and len(r["pts"]):
                f = (t - r["start"]) / r["dur"]
                sel = (r["local"] >= f - 0.06) & (r["local"] <= f)
                pts = r["pts"][sel] if sel.any() else r["pts"][np.argsort(np.abs(r["local"] - f))[:20]]
                x, y = pts.mean(0)
                return float(x), float(y), True, r
        nxt = next((r for r in self.regions if r["start"] > t and len(r["pts"])), None)
        if nxt is not None:
            x, y = nxt["pts"][np.argsort(nxt["local"])[:20]].mean(0)
            return float(x), float(y), False, nxt
        return None


# ------------------------------------------------------------- the sound ---
def scratch_audio(activity: np.ndarray, speed: np.ndarray, seconds: float, seed: int) -> np.ndarray:
    """Pencil-on-paper: band-passed noise, gated by strokes, plus faint room tone."""
    rng = np.random.default_rng(seed)
    n = int(seconds * SR)
    noise = rng.standard_normal(n).astype(np.float32)
    spec = np.fft.rfft(noise)
    f = np.fft.rfftfreq(n, 1 / SR)
    spec *= np.exp(-((np.log(np.maximum(f, 1)) - math.log(3800)) ** 2) / (2 * 0.55 ** 2))
    band = np.fft.irfft(spec, n).astype(np.float32)
    band /= np.abs(band).max() + 1e-6
    t = np.arange(n) / SR
    fr = np.clip((t * M.FPS).astype(int), 0, len(activity) - 1)
    stroke = 0.35 + 0.65 * np.abs(np.sin(2 * math.pi * 5.5 * t))
    env = activity[fr] * stroke * (0.6 + 0.4 * np.clip(speed[fr] / 12.0, 0, 1))
    k = int(SR * 0.02)
    env = np.convolve(env, np.ones(k) / k, mode="same")
    room = rng.standard_normal(n).astype(np.float32)
    room = np.convolve(room, np.ones(64) / 64, mode="same") * 0.02
    out = 0.32 * band * env + room
    return np.clip(out, -1, 1)


def write_wav(path: str, x: np.ndarray) -> None:
    pcm = (x * 32000).astype("<i2")
    stereo = np.repeat(pcm[:, None], 2, 1)
    with wave.open(path, "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes(stereo.tobytes())


# ------------------------------------------------------------- rendering ---
def render(design: "M.Design", out_path: str, title: str, tagline: str, seed: int,
           seconds: float = 14.0, style: int = 1, kicker: str = "Colour with me") -> dict:
    bg, accent = M.BACKGROUNDS[style % len(M.BACKGROUNDS)], M.ACCENTS[style % len(M.ACCENTS)]
    back = M.video_backdrop(title, tagline, bg, accent, kicker)
    art = M.load_art(design.path)
    cw, ch = M.contain_size(*art.size, 940, M.CONTENT_BOTTOM - M.CONTENT_TOP)
    x0 = (M.VID_W - cw) // 2
    y0 = M.CONTENT_TOP + (M.CONTENT_BOTTOM - M.CONTENT_TOP - ch) // 2
    hold_in, hold_out = 1.0, 1.8
    fill_s = seconds - hold_in - hold_out
    base_plan = M.ColourPlan(art, (cw, ch), seed, fill_s)
    plan = HandsPlan(base_plan, fill_s)
    del base_plan
    sh = M.shadow_layer(back.size, (x0, y0, x0 + cw, y0 + ch), radius=20, opacity=60)
    base = np.array(Image.alpha_composite(back.convert("RGBA"), sh).convert("RGB"))
    sprites, tip_off = {}, None
    n = int(round(seconds * M.FPS))
    rest = np.array([x0 + cw * 0.78, y0 + ch * 0.9])
    off_screen = np.array([M.VID_W + 120.0, M.VID_H + 200.0])
    pos = off_screen.copy()
    activity, speed = np.zeros(n, np.float32), np.zeros(n, np.float32)
    tmp_video = out_path[:-4] + ".noaudio.mp4"
    vw = M.VideoWriter(tmp_video, audio=False)
    cover, colour = None, M.FILL_PALETTE[0]
    rng = np.random.default_rng(seed)
    for i in range(n):
        t = i / M.FPS - hold_in
        frame = base.copy()
        frame[y0:y0 + ch, x0:x0 + cw] = plan.frame(t)
        tp = plan.tip(t)
        if t < 0:                                   # hand slides in
            target = np.array([x0 + tp[0], y0 + tp[1]]) if tp else rest
            a = M.ease((t + hold_in) / hold_in)
            target = off_screen + (target - off_screen) * a
        elif tp is None:                            # finished: hand lifts away
            done = plan.regions[-1]["start"] + plan.regions[-1]["dur"] if plan.regions else 0
            a = M.ease((t - done) / 0.9)
            target = rest + (off_screen - rest) * a
        else:
            x, y, active, r = tp
            target = np.array([x0 + x, y0 + y])
            if active:
                amp = min(16.0, max(4.0, r["extent"] / 6))
                target = target + HATCH * amp * math.sin(2 * math.pi * 5.5 * t) + rng.normal(0, 0.8, 2)
                activity[i] = 1.0
                cy, cx = int(min(ch - 1, max(0, y))), int(min(cw - 1, max(0, x)))
                px = plan.fill[cy, cx]
                colour = min(M.FILL_PALETTE, key=lambda c: sum((float(px[q]) - c[q]) ** 2 for q in range(3)))
        new = pos + (target - pos) * (0.55 if activity[i] else 0.25)
        speed[i] = float(np.hypot(*(new - pos)))
        pos = new
        if colour not in sprites:
            sprites[colour], tip_off = hand_sprite(colour)
        spr = sprites[colour]
        im = Image.fromarray(frame)
        im.paste(spr, (int(pos[0] - tip_off[0]), int(pos[1] - tip_off[1])), spr)
        frame = np.asarray(im)
        vw.write(frame)
        if i == int(n * 0.55):
            cover = frame
    vw.close()
    wav = out_path[:-4] + ".wav"
    write_wav(wav, scratch_audio(activity, speed, seconds, seed))
    r = subprocess.run([M.FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-i", tmp_video,
                        "-i", wav, "-c:v", "copy", "-c:a", "aac", "-b:a", "96k", "-shortest",
                        "-movflags", "+faststart", out_path], capture_output=True, text=True)
    for p in (tmp_video, wav):
        try:
            os.remove(p)
        except OSError:
            pass
    if r.returncode:
        raise RuntimeError(f"ffmpeg mux failed: {r.stderr[-300:]}")
    Image.fromarray(cover).save(out_path[:-4] + "_cover.jpg", quality=90)
    return {"regions_by_hand": plan.k, "stroke_seconds": round(float(activity.sum()) / M.FPS, 1)}


# -------------------------------------------------------------- manifest ---
def pick_designs(manifest: dict, n: int, only: str | None) -> list[str]:
    cands = (manifest.get("selection") or {}).get("candidates") or []
    used_hands = {d for a in manifest.get("assets", []) if a.get("type") == "video_hands"
                  for d in a.get("design_ids", [])}
    used_tl = {d for a in manifest.get("assets", []) if a.get("type") == "video_timelapse"
               for d in a.get("design_ids", [])}
    if only:
        return [only]
    ranked = sorted(cands, key=lambda c: (c["design_id"] in used_tl, not c.get("selected"),
                                          -float(c.get("score", 0))))
    return [c["design_id"] for c in ranked if c["design_id"] not in used_hands][:n]


def find_art(art_dir: str, design_id: str) -> str | None:
    for ext in (".png", ".jpg", ".jpeg"):
        p = os.path.join(art_dir, design_id + ext)
        if os.path.exists(p):
            return p
    # art renumbered after the manifest was made ("019-022-x" -> "022-022-x"): match the scene part
    import re
    want = re.sub(r"^(\d+-)+", "", design_id)
    try:
        names = sorted(os.listdir(art_dir))
    except OSError:
        return None
    hits = [n for n in names if os.path.splitext(n)[1].lower() in (".png", ".jpg", ".jpeg")
            and re.sub(r"^(\d+-)+", "", os.path.splitext(n)[0]) == want]
    return os.path.join(art_dir, hits[0]) if len(hits) == 1 else None


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--manifest", required=True)
    ap.add_argument("--art-dir", default=None, help="default: manifest book.art_dir")
    ap.add_argument("--n", type=int, default=1)
    ap.add_argument("--seconds", type=float, default=14.0)
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--design", default=None)
    a = ap.parse_args(argv)
    manifest, err = C.load_json(a.manifest, "manifest")
    if err or not isinstance(manifest, dict) or not isinstance(manifest.get("assets"), list):
        print("FAILED:", err or "manifest has no assets list")
        return 2
    base = os.path.dirname(os.path.abspath(a.manifest))
    book = manifest.get("book") or {}
    # keep existing hands assets whose file is still there; drop ones whose file vanished
    kept = []
    for x in manifest["assets"]:
        if x.get("type") == "video_hands" and not os.path.exists(os.path.join(base, x.get("path", ""))):
            print("note: hands video missing on disk, will re-render:", x.get("path"))
            continue
        kept.append(x)
    manifest["assets"] = kept
    have = sum(1 for x in kept if x.get("type") == "video_hands")
    want = max(0, a.n - have)
    art_dirs = [d for d in (a.art_dir, book.get("art_dir"), os.path.join(os.path.dirname(base), "final-art")) if d]
    made = 0
    for did in pick_designs(manifest, want, a.design):
        path = next((p for p in (find_art(d, did) for d in art_dirs) if p), None)
        if not path:
            print("FAILED: art not found for", did)
            return 2
        design = M.Design(path, 0)
        os.makedirs(os.path.join(base, "video"), exist_ok=True)
        rel = os.path.join("video", f"hands_{have + made + 1:02d}_{did[:40]}.mp4")
        t0 = time.time()
        title = book.get("title") or "Colouring book"
        tagline = book.get("tagline") or ""
        kicker = "Color with me" if book.get("spelling", "us") == "us" else "Colour with me"
        info = render(design, os.path.join(base, rel), title, tagline, a.seed + made, a.seconds,
                      kicker=kicker)
        pr = M.probe(os.path.join(base, rel))
        h = hashlib.sha1(open(os.path.join(base, rel), "rb").read()).hexdigest()[:8]
        manifest["assets"].append({
            "path": rel, "type": "video_hands", "template": "hands_colouring",
            "platforms": ["tiktok", "instagram_reels", "youtube_shorts", "pinterest"],
            "width": pr["width"], "height": pr["height"], "duration_s": pr["duration"],
            "has_audio": pr["has_audio"], "codec": pr["codec"], "pix_fmt": pr["pix_fmt"], "fps": M.FPS,
            "cover": rel[:-4] + "_cover.jpg", "design_ids": [did],
            "variant_id": f"{book.get('slug', 'book')}:video_hands:hands_colouring:{did}:{h}",
            "dedupe_group": f"{book.get('slug', 'book')}:{did}",
            # AK-72: the Coordinator refuses a manifest with an asset that lacks this
            "visual_dhash": f"{M.dhash(Image.open(os.path.join(base, rel[:-4] + '_cover.jpg'))):016x}",
            "suggested_title": f"Color with me | {title}",
            "alt_text": (f"Animation of an illustrated hand with a coloured pencil finishing a "
                         f"line-art page from '{title}', region by region, with pencil sounds."),
            "provenance": "procedural animation (illustrated hand, not real footage, no AI); "
                          "the page is the book's real artwork",
            "ai_label_needed": False,
            "render_seconds": round(time.time() - t0, 1), **info,
        })
        made += 1
        print(f"hands video: {rel} {pr['duration']}s, {info['regions_by_hand']} regions by hand")
    C.atomic_write_json(a.manifest, manifest)
    print(f"hands videos: {have} kept, {made} rendered")
    return 0


if __name__ == "__main__":
    sys.exit(main())
