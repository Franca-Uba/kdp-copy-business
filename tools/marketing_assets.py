#!/usr/bin/env python3
"""
Marketing assets  —  book artwork in, ready-to-post social assets out.

Per book it writes:
  pins/       Pinterest pins, 1000x1500 JPEG, one design per pin, every pin a
              DIFFERENT template (Pinterest treats near-duplicate pins as spam)
  video/      timelapse_*.mp4   colouring time-lapse, 1080x1920, the hero asset
              flipthrough.mp4   page-turn flip through the real interior pages
              kenburns.mp4      slow zoom/pan over one interior page
              *_cover.jpg       a cover/thumbnail frame for each video
  contact_sheet.png             every pin on one sheet, for a human glance
  manifest.json                 every asset + platform fit, copy, alt text and
                                dedupe keys for a scheduler

Only Pillow, numpy, scipy and a local FFmpeg. No network.

Three decisions worth knowing about:

1. WE SELECT, WE DO NOT DUMP.
   Default 6 designs per book, chosen by a simple, printed heuristic:
     coverage_score  ink coverage close to this book's median (in log space).
                     Too sparse reads as empty in a thumbnail; too busy reads as
                     noise at phone size. Hard rejects below 1.5% / above 35%.
     region_score    number of enclosed, fillable regions, capped at 30. More
                     regions = a more convincing time-lapse and a richer pin.
     score = 0.5 * coverage_score + 0.5 * region_score
   then greedy pick by score, skipping any design whose 64-bit dHash is within
   DHASH_MIN_DIST bits of one already picked (near-duplicate guard). If that
   leaves too few, the threshold relaxes and the manifest says so.

2. THE TIME-LAPSE IS A REVEAL-TIME MAP, NOT A FADE.
   Enclosed white regions are labelled (scipy), neighbouring regions get
   different palette colours, and every pixel gets the time at which "the
   pencil" reaches it: regions are coloured one after another in reading
   order, each with its own stroke direction and a little hand-wobble. A frame
   at time t is then just  fill * (t >= T)  multiplied by the line art, so
   black line pixels are mathematically guaranteed to stay black (0 * x = 0)
   and anti-aliased edges keep their smoothness.

3. COPY IS GUARDED.
   No medical / therapeutic claims ("cures anxiety", "therapy", ...). The CLI
   refuses a title or tagline containing them, and every generated string is
   checked before the manifest is written. Calm/relaxing framing is fine.

Usage:
    python marketing_assets.py <art_dir> <out_dir> --title "..." --tagline "..."
                               [--n 6] [--timelapses 2] [--spelling us|uk]
                               [--no-audio] [--seed 7]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import time

try:
    import numpy as np
    from PIL import Image, ImageDraw, ImageFilter, ImageFont
    from scipy import ndimage
except ImportError:
    sys.exit("Needs pillow, numpy and scipy:  "
             "pip install --break-system-packages pillow numpy scipy")

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import video_sound  # noqa: E402  (AK-61: licensed sound + .sound.json sidecar)
try:  # reuse the real interior layout so the flip-through shows the real book
    from compose_interior import compose_page as _compose_interior_page
except Exception:  # pragma: no cover - fall back to a plain page
    _compose_interior_page = None

FFMPEG = shutil.which("ffmpeg") or "/usr/local/bin/ffmpeg"
FFPROBE = shutil.which("ffprobe") or "/usr/local/bin/ffprobe"

PIN_W, PIN_H = 1000, 1500             # Pinterest 2:3
VID_W, VID_H = 1080, 1920             # 9:16 Reels / Shorts / TikTok
FPS = 30
WHITE_CLAMP, BLACK_CLAMP = 250, 8     # same haze clamp as compose_interior.py
INK_THRESHOLD = 128
DHASH_MIN_DIST = 10                   # bits out of 64

# Short-form UI overlays (captions, buttons) sit roughly in the top ~220px,
# bottom ~380px and right ~120px of a 1080x1920 frame. Text stays out of them.
SAFE_TOP, SAFE_BOTTOM = 230, 380

# ---------------------------------------------------------------- palette ---
# AK-102: one saturated, marker-like brand palette for every fill (tools/brand_palette.py), so the
# look stays the same in every format and every week. The old soft pastels read pale on a phone.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import brand_palette  # noqa: E402
FILL_PALETTE = list(brand_palette.FILLS)
ACCENTS = [  # darker band colours, legible under white text
    (110, 139, 102), (184, 103, 79), (78, 106, 133),
    (125, 90, 122), (122, 122, 74), (166, 94, 107),
]
BACKGROUNDS = [(251, 246, 236), (244, 237, 225), (238, 242, 234),
               (251, 239, 234), (240, 243, 247), (247, 242, 232)]
INK = (38, 34, 30)

# --------------------------------------------------------------- fonts -----
_FONT_DIRS = ["/usr/share/fonts/truetype/google-fonts", "/usr/share/fonts/truetype/dejavu"]
SERIF = ("Lora-Variable.ttf", "DejaVuSerif-Bold.ttf")
SANS = ("Poppins-Medium.ttf", "DejaVuSans.ttf")
SANS_BOLD = ("Poppins-Bold.ttf", "DejaVuSans-Bold.ttf")
SANS_LIGHT = ("Poppins-Light.ttf", "DejaVuSans.ttf")


def font(spec: tuple[str, str], size: int, weight: str | None = None) -> ImageFont.FreeTypeFont:
    for name in spec:
        for d in _FONT_DIRS:
            p = os.path.join(d, name)
            if os.path.exists(p):
                f = ImageFont.truetype(p, size)
                if weight:
                    try:
                        f.set_variation_by_name(weight)
                    except Exception:
                        pass
                return f
    return ImageFont.load_default(size)


# ------------------------------------------------------- copy guardrail ----
BANNED = [r"\bcure[sd]?\b", r"\bheal(s|ing|ed)?\b", r"\btreat(s|ment|ing)?\b",
          r"\btherap(y|ies|eutic|ist)\b", r"\banxiety\b", r"\bdepress(ion|ed)?\b",
          r"\bptsd\b", r"\badhd\b", r"\bmental[- ]health\b", r"\bclinically\b",
          r"\bmedical\b", r"\bdiagnos", r"\binsomnia\b", r"\bstress[- ]relie(f|ving)\b",
          r"\bpanic\b", r"\btrauma\b", r"\bdoctor", r"\bproven\b"]


def medical_claims(text: str) -> list[str]:
    """AK-201: the list comes from config/brand_rules.yaml (claims.health_banned); BANNED above is the fallback."""
    try:
        import brand_rules as BR
        pats = BR.patterns("health_banned") or BANNED
    except Exception:  # noqa: BLE001  the rules module itself missing: still check, with the built-in list
        pats = BANNED
    return [m.group(0) for p in pats for m in re.finditer(p, text, re.I)]


def clip_text(s: str, limit: int) -> str:
    s = re.sub(r"\s+", " ", s).strip()
    if len(s) <= limit:
        return s
    cut = s[: limit - 1].rsplit(" ", 1)[0].rstrip(",;:-–")
    return cut + "…"


# ------------------------------------------------------------- imaging -----
def clamp(a: np.ndarray) -> np.ndarray:
    a = a.copy()
    a[a >= WHITE_CLAMP] = 255
    a[a <= BLACK_CLAMP] = 0
    return a


def load_art(path: str) -> Image.Image:
    return Image.fromarray(clamp(np.asarray(Image.open(path).convert("L"))))


def contain_size(w: int, h: int, max_w: int, max_h: int) -> tuple[int, int]:
    s = min(max_w / w, max_h / h)
    return max(1, round(w * s)), max(1, round(h * s))


def dhash(img: Image.Image) -> int:
    a = np.asarray(img.convert("L").resize((9, 8), Image.LANCZOS), dtype=np.int16)
    bits = (a[:, 1:] > a[:, :-1]).ravel()
    return int("".join("1" if b else "0" for b in bits), 2)


def hamming(a: int, b: int) -> int:
    return bin(a ^ b).count("1")


def shadow_layer(size: tuple[int, int], box: tuple[int, int, int, int],
                 radius: int = 18, offset: tuple[int, int] = (0, 10),
                 opacity: int = 70) -> Image.Image:
    """RGBA layer holding a soft drop shadow for a rectangle."""
    lay = Image.new("RGBA", size, (0, 0, 0, 0))
    d = ImageDraw.Draw(lay)
    x0, y0, x1, y1 = box
    d.rectangle([x0 + offset[0], y0 + offset[1], x1 + offset[0], y1 + offset[1]],
                fill=(40, 30, 20, opacity))
    return lay.filter(ImageFilter.GaussianBlur(radius))


def paste_card(canvas: Image.Image, card: Image.Image, xy: tuple[int, int],
               shadow: bool = True, radius: int = 18, opacity: int = 70) -> None:
    x, y = xy
    if shadow:
        sh = shadow_layer(canvas.size, (x, y, x + card.width, y + card.height),
                          radius=radius, opacity=opacity)
        canvas.alpha_composite(sh) if canvas.mode == "RGBA" else canvas.paste(
            Image.alpha_composite(canvas.convert("RGBA"), sh).convert("RGB"))
    canvas.paste(card.convert(canvas.mode), (x, y))


def fit_font(text: str, spec, max_w: int, start: int, minimum: int,
             weight: str | None = None, tracking: int = 0):
    size = start
    while size >= minimum:
        f = font(spec, size, weight)
        if text_width(text, f, tracking) <= max_w:
            return f
        size -= 2
    return font(spec, minimum, weight)


def text_width(text: str, f, tracking: int = 0) -> int:
    if not text:
        return 0
    l, _, r, _ = f.getbbox(text)
    return (r - l) + tracking * (len(text) - 1)


def wrap_lines(text: str, f, max_w: int, max_lines: int = 2) -> list[str]:
    words, lines, cur = text.split(), [], ""
    for w in words:
        trial = f"{cur} {w}".strip()
        if text_width(trial, f) <= max_w or not cur:
            cur = trial
        else:
            lines.append(cur)
            cur = w
    lines.append(cur)
    if len(lines) > max_lines:
        lines = lines[: max_lines - 1] + [" ".join(lines[max_lines - 1:])]
    return lines


def draw_centered(draw: ImageDraw.ImageDraw, text: str, cx: int, y: int, f, fill,
                  tracking: int = 0) -> int:
    """Draw text horizontally centred with its visual top at y. Returns bottom y."""
    l, t, r, b = f.getbbox(text)
    if tracking == 0:
        draw.text((cx - (r - l) // 2 - l, y - t), text, font=f, fill=fill)
    else:
        x = cx - text_width(text, f, tracking) // 2
        for ch in text:
            draw.text((x, y - t), ch, font=f, fill=fill)
            x += f.getbbox(ch)[2] - f.getbbox(ch)[0] + tracking if ch != " " \
                else int(f.size * 0.3) + tracking
    return y + (b - t)


def draw_title_block(draw, title: str, cx: int, y: int, max_w: int, spec, start: int,
                     minimum: int, fill, weight: str | None = "Bold",
                     line_gap: float = 0.18) -> int:
    """Title on one line if it fits at >= minimum, else wrapped to two."""
    f = font(spec, start, weight)
    if text_width(title, f) > max_w:
        f1 = fit_font(title, spec, max_w, start, minimum, weight)
        if text_width(title, f1) <= max_w:
            f = f1
            lines = [title]
        else:
            f = font(spec, max(minimum, int(start * 0.8)), weight)
            words = title.split()
            # balanced two-line split: minimise the wider line
            best = min(range(1, len(words)), key=lambda i: max(
                text_width(" ".join(words[:i]), f), text_width(" ".join(words[i:]), f)))
            lines = [" ".join(words[:best]), " ".join(words[best:])]
            f = fit_font(max(lines, key=lambda s: text_width(s, f)), spec, max_w,
                         f.size, int(minimum * 0.75), weight)
    else:
        lines = [title]
    for ln in lines:
        bottom = draw_centered(draw, ln, cx, y, f, fill)
        y = bottom + int(f.size * line_gap)
    return y


# ------------------------------------------------------ design analysis ----
class Design:
    def __init__(self, path: str, index: int):
        self.path = path
        self.index = index                       # position in sorted art_dir
        self.id = os.path.splitext(os.path.basename(path))[0]
        small = Image.open(path).convert("L")
        small.thumbnail((512, 512), Image.LANCZOS)
        a = clamp(np.asarray(small))
        self.coverage = float((a < INK_THRESHOLD).mean())
        self.regions = count_fillable_regions(a)
        self.hash = dhash(Image.fromarray(a))
        self.score = 0.0
        self.coverage_score = 0.0
        self.region_score = 0.0
        self.note = ""


def region_labels(a: np.ndarray, min_frac: float = 0.0004):
    """Label enclosed white regions. Returns (labels, keep_ids, background_ids)."""
    white = a >= 200
    lab, n = ndimage.label(white)  # 4-connectivity: no leaks through diagonal gaps
    if n == 0:
        return lab, [], []
    areas = np.bincount(lab.ravel(), minlength=n + 1)
    border = set(np.unique(np.concatenate([lab[0], lab[-1], lab[:, 0], lab[:, -1]]))) - {0}
    total = a.size
    bg = set(border)
    # a drawn frame encloses the "background" too: treat any huge region as bg
    for i in range(1, n + 1):
        if areas[i] > 0.35 * total:
            bg.add(i)
    keep = [i for i in range(1, n + 1) if i not in bg and areas[i] >= min_frac * total]
    return lab, keep, sorted(bg)


def count_fillable_regions(a: np.ndarray) -> int:
    return len(region_labels(a)[1])


def select_designs(designs: list[Design], n: int) -> tuple[list[Design], list[str]]:
    notes = []
    covs = np.array([d.coverage for d in designs])
    med = float(np.median(covs[covs > 0])) if (covs > 0).any() else 0.08
    for d in designs:
        if d.coverage < 0.015:
            d.note = "rejected: too sparse (<1.5% ink)"
            continue
        if d.coverage > 0.35:
            d.note = "rejected: too busy (>35% ink)"
            continue
        d.coverage_score = math.exp(-(math.log(d.coverage / med) / 0.35) ** 2)
        d.region_score = min(d.regions, 30) / 30
        d.score = 0.5 * d.coverage_score + 0.5 * d.region_score
    ranked = sorted((d for d in designs if not d.note), key=lambda d: -d.score)
    chosen: list[Design] = []
    for thresh in (DHASH_MIN_DIST, 6, 3, 0):
        for d in ranked:
            if len(chosen) >= n:
                break
            if d in chosen:
                continue
            near = [c for c in chosen if hamming(c.hash, d.hash) < thresh]
            if near:
                if not d.note:
                    d.note = f"skipped at dHash<{thresh}: near-duplicate of {near[0].id}"
                continue
            chosen.append(d)
            d.note = f"selected (dHash threshold {thresh})"
        if len(chosen) >= n:
            break
        if thresh:
            notes.append(f"only {len(chosen)} designs pass dHash>={thresh}; relaxing")
    for d in designs:
        if d not in chosen and d.note.startswith("selected"):
            d.note = ""
        if d not in chosen and not d.note:
            d.note = "not selected: lower score"
    return chosen, notes



# ------------------------------------------------------- marker texture ----
# AK-139: the AK-102 texture (streaks of 1-3 %) was erased by video compression: every marker and
# bloom post measured 0.24 against the feels-human floor of 0.60 ("a pure flat fill"). These amounts
# are sized so the look survives H.264 at CRF 20 and the 86 % ending card (tests/test_ak139_*).
TEX_OVERLAP = 0.16        # darker line where two marker passes overlap (ink laid twice)
TEX_PASS = 0.06           # pass-to-pass difference in ink load
TEX_TOOTH = 0.07          # paper tooth: specks where the nib skips the grain
TEX_RIM = 0.12            # ink pooling against the black outline


def marker_texture(comp: np.ndarray, line: np.ndarray, ang_of: np.ndarray, band_px: float,
                   seed: int) -> np.ndarray:
    """Multiplier (h, w) around 1.0 that makes a flat colour read as alcohol marker on paper:
    parallel passes along each region's stroke angle with darker overlaps, uneven ink per pass,
    paper tooth, and a deeper rim at the outline. comp: region id per pixel (0 = unfilled),
    line: the 0-255 line art, ang_of: stroke angle per region id (radians)."""
    h, w = comp.shape
    rng = np.random.default_rng(seed + 139)
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    ang = np.asarray(ang_of, np.float32)[np.clip(comp, 0, None)]
    v = -xx * np.sin(ang) + yy * np.cos(ang)
    del xx, yy, ang
    ph = v / float(band_px) + (np.clip(comp, 0, None) * 0.37).astype(np.float32)
    del v
    overlap = (0.5 + 0.5 * np.cos(2 * np.pi * ph)) ** 6
    loads = rng.uniform(-1.0, 1.0, 4096).astype(np.float32)
    load = loads[(np.floor(ph).astype(np.int64) + np.clip(comp, 0, None).astype(np.int64) * 97) % 4096]
    del ph
    tooth = ndimage.gaussian_filter(rng.standard_normal((h, w)).astype(np.float32), 0.8)
    tooth = tooth / (tooth.std() + 1e-6)
    rim = np.exp(-ndimage.distance_transform_edt(line >= 200) / max(2.0, w / 300.0)).astype(np.float32)
    tex = 1.0 - TEX_OVERLAP * overlap + TEX_PASS * load - TEX_TOOTH * np.maximum(tooth, -1.0) * 0.6 - TEX_RIM * rim
    return np.clip(tex, 0.6, 1.12).astype(np.float32)


def textured_fill(colour_of: np.ndarray, comp: np.ndarray, line: np.ndarray, ang_of: np.ndarray,
                  band_px: float, seed: int) -> np.ndarray:
    """Colour per pixel (h, w, 3, 0..255) with marker_texture applied; unfilled stays white."""
    tex = marker_texture(comp, line, ang_of, band_px, seed)
    tex[comp <= 0] = 1.0
    fill = colour_of[np.clip(comp, 0, None)] * tex[..., None]
    return np.clip(fill, 0, 255).astype(np.float32)


# ------------------------------------------------------ colouring model ----
class ColourPlan:
    """Precomputed reveal-time map for one design at one render size."""

    def __init__(self, art: Image.Image, size: tuple[int, int], seed: int,
                 fill_seconds: float):
        self.size = size
        a = clamp(np.asarray(art.resize(size, Image.LANCZOS)))
        self.line = (a.astype(np.float32) / 255.0)[..., None]   # multiply layer
        h, w = a.shape
        rng = np.random.default_rng(seed)

        lab, keep, _bg = region_labels(a, min_frac=0.00025)
        k = len(keep)
        comp = np.full(lab.shape, -1, np.int32)        # -1 = line / speck: expand
        comp[lab > 0] = 0                              # 0  = left white (bg)
        for j, rid in enumerate(keep, start=1):
            comp[lab == rid] = j
        if k == 0:
            # nothing enclosed (open line art): give the background a pale wash
            comp[lab > 0] = 1
            k = 1
        unknown = comp < 0
        if unknown.any():
            _, (iy, ix) = ndimage.distance_transform_edt(unknown, return_indices=True)
            comp = comp[iy, ix]
        self.k = k

        # --- neighbour-aware colour assignment
        adj = [set() for _ in range(k + 1)]
        for p, q in ((comp[:, :-1], comp[:, 1:]), (comp[:-1, :], comp[1:, :])):
            m = (p != q) & (p > 0) & (q > 0)
            for u, v in set(zip(p[m].tolist(), q[m].tolist())):
                adj[u].add(v)
                adj[v].add(u)
        # AK-102: six colours of the brand palette per page, so a page reads as one scheme, not a rainbow
        order_pal = rng.permutation(len(FILL_PALETTE))[:6]
        colour_of = np.zeros((k + 1, 3), np.float32) + 255
        used, counts = {}, {int(c): 0 for c in order_pal}
        for j in range(1, k + 1):
            taken = {used[v] for v in adj[j] if v in used}
            choices = [int(c) for c in order_pal if c not in taken] or [int(c) for c in order_pal]
            # least-used colour first, so a page gets a varied palette
            c = min(choices, key=lambda c: (counts[c], rng.random()))
            counts[c] += 1
            used[j] = c
            colour_of[j] = FILL_PALETTE[c]

        yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
        # --- reveal times: region order, per-region stroke direction + wobble
        idx = np.arange(1, k + 1)
        ones = np.ones_like(comp, np.float32)
        areas = ndimage.sum(ones, comp, idx)
        cy = ndimage.mean(yy, comp, idx)
        cx = ndimage.mean(xx, comp, idx)
        # reading order in horizontal bands, like a person working down the page
        band = np.floor(cy / (h / 5.0))
        order = np.lexsort((cx + rng.normal(0, w * 0.05, k), band))
        weights = np.sqrt(areas[order])
        cum = np.concatenate([[0], np.cumsum(weights)[:-1]]) / weights.sum()
        start = np.zeros(k + 1, np.float32)
        dur = np.zeros(k + 1, np.float32)
        start[idx[order]] = cum * fill_seconds * 0.9
        dur[idx[order]] = np.clip(weights / weights.sum() * fill_seconds * 1.6,
                                  0.35, fill_seconds * 0.45)
        ang = rng.uniform(-0.9, 0.9, k + 1).astype(np.float32) + np.pi / 4
        proj = xx * np.cos(ang)[comp] + yy * np.sin(ang)[comp]
        lo = np.zeros(k + 1, np.float32)
        hi = np.ones(k + 1, np.float32)
        lo[1:] = ndimage.minimum(proj, comp, idx)
        hi[1:] = ndimage.maximum(proj, comp, idx)
        local = (proj - lo[comp]) / np.maximum(hi[comp] - lo[comp], 1.0)
        perp = -xx * np.sin(ang)[comp] + yy * np.cos(ang)[comp]
        # AK-139: marker on paper, strokes along each region's sweep (see marker_texture)
        self.fill = textured_fill(colour_of, comp, a, ang, max(6.0, w / 90.0), seed)
        wobble = ndimage.gaussian_filter(rng.standard_normal((h, w)).astype(np.float32), 12)
        wobble /= (np.abs(wobble).max() + 1e-6)
        local = local + 0.06 * np.sin(perp / 9.0) + 0.10 * wobble
        local = np.clip(local, 0, 1)
        T = start[comp] + dur[comp] * local
        # kept for g6_hands_video (AK-55): per-region sweep, so a hand can follow it
        self.comp, self.local = comp, local.astype(np.float32)
        self.region_start, self.region_area = start, areas
        # kept for g6_paper_video (AK-72): flat colour and stroke angle per region
        self.colour_of, self.region_ang = colour_of, ang
        T[comp == 0] = np.inf
        self.T = T.astype(np.float32)
        self.edge = 0.12          # seconds of soft edge on the pencil front

    def frame(self, t: float) -> np.ndarray:
        alpha = np.clip((t - self.T) / self.edge, 0.0, 1.0)[..., None]
        col = 255.0 - alpha * (255.0 - self.fill)
        return (col * self.line).astype(np.uint8)

    def final(self) -> np.ndarray:
        return self.frame(1e9)


# ------------------------------------------------------------- video I/O ---
class VideoWriter:
    def __init__(self, path: str, size=(VID_W, VID_H), fps=FPS, audio=True):
        self.path, self.size = path, size
        cmd = [FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
               "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{size[0]}x{size[1]}",
               "-r", str(fps), "-i", "-"]
        if audio:   # silent track first; AK-61 video_sound.apply_sound mixes real sound in after
            cmd += ["-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo"]
        cmd += ["-vf", "scale=out_color_matrix=bt709:out_range=tv,format=yuv420p",
                "-c:v", "libx264", "-preset", "medium", "-crf", "19",
                "-profile:v", "high", "-level", "4.1", "-pix_fmt", "yuv420p",
                "-colorspace", "bt709", "-color_primaries", "bt709",
                "-color_trc", "bt709", "-color_range", "tv",
                "-g", str(fps * 2), "-movflags", "+faststart"]
        if audio:
            cmd += ["-c:a", "aac", "-b:a", "96k", "-shortest"]
        cmd += [path]
        self.proc = subprocess.Popen(cmd, stdin=subprocess.PIPE)
        self.frames = 0

    def write(self, frame) -> None:
        if isinstance(frame, Image.Image):
            frame = np.asarray(frame.convert("RGB"))
        self.proc.stdin.write(np.ascontiguousarray(frame, dtype=np.uint8).tobytes())
        self.frames += 1

    def close(self) -> None:
        self.proc.stdin.close()
        if self.proc.wait() != 0:
            raise RuntimeError(f"ffmpeg failed writing {self.path}")


def probe(path: str) -> dict:
    out = subprocess.run([FFPROBE, "-v", "error", "-print_format", "json",
                          "-show_streams", "-show_format", path],
                         capture_output=True, text=True, check=True)
    j = json.loads(out.stdout)
    v = next(s for s in j["streams"] if s["codec_type"] == "video")
    return {"width": v["width"], "height": v["height"], "codec": v["codec_name"],
            "pix_fmt": v["pix_fmt"], "duration": round(float(j["format"]["duration"]), 2),
            "has_audio": any(s["codec_type"] == "audio" for s in j["streams"])}


def ease(x: float) -> float:
    x = min(1.0, max(0.0, x))
    return x * x * (3 - 2 * x)


# --------------------------------------------------------- video scenes ----
# AK-102: no book-title header on videos. Wearing the title across the top made every video read
# as an advert; the hook line is added per post by g6_video_finish.py instead.
VIDEO_HEADER = False


def video_backdrop(title: str, tagline: str, bg, accent, kicker: str) -> Image.Image:
    im = Image.new("RGB", (VID_W, VID_H), bg)
    if not VIDEO_HEADER:
        return im
    d = ImageDraw.Draw(im)
    cx = VID_W // 2
    y = SAFE_TOP + 10
    kf = font(SANS_BOLD, 30)
    y = draw_centered(d, kicker.upper(), cx, y, kf, accent, tracking=6) + 22
    y = draw_title_block(d, title, cx, y, 900, SERIF, 84, 56, INK)
    draw_centered(d, tagline, cx, y + 8, fit_font(tagline, SANS, 900, 40, 28), accent)
    return im


CONTENT_TOP = 520 if VIDEO_HEADER else 140   # below the title block, or near the top with no header
CONTENT_BOTTOM = VID_H - 150           # card may run under the caption zone


def render_timelapse(design: Design, out_path: str, title: str, tagline: str,
                     style: int, seed: int, audio: bool, seconds: float = 10.0,
                     kicker: str = "Color along") -> dict:
    bg, accent = BACKGROUNDS[style % len(BACKGROUNDS)], ACCENTS[style % len(ACCENTS)]
    back = video_backdrop(title, tagline, bg, accent, kicker)
    art = load_art(design.path)
    cw, ch = contain_size(*art.size, 940, CONTENT_BOTTOM - CONTENT_TOP)
    x0 = (VID_W - cw) // 2
    y0 = CONTENT_TOP + (CONTENT_BOTTOM - CONTENT_TOP - ch) // 2
    hold_in, hold_out = 0.7, 1.6
    fill_s = seconds - hold_in - hold_out
    plan = ColourPlan(art, (cw, ch), seed, fill_s)
    sh = shadow_layer(back.size, (x0, y0, x0 + cw, y0 + ch), radius=20, opacity=60)
    base = np.array(Image.alpha_composite(back.convert("RGBA"), sh).convert("RGB"))
    vw = VideoWriter(out_path, audio=audio)
    n = int(round(seconds * FPS))
    cover = None
    for i in range(n):
        t = i / FPS - hold_in
        frame = base.copy()
        frame[y0:y0 + ch, x0:x0 + cw] = plan.frame(t)
        vw.write(frame)
        if i == int(n * 0.62):
            cover = frame
    vw.close()
    Image.fromarray(cover).save(out_path.replace(".mp4", "_cover.jpg"), quality=90)
    return {"regions": plan.k, "final": plan.final(), "line_box": (x0, y0, cw, ch)}


def perspective_coeffs(dst, src):
    """Coefficients for Image.PERSPECTIVE mapping output (dst) -> input (src)."""
    A, B = [], []
    for (x, y), (u, v) in zip(dst, src):
        A.append([x, y, 1, 0, 0, 0, -u * x, -u * y]); B.append(u)
        A.append([0, 0, 0, x, y, 1, -v * x, -v * y]); B.append(v)
    return np.linalg.solve(np.array(A, float), np.array(B, float)).tolist()


def interior_page(design: Design, recto: bool) -> Image.Image:
    if _compose_interior_page is not None:
        return _compose_interior_page(design.path, recto).convert("RGB")
    art = load_art(design.path)
    page = Image.new("L", (2550, 3300), 255)
    w, h = contain_size(*art.size, 2200, 2900)
    page.paste(art.resize((w, h), Image.LANCZOS), ((2550 - w) // 2, (3300 - h) // 2))
    return page.convert("RGB")


def render_flipthrough(designs: list[Design], out_path: str, title: str, tagline: str,
                       style: int, audio: bool, hold: float = 1.35, flip: float = 0.65) -> dict:
    bg, accent = BACKGROUNDS[style % len(BACKGROUNDS)], ACCENTS[style % len(ACCENTS)]
    back = video_backdrop(title, tagline, bg, accent, "Look inside").convert("RGBA")
    pw, ph = contain_size(2550, 3300, 940, CONTENT_BOTTOM - CONTENT_TOP)
    x0 = (VID_W - pw) // 2
    y0 = CONTENT_TOP + (CONTENT_BOTTOM - CONTENT_TOP - ph) // 2
    pages = [interior_page(d, recto=(i % 2 == 0)).resize((pw, ph), Image.LANCZOS).convert("RGBA")
             for i, d in enumerate(designs)]
    sh = shadow_layer(back.size, (x0, y0, x0 + pw, y0 + ph), radius=20, opacity=60)
    base = Image.alpha_composite(back, sh)
    # slight "stack" edges so it reads as a book, not a slideshow
    d = ImageDraw.Draw(base)
    for k in (3, 2, 1):
        d.rectangle([x0 + 4 * k, y0 + 4 * k, x0 + pw + 4 * k, y0 + ph + 4 * k],
                    fill=(236 - 6 * k, 232 - 6 * k, 224 - 6 * k), outline=(205, 200, 190))
    # gradient used for the shadow the lifting page casts on the next page
    grad = Image.linear_gradient("L").rotate(90, expand=True).resize((120, ph))
    vw = VideoWriter(out_path, audio=audio)
    seg = hold + flip
    total = len(pages) * hold + (len(pages) - 1) * flip
    n = int(round(total * FPS))
    cover = None
    for i in range(n):
        t = i / FPS
        k = min(int(t // seg), len(pages) - 1)
        local = t - k * seg
        frame = base.copy()
        if local < hold or k == len(pages) - 1:
            frame.alpha_composite(pages[k], (x0, y0))
        else:
            p = ease((local - hold) / flip)
            theta = p * math.pi / 2
            under = pages[k + 1].copy()
            fx = int(pw * math.cos(theta))           # free edge x within the page
            if fx > 2:
                # shadow on the next page, strongest right at the lifting edge
                alpha = grad.point(lambda v, s=math.sin(theta): int((255 - v) * 0.5 * (0.4 + 0.6 * s)))
                shade = Image.new("RGBA", grad.size, (30, 25, 20, 0))
                shade.putalpha(alpha)
                if fx < pw - 1:
                    under.alpha_composite(shade.crop((0, 0, min(120, pw - fx), ph)), (fx, 0))
            frame.alpha_composite(under, (x0, y0))
            if fx > 2:
                lift = 0.07 * math.sin(theta) * ph
                ex = x0 + fx
                dst = [(x0, y0), (ex, y0 - lift), (ex, y0 + ph + lift), (x0, y0 + ph)]
                src = [(0, 0), (pw, 0), (pw, ph), (0, ph)]
                top = pages[k]
                dim = 1.0 - 0.18 * math.sin(theta)
                top = Image.merge("RGBA", [c.point(lambda v, m=dim: int(v * m))
                                           for c in top.split()[:3]] + [top.split()[3]])
                warped = top.transform(frame.size, Image.PERSPECTIVE,
                                       perspective_coeffs(dst, src), Image.BICUBIC,
                                       fillcolor=(0, 0, 0, 0))
                frame.alpha_composite(warped)
        rgb = frame.convert("RGB")
        vw.write(rgb)
        if cover is None and t >= hold * 0.5:
            cover = rgb
    vw.close()
    cover.save(out_path.replace(".mp4", "_cover.jpg"), quality=90)
    return {"pages": len(pages)}


def render_kenburns(design: Design, out_path: str, title: str, tagline: str,
                    style: int, audio: bool, seconds: float = 8.0, zoom: float = 1.6) -> dict:
    bg, accent = BACKGROUNDS[style % len(BACKGROUNDS)], ACCENTS[style % len(ACCENTS)]
    back = video_backdrop(title, tagline, bg, accent, "Page preview")
    vw_, vh_ = contain_size(2550, 3300, 960, CONTENT_BOTTOM - CONTENT_TOP)
    x0 = (VID_W - vw_) // 2
    y0 = CONTENT_TOP + (CONTENT_BOTTOM - CONTENT_TOP - vh_) // 2
    page = interior_page(design, recto=True)
    src = page.resize((vw_ * 2, vh_ * 2), Image.LANCZOS)      # 2x supersample source
    W, H = src.size
    # region of interest: densest ink window at the final zoom
    g = np.asarray(src.convert("L").resize((W // 8, H // 8)), np.float32)
    ink = (g < 128).astype(np.float32)
    win_w, win_h = W / zoom / 8, H / zoom / 8
    dens = ndimage.uniform_filter(ink, size=(int(win_h), int(win_w)))
    cy, cx = np.unravel_index(np.argmax(dens), dens.shape)
    cx, cy = cx * 8.0, cy * 8.0
    ew, eh = W / zoom, H / zoom
    cx = min(max(cx, ew / 2), W - ew / 2)
    cy = min(max(cy, eh / 2), H - eh / 2)
    sh = shadow_layer(back.size, (x0, y0, x0 + vw_, y0 + vh_), radius=20, opacity=60)
    base = np.array(Image.alpha_composite(back.convert("RGBA"), sh).convert("RGB"))
    vw = VideoWriter(out_path, audio=audio)
    n = int(round(seconds * FPS))
    cover = None
    for i in range(n):
        p = ease(i / (n - 1))
        z = 1.0 + (zoom - 1.0) * p
        w_, h_ = W / z, H / z
        ccx = W / 2 + (cx - W / 2) * p
        ccy = H / 2 + (cy - H / 2) * p
        box = (ccx - w_ / 2, ccy - h_ / 2, ccx + w_ / 2, ccy + h_ / 2)
        view = src.transform((vw_, vh_), Image.EXTENT, box, Image.BICUBIC)
        frame = base.copy()
        frame[y0:y0 + vh_, x0:x0 + vw_] = np.asarray(view)
        vw.write(frame)
        if i == 0:
            cover = frame
    vw.close()
    Image.fromarray(cover).save(out_path.replace(".mp4", "_cover.jpg"), quality=90)
    return {"zoom": zoom}


# ------------------------------------------------------------ pin layouts --
def art_rgb(design: Design, max_w: int, max_h: int) -> Image.Image:
    a = load_art(design.path)
    return a.resize(contain_size(*a.size, max_w, max_h), Image.LANCZOS).convert("RGB")


def coloured_rgb(design: Design, max_w: int, max_h: int, seed: int) -> Image.Image:
    a = load_art(design.path)
    size = contain_size(*a.size, max_w, max_h)
    return Image.fromarray(ColourPlan(a, size, seed, 5.0).final())


# AK-140: the pin is the coloured page itself, like a colourer's own scan of a finished sheet. The
# AI editor withdrew five Cottagecore pins on 23 Nov for a slide-style title band, a stock table with
# clip-art pencils, a card with wide margins and an airbrushed fill. So: no text, no band, no table,
# no card or drop shadow; the page fills the pin and the colour is the AK-139 marker texture.
SCAN_PAPER = np.array([251, 248, 240], np.float32)      # same warm white as the paper close-up
SCAN_MARGIN = 0.035                                      # of the pin width, around the ink
SCAN_TOOTH = 0.035                                       # paper grain over the whole sheet
SCAN_SIDE_TRIM = 0.25     # a wide drawing loses up to this share of its width (half each side), so it
                          # fills more of the tall pin instead of floating in empty paper


def pin_box(box: tuple[int, int, int, int], size: tuple[int, int] = (PIN_W, PIN_H)) -> tuple[int, int, int, int]:
    """The ink box, trimmed evenly at the sides when the drawing is wider than the pin."""
    x0, y0, x1, y1 = box
    w, h = x1 - x0, y1 - y0
    want = max(size[0] / size[1] * h, (1 - SCAN_SIDE_TRIM) * w)
    if w > want:
        cut = int((w - want) // 2)
        x0, x1 = x0 + cut, x1 - cut
    return x0, y0, x1, y1


def ink_box(a: np.ndarray, pad: int = 6) -> tuple[int, int, int, int]:
    """(x0, y0, x1, y1) around the dark ink of a 0-255 greyscale page; the whole page when blank."""
    ys, xs = np.nonzero(a < 128)
    if len(xs) == 0:
        return 0, 0, a.shape[1], a.shape[0]
    return (max(0, int(xs.min()) - pad), max(0, int(ys.min()) - pad),
            min(a.shape[1], int(xs.max()) + pad + 1), min(a.shape[0], int(ys.max()) + pad + 1))


def scan_pin(page: np.ndarray | Image.Image, seed: int, size: tuple[int, int] = (PIN_W, PIN_H),
             trim: bool = True) -> Image.Image:
    """A finished coloured page (RGB) laid out as a 2:3 pin: trimmed to its ink, as large as fits,
    on the same paper, with paper grain over everything. No text, band, card or shadow."""
    W, H = size
    im = page if isinstance(page, Image.Image) else Image.fromarray(np.clip(page, 0, 255).astype(np.uint8))
    im = im.convert("RGB")
    if trim:      # page_pin trims the line art before colouring, so it passes trim=False
        im = im.crop(pin_box(ink_box(np.asarray(im.convert("L"))), size))
    m = int(round(W * SCAN_MARGIN))
    pw, ph = contain_size(*im.size, W - 2 * m, H - 2 * m)
    im = im.resize((pw, ph), Image.LANCZOS)
    sheet = np.full((H, W, 3), 255.0, np.float32)
    px, py = (W - pw) // 2, (H - ph) // 2
    sheet[py:py + ph, px:px + pw] = np.asarray(im, np.float32)
    rng = np.random.default_rng(seed + 140)
    grain = ndimage.gaussian_filter(rng.standard_normal((H, W)).astype(np.float32), 0.9)
    grain /= grain.std() + 1e-6
    slow = ndimage.gaussian_filter(rng.standard_normal((H, W)).astype(np.float32), 80)
    slow /= np.abs(slow).max() + 1e-6
    paper = (1.0 + SCAN_TOOTH * np.clip(grain, -2.5, 2.5) * 0.5 + 0.012 * slow)[..., None]
    out = sheet / 255.0 * SCAN_PAPER * paper
    return Image.fromarray(np.clip(out, 0, 255).astype(np.uint8))


def page_pin(design: Design, seed: int, size: tuple[int, int] = (PIN_W, PIN_H)) -> Image.Image:
    """Our page coloured with the AK-139 marker texture, laid out by scan_pin."""
    art = load_art(design.path)
    art = art.crop(pin_box(ink_box(clamp(np.asarray(art))), size))
    m = int(round(size[0] * SCAN_MARGIN))
    fit = contain_size(*art.size, size[0] - 2 * m, size[1] - 2 * m)
    return scan_pin(ColourPlan(art, fit, seed, 5.0).final(), seed, size, trim=False)


def pin_band_top(ctx) -> Image.Image:
    """Solid accent band at the top, art on a paper card below."""
    im = Image.new("RGBA", (PIN_W, PIN_H), ctx["bg"] + (255,))
    d = ImageDraw.Draw(im)
    d.rectangle([0, 0, PIN_W, 300], fill=ctx["accent"])
    y = draw_title_block(d, ctx["title"], PIN_W // 2, 70, 880, SERIF, 82, 52, (255, 255, 255))
    draw_centered(d, ctx["tagline"], PIN_W // 2, y + 10,
                  fit_font(ctx["tagline"], SANS, 860, 38, 26), (255, 255, 255))
    art = art_rgb(ctx["design"], 800, 1100)
    paste_card(im, art, ((PIN_W - art.width) // 2, 345))
    return im.convert("RGB")


def pin_before_after(ctx) -> Image.Image:
    """Diagonal split: line art top-left, coloured example bottom-right."""
    im = Image.new("RGBA", (PIN_W, PIN_H), ctx["bg"] + (255,))
    line = art_rgb(ctx["design"], 860, 1130)
    col = coloured_rgb(ctx["design"], 860, 1130, ctx["seed"])
    mask = Image.new("L", line.size, 0)
    ImageDraw.Draw(mask).polygon([(line.width, 0), (line.width, line.height),
                                  (0, line.height)], fill=255)
    merged = line.copy()
    merged.paste(col, (0, 0), mask)
    ImageDraw.Draw(merged).line([(line.width, 0), (0, line.height)], fill=ctx["accent"], width=4)
    x, y = (PIN_W - merged.width) // 2, 60
    paste_card(im, merged, (x, y))
    d = ImageDraw.Draw(im)
    chip = font(SANS_BOLD, 26)
    for label, (cx, cy) in ((ctx["words"]["before"], (x + 120, y + 40)),
                            (ctx["words"]["after"], (x + merged.width - 120, y + merged.height - 70))):
        w = text_width(label, chip) + 44
        d.rounded_rectangle([cx - w // 2, cy, cx + w // 2, cy + 50], radius=25,
                            fill=(255, 255, 255, 235), outline=ctx["accent"], width=3)
        draw_centered(d, label, cx, cy + 12, chip, ctx["accent"])
    d.rectangle([0, 1230, PIN_W, PIN_H], fill=INK)
    y2 = draw_title_block(d, ctx["title"], PIN_W // 2, 1270, 900, SERIF, 76, 48, (255, 255, 255))
    draw_centered(d, ctx["tagline"], PIN_W // 2, y2 + 6,
                  fit_font(ctx["tagline"], SANS, 880, 36, 24), ctx["soft"])
    return im.convert("RGB")


def pin_minimal_frame(ctx) -> Image.Image:
    """White page, thin double rule border, large art, quiet type at the bottom."""
    im = Image.new("RGB", (PIN_W, PIN_H), (255, 255, 255))
    d = ImageDraw.Draw(im)
    d.rectangle([28, 28, PIN_W - 28, PIN_H - 28], outline=ctx["accent"], width=4)
    d.rectangle([42, 42, PIN_W - 42, PIN_H - 42], outline=ctx["accent"], width=1)
    art = art_rgb(ctx["design"], 820, 1080)
    im.paste(art, ((PIN_W - art.width) // 2, 80))
    d.line([(300, 1205), (700, 1205)], fill=ctx["accent"], width=2)
    y = draw_title_block(d, ctx["title"], PIN_W // 2, 1235, 860, SERIF, 72, 46, INK,
                         weight="SemiBold")
    tg = ctx["tagline"].upper()
    draw_centered(d, tg, PIN_W // 2, y + 14, fit_font(tg, SANS, 820, 28, 18, tracking=4),
                  ctx["accent"], tracking=4)
    return im


def pin_fanned(ctx) -> Image.Image:
    """Three pages fanned like a book spread, ribbon title across the bottom."""
    im = Image.new("RGBA", (PIN_W, PIN_H), ctx["bg"] + (255,))
    # a gentle diagonal tint
    tint = Image.linear_gradient("L").resize((PIN_W, PIN_H)).point(lambda v: v // 5)
    im.alpha_composite(Image.merge("RGBA", [Image.new("L", im.size, c) for c in ctx["soft"]]
                                   + [tint]))
    others = ctx["others"][:2] or [ctx["design"]]
    stack = [(others[0], -9, (-150, 30)), (others[-1], 8, (150, 50)), (ctx["design"], 0, (0, 0))]
    for des, ang, (dx, dy) in stack:
        a = art_rgb(des, 600, 800)
        card = Image.new("RGB", (a.width + 40, a.height + 40), (255, 255, 255))
        card.paste(a, (20, 20))
        card = card.convert("RGBA")
        sh = Image.new("RGBA", (card.width + 80, card.height + 80), (0, 0, 0, 0))
        ImageDraw.Draw(sh).rectangle([40, 52, 40 + card.width, 52 + card.height],
                                     fill=(40, 30, 20, 90))
        sh = sh.filter(ImageFilter.GaussianBlur(16))
        sh.alpha_composite(card, (40, 40))
        sh = sh.rotate(ang, resample=Image.BICUBIC, expand=True)
        im.alpha_composite(sh, ((PIN_W - sh.width) // 2 + dx, 70 + dy))
    d = ImageDraw.Draw(im)
    d.polygon([(0, 1110), (PIN_W, 1060), (PIN_W, 1360), (0, 1410)], fill=ctx["accent"])
    y = draw_title_block(d, ctx["title"], PIN_W // 2, 1135, 880, SERIF, 80, 50, (255, 255, 255))
    draw_centered(d, ctx["tagline"], PIN_W // 2, y + 8,
                  fit_font(ctx["tagline"], SANS, 860, 36, 24), (255, 255, 255))
    return im.convert("RGB")


def pin_coloured_hero(ctx) -> Image.Image:
    """Coloured example on a card, title up top, palette swatches + tagline pill."""
    im = Image.new("RGBA", (PIN_W, PIN_H), ctx["bg"] + (255,))
    d = ImageDraw.Draw(im)
    kf = font(SANS_BOLD, 26)
    draw_centered(d, ctx["words"]["kicker"].upper(), PIN_W // 2, 60, kf, ctx["accent"], tracking=5)
    y = draw_title_block(d, ctx["title"], PIN_W // 2, 110, 900, SERIF, 84, 52, INK)
    col = coloured_rgb(ctx["design"], 760, 1000, ctx["seed"])
    top = max(y + 30, 270)
    room = 1290 - top
    if col.height > room:
        col = col.resize(contain_size(*col.size, 760, room), Image.LANCZOS)
    paste_card(im, col, ((PIN_W - col.width) // 2, top))
    d = ImageDraw.Draw(im)
    sw = ctx["swatches"]
    sx = PIN_W // 2 - (len(sw) * 54 - 14) // 2
    for i, c in enumerate(sw):
        d.ellipse([sx + i * 54, 1318, sx + i * 54 + 40, 1358], fill=c, outline=(255, 255, 255), width=3)
    tf = fit_font(ctx["tagline"], SANS, 760, 34, 22)
    w = text_width(ctx["tagline"], tf) + 70
    d.rounded_rectangle([PIN_W // 2 - w // 2, 1385, PIN_W // 2 + w // 2, 1455], radius=35,
                        fill=ctx["accent"])
    draw_centered(d, ctx["tagline"], PIN_W // 2, 1385 + (70 - tf.size) // 2 + 2, tf, (255, 255, 255))
    return im.convert("RGB")


def pin_arch(ctx) -> Image.Image:
    """Art inside an arched window on a soft field, serif title above."""
    im = Image.new("RGBA", (PIN_W, PIN_H), ctx["soft"] + (255,))
    d = ImageDraw.Draw(im)
    y = draw_title_block(d, ctx["title"], PIN_W // 2, 70, 880, SERIF, 82, 50, INK)
    draw_centered(d, ctx["tagline"], PIN_W // 2, y + 8,
                  fit_font(ctx["tagline"], SANS, 840, 36, 24), ctx["accent"])
    aw, ah = 780, 1090
    ax, ay = (PIN_W - aw) // 2, 330
    mask = Image.new("L", (aw, ah), 0)
    md = ImageDraw.Draw(mask)
    md.ellipse([0, 0, aw, aw], fill=255)
    md.rectangle([0, aw // 2, aw, ah], fill=255)
    window = Image.new("RGB", (aw, ah), (255, 255, 255))
    art = art_rgb(ctx["design"], aw - 120, ah - 170)
    window.paste(art, ((aw - art.width) // 2, ah - art.height - 40))
    outline = Image.new("L", (aw + 24, ah + 24), 0)
    od = ImageDraw.Draw(outline)
    od.ellipse([0, 0, aw + 24, aw + 24], fill=255)
    od.rectangle([0, (aw + 24) // 2, aw + 24, ah + 24], fill=255)
    rim = Image.new("RGBA", outline.size, ctx["accent"] + (255,))
    rim.putalpha(outline)
    sh = Image.new("RGBA", im.size, (0, 0, 0, 0))
    sh.paste(Image.new("RGBA", outline.size, (40, 30, 20, 80)), (ax - 12, ay - 2), outline)
    im.alpha_composite(sh.filter(ImageFilter.GaussianBlur(14)))
    im.alpha_composite(rim, (ax - 12, ay - 12))
    im.paste(window, (ax, ay), mask)
    return im.convert("RGB")


TEMPLATES = [("band_top", pin_band_top), ("before_after", pin_before_after),
             ("minimal_frame", pin_minimal_frame), ("fanned_pages", pin_fanned),
             ("coloured_hero", pin_coloured_hero), ("arch_window", pin_arch)]


# ------------------------------------------------------------------ copy ---
def words_for(spelling: str) -> dict:
    us = spelling == "us"
    c = "color" if us else "colour"
    return {
        "colour": c, "coloured": c + "ed", "colours": c + "s", "colouring": c + "ing",
        "before": "Line art", "after": (c + "ed").capitalize(),
        "kicker": f"{c.capitalize()} it your way",
    }


def copy_for(kind: str, w: dict, title: str, tagline: str, k: int, extra: str = "") -> dict:
    """Title / description / alt text. Rotated phrasings so posts don't read as clones."""
    cb = f"{w['colouring']} book"
    pin_titles = [f"{title}: {tagline}",
                  f"{title} {cb} – {tagline}",
                  f"{tagline} | {title}",
                  f"{title} – bold, easy {w['colouring']} pages",
                  f"Cozy {w['colouring']} page from {title}",
                  f"{title}: a calm, cozy {cb}"]
    pin_desc = [
        f"A page from {title}, a {cb} with {tagline.lower()}. Bold lines and simple "
        f"shapes make it a relaxing, cozy way to unwind with your pencils or markers.",
        f"Slow down with a cup of tea and {title}. {tagline}, printed one per page so "
        f"you can {w['colour']} at your own pace. A calm, screen-free hobby for adults and teens.",
        f"Thick, clear outlines that are easy to stay inside. {title} – {tagline.lower()}. "
        f"Great for a quiet evening, a cozy weekend or a thoughtful gift.",
        f"Peek inside {title}: {tagline.lower()} with plenty of white space and bold lines. "
        f"Perfect for {w['colouring']} with markers, gel pens or pencils.",
        f"See how a page from {title} looks once it is {w['coloured']} in. {tagline}. "
        f"Pick your own palette – soft pastels, warm earth tones or bright brights.",
        f"Bring a little cottage calm to your day with {title}. {tagline}, single-sided "
        f"style layout, relaxing and beginner-friendly.",
    ]
    vid = {
        "timelapse": (f"Watch this page get {w['coloured']} in | {title}",
                      f"Satisfying {w['colouring']} time-lapse of a page from {title}. "
                      f"{tagline}. Which {w['colours']} would you pick? "
                      f"#{w['colouring']}book #{w['colouring']} #cozyhobby #timelapse"),
        "flipthrough": (f"Flip through {title} – {tagline}",
                        f"A quick look inside {title}: {tagline.lower()}. Bold, easy pages "
                        f"for a calm, cozy {w['colouring']} session. "
                        f"#{w['colouring']}book #lookinside #cozyhobby"),
        "kenburns": (f"Up close with a page from {title}",
                     f"Take a closer look at the bold, clean lines in {title}. {tagline}. "
                     f"Relaxing, beginner-friendly {w['colouring']} pages. "
                     f"#{w['colouring']}book #adult{w['colouring']} #cozyhobby"),
    }
    if kind == "pin":
        t, desc = pin_titles[k % len(pin_titles)], pin_desc[k % len(pin_desc)]
    else:
        t, desc = vid[kind]
    return {"title": clip_text(t, 100), "description": clip_text(desc, 500)}


# ------------------------------------------------------------------ main ---
def slugify(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-") or "book"


def file_hash(path: str) -> str:
    h = hashlib.sha1()
    with open(path, "rb") as f:
        h.update(f.read())
    return h.hexdigest()[:8]


def contact_sheet(paths: list[str], out: str, cols: int = 3) -> None:
    tw, th, pad = 300, 450, 16
    rows = math.ceil(len(paths) / cols)
    sheet = Image.new("RGB", (cols * (tw + pad) + pad, rows * (th + pad + 28) + pad), (230, 230, 230))
    d = ImageDraw.Draw(sheet)
    f = font(SANS, 16)
    for i, p in enumerate(paths):
        x = pad + (i % cols) * (tw + pad)
        y = pad + (i // cols) * (th + pad + 28)
        sheet.paste(Image.open(p).resize((tw, th), Image.LANCZOS), (x, y))
        d.text((x, y + th + 4), os.path.basename(p), font=f, fill=(40, 40, 40))
    sheet.save(out)


def safe_console(*streams) -> None:
    """AK-48: on Windows the console is often cp1252, so printing a title with an arrow or an
    emoji raised UnicodeEncodeError and killed the run after all the rendering. Keep the
    console's encoding but replace what it can't show."""
    for st in streams or (sys.stdout, sys.stderr):
        try:
            st.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass


def write_manifest(path: str, manifest: dict) -> None:
    """AK-48: always UTF-8 (the G6 agents read it as UTF-8; the platform default on Windows
    is cp1252), written to a temp file then renamed so a crash never leaves half a manifest."""
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(manifest, f, indent=2, ensure_ascii=False)
    os.replace(tmp, path)


def main() -> int:
    safe_console()
    ap = argparse.ArgumentParser(description="Turn book artwork into social marketing assets")
    ap.add_argument("art_dir")
    ap.add_argument("out_dir")
    ap.add_argument("--title", required=True)
    ap.add_argument("--tagline", required=True)
    ap.add_argument("--n", type=int, default=6, help="designs to select (default 6)")
    ap.add_argument("--timelapses", type=int, default=2,
                    help="colouring time-lapses to render from the top designs (default 2)")
    ap.add_argument("--spelling", choices=["us", "uk"], default="us",
                    help="spelling in generated copy; 'us' (color) matches most Pinterest "
                         "and Amazon.com search volume (default us)")
    ap.add_argument("--no-audio", action="store_true", help="omit the audio track entirely")
    ap.add_argument("--silent", action="store_true",
                    help="keep a silent track instead of mixing licensed sound (AK-61)")
    ap.add_argument("--seed", type=int, default=7)
    args = ap.parse_args()

    for label, txt in (("title", args.title), ("tagline", args.tagline)):
        bad = medical_claims(txt)
        if bad:
            print(f"REFUSING: {label} contains health/medical claim wording {bad}. "
                  f"Use calm/relaxing framing instead.")
            return 2
    if len(args.title) > 70:
        print("WARNING: title over 70 chars will wrap on pins and may be truncated in copy")

    exts = (".png", ".jpg", ".jpeg", ".webp", ".tif", ".tiff")
    files = sorted(f for f in os.listdir(args.art_dir) if f.lower().endswith(exts))
    if not files:
        print(f"no artwork found in {args.art_dir}")
        return 1
    t_all = time.time()
    slug = slugify(args.title)
    os.makedirs(os.path.join(args.out_dir, "pins"), exist_ok=True)
    os.makedirs(os.path.join(args.out_dir, "video"), exist_ok=True)
    w = words_for(args.spelling)
    audio = not args.no_audio

    def sound(path, kind, events=None) -> dict:
        """AK-61: licensed, mood-matched sound + a .sound.json sidecar; silent if --silent/--no-audio."""
        if not audio or args.silent:
            return {}
        side = video_sound.apply_sound(path, kind, events)
        print(f"  sound: {side['status']}, {side['loudness']['lufs']} LUFS, "
              f"{', '.join(t['id'] for t in side['tracks']) or 'no track'}")
        return {"sound": video_sound.summary(side)}

    # ---- select
    t0 = time.time()
    designs = [Design(os.path.join(args.art_dir, f), i) for i, f in enumerate(files)]
    n = max(1, min(args.n, len(designs)))
    chosen, sel_notes = select_designs(designs, n)
    print(f"selected {len(chosen)}/{len(designs)} designs in {time.time() - t0:.1f}s")
    for d in sorted(designs, key=lambda d: -d.score):
        print(f"  {d.id:<14} ink {d.coverage * 100:5.2f}%  regions {d.regions:3d}  "
              f"score {d.score:.3f}  {d.note}")
    for s in sel_notes:
        print("  note:", s)

    assets = []
    timings = {}

    def add(path, kind, platforms, dims, duration, copy, alt, design_ids, template,
            render_s, extra=None):
        fp = dhash(Image.open(path if path.endswith(".jpg") else
                              path.replace(".mp4", "_cover.jpg")))
        entry = {
            "path": os.path.relpath(path, args.out_dir),
            "type": kind,
            "platforms": platforms,
            "width": dims[0], "height": dims[1],
            "duration_s": duration,
            "suggested_title": copy["title"],
            "suggested_description": copy["description"],
            "alt_text": clip_text(alt, 500),
            "design_ids": design_ids,
            "template": template,
            "variant_id": f"{slug}:{kind}:{template}:{'+'.join(design_ids)}:{file_hash(path)}",
            "dedupe_group": f"{slug}:{design_ids[0]}" if len(design_ids) == 1 else f"{slug}:multi",
            "visual_dhash": f"{fp:016x}",
            "render_seconds": round(render_s, 2),
        }
        if extra:
            entry.update(extra)
        assets.append(entry)

    # ---- pins: one per selected design, each a different template
    t0 = time.time()
    pin_paths = []
    for k, d in enumerate(chosen):
        tname, fn = TEMPLATES[k % len(TEMPLATES)]
        ts = time.time()
        others = [o for o in chosen if o is not d]
        ctx = {"title": args.title, "tagline": args.tagline, "design": d,
               "others": others[k % max(1, len(others)):] + others[:k % max(1, len(others))],
               "accent": ACCENTS[k % len(ACCENTS)], "bg": BACKGROUNDS[k % len(BACKGROUNDS)],
               "soft": FILL_PALETTE[(k * 3) % len(FILL_PALETTE)],
               "swatches": FILL_PALETTE[:6], "seed": args.seed + d.index, "words": w}
        img = fn(ctx)
        assert img.size == (PIN_W, PIN_H), img.size
        p = os.path.join(args.out_dir, "pins", f"pin_{k + 1:02d}_{tname}_{d.id}.jpg")
        img.save(p, quality=90, optimize=True, progressive=True)
        pin_paths.append(p)
        coloured = tname in ("before_after", "coloured_hero")
        alt = (f"Pinterest graphic for the {w['colouring']} book '{args.title}'. "
               + ("Shows one page as black-and-white line art and as a soft pastel "
                  f"{w['coloured']} example. " if coloured else
                  "Shows one black-and-white line-art page from the book. ")
               + f"Text reads '{args.title}' and '{args.tagline}'.")
        add(p, "pinterest_pin", ["pinterest"], (PIN_W, PIN_H), None,
            copy_for("pin", w, args.title, args.tagline, k), alt, [d.id], tname,
            time.time() - ts)
    timings["pins"] = time.time() - t0
    contact = os.path.join(args.out_dir, "contact_sheet.png")
    contact_sheet(pin_paths, contact)
    print(f"pins: {len(pin_paths)} in {timings['pins']:.1f}s  -> {contact}")

    short_form = ["instagram_reels", "youtube_shorts", "tiktok", "pinterest"]

    # ---- time-lapses (hero)
    for k, d in enumerate(chosen[: max(0, args.timelapses)]):
        ts = time.time()
        p = os.path.join(args.out_dir, "video", f"timelapse_{k + 1:02d}_{d.id}.mp4")
        info = render_timelapse(d, p, args.title, args.tagline, k, args.seed + d.index, audio,
                                kicker=f"{w['colour'].capitalize()} along")
        snd = sound(p, "video_timelapse")
        dt = time.time() - ts
        timings[os.path.basename(p)] = dt
        pr = probe(p)
        alt = (f"Time-lapse of a black-and-white line-art page from '{args.title}' being "
               f"{w['coloured']} in region by region with soft pastel {w['colours']} while the "
               f"black outlines stay crisp. Text reads '{args.title}' and '{args.tagline}'.")
        add(p, "video_timelapse", short_form, (pr["width"], pr["height"]), pr["duration"],
            copy_for("timelapse", w, args.title, args.tagline, k), alt, [d.id], "timelapse",
            dt, {"cover": os.path.relpath(p.replace(".mp4", "_cover.jpg"), args.out_dir),
                 "codec": pr["codec"], "pix_fmt": pr["pix_fmt"], "fps": FPS,
                 "regions_filled": info["regions"], **brand_palette.look_stamp("video_timelapse"),
                 "finished_page": os.path.relpath(p.replace(".mp4", "_finished.png"), args.out_dir)} | snd)
        Image.fromarray(info["final"]).save(p.replace(".mp4", "_finished.png"))
        print(f"timelapse {d.id}: {pr['duration']}s, {info['regions']} regions, {dt:.1f}s")

    # ---- flip-through: up to 5 selected pages
    ts = time.time()
    flip = chosen[:5]
    p = os.path.join(args.out_dir, "video", "flipthrough.mp4")
    render_flipthrough(flip, p, args.title, args.tagline, 2, audio)
    flips = video_sound.flip_times(len(flip))
    snd = sound(p, "video_flipthrough", flips)
    dt = time.time() - ts
    timings["flipthrough.mp4"] = dt
    pr = probe(p)
    add(p, "video_flipthrough", short_form, (pr["width"], pr["height"]), pr["duration"],
        copy_for("flipthrough", w, args.title, args.tagline, 0),
        f"Pages of the {w['colouring']} book '{args.title}' turning one after another, showing "
        f"{len(flip)} black-and-white line-art pages. Text reads '{args.title}' and "
        f"'{args.tagline}'.", [d.id for d in flip], "page_turn", dt,
        {"cover": "video/flipthrough_cover.jpg", "codec": pr["codec"],
         "pix_fmt": pr["pix_fmt"], "fps": FPS, "flip_times": flips, "look": brand_palette.LOOK} | snd)
    print(f"flip-through: {pr['duration']}s, {len(flip)} pages, {dt:.1f}s")

    # ---- Ken Burns on a design not used for a time-lapse if possible
    ts = time.time()
    kb = chosen[min(len(chosen) - 1, max(0, args.timelapses))]
    p = os.path.join(args.out_dir, "video", "kenburns.mp4")
    render_kenburns(kb, p, args.title, args.tagline, 3, audio)
    snd = sound(p, "video_kenburns")
    dt = time.time() - ts
    timings["kenburns.mp4"] = dt
    pr = probe(p)
    add(p, "video_kenburns", short_form, (pr["width"], pr["height"]), pr["duration"],
        copy_for("kenburns", w, args.title, args.tagline, 0),
        f"Slow zoom across one black-and-white line-art page from the {w['colouring']} book "
        f"'{args.title}'. Text reads '{args.title}' and '{args.tagline}'.", [kb.id],
        "kenburns", dt, {"cover": "video/kenburns_cover.jpg", "codec": pr["codec"],
                         "pix_fmt": pr["pix_fmt"], "fps": FPS} | snd)
    print(f"ken burns {kb.id}: {pr['duration']}s, {dt:.1f}s")

    # ---- guardrails on every generated string
    problems = []
    for a in assets:
        for key in ("suggested_title", "suggested_description", "alt_text"):
            bad = medical_claims(a[key])
            if bad:
                problems.append(f"{a['path']} {key}: {bad}")
        if len(a["suggested_title"]) > 100 or len(a["suggested_description"]) > 500:
            problems.append(f"{a['path']}: copy over length limit")
    if problems:
        print("COPY CHECK FAILED:\n  " + "\n  ".join(problems))
        return 3

    manifest = {
        "book": {"title": args.title, "tagline": args.tagline, "slug": slug,
                 "art_dir": os.path.abspath(args.art_dir), "spelling": args.spelling},
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "selection": {
            "method": "score = 0.5*coverage_score + 0.5*region_score; coverage_score = "
                      "exp(-(ln(ink/book_median)/0.35)^2), hard reject <1.5% or >35% ink; "
                      "region_score = min(enclosed_regions,30)/30; greedy by score with "
                      f"dHash near-duplicate guard (>= {DHASH_MIN_DIST} bits apart, relaxed "
                      "only if needed)",
            "notes": sel_notes,
            "candidates": [{"design_id": d.id, "ink_coverage": round(d.coverage, 4),
                            "enclosed_regions": d.regions, "score": round(d.score, 3),
                            "dhash": f"{d.hash:016x}", "selected": d in chosen,
                            "note": d.note} for d in designs],
        },
        "scheduling_hints": {
            "dedupe": "Do not post two assets sharing a dedupe_group (same design) within "
                      "the same few days; compare visual_dhash (Hamming distance < 10 bits "
                      "= visually near-identical) across books too.",
            "video_safe_zones": f"text kept below y={SAFE_TOP}px and above the bottom "
                                f"{SAFE_BOTTOM}px caption zone on 1080x1920",
        },
        "assets": assets,
        "render_seconds_total": round(time.time() - t_all, 1),
    }
    write_manifest(os.path.join(args.out_dir, "manifest.json"), manifest)
    print(f"\n{len(assets)} assets in {time.time() - t_all:.1f}s -> "
          f"{os.path.join(args.out_dir, 'manifest.json')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
