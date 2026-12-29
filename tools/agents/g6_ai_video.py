#!/usr/bin/env python3
"""G6 AI-hands video test (AK-72 slice S5): Kling on fal.ai, first frame and last frame are ours.

What it is
  A small, capped TEST of whether AI video can show believable hands colouring our own page.
  The model is given two pictures we make ourselves: our real blank page on the table (first
  frame) and the same page coloured (last frame). It invents only the motion in between. Every
  clip then ends on a hard cut to the real coloured page, so what the AI drew in the middle is
  never the last thing shown as "the book".

Money (the owner said yes to at most CAD 25, one time, 13 Nov 2026)
  * fal.ai is prepaid: it can only spend the credit she loaded.
  * On top of that, this tool keeps its own ledger (data/g6/ai_video_spend.jsonl) and refuses any
    clip that would take the total over the ceiling. A clip is counted from the moment it is
    submitted, so a crash can never hide a charge.
  * `plan` (the default) prints the cost of every clip and sends nothing. Only `run --yes` spends.

Honesty
  * Every asset is marked ai_label_needed, and its suggested words say "AI-animated". The
    feels-human gate blocks an AI clip whose words don't say so.
  * Clips go into out/<book>/marketing/ai_test/, never into the live manifest. They are posted
    only after the owner has looked at them and they pass the reviewer.

Research and choices: docs/research/ak-72-marketing-rethink.md (2f and "S5").
Price and API facts read on fal.ai on 2026-11-13: Kling O1 first-frame-last-frame, US$0.112 per
second, durations 5 or 10 s, commercial use allowed.

  python tools/agents/g6_ai_video.py plan --manifest out/<book>/marketing/manifest.json [--n 8]
  python tools/agents/g6_ai_video.py run  --manifest ... --n 8 --yes
  python tools/agents/g6_ai_video.py status
"""
from __future__ import annotations

import argparse
import base64
import datetime as dt
import io
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request

AGENTS = os.path.dirname(os.path.abspath(__file__))
TOOLS = os.path.dirname(AGENTS)
REPO = os.path.dirname(TOOLS)
sys.path.insert(0, TOOLS)
sys.path.insert(0, AGENTS)

MODEL = "fal-ai/kling-video/o1/image-to-video"
USD_PER_S = 0.112                 # fal.ai model page, read 2026-11-13
DURATIONS = (5, 10)
CEILING_CAD = 25.0                # the owner's yes, 13 Nov 2026: one time, never more
USD_TO_CAD = 1.39                 # used only for the estimate; the ledger records what fal charged in USD
QUEUE = "https://queue.fal.run/"
# Plain names for marketing_assets.FILL_PALETTE (= brand_palette.MARKER, in the same order): the pencil in the
# prompt. Built from the palette itself so the two can't drift apart: AK-102 moved the fills to 12 marker shades
# while this list still held the 10 old pastel names, so any page whose "left" colour was the 11th or 12th crashed.
import brand_palette as _BP  # noqa: E402
_PLAIN = {"tomato": "tomato red", "marigold": "marigold orange", "butter": "butter yellow", "leaf": "leaf green",
          "sage": "sage green", "teal": "teal", "cornflower": "cornflower blue", "plum": "plum purple",
          "berry": "berry pink", "blush": "blush pink", "terracotta": "terracotta", "chestnut": "chestnut brown"}
PALETTE_NAMES = [_PLAIN.get(n, n) for n in _BP.MARKER]


def prompt_for(colour_name: str) -> str:
    """One pencil, one colour (v2, 13 Nov). The first test used a generic prompt: the model drew a
    yellow office pencil with an eraser while six colours appeared, and coloured the whole page
    in 5 seconds, so colour showed up away from the tip. Now the page starts mostly coloured and
    the hand only finishes the areas of one colour."""
    return (f"Top-down view of a colouring book page on a wooden table. A real adult hand holds one "
            f"{colour_name} wooden colouring pencil with no eraser and calmly colours in only the areas "
            f"that are still white in @Image1, with short strokes, until the page looks like @Image2. "
            f"Colour appears only under the pencil tip. Everything already coloured stays exactly as it is. "
            f"The printed black line art never changes or moves. Natural daylight, steady camera, no text.")
LABEL = "AI-animated; the last frame is the real page from the book."


class AiVideoError(Exception):
    pass


class Refused(AiVideoError):
    """fal refused the request before any job existed (no credit, bad key, bad input: HTTP 4xx
    on the submit call). No job means nothing can have been charged."""


# ------------------------------------------------------------------ money ---
def spend_path(root: str) -> str:
    return os.path.join(root, "data", "g6", "ai_video_spend.jsonl")


def spent_usd(root: str) -> tuple[float, int]:
    """(USD committed so far, unreadable lines). An unreadable line counts as the dearest clip,
    so a damaged ledger can only make the tool stricter, never looser."""
    rows, bad = [], 0
    try:
        with open(spend_path(root), encoding="utf-8") as f:
            for line in f:
                if not line.strip():
                    continue
                try:
                    r = json.loads(line)
                    usd = float(r["usd"])
                    if usd < 0 or usd != usd:
                        raise ValueError
                    rows.append(r)
                except (ValueError, KeyError, TypeError):
                    bad += 1
    except FileNotFoundError:
        pass
    # a "refused" row cancels the one "submitted" row it names: fal turned the request away
    # before a job existed, so that clip cost nothing. It can cancel one row, once, and only
    # a row that really is in the ledger.
    live = {_row_id(r): r for r in rows if r.get("status") == "submitted"}
    cancelled = set()
    for r in rows:
        if r.get("status") == "refused" and r.get("cancels") in live:
            cancelled.add(r["cancels"])
    total = sum(float(r["usd"]) for r in rows
                if not (r.get("status") == "submitted" and _row_id(r) in cancelled))
    total += bad * max(DURATIONS) * USD_PER_S
    return round(total, 4), bad


def _row_id(r: dict) -> str:
    return str(r.get("id") or f"{r.get('at')}|{r.get('design')}")


def cost_usd(seconds: int) -> float:
    return round(seconds * USD_PER_S, 4)


def budget(root: str, seconds: int, n: int, ceiling_cad: float = CEILING_CAD) -> dict:
    spent, bad = spent_usd(root)
    ceiling_usd = round(min(ceiling_cad, CEILING_CAD) / USD_TO_CAD, 2)      # the ceiling can be lowered, never raised
    each = cost_usd(seconds)
    room = max(0, int((ceiling_usd - spent + 1e-9) // each)) if each > 0 else 0
    return {"spent_usd": spent, "ceiling_usd": ceiling_usd, "ceiling_cad": min(ceiling_cad, CEILING_CAD),
            "each_usd": each, "each_cad": round(each * USD_TO_CAD, 2), "asked": n, "allowed": min(n, room),
            "would_total_usd": round(spent + min(n, room) * each, 2),
            "would_total_cad": round((spent + min(n, room) * each) * USD_TO_CAD, 2), "ledger_bad_lines": bad}


def record(root: str, **row) -> str:
    """Append one row; returns its id."""
    p = spend_path(root)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    full = {"at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"), **row}
    full.setdefault("id", f"{full['at']}|{full.get('design')}")
    with open(p, "a", encoding="utf-8", newline="\n") as f:
        f.write(json.dumps(full) + "\n")
        f.flush()
        os.fsync(f.fileno())
    return full["id"]


# ----------------------------------------------------------------- frames ---
def frames(design_path: str, seed: int, size=(1080, 1920)):
    """(first, last, colour_name) : our page on the table with every colour done except one, the
    same page fully coloured, and the name of the colour left for the hand to do.
    Both pictures are made by our own code from the book's real art; the AI gets nothing else."""
    import numpy as np
    from PIL import Image
    from scipy import ndimage
    import marketing_assets as M
    import g6_paper_video as P
    W, H = size
    rng = np.random.default_rng(seed)
    art = M.load_art(design_path)
    pw, ph = M.contain_size(*art.size, int(W * 0.86), int(H * 0.8))
    px, py = (W - pw) // 2, (H - ph) // 2
    scene = P.table(H, W, rng)
    sh = np.zeros((H, W), np.float32)
    sh[py + 8:py + ph + 14, px + 6:px + pw + 12] = 1.0
    scene *= (1.0 - 0.42 * ndimage.gaussian_filter(sh, 14))[..., None]
    plan = M.ColourPlan(art, (pw, ph), seed, 5.0)
    cov = P.coverage(plan, rng)
    pigment = 1.0 - plan.colour_of[plan.comp] / 255.0
    paper = (P.paper_texture(ph, pw, rng) * np.clip(plan.line[..., 0] * 0.9 + 0.1, 0, 1))[..., None] * P.PAPER
    # the colour left for the hand: the one covering 6-25% of the coloured area, nearest 12%
    # (enough to see, little enough to finish in 5 seconds); else the largest
    pal = np.array(M.FILL_PALETTE, np.float32)
    idx = np.argmin(((plan.colour_of[:, None, :] - pal[None]) ** 2).sum(-1), 1)      # region -> palette index
    region_px = np.bincount(plan.comp[plan.comp > 0].ravel(), minlength=len(idx))
    share = np.array([region_px[idx == c].sum() for c in range(len(pal))], np.float64)
    share[np.unique(idx[0:1])] -= region_px[0]                                         # region 0 is not a fill
    share = share / max(1.0, share.sum())
    ok = [c for c in range(len(pal)) if 0.06 <= share[c] <= 0.25]
    left = min(ok, key=lambda c: abs(share[c] - 0.12)) if ok else int(np.argmax(share))
    keep = (idx[plan.comp] != left) | (plan.comp <= 0)
    out = []
    for mask in (keep, np.ones_like(keep)):
        fr = scene.copy()
        fr[py:py + ph, px:px + pw] = paper * (1.0 - (cov * mask)[..., None] * pigment)
        out.append(Image.fromarray(np.clip(fr, 0, 255).astype(np.uint8)))
    return out[0], out[1], PALETTE_NAMES[left]


def data_uri(im) -> str:
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=88)
    return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode("ascii")


# -------------------------------------------------------------------- fal ---
def http_json(method: str, url: str, key: str, body: dict | None = None, timeout: int = 60) -> dict:
    """One call to fal. The key is only ever put in the header; it is never logged or returned."""
    req = urllib.request.Request(url, method=method,
                                 data=None if body is None else json.dumps(body).encode("utf-8"),
                                 headers={"Authorization": f"Key {key}", "Content-Type": "application/json",
                                          "User-Agent": "kdp-ai-video-test"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:300].replace(key, "[key]")
        err = AiVideoError(f"fal answered {e.code}: {detail}")
        err.code = e.code
        raise err from None
    except (urllib.error.URLError, TimeoutError, ValueError) as e:
        raise AiVideoError(f"could not reach fal ({type(e).__name__})") from None


def generate(key: str, first, last, seconds: int, call=http_json, sleep=time.sleep,
             max_wait_s: int = 900, prompt: str | None = None) -> str:
    """Submit one clip and wait for it. -> the video URL. Raises AiVideoError."""
    try:
        sub = call("POST", QUEUE + MODEL, key, {"prompt": prompt or prompt_for("coloured"),
                                                "start_image_url": data_uri(first),
                                                "end_image_url": data_uri(last), "duration": str(seconds)})
    except AiVideoError as e:
        if 400 <= int(getattr(e, "code", 0) or 0) < 500:      # turned away at the door: no job, no charge
            raise Refused(str(e)) from None
        raise
    status_url, result_url = sub.get("status_url"), sub.get("response_url")
    if not (isinstance(status_url, str) and isinstance(result_url, str)
            and status_url.startswith(QUEUE) and result_url.startswith(QUEUE)):
        raise AiVideoError("fal did not return status and result addresses on its own queue")
    waited = 0
    while True:
        st = call("GET", status_url, key).get("status")
        if st == "COMPLETED":
            break
        if st not in ("IN_QUEUE", "IN_PROGRESS"):
            raise AiVideoError(f"fal job ended as {st!r}")
        if waited >= max_wait_s:
            raise AiVideoError(f"fal job still not finished after {max_wait_s} s")
        sleep(10)
        waited += 10
    url = ((call("GET", result_url, key).get("video") or {}).get("url"))
    if not (isinstance(url, str) and url.startswith("https://") and ".fal.media/" in url.split("?")[0]):
        raise AiVideoError("fal returned no video address on its own media host")
    return url


def _curl(url: str, limit: int) -> bytes:
    """Second way to fetch the file: the system's curl, which uses Windows' own certificate store.
    Certificate checking stays ON in both ways; it is never switched off."""
    import shutil
    exe = shutil.which("curl") or shutil.which("curl.exe")
    if not exe:
        raise AiVideoError("the video could not be downloaded (certificate check failed and curl is not installed)")
    r = subprocess.run([exe, "-fsSL", "--proto", "=https", "--max-filesize", str(limit), "--max-time", "180", url],
                       capture_output=True)
    if r.returncode:
        raise AiVideoError(f"the video could not be downloaded (curl exit {r.returncode})")
    return r.stdout


def download(url: str, path: str, opener=urllib.request.urlopen, limit: int = 60 * 2**20, curl=_curl) -> None:
    try:
        with opener(urllib.request.Request(url, headers={"User-Agent": "kdp-ai-video-test"}), timeout=120) as r:
            data = r.read(limit + 1)
    except (urllib.error.URLError, TimeoutError, OSError):
        # 13 Nov: this Python could not verify fal's media host certificate though the API host was fine
        data = curl(url, limit)
    if len(data) > limit or data[4:8] != b"ftyp":
        raise AiVideoError("the file fal returned is not an MP4 video (or is far too large)")
    with open(path, "wb") as f:
        f.write(data)


def finish(raw: str, last, out: str, hold_s: float = 1.4) -> None:
    """Make the clip 9:16 1080x1920 and end it on a hard cut to OUR real coloured page."""
    import shutil
    ff = shutil.which("ffmpeg") or "ffmpeg"
    still = out[:-4] + "_real_page.jpg"
    last.save(still, quality=92)
    vf = ("[0:v]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,fps=30,setsar=1[a];"
          f"[1:v]scale=1080:1920,fps=30,setsar=1[b];[a][b]concat=n=2:v=1:a=0[v]")
    r = subprocess.run([ff, "-nostdin", "-v", "error", "-y", "-i", raw, "-loop", "1", "-t", f"{hold_s}", "-i", still,
                        "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo", "-filter_complex", vf,
                        "-map", "[v]", "-map", "2:a", "-shortest", "-c:v", "libx264", "-crf", "19",
                        "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "96k", "-movflags", "+faststart", out],
                       capture_output=True, text=True)
    if r.returncode:
        raise AiVideoError(f"ffmpeg could not finish the clip: {r.stderr.strip()[-200:]}")


# ---------------------------------------------------------------- promote ---
GOOD = ("good",)          # review verdicts allowed into the live manifest


def promote(manifest_path: str, verdicts=GOOD) -> tuple[int, list[str]]:
    """Move reviewed test clips into the book's live manifest (AK-72 S5; the owner said "use them",
    13 Nov 2026). Only clips whose review verdict is in `verdicts`. Each gets sound, a cover
    picture and every field the Coordinator requires, and keeps ai_label_needed so the writer
    labels it and the reviewer checks the label. Appends only; a clip is never promoted twice.
    -> (how many were added, notes)."""
    import hashlib
    import shutil
    from PIL import Image
    import marketing_assets as M
    import video_sound as VS
    import g6_copy_common as C
    base = os.path.dirname(os.path.abspath(manifest_path))
    live, err = C.load_json(manifest_path, "manifest")
    if err or not isinstance(live, dict) or not isinstance(live.get("assets"), list):
        raise AiVideoError(err or "manifest has no assets list")
    test, err = C.load_json(os.path.join(base, "ai_test", "manifest.json"), "ai test manifest")
    if err or not isinstance(test, dict) or not isinstance(test.get("assets"), list):
        raise AiVideoError(err or "there are no test clips to promote")
    book = live.get("book") if isinstance(live.get("book"), dict) else {}
    slug = book.get("slug", "book")
    have = {a.get("promoted_from") for a in live["assets"] if isinstance(a, dict)}
    ff = shutil.which("ffmpeg") or "ffmpeg"
    added, notes = 0, []
    for a in test["assets"]:
        if not isinstance(a, dict) or not isinstance(a.get("path"), str):
            continue
        verdict = (a.get("review") or {}).get("verdict") if isinstance(a.get("review"), dict) else None
        if verdict not in verdicts:
            notes.append(f"left out ({verdict or 'not reviewed'}): {a['path']}")
            continue
        if a["path"] in have:
            notes.append(f"already in the book: {a['path']}")
            continue
        src = os.path.join(base, "ai_test", a["path"])
        if not os.path.isfile(src):
            notes.append(f"file missing, left out: {a['path']}")
            continue
        did = (a.get("design_ids") or ["page"])[0]
        n = sum(1 for x in live["assets"] if isinstance(x, dict) and x.get("type") == "video_ai_hands") + 1
        rel = os.path.join("video", f"ai_hands_{n:02d}_{str(did)[:40]}.mp4")
        dst = os.path.join(base, rel)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copyfile(src, dst)
        side = VS.apply_sound(dst, "video_ai_hands")
        cover = dst[:-4] + "_cover.jpg"
        try:
            at = max(0.0, min(2.5, float(M.probe(dst)["duration"]) * 0.4))     # a frame with the hand in it
        except Exception:  # noqa: BLE001
            at = 0.0
        r = subprocess.run([ff, "-nostdin", "-v", "error", "-y", "-ss", f"{at:.2f}", "-i", dst, "-frames:v", "1", cover],
                           capture_output=True, text=True)
        if r.returncode or not os.path.isfile(cover):
            os.remove(dst)
            notes.append(f"cover could not be made, left out: {a['path']}")
            continue
        pr = M.probe(dst)
        with open(dst, "rb") as fh:
            h = hashlib.sha1(fh.read()).hexdigest()[:8]
        live["assets"].append({
            "path": rel, "type": "video_ai_hands", "template": "ai_hands",
            "platforms": ["tiktok", "instagram_reels", "youtube_shorts", "pinterest"],
            "width": pr["width"], "height": pr["height"], "duration_s": pr["duration"], "has_audio": pr["has_audio"],
            "codec": pr["codec"], "pix_fmt": pr["pix_fmt"], "fps": 30, "cover": rel[:-4] + "_cover.jpg",
            "design_ids": [did], "variant_id": f"{slug}:video_ai_hands:ai_hands:{did}:{h}",
            "dedupe_group": f"{slug}:{did}", "visual_dhash": f"{M.dhash(Image.open(cover)):016x}",
            "suggested_title": a.get("suggested_title"), "alt_text": a.get("alt_text"),
            "provenance": a.get("provenance"), "ai_label_needed": True, "ai_label_text": LABEL,
            "promoted_from": a["path"], "review": a.get("review"), "sound": VS.summary(side),
        })
        added += 1
        notes.append(f"added: {rel} (sound {side['status']})")
    if added:
        C.atomic_write_json(manifest_path, live)
    return added, notes


# -------------------------------------------------------------------- CLI ---
def load_key(root: str) -> str | None:
    """FAL_KEY from .env. The value is returned to the caller only; never printed."""
    try:
        with open(os.path.join(root, ".env"), encoding="utf-8", errors="replace") as f:
            for line in f:
                if line.strip().startswith("FAL_KEY="):
                    v = line.split("=", 1)[1].strip().strip('"').strip("'")
                    return v or None
    except OSError:
        pass
    return None


def pick(manifest: dict, n: int) -> list[str]:
    sel = manifest.get("selection") if isinstance(manifest.get("selection"), dict) else {}
    cands = sorted((c for c in (sel.get("candidates") or []) if isinstance(c, dict) and c.get("design_id")),
                   key=lambda c: (not c.get("selected"), -float(c.get("score", 0) or 0)))
    ids = [c["design_id"] for c in cands]
    return [ids[i % len(ids)] for i in range(n)] if ids else []


def main(argv=None, call=http_json, opener=urllib.request.urlopen, sleep=time.sleep) -> int:
    import g6_copy_common as C
    import g6_hands_video as H
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("cmd", choices=["plan", "run", "status", "promote"])
    ap.add_argument("--manifest")
    ap.add_argument("--art-dir", default=None)
    ap.add_argument("--root", default=REPO)
    ap.add_argument("--n", type=int, default=8)
    ap.add_argument("--seconds", type=int, default=5, choices=DURATIONS)
    ap.add_argument("--ceiling-cad", type=float, default=CEILING_CAD, help="may be lowered, never raised above 25")
    ap.add_argument("--yes", action="store_true", help="really spend (run only)")
    ap.add_argument("--seed", type=int, default=31)
    ap.add_argument("--skip", type=int, default=0, help="skip this many pages from the top of the list")
    a = ap.parse_args(argv)
    if a.cmd == "promote":      # costs nothing: it only moves clips that already exist
        if not a.manifest:
            print("FAILED: --manifest is required")
            return 2
        try:
            added, notes = promote(a.manifest)
        except AiVideoError as e:
            print("FAILED:", e)
            return 2
        for line in notes:
            print(" ", line)
        print(f"{added} AI-hands clip(s) added to the book's videos")
        return 0
    if a.n < 1 or a.n > 20 or not (0 < a.ceiling_cad):
        print("FAILED: --n must be 1 to 20 and --ceiling-cad above 0")
        return 2
    b = budget(a.root, a.seconds, a.n, a.ceiling_cad)
    print(f"Each {a.seconds}-second clip costs US${b['each_usd']:.2f} (about CAD {b['each_cad']:.2f}).")
    print(f"Spent so far: US${b['spent_usd']:.2f}. Ceiling: CAD {b['ceiling_cad']:.2f} (US${b['ceiling_usd']:.2f}).")
    print(f"Asked for {b['asked']} clip(s); the ceiling allows {b['allowed']}. "
          f"Total after them: US${b['would_total_usd']:.2f} (about CAD {b['would_total_cad']:.2f}).")
    if b["ledger_bad_lines"]:
        print(f"note: {b['ledger_bad_lines']} unreadable line(s) in the spend ledger were counted at the dearest price")
    if a.cmd == "status":
        return 0
    if not a.manifest:
        print("FAILED: --manifest is required")
        return 2
    manifest, err = C.load_json(a.manifest, "manifest")
    if err or not isinstance(manifest, dict):
        print("FAILED:", err or "manifest is not a JSON object")
        return 2
    base = os.path.dirname(os.path.abspath(a.manifest))
    book = manifest.get("book") if isinstance(manifest.get("book"), dict) else {}
    designs = pick(manifest, b["allowed"] + max(0, a.skip))[max(0, a.skip):]
    for i, d in enumerate(designs, 1):
        print(f"  clip {i}: {d}  US${b['each_usd']:.2f}")
    if a.cmd == "plan" or not a.yes:
        print("Nothing was sent and nothing was spent. To make them: run ... --yes")
        return 0
    if not designs:
        print("Nothing to make: the ceiling is reached or the manifest lists no pages.")
        return 3 if b["allowed"] == 0 else 0
    key = load_key(a.root)
    if not key:
        print("FAILED: FAL_KEY is not in .env yet (the owner adds it; see her card)")
        return 2
    out_dir = os.path.join(base, "ai_test")
    os.makedirs(out_dir, exist_ok=True)
    tpath = os.path.join(out_dir, "manifest.json")
    test = C.load_json(tpath, "ai test manifest")[0] if os.path.exists(tpath) else None
    if not isinstance(test, dict) or not isinstance(test.get("assets"), list):
        test = {"book": book, "note": "AK-72 AI-hands test clips. Not for posting until the owner has seen them.",
                "assets": []}
    art_dirs = [x for x in (a.art_dir, book.get("art_dir"), os.path.join(os.path.dirname(base), "final-art")) if x]
    made = failed = 0
    title = str(book.get("title") or "our coloring book")
    for i, did in enumerate(designs):
        if budget(a.root, a.seconds, 1, a.ceiling_cad)["allowed"] < 1:      # re-checked before EVERY clip
            print("Stopped: the next clip would go over the ceiling.")
            break
        path = next((p for p in (H.find_art(x, did) for x in art_dirs) if p), None)
        if not path:
            print("skipped, art not found:", did)
            failed += 1
            continue
        k = len(test["assets"]) + 1
        rel = f"ai_hands_{k:02d}_{did[:40]}.mp4"
        try:
            first, last, colour = frames(path, a.seed + i)
        except Exception as e:  # noqa: BLE001
            print(f"skipped, frames could not be made for {did}: {type(e).__name__}")
            failed += 1
            continue
        # count the money BEFORE sending: if anything dies after this line the ledger already has it
        rid = record(a.root, usd=b["each_usd"], seconds=a.seconds, model=MODEL, design=did, status="submitted")
        try:
            url = generate(key, first, last, a.seconds, call=call, sleep=sleep, prompt=prompt_for(colour))
            # keep the address the moment we have it: a paid clip must never be lost to a later failure
            record(a.root, usd=0.0, design=did, status="generated", video_url=url, of=rid)
            raw = os.path.join(out_dir, rel[:-4] + ".raw.mp4")
            download(url, raw, opener)
            finish(raw, last, os.path.join(out_dir, rel))
            os.remove(raw)
        except Refused as e:
            record(a.root, usd=0.0, design=did, status="refused", cancels=rid, why=str(e)[:200])
            print(f"clip {i + 1} REFUSED by fal before it started (not charged, not counted): {e}")
            failed += 1
            break                       # the same refusal would meet every other clip
        except Exception as e:  # noqa: BLE001 - anything after submit: keep it counted, keep going
            if not isinstance(e, AiVideoError):
                e = AiVideoError(f"{type(e).__name__}: {e}"[:200].replace(key, "[key]"))
            # fal bills only successful outputs, but we can't prove a failed job was free, so the
            # charge stays counted. The ceiling may then stop one clip early; it never lets one too many.
            record(a.root, usd=0.0, design=did, status="failed", why=str(e)[:200])
            print(f"clip {i + 1} FAILED: {e}")
            failed += 1
            continue
        test["assets"].append({
            "path": rel, "type": "video_ai_hands", "template": "ai_hands", "design_ids": [did],
            "platforms": ["tiktok", "instagram_reels", "youtube_shorts", "pinterest"],
            "duration_s": a.seconds + 1.4, "ai_label_needed": True, "ai_label_text": LABEL,
            "suggested_title": f"Color with me (AI-animated) | {title}",
            "alt_text": f"AI-animated clip of a hand colouring a page from '{title}', ending on the real page.",
            "provenance": f"AI-generated motion ({MODEL} on fal.ai) between two frames made from the book's "
                          "real page; the final held frame is the real page. Must carry an AI label.",
            "cost_usd": b["each_usd"], "setup": f"v2: one colour left for the hand ({colour})", "review": {"hands": None, "lines": None, "pencil_sync": None,
                                                  "end_frame": None, "note": "score each 0-2 after watching"},
        })
        C.atomic_write_json(tpath, test)
        made += 1
        print(f"clip {i + 1} made: {rel}")
    spent, _ = spent_usd(a.root)
    print(f"{made} made, {failed} failed. Counted so far: US${spent:.2f} (about CAD {spent * USD_TO_CAD:.2f}).")
    return 0 if made else 2


if __name__ == "__main__":
    sys.exit(main())
