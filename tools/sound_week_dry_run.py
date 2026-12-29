#!/usr/bin/env python3
"""AK-109: re-sound the coming week's video clips for the live books, on COPIES, and write the
evidence a reviewer who cannot listen can check: each clip's recipe, choice reason and
measurements, plus spectrogram images (FFmpeg showspectrumpic).

Nothing in out/ is changed: clips are copied to --out first, and the sound history used for
"never the same bed twice in a week" is a file in --out.

    python tools/sound_week_dry_run.py --root <repo> --out <dir> --from 2026-11-18 [--days 7]
           [--cuts 4] [--spectrograms 3] [--evidence docs/research/evidence/x.txt]
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import shutil
import subprocess
import sys
import time

TOOLS = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, TOOLS)
sys.path.insert(0, os.path.join(TOOLS, "agents"))
import video_sound as VS  # noqa: E402


def week_clips(root: str, start: str, days: int) -> list[dict]:
    end = (dt.date.fromisoformat(start) + dt.timedelta(days=days - 1)).isoformat()
    out = []
    for book in sorted(os.listdir(os.path.join(root, "out"))):
        mdir = os.path.join(root, "out", book, "marketing")
        try:
            with open(os.path.join(mdir, "manifest.json"), encoding="utf-8") as f:
                man = json.load(f)
            with open(os.path.join(mdir, "posts", "posts.json"), encoding="utf-8") as f:
                doc = json.load(f)
        except (OSError, ValueError):
            continue
        assets = {a.get("variant_id"): a for a in man.get("assets", []) if isinstance(a, dict)}
        posts = doc.get("posts") if isinstance(doc, dict) else doc
        seen = {}
        for p in sorted(posts or [], key=lambda p: str(p.get("date"))):
            a = assets.get(p.get("asset_variant_id"))
            if (not a or not str(a.get("type", "")).startswith("video_") or p.get("status") == "withdrawn"
                    or not start <= str(p.get("date")) <= end):
                continue
            c = seen.setdefault(a["path"], {"book": book, "mdir": mdir, "asset": a, "posts": [], "first": p["date"]})
            c["posts"].append({"date": p["date"], "platform": p.get("platform"), "post_id": p.get("post_id"),
                               "hook": (p.get("copy") or {}).get("on_screen_text") or p.get("hook"),
                               "angle": p.get("angle")})
        out += seen.values()
    return sorted(out, key=lambda c: (c["first"], c["book"], c["asset"]["path"]))


def spectrogram(video: str, png: str, title: str) -> None:
    subprocess.run([VS.FFMPEG, "-nostdin", "-v", "error", "-y", "-i", video, "-lavfi",
                    "showspectrumpic=s=1000x400:legend=1:scale=log:fscale=lin:stop=12000,"
                    f"drawtext=text='{title}':x=10:y=4:fontsize=16:fontcolor=white", png],
                   check=False, capture_output=True)
    if not os.path.exists(png):        # drawtext needs a font; fall back to the plain picture
        subprocess.run([VS.FFMPEG, "-nostdin", "-v", "error", "-y", "-i", video, "-lavfi",
                        "showspectrumpic=s=1000x400:legend=1:scale=log:fscale=lin:stop=12000", png],
                       check=True, capture_output=True)


def line(c: dict, side: dict) -> str:
    m, g = side.get("measurements") or {}, side.get("gate") or {}
    b = m.get("bands") or {}
    sil = m.get("silences") or []
    tracks = ", ".join(f"{t.get('id')} ({t.get('licence')})" for t in side.get("tracks") or []) or "none"
    return (f"- {c['book']}/{c['asset']['path'].replace(chr(92), '/')} [{side.get('kind')}] "
            f"first post {c['first']}, {len(c['posts'])} posts ({', '.join(sorted({p['platform'] for p in c['posts']}))})\n"
            f"  recipe {(side.get('sound_recipe') or {}).get('key')}; status {side['status']}; gate "
            f"{'PASS' if g.get('passed') else 'FAIL: ' + '; '.join(g.get('failed') or [])}\n"
            f"  why: {(side.get('choice') or {}).get('reason')}\n"
            f"  tracks: {tracks}\n"
            f"  loudness {m.get('lufs')} LUFS, LRA {m.get('lra_lu')} LU, true peak {m.get('true_peak_db')} dBTP, "
            f"clipped {m.get('clipped_samples')}, range {m.get('dynamic_range_db')} dB, first second {m.get('first_second_db')} dB, "
            f"silences {sil or 'none'}, bands low/mid/high {b.get('low_lt_200hz')}/{b.get('mid_200_5000hz')}/"
            f"{b.get('high_gt_5000hz')}, loop {m.get('self_repeat')}, most similar this week "
            f"{next((x['value'] for x in g.get('checks') or [] if x['id'] == 'week_repeat'), None)}\n")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--root", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--from", dest="start", required=True)
    ap.add_argument("--days", type=int, default=7)
    ap.add_argument("--cuts", type=int, default=4)
    ap.add_argument("--spectrograms", type=int, default=3)
    ap.add_argument("--evidence", default=None)
    a = ap.parse_args(argv)
    os.makedirs(a.out, exist_ok=True)
    hist = os.path.join(a.out, "sound_history.jsonl")
    if os.path.exists(hist):
        os.remove(hist)
    now = dt.datetime.fromisoformat(a.start + "T09:00:00+00:00")
    clips = week_clips(a.root, a.start, a.days)
    rows, sides = [], []
    for i, c in enumerate(clips):
        src = os.path.join(c["mdir"], c["asset"]["path"].replace("\\", "/"))
        dst = os.path.join(a.out, f"{c['book']}__{os.path.basename(src)}")
        err = None
        for _ in range(4):            # a live job may hold the file for a moment
            try:
                shutil.copy(src, dst)
                err = None
                break
            except OSError as e:
                err = e
                time.sleep(5)
        if err:
            rows.append(f"- {c['book']}/{c['asset']['path']}: NOT CHECKED, could not read the live file ({err.strerror})\n")
            print(rows[-1], flush=True)
            continue
        for ext in (".strokes.npz",):
            s2 = os.path.splitext(src)[0] + ext
            if os.path.exists(s2):
                shutil.copy(s2, os.path.splitext(dst)[0] + ext)
        angle = next((p["angle"] for p in c["posts"] if p.get("angle")), None)
        side = VS.resound(dst, c["asset"]["type"], seed=1000 + i, now=now + dt.timedelta(minutes=i),
                          history_path=hist, context={"platforms": sorted({p["platform"] for p in c["posts"]}),
                                                      "angle": angle})
        c["dst"] = dst
        c["side"] = side
        sides.append(side)
        rows.append(line(c, side))
        print(rows[-1], flush=True)
    clips = [c for c in clips if c.get("side")]
    cut_rows = []
    if a.cuts:
        import g6_video_finish as F
        done = set()
        for c in clips:
            for p in c["posts"]:
                if len(done) >= a.cuts or p["platform"] in done or p["platform"] not in F.CUTS:
                    continue
                book_dir = os.path.dirname(c["mdir"])
                out = os.path.splitext(c["dst"])[0] + f"__{p['platform']}.mp4"
                try:
                    info = F.finish_clip(c["dst"], out, p["platform"], p.get("hook") or "Color with me",
                                         F.finished_page_for(c["asset"], c["mdir"], []), F.find_cover(book_dir))
                    s = VS.read_sidecar(out) or {}
                    done.add(p["platform"])
                    cut_rows.append(line(dict(c, first=p["date"], posts=[p]), s).replace("- ", "- CUT ", 1))
                except F.FinishError as e:
                    cut_rows.append(f"- CUT {os.path.basename(out)}: sent back: {e}\n")
                print(cut_rows[-1], flush=True)
    pngs = []
    picks = []
    for want in ("asmr_only", "bed:"):           # show both recipes, then any other
        picks += [k for k, s in enumerate(sides) if (s.get("sound_recipe") or {}).get("key", "").startswith(want)][:2]
    for k in list(dict.fromkeys(picks))[: a.spectrograms]:
        c, s = clips[k], sides[k]
        png = os.path.splitext(c["dst"])[0] + ".spectrogram.png"
        spectrogram(c["dst"], png, f"{c['book']} {s.get('kind')} {(s.get('sound_recipe') or {}).get('key')}")
        pngs.append(png)
    beds = [s["sound_recipe"]["bed"] for s in sides if (s.get("sound_recipe") or {}).get("bed")]
    lib, _ = VS.load_library()
    head = (f"AK-109 dry run: the week {a.start} +{a.days - 1} days, re-sounded on copies "
            f"({dt.datetime.now(dt.timezone.utc):%Y-%m-%d %H:%M} UTC, code tools/video_sound.py + tools/stroke_sound.py)\n"
            f"Library: {len(VS.beds(lib))} measured music beds usable; keyboard test clip retired.\n"
            f"{len(sides)} clips: {sum(1 for s in sides if s['gate']['passed'])} pass the gate, "
            f"{sum(1 for s in sides if not s['gate']['passed'])} held; recipes "
            f"{dict((k, sum(1 for s in sides if (s.get('sound_recipe') or {}).get('key') == k)) for k in sorted({(s.get('sound_recipe') or {}).get('key') for s in sides}))}; "
            f"beds used {beds} (repeats: {len(beds) - len(set(beds))}).\n"
            f"Spectrograms: {', '.join(os.path.basename(p) for p in pngs)}\n\n")
    text = head + "Base clips (each is the source of that clip's platform cuts):\n" + "".join(rows) + \
        ("\nPlatform cuts (end card's last 1.8 s exempt from dead air):\n" + "".join(cut_rows) if cut_rows else "")
    if a.evidence:
        os.makedirs(os.path.dirname(os.path.abspath(a.evidence)), exist_ok=True)
        with open(a.evidence, "w", encoding="utf-8") as f:
            f.write(text)
        for p in pngs:
            shutil.copy(p, os.path.join(os.path.dirname(os.path.abspath(a.evidence)), os.path.basename(p)))
    print(head)
    return 0 if all(s["gate"]["passed"] for s in sides) else 1


if __name__ == "__main__":
    sys.exit(main())
