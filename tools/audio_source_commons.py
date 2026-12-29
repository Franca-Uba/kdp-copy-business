#!/usr/bin/env python3
"""AK-109: source music beds from Wikimedia Commons (CC0 only), measured, never judged by ear.

Why Commons: it is the one music source an agent may fetch from within its terms (open API,
files under free licences; docs/research/g6_sound.md). Freesound's API terms and Pixabay's terms
forbid automated or systematic download, so they are never used here.

For each candidate file:
  1. The licence is read from the file's own page through the API (`extmetadata` LicenseShortName
     must be CC0, AttributionRequired false) and the page must be in Category:CC-Zero and not in a
     "License review needed", deletion or "no permission" category.
  2. Titles that say what the file is not (test, tuning, chord demo, sample, word pronunciations,
     tense or dark moods that don't suit a cosy colouring video) are skipped before download.
  3. The file is downloaded once (politely: one request at a time, a pause between them, the
     server's Retry-After obeyed), its SHA-1 checked against the one Commons publishes.
  4. A 60 s excerpt is measured (video_sound.bed_measure) and refused if it has a long silence,
     clips, is one sustained sound, has a narrow single-instrument spectrum or swings loud/quiet.
  5. Accepted excerpts are stored as Ogg Vorbis 48 kHz stereo with a library.json entry: licence
     page URL, author, source SHA-1, our SHA-256, date, measurements and a measured mood tag.

    python tools/audio_source_commons.py --want 12 [--dry-run] [--report out.json]

Fewer than 6 good beds -> the Sound Director simply plays ASMR-only more often; no padding.
"""
from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import hashlib

TOOLS = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, TOOLS)
import video_sound as VS  # noqa: E402
import safe_tmp as ST  # noqa: E402  AK-130

API = "https://commons.wikimedia.org/w/api.php"
UA = "KettleCrayonSoundSourcing/1.0 (one-off CC0 music sourcing; https://commons.wikimedia.org/wiki/Commons:API)"
PAUSE_S = 3.0
SEARCHES = ["lofi", "chill", "calm", "relax", "soft", "gentle", "acoustic guitar", "ukulele", "music box",
            "cozy", "peaceful", "jazz", "Komiku", "Jorge Mario Zuleta", "Frederic Lardon", "John Bartmann",
            "Chill Beat", "lullaby"]
SKIP_TITLE = re.compile(
    r"test|tuning|chord|scale|sample|demo|LL-Q|^File:En-|pronunciation|drum roll|anthem|himno|"
    r"action|fight|evil|anxiety|shock|chas|ghost|monster|nervous|bad guys|sexy|horror|dark|war|"
    r"metal|techno|chirp|LRAD|kitchen|field recording|ambien(t|ce) sounds?|slot|judi|noise|"
    r"cochlear|pedal steel|tension|bullies|grotesque|breakdown|obscur|inconvenient|truth|point of no return|"
    r"intro|introduction|wait|alien|drug|dystopi|impact|suspense|foul|disorient|endgame|factory|static|"
    r"subway|enigmatic|broken|\.mid$", re.I)
BAD_CATS = re.compile(r"license review needed|deletion|no permission|copyright violation|unknown as of|"
                      r"no source|disputed", re.I)
MIN_S, MAX_S = 45.0, 480.0
EXCERPT_S = 60.0
MAX_BYTES = 40_000_000


class Polite:
    """One request at a time with a pause; obeys Retry-After on 429/503."""

    def __init__(self, pause: float = PAUSE_S, opener=None):
        self.pause, self.last = pause, 0.0
        self.open = opener or (lambda req, timeout: urllib.request.urlopen(req, timeout=timeout))

    def get(self, url: str, timeout: int = 60) -> bytes:
        for attempt in range(4):
            wait = self.pause - (time.time() - self.last)
            if wait > 0:
                time.sleep(wait)
            self.last = time.time()
            try:
                with self.open(urllib.request.Request(url, headers={"User-Agent": UA}), timeout) as r:
                    return r.read()
            except urllib.error.HTTPError as e:
                if e.code in (429, 503) and attempt < 3:
                    ra = e.headers.get("Retry-After") if e.headers else None
                    time.sleep(min(120.0, float(ra) if ra and ra.isdigit() else 20.0 * (attempt + 1)))
                    continue
                raise
        raise RuntimeError("unreachable")


def api(net: Polite, **params) -> dict:
    params.update(format="json", action="query", maxlag="5")
    return json.loads(net.get(API + "?" + urllib.parse.urlencode(params)))


def candidates(net: Polite, searches=SEARCHES) -> dict:
    """title -> {url, sha1, size, duration, mime, licence, artist, description, categories, page}."""
    out = {}
    for q in searches:
        j = api(net, generator="search", gsrnamespace=6, gsrlimit=50,
                gsrsearch=f'{q} filetype:audio incategory:"CC-Zero"', prop="imageinfo|categories",
                cllimit="max", iiprop="url|size|sha1|extmetadata|mime",
                iiextmetadatafilter="LicenseShortName|AttributionRequired|Artist|ImageDescription|UsageTerms")
        for pg in ((j.get("query") or {}).get("pages") or {}).values():
            ii = (pg.get("imageinfo") or [{}])[0]
            em = ii.get("extmetadata") or {}
            out.setdefault(pg["title"], {
                "url": ii.get("url"), "page": ii.get("descriptionurl"), "sha1": ii.get("sha1"),
                "size": ii.get("size"), "duration": ii.get("duration"), "mime": ii.get("mime"),
                "licence": (em.get("LicenseShortName") or {}).get("value"),
                "attribution_required": (em.get("AttributionRequired") or {}).get("value"),
                "artist": _text((em.get("Artist") or {}).get("value")),
                "description": _text((em.get("ImageDescription") or {}).get("value"))[:200],
                "categories": [c["title"] for c in pg.get("categories") or []], "query": q})
    return out


def _text(v) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", str(v or "")))).strip()


def prefilter(title: str, c: dict) -> str:
    """'' when worth downloading, else why not (no download needed to tell)."""
    if c.get("licence") != "CC0":
        return f"licence on the file page is {c.get('licence')!r}, not CC0"
    if str(c.get("attribution_required")).lower() not in ("false", ""):
        return "file page says attribution is required"
    cats = c.get("categories") or []
    if not any(x.endswith("CC-Zero") for x in cats):
        return "file page is not in Category:CC-Zero"
    bad = [x for x in cats if BAD_CATS.search(x)]
    if bad:
        return f"flagged on Commons: {bad[0]}"
    if SKIP_TITLE.search(title) or SKIP_TITLE.search(c.get("description") or ""):
        return "title or description says it is not a calm music bed (test, demo, tense mood, sound effect...)"
    d = c.get("duration") or 0
    if not MIN_S <= d <= MAX_S:
        return f"length {d:.0f} s (want {MIN_S:g}-{MAX_S:g} s)"
    if (c.get("size") or 0) > MAX_BYTES:
        return "file too large to fetch politely"
    if not str(c.get("mime") or "").startswith(("audio/", "application/ogg")):
        return f"not audio ({c.get('mime')})"
    return ""


def slug(title: str) -> str:
    s = re.sub(r"^File:", "", title)
    s = os.path.splitext(s)[0].lower()
    return "music_" + re.sub(r"[^a-z0-9]+", "_", s).strip("_")[:48]


def excerpt(src: str, dst: str, start: float) -> None:
    subprocess.run([VS.FFMPEG, "-nostdin", "-v", "error", "-y", "-ss", f"{start:.1f}", "-t", f"{EXCERPT_S:g}",
                    "-i", src, "-vn", "-ac", "2", "-ar", "48000", "-af", "afade=t=in:d=1.5,"
                    f"afade=t=out:st={EXCERPT_S - 2:g}:d=2", "-c:a", "libvorbis", "-q:a", "5", dst], check=True)


def run(want: int, lib_dir: str, dry_run: bool, net: Polite | None = None, report: str | None = None,
        today: str | None = None) -> dict:
    net = net or Polite()
    today = today or dt.date.today().isoformat()
    with open(os.path.join(lib_dir, "library.json"), encoding="utf-8") as f:
        lib = json.load(f)
    have = {t.get("source_page") for t in lib["tracks"]}
    cands = candidates(net)
    rep = {"at": today, "searched": SEARCHES, "candidates": len(cands), "accepted": [], "refused": []}
    work = ST.make_tmp_dir("commons_", lib_dir)  # own new folder; AK-130: inherits the library's ACL
    try:
        for title, c in sorted(cands.items()):
            if len(rep["accepted"]) >= want:
                break
            if c.get("page") in have:
                continue
            why = prefilter(title, c)
            if why:
                rep["refused"].append({"title": title, "why": why})
                continue
            raw = os.path.join(work, "src" + os.path.splitext(c["url"])[1])
            data = net.get(c["url"], timeout=120)
            if hashlib.sha1(data).hexdigest() != c.get("sha1"):
                rep["refused"].append({"title": title, "why": "download does not match the SHA-1 Commons publishes"})
                continue
            with open(raw, "wb") as f:
                f.write(data)
            start = min(20.0, max(0.0, (c.get("duration") or 0) * 0.15))
            ogg = os.path.join(work, slug(title) + ".ogg")
            try:
                excerpt(raw, ogg, start)
            except subprocess.CalledProcessError:
                rep["refused"].append({"title": title, "why": "could not be decoded"})
                continue
            m = VS.bed_measure(ogg)
            probs = VS.bed_problems(m)
            row = {"title": title, "page": c["page"], "artist": c["artist"],
                   "measured": {k: m.get(k) for k in ("lufs", "lra_lu", "true_peak_db", "onsets_per_s", "spread_hz",
                                                      "brightness_hz", "centroid_cv", "clipped_samples", "silences")}}
            if probs:
                rep["refused"].append(dict(row, why="; ".join(probs)))
                continue
            entry = {"id": slug(title), "file": slug(title) + ".ogg", "role": "music",
                     "title": re.sub(r"^File:|\.\w+$", "", title), "artist": c["artist"] or "unknown",
                     "mood": f"measured: {VS.bed_mood(m)} (brightness {m.get('brightness_hz'):.0f} Hz, "
                             f"{m.get('onsets_per_s')} onsets/s)", "mood_tag": VS.bed_mood(m),
                     "licence": "CC0-1.0", "licence_url": "https://creativecommons.org/publicdomain/zero/1.0/",
                     "licence_page": c["page"], "source_page": c["page"], "source_sha1": c["sha1"],
                     "edit": f"{EXCERPT_S:g} s from {start:.1f} s of the original, faded in/out, Ogg Vorbis 48 kHz stereo",
                     "lufs": m.get("lufs"), "fetched": today, "sourced_by": "tools/audio_source_commons.py (AK-109)",
                     "measured": row["measured"]}
            rep["accepted"].append(dict(row, id=entry["id"], mood_tag=entry["mood_tag"]))
            if not dry_run:
                dst = os.path.join(lib_dir, entry["file"])
                os.replace(ogg, dst)
                entry["sha256"] = VS.sha256_file(dst)
                lib["tracks"].append(entry)
            os.remove(raw)
    finally:
        for p in os.listdir(work):
            os.remove(os.path.join(work, p))
        os.rmdir(work)
    if not dry_run:
        tmp = os.path.join(lib_dir, "library.json.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(lib, f, indent=2, ensure_ascii=False)
        os.replace(tmp, os.path.join(lib_dir, "library.json"))
    if report:
        with open(report, "w", encoding="utf-8") as f:
            json.dump(rep, f, indent=1, ensure_ascii=False)
    return rep


def remeasure(lib_dir: str) -> list[dict]:
    """Measure the beds already in the library with the same rules; tag their mood; retire a bed
    that fails (kept as the record, never mixed)."""
    p = os.path.join(lib_dir, "library.json")
    with open(p, encoding="utf-8") as f:
        lib = json.load(f)
    out = []
    for t in lib["tracks"]:
        if t.get("role") != "music" or t.get("retired"):
            continue
        f = os.path.join(lib_dir, t["file"])
        m = VS.bed_measure(f)
        probs = VS.bed_problems(m)
        t["mood_tag"] = VS.bed_mood(m)
        t["measured"] = {k: m.get(k) for k in ("lufs", "lra_lu", "true_peak_db", "onsets_per_s", "spread_hz",
                                               "brightness_hz", "centroid_cv", "clipped_samples", "silences")}
        if probs:
            t["retired"], t["retired_why"] = True, "AK-109 measurement: " + "; ".join(probs) + " (file removed)"
            os.remove(f)
        out.append({"id": t["id"], "mood_tag": t["mood_tag"], "problems": probs})
    with open(p + ".tmp", "w", encoding="utf-8") as f:
        json.dump(lib, f, indent=2, ensure_ascii=False)
    os.replace(p + ".tmp", p)
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--want", type=int, default=12)
    ap.add_argument("--lib-dir", default=VS.LIB_DIR)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--report", default=None)
    ap.add_argument("--remeasure", action="store_true", help="only re-measure the beds already in the library")
    a = ap.parse_args(argv)
    if a.remeasure:
        print(json.dumps(remeasure(a.lib_dir), indent=1))
        return 0
    rep = run(a.want, a.lib_dir, a.dry_run, report=a.report)
    print(f"{rep['candidates']} candidates, {len(rep['accepted'])} accepted, {len(rep['refused'])} refused")
    for r in rep["accepted"]:
        print("  +", r["id"], r["mood_tag"], r["page"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
