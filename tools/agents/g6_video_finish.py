#!/usr/bin/env python3
"""G6 video finish (AK-102): one cut per post, from the format's base clip.

Watching every format end to end (15 Nov) found: still openings, the book title worn as a header,
no ending and no ask, and the identical file sent to all four platforms. This step fixes the
parts that are the same for every format:

  opening   the cut starts at the first frame that moves (found by measuring the clip), plus a
            per-platform offset, so frame one is in motion. A clip that never moves in its first
            4 s is refused.
  hook      the Creative Director's hook line on screen for the first 2.8 s: one or two lines of
            plain text with a soft shadow over the moving page. No band, no border, no title card.
            Empty, over 60 characters, or medical wording: refused (sent back, never shortened).
  ending    1.5 s: the finished page large, the book's real cover file beside it, and the ask:
            "Link in profile" (Instagram), "Link on our channel page" (YouTube), "Search
            Kettle & Crayon" (TikTok: a general account may not show a profile link, and TikTok
            copy never says Amazon), "Save it for later" (Pinterest video pins carry no link).
  cut       opening offset, length and caption differ per platform (TikTok excludes reused
            material; Instagram shows already-posted reels less).

Usage:
  python tools/agents/g6_video_finish.py --posts <posts.json> --manifest <manifest.json>
         [--out-dir <dir>] [--dry-run]
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import re
import subprocess
import sys

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

AGENTS = os.path.dirname(os.path.abspath(__file__))
TOOLS = os.path.dirname(AGENTS)
sys.path.insert(0, AGENTS)
sys.path.insert(0, TOOLS)
import brand_palette as BP  # noqa: E402
import marketing_assets as M  # noqa: E402
import video_sound as VS  # noqa: E402
import safe_tmp as ST  # noqa: E402  AK-130

BRAND = "Kettle & Crayon"
HOOK_MAX = 60
HOOK_SECONDS = 2.8
END_SECONDS = 1.5
RESOUND_PER_RUN = 8          # AK-109: ~15 s each; keeps go-live's 900 s finish step in time
MOTION_DIFF = 1.2            # mean abs grey difference (0-255) between frames 2 apart that counts as motion
COLOURED_SAT = 0.18          # or: this share of the frame is saturated colour (a finished page)
MIN_COLOUR = 0.03            # and always: at least this share is colour (motion over a bare page is not enough)
SCAN_SECONDS = 4.0
# 12 Dec (the owner: "add the 2-second cut rule"): short-form retention research says something must visibly change
# every ~2 s. Our clips are one continuous colouring shot, so a hard cut every 2 s would chop the satisfying part;
# instead no stretch may stay frozen longer than MAX_STILL_S: a longer still stretch is jump-cut down to KEEP_STILL_S.
MAX_STILL_S = 2.5
KEEP_STILL_S = 0.6
MIN_KEPT_S = 8.0             # if cutting dead air would leave less than this, the cut is left as it was
NO_JUMP_CUTS = {"video_calm"}  # AK-144: the calm colour-along is slow on purpose
# per platform: extra seconds skipped after the first moving frame, longest cut, the ask
CUTS = {
    "tiktok": {"skip": 1.0, "max_len": 27.0, "cta": f"Search \u201c{BRAND}\u201d"},
    "instagram": {"skip": 0.0, "max_len": 34.0, "cta": "Link in profile"},
    "youtube_shorts": {"skip": 0.5, "max_len": 45.0, "cta": "Link on our channel page"},
    "pinterest": {"skip": 2.0, "max_len": 22.0, "cta": f"Save it \u00b7 {BRAND}"},
}
# AK-144: the calm colour-along is the long format (50-60 s); its cut keeps that length on every platform
LONG_CUTS = {"video_calm": {"tiktok": 58.0, "instagram": 58.0, "youtube_shorts": 58.0, "pinterest": 45.0}}
_FONTS = [os.path.join(d, n) for d in ("/usr/share/fonts/truetype/google-fonts", "C:/Windows/Fonts",
                                         "/usr/share/fonts/truetype/dejavu")
          for n in ("Poppins-Bold.ttf", "segoeuib.ttf", "arialbd.ttf", "DejaVuSans-Bold.ttf")]


class FinishError(ValueError):
    """A post that must go back to the writer/director (never patched over here)."""


def bold(size: int) -> ImageFont.FreeTypeFont:
    for p in _FONTS:
        if os.path.exists(p):
            return ImageFont.truetype(p, size)
    return ImageFont.load_default(size)


def check_hook(hook) -> str:
    if not isinstance(hook, str) or not hook.strip():
        raise FinishError("hook is empty: the on-screen line must say what the video is")
    h = re.sub(r"\s+", " ", hook).strip()
    if len(h) > HOOK_MAX:
        raise FinishError(f"hook is {len(h)} characters; on-screen hooks must be {HOOK_MAX} or fewer")
    bad = M.medical_claims(h)
    if bad:
        raise FinishError(f"hook has medical wording {sorted(set(bad))}")
    return h


def find_cover(book_dir: str) -> str:
    """The book's real front cover: the file concept.json's cover_file names (the one the factory put
    on the printed wrap), else cover/*final*.png. Raises FinishError if none.
    AK-139: Toadstool Hollow's cover is cover/cover-option-B.png (no "final" in the name), so every
    Toadstool video went uncut and was held for "V5: no ending"."""
    hits = []
    try:
        with open(os.path.join(book_dir, "concept.json"), encoding="utf-8") as f:
            named = (json.load(f) or {}).get("cover_file")
        if isinstance(named, str) and named.lower().endswith((".png", ".jpg", ".jpeg"))                 and os.path.isfile(os.path.join(book_dir, named)):
            hits.append(os.path.join(book_dir, named))
    except (OSError, ValueError, AttributeError):
        pass
    hits += sorted(glob.glob(os.path.join(book_dir, "cover", "*final*.png"))
                   + glob.glob(os.path.join(book_dir, "cover", "*final*.jpg")))
    if not hits:
        raise FinishError(f"no final cover file in {os.path.join(book_dir, 'cover')} (and concept.json "
                          "names none)")
    try:
        with Image.open(hits[0]) as im:
            im.verify()
    except (OSError, ValueError) as e:
        raise FinishError(f"cover file unreadable: {hits[0]}: {e}") from e
    return hits[0]


# ------------------------------------------------------------ measuring ---
FFMPEG_TIMEOUT_S = 120


def grey_frames(path: str, seconds: float, size=(64, 114), start: float = 0.0) -> np.ndarray:
    """Small RGB frames from the clip (n, h, w, 3), for motion and colour checks."""
    w, h = size
    # AK-180: -nostdin + a timeout. Without them one ffmpeg that waited on stdin held the whole coordinator run
    # (it runs this for every video post) until the task was killed, and nothing was sent.
    try:
        r = subprocess.run([M.FFMPEG, "-nostdin", "-v", "error", "-ss", f"{start:.3f}", "-t", f"{seconds:.3f}", "-i", path,
                            "-vf", f"scale={w}:{h}", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
                           capture_output=True, stdin=subprocess.DEVNULL, timeout=FFMPEG_TIMEOUT_S)
    except subprocess.TimeoutExpired as e:
        raise FinishError(f"clip could not be read in {FFMPEG_TIMEOUT_S} s: {os.path.basename(path)}") from e
    if r.returncode:
        raise FinishError(f"clip unreadable: {os.path.basename(path)}")
    a = np.frombuffer(r.stdout, np.uint8)
    n = a.size // (w * h * 3)
    if n == 0:
        raise FinishError(f"clip has no frames: {os.path.basename(path)}")
    return a[:n * w * h * 3].reshape(n, h, w, 3)


def saturated_share(frame: np.ndarray) -> float:
    f = frame.astype(np.float32)
    mx, mn = f.max(-1), f.min(-1)
    sat = (mx - mn) / np.maximum(mx, 1)
    return float(((sat > 0.35) & (mx > 60)).mean())


def good_opening(frames: np.ndarray, i: int) -> bool:
    """Frame i shows colour, and is moving or already fully coloured (AK-102: motion AND colour)."""
    sat = saturated_share(frames[i])
    if sat < MIN_COLOUR:
        return False
    if sat >= COLOURED_SAT:
        return True
    g = frames[i:i + 3].astype(np.float32).mean(-1)
    return len(g) == 3 and float(np.abs(g[2] - g[0]).mean()) >= MOTION_DIFF


def first_motion(path: str) -> float | None:
    """Seconds to the first frame with colour that is moving (or fully coloured). None: no such
    frame in the first 4 s."""
    fr = grey_frames(path, SCAN_SECONDS)
    for i in range(len(fr) - 2):
        if good_opening(fr, i):
            return i / M.FPS
    return None


def opening_report(path: str) -> dict:
    """What a viewer sees in the first half second: used by the finish step's own check and by
    the Content Reviewer."""
    fr = grey_frames(path, 0.6)
    g = fr.astype(np.float32).mean(-1)
    motion = float(np.abs(g[-1] - g[0]).mean()) if len(g) > 1 else 0.0
    sat = saturated_share(fr[0])
    # bordered / mostly-text: a near-flat frame (one background colour over most of it)
    flat = float((np.abs(fr[0].astype(np.int16) - np.median(fr[0].reshape(-1, 3), 0)).sum(-1) < 18).mean())
    return {"motion": round(motion, 2), "saturated_share": round(sat, 3), "flat_share": round(flat, 3),
            "in_motion": motion >= MOTION_DIFF, "coloured": sat >= COLOURED_SAT,
            "has_colour": sat >= MIN_COLOUR, "mostly_flat": flat >= 0.6,
            "ok": sat >= MIN_COLOUR and (motion >= MOTION_DIFF or sat >= COLOURED_SAT) and flat < 0.6}


# ------------------------------------------------------------ drawing ---
def hook_overlay(text: str, W: int, H: int) -> Image.Image:
    """Transparent W x H layer: the hook, centred in the upper safe area, white with a soft shadow."""
    im = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    size = int(H * 0.040)
    f = bold(size)
    words, lines, cur = text.split(), [], ""
    for wd in words:
        t = (cur + " " + wd).strip()
        if f.getlength(t) <= W * 0.84 or not cur:
            cur = t
        else:
            lines.append(cur)
            cur = wd
    lines.append(cur)
    if len(lines) > 2:
        size = int(size * 0.8)
        f = bold(size)
    y = int(H * 0.135)
    shadow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d, ds = ImageDraw.Draw(im), ImageDraw.Draw(shadow)
    for ln in lines[:3]:
        x = (W - f.getlength(ln)) / 2
        ds.text((x + 2, y + 3), ln, font=f, fill=(0, 0, 0, 170), stroke_width=max(2, size // 9),
                stroke_fill=(0, 0, 0, 170))
        d.text((x, y), ln, font=f, fill=(255, 255, 255, 255), stroke_width=max(2, size // 12),
               stroke_fill=BP.INK + (255,))
        y += int(size * 1.22)
    shadow = shadow.filter(ImageFilter.GaussianBlur(max(2, size // 8)))
    shadow.alpha_composite(im)
    return shadow


def end_card(finished: Image.Image, cover: Image.Image, cta: str, W: int, H: int) -> Image.Image:
    """The same ending for every format (AK-102, Destroyer 17 Nov): the finished page fills most of
    the frame, the real cover overlaps its lower-left corner large enough to read its title on a
    phone, and the ask sits in a bold pill above the page. Everything stays clear of the top bar
    (~8 %), the right-hand buttons (~11 %) and the bottom caption zone (~20 %)."""
    card = Image.new("RGB", (W, H), BP.CREAM)
    pg = finished.convert("RGB")
    # trim the page's own white margin so the drawing itself is what fills the frame
    a = np.asarray(pg.convert("L"))
    ys, xs = np.nonzero(a < 200)
    if len(ys):
        m = int(0.03 * max(pg.size))
        pg = pg.crop((max(0, xs.min() - m), max(0, ys.min() - m),
                      min(pg.size[0], xs.max() + m), min(pg.size[1], ys.max() + m)))
    box_w, box_h = int(W * 0.86), int(H * 0.60)
    s = min(box_w / pg.size[0], box_h / pg.size[1])
    pw, ph = int(pg.size[0] * s), int(pg.size[1] * s)
    pg = pg.resize((pw, ph), Image.LANCZOS)
    px = int(W * 0.05) + (box_w - pw) // 2
    py = int(H * 0.19)
    _shadowed(card, pg, px, py, int(W * 0.012))
    cv = cover.convert("RGB")
    cw = int(W * 0.42)
    ch = int(cw * cv.size[1] / cv.size[0])
    cv = cv.resize((cw, ch), Image.LANCZOS)
    cx = int(W * 0.04)
    cy = min(int(H * 0.80) - ch, py + ph - int(ch * 0.55))
    _shadowed(card, cv, cx, cy, int(W * 0.014))
    d = ImageDraw.Draw(card)
    size = int(H * 0.036)
    f = bold(size)
    while f.getlength(cta) > W * 0.78 and size > 12:
        size -= 2
        f = bold(size)
    tw = f.getlength(cta)
    pad = int(size * 0.55)
    by = int(H * 0.095)
    bx0 = (W - tw) / 2 - pad * 1.6
    d.rounded_rectangle((bx0, by, bx0 + tw + pad * 3.2, by + size + pad * 2), radius=pad * 2, fill=BP.ACCENT)
    d.text(((W - tw) / 2, by + pad * 0.75), cta, font=f, fill=(255, 255, 255))
    return card


def _shadowed(card: Image.Image, im: Image.Image, x: int, y: int, off: int) -> None:
    W, H = card.size
    sh = Image.new("L", (W, H), 0)
    ImageDraw.Draw(sh).rectangle((x + off, y + off, x + im.size[0] + off, y + im.size[1] + off), fill=90)
    sh = sh.filter(ImageFilter.GaussianBlur(max(2, off)))
    card.paste(Image.new("RGB", (W, H), (60, 50, 40)), (0, 0), sh)
    card.paste(im, (x, y))


# ------------------------------------------------------------ cutting ---
def cut_for(platform: str, kind: str | None = None) -> dict:
    """The platform's cut; AK-144: the calm colour-along keeps its long length."""
    cut = dict(CUTS[platform])
    if platform in LONG_CUTS.get(kind or "", {}):
        cut["max_len"] = LONG_CUTS[kind][platform]
    return cut


def finish_clip(base: str, out: str, platform: str, hook: str, finished: Image.Image, cover_path: str,
                length: float | None = None, kind: str | None = None) -> dict:
    """Write one platform's cut of `base` to `out`. Raises FinishError for anything that must go
    back (bad hook, clip that never moves, missing cover)."""
    if platform not in CUTS:
        raise FinishError(f"unknown platform {platform!r}")
    hook = check_hook(hook)
    if not os.path.isfile(base):
        raise FinishError(f"base clip missing: {base}")
    with Image.open(cover_path) as im:      # AK-139: read and closed, so the file is never left locked
        cover = im.copy()
    cover.filename = cover_path
    pr = M.probe(base)
    W, H, dur = pr["width"], pr["height"], pr["duration"]
    start = first_motion(base)
    if start is None:
        raise FinishError(f"clip is still for its first {SCAN_SECONDS:g} s: {os.path.basename(base)}")
    cut = cut_for(platform, kind)
    first = min(start + cut["skip"], max(0.0, dur - 3.0))
    tries = [first] + [t for t in (start, start + 0.5, start + 1.5, start + 3.0, start + 6.0, start + 10.0)
                       if t != first and t < dur - 3.0]
    last_rep = None
    for ss in tries:                  # AK-102: a cut that doesn't open on moving colour is re-cut
        if first_motion_at(base, ss) is None:
            continue
        span = min(length or cut["max_len"], cut["max_len"], dur - ss)
        info = _cut(base, out, platform, hook, finished, cover, cut, ss, span, W, H, pr["has_audio"],
                    segs=dead_air_segments(base, ss, span, kind))
        fh = opening_feels_human(out, platform) if info["opening"]["ok"] else []
        if fh:                        # AK-139: the reviewer would send this opening back; try a later start
            info["opening"] = dict(info["opening"], ok=False, feels_human=fh)
        if info["opening"]["ok"]:
            info["tries"] = tries.index(ss) + 1
            snd = VS.cut_sound(base, out, platform, end_exempt=END_SECONDS + 0.3)    # AK-109: measured
            for _ in range(2):        # AK-202: re-encoding overshot the peak: limit the cut's audio and measure again
                bad = {c["id"] for c in snd["gate"].get("checks") or [] if not c.get("ok")}
                if snd["status"] == "silent_fallback" or not bad or not bad <= {"true_peak", "clipping"}:
                    break
                tp = next((c.get("value") for c in snd["gate"]["checks"] if c["id"] == "true_peak"), None)
                if VS.tame_peaks(out, (tp if isinstance(tp, (int, float)) else 0.0) - VS.GATE["true_peak_max"]):
                    break
                snd = VS.cut_sound(base, out, platform, end_exempt=END_SECONDS + 0.3)
            info["sound"] = {"status": snd["status"], "recipe": (snd.get("sound_recipe") or {}).get("key"),
                             "gate_passed": snd["gate"]["passed"], "failed": snd["gate"]["failed"]}
            if snd["status"] == "silent_fallback" or not snd["gate"]["passed"]:
                raise FinishError("sound fails its measured checks: " +
                                  "; ".join(snd["gate"]["failed"] or ["the clip has no sound"]))
            return info
        last_rep = info["opening"]
    raise FinishError(f"no start point gives an opening of moving colour (tried {len(tries)}; last {last_rep})")


def _cut(base, out, platform, hook, finished, cover, cut, ss, span, W, H, has_audio, segs=None) -> dict:
    tmp = ST.make_tmp_dir("g6fin_", os.path.dirname(os.path.abspath(out)))  # AK-130
    try:
        hook_png = os.path.join(tmp, "hook.png")
        end_png = os.path.join(tmp, "end.png")
        hook_overlay(hook, W, H).save(hook_png)
        end_card(finished, cover, cut["cta"], W, H).save(end_png)
        segs = segs if segs and len(segs) > 1 else None
        if segs:   # 12 Dec: frozen stretches jump-cut out (dead_air_segments); video and sound cut together
            span = sum(b - a for a, b in segs)
            k = len(segs)
            fc = "".join(f"[0:v]trim=start={ss + a:.3f}:end={ss + b:.3f},setpts=PTS-STARTPTS[s{i}];"
                         for i, (a, b) in enumerate(segs))
            fc += "".join(f"[s{i}]" for i in range(k)) + f"concat=n={k}:v=1:a=0,fps={M.FPS},format=rgba[v0];"
        else:
            fc = f"[0:v]trim=start={ss:.3f}:duration={span:.3f},setpts=PTS-STARTPTS,fps={M.FPS},format=rgba[v0];"
        fc += (
              f"[1:v]format=rgba,fade=t=out:st={HOOK_SECONDS - 0.4:.2f}:d=0.4:alpha=1[hk];"
              f"[v0][hk]overlay=0:0:eof_action=pass:enable='lt(t,{HOOK_SECONDS:.2f})',format=yuv420p[vm];"
              f"[2:v]fps={M.FPS},format=yuv420p,trim=duration={END_SECONDS},setpts=PTS-STARTPTS[ve];"
              f"[vm][ve]concat=n=2:v=1:a=0[v];")
        if has_audio and segs:
            fc += "".join(f"[0:a]atrim=start={ss + a:.3f}:end={ss + b:.3f},asetpts=PTS-STARTPTS[t{i}];"
                          for i, (a, b) in enumerate(segs))
            fc += ("".join(f"[t{i}]" for i in range(len(segs))) + f"concat=n={len(segs)}:v=0:a=1,"
                   f"apad,atrim=duration={span + END_SECONDS:.3f},afade=t=out:st={span + END_SECONDS - 1.2:.2f}:d=1.2[a]")
        elif has_audio:
            fc += (f"[0:a]atrim=start={ss:.3f},asetpts=PTS-STARTPTS,apad,atrim=duration={span + END_SECONDS:.3f},"
                   f"afade=t=out:st={span + END_SECONDS - 1.2:.2f}:d=1.2[a]")
        else:
            fc += f"anullsrc=r=48000:cl=stereo,atrim=duration={span + END_SECONDS:.3f}[a]"
        cmd = [M.FFMPEG, "-nostdin", "-v", "error", "-y", "-i", base,
               "-loop", "1", "-t", f"{HOOK_SECONDS:.2f}", "-i", hook_png,
               "-loop", "1", "-t", f"{END_SECONDS + 0.2:.2f}", "-i", end_png,
               "-filter_complex", fc, "-map", "[v]", "-map", "[a]",
               "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
               "-c:a", "aac", "-b:a", "128k", "-ar", "48000", "-movflags", "+faststart", out]
        r = subprocess.run(cmd, capture_output=True, text=True)
        if r.returncode:
            raise RuntimeError(f"ffmpeg failed: {r.stderr.strip()[-300:]}")
    finally:
        for p in glob.glob(os.path.join(tmp, "*")):
            os.remove(p)
        os.rmdir(tmp)
    rep = opening_report(out)
    return {"path": out, "platform": platform, "start_s": round(ss, 2), "length_s": round(span + END_SECONDS, 2),
            "hook": hook, "cta": cut["cta"], "opening": rep, "ending": "finished page + real cover",
            "cover_file": os.path.basename(getattr(cover, "filename", "") or ""),
            "jump_cuts": (len(segs) - 1) if segs else 0}


def opening_feels_human(path: str, platform: str) -> list[str]:
    """AK-139: the reviewer's own first-frame checks (g6_feels_human title_band, blank_start) on a cut,
    so the cutter never hands over an opening that is sent straight back. -> reasons ([] = fine)."""
    import g6_feels_human as FH
    try:
        checks = FH.video_checks(path, platform=platform, ending_s=END_SECONDS)
    except Exception:  # noqa: BLE001 - can't measure: the reviewer judges it later
        return []
    return [c["why"] for c in checks if c["id"] in ("title_band", "blank_start") and not c["ok"]
            and c["level"] == "block"]


def keep_segments(frames: np.ndarray, fps: float, max_still: float = MAX_STILL_S, keep_still: float = KEEP_STILL_S,
                  protect: float = HOOK_SECONDS) -> list[tuple[float, float]]:
    """Seconds (start, end) of the span to keep, so no stretch shows nothing moving for longer than max_still.
    A still stretch keeps its first keep_still seconds; the hook's opening seconds are never cut."""
    n = len(frames)
    if n < 3:
        return [(0.0, n / fps)]
    g = frames.astype(np.float32).mean(-1)
    moving = np.zeros(n, bool)
    d = np.abs(g[2:] - g[:-2]).mean(axis=(1, 2)) >= MOTION_DIFF
    moving[1:-1] = d
    moving[0], moving[-1] = moving[1], moving[-2]
    cuts, i = [], 0
    while i < n:
        if moving[i]:
            i += 1
            continue
        j = i
        while j < n and not moving[j]:
            j += 1
        a, b = i / fps, j / fps
        if b - a > max_still:
            drop_from = max(a + keep_still, protect)
            if b - drop_from > 0.2:
                cuts.append((drop_from, b))
        i = j
    segs, t = [], 0.0
    for a, b in cuts:
        if a > t:
            segs.append((t, a))
        t = b
    if n / fps > t:
        segs.append((t, n / fps))
    return segs or [(0.0, n / fps)]


def dead_air_segments(path: str, ss: float, span: float, kind: str | None = None) -> list[tuple[float, float]]:
    """Kept parts of [ss, ss+span] (relative to ss). One segment = nothing to cut (or not measurable)."""
    whole = [(0.0, span)]
    if (kind or "") in NO_JUMP_CUTS:
        return whole
    try:
        fr = grey_frames(path, span, start=ss)
    except FinishError:
        return whole
    segs = keep_segments(fr, M.FPS)
    if len(segs) < 2 or sum(b - a for a, b in segs) < MIN_KEPT_S:
        return whole
    return [(a, min(b, span)) for a, b in segs if min(b, span) - a > 0.05]


def first_motion_at(path: str, at: float) -> float | None:
    fr = grey_frames(path, 0.5, start=at)
    return at if len(fr) > 2 and good_opening(fr, 0) else None


def finished_page_for(asset: dict, base_dir: str, art_dirs: list[str]) -> Image.Image:
    """The page as it looks finished: the clip's own saved finished page, else the clip's last
    frame (every format ends on its finished page)."""
    fp = asset.get("finished_page")
    if fp and os.path.isfile(os.path.join(base_dir, fp)):
        return Image.open(os.path.join(base_dir, fp))
    clip = os.path.join(base_dir, str(asset.get("path") or ""))
    pr = M.probe(clip)
    fr = grey_frames(clip, 0.2, size=(pr["width"] // 2, pr["height"] // 2), start=max(0.0, pr["duration"] - 0.25))
    return Image.fromarray(fr[-1])


# ------------------------------------------------------------ posts ---
def finish_posts(posts_path: str, manifest_path: str, out_dir: str | None = None,
                 book_dir: str | None = None, only_from: str | None = None) -> dict:
    """For every video post: cut, hook, ending. Updates each post's asset_path to its own cut,
    or marks it needs_revision with the reason. Returns a summary."""
    with open(posts_path, encoding="utf-8") as f:
        doc = json.load(f)
    with open(manifest_path, encoding="utf-8") as f:
        man = json.load(f)
    if not isinstance(man, dict) or not isinstance(man.get("assets"), list):
        raise FinishError("manifest has no assets list")
    base = os.path.dirname(os.path.abspath(manifest_path))
    book_dir = book_dir or os.path.dirname(base)
    out_dir = out_dir or os.path.join(base, "video", "cuts")
    os.makedirs(out_dir, exist_ok=True)
    posts = doc.get("posts") if isinstance(doc, dict) else doc
    assets = {a.get("variant_id"): a for a in man["assets"] if isinstance(a, dict)}
    cover = find_cover(book_dir)
    done, sent_back, not_cut, resounded, resound_log = [], [], [], set(), []
    for p in posts if isinstance(posts, list) else []:
        a = assets.get(p.get("asset_variant_id"))
        if not a or not str(a.get("type", "")).startswith("video_"):
            continue
        if p.get("finish") or p.get("status") in ("withdrawn", "blocked"):
            continue                                  # already cut, or not going out
        if only_from and (str(p.get("date") or "") < only_from or not BP.look_ok(a)):
            continue      # AK-139 (go-live's retry): a day that has passed, or an old-look clip go-live re-plans
        plat = p.get("platform")
        hook = (p.get("copy") or {}).get("on_screen_text") or p.get("hook")
        name = re.sub(r"[^a-z0-9]+", "-", str(p.get("post_id", "post")).lower()).strip("-")[-60:] + ".mp4"
        clip = os.path.join(base, a["path"])
        why = VS.needs_resound(clip) if os.path.isfile(clip) and clip not in resounded else ""
        if why and len(resounded) >= RESOUND_PER_RUN:
            # stays uncut this run (never cut with the old sound); the next go-live run re-sounds it
            resound_log.append({"clip": a["path"], "why": why, "now": "next run", "status": "waiting"})
            continue
        if why:              # AK-109: a clip made before the Sound Director (e.g. the retired piano)
            resounded.add(clip)
            side = VS.resound(clip, a["type"], context={"platforms": a.get("platforms") or [plat]})
            resound_log.append({"clip": a["path"], "why": why, "now": (side.get("sound_recipe") or {}).get("key"),
                                "status": side["status"]})
        try:
            info = finish_clip(clip, os.path.join(out_dir, name), plat, hook,
                               finished_page_for(a, base, []), cover, kind=a.get("type"))
            p["base_asset_path"] = a["path"]
            p["asset_path"] = os.path.relpath(info["path"], base)
            p["finish"] = {k: v for k, v in info.items() if k != "path"}
            done.append(p.get("post_id"))
        except FinishError as e:
            # AK-102: never posted as it is. Withdrawn, so go-live's re-plan (replan_formats) fills
            # the day with another asset; the factory path simply doesn't post it.
            p.update(status="withdrawn", withdrawn_by="AK-102", withdrawn_why=f"video cut failed: {e}")
            p.setdefault("checks", {})["finish"] = str(e)
            sent_back.append({"post_id": p.get("post_id"), "why": str(e)})
        except Exception as e:  # noqa: BLE001 - AK-139: one unreadable clip must not leave every post uncut
            # not the clip's fault as far as we know (e.g. a file this account can't read): left uncut
            # and NOT withdrawn; the next go-live run tries again (cut_missing)
            p.setdefault("checks", {})["finish_error"] = f"{type(e).__name__}: {str(e)[:200]}"
            not_cut.append({"post_id": p.get("post_id"), "why": f"{type(e).__name__}: {str(e)[:200]}"})
    tmp = posts_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(doc, f, indent=1, ensure_ascii=False)
    os.replace(tmp, posts_path)
    return {"finished": len(done), "sent_back": sent_back, "not_cut": not_cut, "cover": os.path.basename(cover),
            "resounded": resound_log}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--posts", required=True)
    ap.add_argument("--manifest", required=True)
    ap.add_argument("--out-dir", default=None)
    ap.add_argument("--from", dest="only_from", default=None, help="only posts dated on/after YYYY-MM-DD")
    a = ap.parse_args(argv)
    try:
        r = finish_posts(a.posts, a.manifest, a.out_dir, only_from=a.only_from)
    except (FinishError, OSError, ValueError) as e:
        print(f"FAILED: {e}")
        return 2
    print(f"video cuts: {r['finished']} finished, {len(r['sent_back'])} sent back; cover {r['cover']}")
    for s in r["sent_back"]:
        print("  sent back:", s["post_id"], "-", s["why"])
    for s in r.get("not_cut") or []:
        print("  not cut (tried again next run):", s["post_id"], "-", s["why"])
    for s in r.get("resounded") or []:
        print("  re-sounded:", s["clip"], "-", s["why"], "->", s["now"], s["status"])
    return 3 if r["sent_back"] else 0


if __name__ == "__main__":
    sys.exit(main())
