#!/usr/bin/env python3
"""AK-61 / AK-109: give a marketing video real sound, measure it, and record exactly what it is.

The Sound Director (AK-109) chooses each video's sound from its type, angle, season and platforms
with a seeded draw:
  * the lead is the tool on paper (marker, pencil or the bloom's wash), synthesised from the
    strokes on screen by tools/stroke_sound.py (own work); music is a thin bed or absent;
  * a music bed comes only from assets/audio/library.json (CC0 / public domain / own work, file
    present, sha256 matching, decodable, not retired), and the same bed is never used twice in
    one week across all videos (data/sound/history.jsonl);
  * the choice and its reason go in the sidecar `<video>.sound.json`.

The quality gate (nobody can listen, so the sound is measured): integrated loudness, loudness
range and true peak (ebur128), clipping and dynamic range (astats), dead air including the first
second (silencedetect), spectral balance, a loop check inside the clip and a repetition check
against the week's other videos. A failing mix is re-mixed (gain, another bed or offset); if it
still fails the sidecar says "held" with the reason, and the Content Reviewer sends it back.
Nothing is ever sent silent by accident: a silent result fails the gate.

Nothing unlicensed is ever mixed in: only tracks that pass load_library() are used.

    python tools/video_sound.py out/<book>/marketing      # re-sound every video in a manifest
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import time
import zlib

import safe_tmp as ST  # AK-130: temp folders that inherit the parent's ACL

import numpy as np

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIB_DIR = os.path.join(REPO, "assets", "audio")
FFMPEG = shutil.which("ffmpeg") or "ffmpeg"
FFPROBE = shutil.which("ffprobe") or "ffprobe"
SIDECAR_VERSION = "video-sound/2"

# The only licences ever mixed in: free for commercial use, no attribution, no conditions.
ALLOWED_LICENCES = {"CC0-1.0", "public-domain", "own-work"}
# "own-work" (AK-72): a sound our own code synthesised for this one video (e.g. the pencil
# scratch that follows the strokes on screen). Its "source page" is the script that made it.
TARGET_LUFS = -14.0
TRUE_PEAK = -1.5
SILENT_DB = -60.0         # mean_volume at or below this counts as silent
MAX_LIMIT_DB = 8.0        # most peak reduction we ask of the limiter to reach the target
WEEK_DAYS = 7
BED_LUFS = -30.0          # a music bed sits this far under the lead (thin bed)

# The gate (AK-109). Thresholds set from the platforms' common target (-14 LUFS, about -1 dBTP;
# docs/research/g6_sound.md) and from measuring our own stroke-sound mixes.
GATE = {"lufs_tol": 2.0, "true_peak_max": -1.0, "clipped_max": 0, "dead_air_db": -50.0,
        "dead_air_max_s": 1.5, "first_second_min_db": -50.0, "lra_max": 18.0,
        "dynamic_range_min_db": 6.0, "mid_share_min": 0.30, "high_share_max": 0.55,
        "low_share_max": 0.55, "repeat_max": 0.80, "loop_max": 0.86}

_PENCIL_OWN = {"own": "pencil", "lufs": -16}
_PENCIL_FOLEY = {"track": "foley_pencil_scratchings", "lufs": -18, "loop": True, "highpass": 250, "compress": True}
# Per video type: the lead layers, how often a colour-along plays ASMR-only by default, and the
# lead's mood. "own" layers are passed in by the renderer (synthesised from its strokes).
PLANS = {
    "video_marker": {"lead": [{"own": "marker", "lufs": -16}], "asmr_share": 0.6,
                     "mood": "felt-tip marker on paper (ASMR)"},
    # AK-144: the relaxation format. The marker a little softer and, most of the time, nothing else
    # headroom_db: its slow, sustained strokes overshoot after the platform cut's AAC re-encode (AK-144 proof,
    # 24 Nov: base -1.3 dBTP, TikTok cut +0.3 dBTP), so its limiter starts this much lower
    "video_calm": {"lead": [{"own": "marker", "lufs": -17}], "asmr_share": 0.8, "headroom_db": 4.0,
                   "mood": "slow felt-tip marker on paper (ASMR), gentle"},
    "video_closeup": {"lead": [{"own": "pencil", "lufs": -16}], "asmr_share": 0.6,
                      "mood": "pencil on paper (ASMR)"},
    "video_bloom": {"lead": [{"own": "wash", "lufs": -17}], "asmr_share": 0.5,
                    "mood": "soft marker wash following the colour on screen"},
    # the pencil follows the strokes when the renderer (or re-sound from motion) supplies them;
    # otherwise the recorded public-domain pencil foley, looped
    "video_ai_hands": {"lead": [dict(_PENCIL_OWN, fallback=_PENCIL_FOLEY)], "asmr_share": 0.6,
                       "mood": "pencil on paper (ASMR)"},
    "video_timelapse": {"lead": [dict(_PENCIL_OWN, fallback=_PENCIL_FOLEY)], "asmr_share": 0.6,
                        "mood": "pencil on paper (ASMR)"},
    "video_hands": {"lead": [dict(_PENCIL_OWN, fallback=_PENCIL_FOLEY)], "asmr_share": 0.6,
                    "mood": "pencil on paper (ASMR)"},
    "video_flipthrough": {"lead": [{"track": "foley_turning_a_page", "lufs": -16, "events": True,
                                    "trim": (1.1, 2.4)}], "asmr_share": 0.3, "bed_lufs": -22,
                          "mood": "paper page-turns"},
    # a slow pan with no strokes: a bed is the only sound
    "video_kenburns": {"lead": [], "asmr_share": 0.0, "bed_lufs": -18, "mood": "calm"},
}
RETIRED_NOTE = "retired by AK-109"
SEASON_MOODS = {"winter": ["warm", "gentle"], "spring": ["bright", "gentle"],
                "summer": ["bright", "lively"], "autumn": ["warm", "gentle"]}
ANGLE_MOODS = (("gift|christmas|holiday|cosy|cozy|winter", "warm"), ("relax|calm|unwind|slow|quiet", "gentle"),
               ("fun|kids|spring|summer|bright|happy", "bright"))


def plan_for(kind: str, variant: int | str | None = None) -> dict | None:
    """The sound plan for a kind (the lead layers; the Director adds a bed or not)."""
    return PLANS.get(kind)


def own_track(path: str, title: str, made_by: str) -> dict:
    """A track record for a sound our own code synthesised (licence "own-work")."""
    m = _measure(path)
    return {"id": "own_" + os.path.splitext(os.path.basename(path))[0], "path": path,
            "role": "foley", "title": title, "artist": "Kettle & Crayon (synthesised)",
            "mood": title, "licence": "own-work", "licence_url": "repo:" + made_by,
            "source_page": "repo:" + made_by, "lufs": m.get("lufs"),
            "sha256": sha256_file(path)}


PLATFORM_NOTE = ("Sound is baked into the file and is own work or CC0/public domain, so it is usable on "
                 "TikTok (business), Instagram Reels, YouTube Shorts and Pinterest. TikTok may ask "
                 "for a music-usage confirmation; a wrong third-party Content ID claim is disputed "
                 "with the source page.")


# ------------------------------------------------------------- library ----
def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def duration(path: str) -> float | None:
    """Seconds of decodable audio/video, or None if ffprobe can't read the file."""
    r = subprocess.run([FFPROBE, "-v", "error", "-show_entries", "format=duration", "-of",
                        "default=nw=1:nk=1", path], capture_output=True, text=True)
    try:
        d = float(r.stdout.strip())
    except ValueError:
        return None
    return d if r.returncode == 0 and d > 0 else None


def video_format(path: str) -> dict | None:
    """{duration_s, width, height, aspect} of a video, or None if it can't be read."""
    r = subprocess.run([FFPROBE, "-v", "error", "-select_streams", "v:0", "-show_entries",
                        "stream=width,height:format=duration", "-of", "json", path],
                       capture_output=True, text=True)
    try:
        j = json.loads(r.stdout)
        w, h = int(j["streams"][0]["width"]), int(j["streams"][0]["height"])
        d = round(float(j["format"]["duration"]), 2)
    except (ValueError, KeyError, IndexError, TypeError):
        return None
    return {"duration_s": d, "width": w, "height": h, "aspect": f"{w}:{h}",
            "vertical_9_16": abs(w / h - 9 / 16) < 0.01}


def licence_ok(track: dict) -> str:
    """'' when the track's licence is usable, else why not."""
    lic = track.get("licence")
    if not lic:
        return "no licence recorded"
    if lic not in ALLOWED_LICENCES:
        return f"licence {lic!r} is not on the allowed list ({', '.join(sorted(ALLOWED_LICENCES))})"
    if not track.get("licence_url") or not track.get("source_page"):
        return "no licence URL or source page recorded"
    return ""


def load_library(lib_dir: str = LIB_DIR) -> tuple[dict, list[str]]:
    """-> ({track_id: track with abs 'path'}, problems). Only usable tracks are returned."""
    path = os.path.join(lib_dir, "library.json")
    try:
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
        tracks = raw["tracks"]
        assert isinstance(tracks, list)
    except (OSError, ValueError, KeyError, TypeError, AssertionError) as e:
        return {}, [f"audio library unreadable ({type(e).__name__}): {path}"]
    ok, problems = {}, []
    for t in tracks:
        if not isinstance(t, dict) or not t.get("id") or not t.get("file"):
            problems.append(f"malformed library entry: {t!r:.80}")
            continue
        if t.get("retired"):
            continue
        why = licence_ok(t)
        p = os.path.join(lib_dir, t["file"])
        if not why and not os.path.isfile(p):
            why = "file missing"
        if not why and sha256_file(p) != t.get("sha256"):
            why = "file does not match its recorded sha256 (changed or corrupt)"
        if not why and duration(p) is None:
            why = "file can't be decoded"
        if why:
            problems.append(f"{t['id']}: {why}; not used")
            continue
        ok[t["id"]] = dict(t, path=p)
    return ok, problems


def beds(lib: dict) -> dict:
    """Music beds that passed measurement (tools/audio_source_commons.py gives each a mood_tag);
    an unmeasured music file is never played."""
    return {k: t for k, t in lib.items() if t.get("role") == "music" and t.get("mood_tag")}


# ------------------------------------------------------------ measuring ----
def _measure(path: str) -> dict:
    """Integrated loudness, true peak and mean volume of the audio in `path`."""
    r = subprocess.run([FFMPEG, "-nostdin", "-hide_banner", "-nostats", "-i", path, "-vn", "-af",
                        "ebur128=peak=true:framelog=quiet,volumedetect", "-f", "null", "-"],
                       capture_output=True, text=True)
    err = r.stderr

    def num(pat):
        m = re.findall(pat, err)
        try:
            return float(m[-1]) if m else None
        except ValueError:
            return None
    return {"lufs": num(r"\bI:\s+(-?[\d.]+|-inf) LUFS"), "true_peak_db": num(r"Peak:\s+(-?[\d.]+) dBFS"),
            "mean_volume_db": num(r"mean_volume:\s+(-?[\d.]+) dB"),
            "max_volume_db": num(r"max_volume:\s+(-?[\d.]+) dB")}


def decode(path: str, sr: int = 16000, channels: int = 1) -> np.ndarray | None:
    """The audio of `path` as float32 (n, channels), or None when there is no decodable audio."""
    r = subprocess.run([FFMPEG, "-nostdin", "-v", "error", "-i", path, "-vn", "-ac", str(channels),
                        "-ar", str(sr), "-f", "f32le", "-"], capture_output=True)
    if r.returncode or not r.stdout:
        return None
    a = np.frombuffer(r.stdout, np.float32)
    return a[: a.size // channels * channels].reshape(-1, channels)


def _frames_db(x: np.ndarray, sr: int, win: float) -> np.ndarray:
    k = max(1, int(sr * win))
    n = len(x) // k
    if n == 0:
        return np.array([-120.0])
    p = (x[: n * k].reshape(n, k) ** 2).mean(1)
    return 10 * np.log10(p + 1e-12)


def _stft_power(x: np.ndarray, sr: int, nfft: int = 1024, hop: int = 512):
    if len(x) < nfft:
        x = np.pad(x, (0, nfft - len(x)))
    n = 1 + (len(x) - nfft) // hop
    idx = np.arange(nfft)[None, :] + hop * np.arange(n)[:, None]
    fr = x[idx] * np.hanning(nfft)[None, :]
    return np.abs(np.fft.rfft(fr, axis=1)) ** 2, np.fft.rfftfreq(nfft, 1 / sr)


def fingerprint(x: np.ndarray, sr: int) -> list[int]:
    """Coarse audio print: 16 log bands, 0.25 s frames, sign of the band-energy change across
    neighbouring bands and frames (the Haitsma-Kalker method). One int (16 bits) per frame."""
    P, f = _stft_power(x, sr, 2048, 1024)
    edges = np.geomspace(150, min(7000, sr / 2 - 1), 18)
    E = np.stack([P[:, (f >= a) & (f < b)].sum(1) for a, b in zip(edges[:-1], edges[1:])], 1)
    per = max(1, int(0.25 * sr / 1024))
    m = E.shape[0] // per
    if m < 2:
        return []
    E = np.log(E[: m * per].reshape(m, per, -1).sum(1) + 1e-9)
    d = (E[1:, :-1] - E[1:, 1:]) - (E[:-1, :-1] - E[:-1, 1:])
    bits = (d > 0).astype(np.int64)
    return [int(sum(int(b) << i for i, b in enumerate(row))) for row in bits]


def similarity(a: list[int], b: list[int], max_shift: int = 8) -> float:
    """Share of matching bits at the best alignment (0.5 = unrelated, 1.0 = the same sound)."""
    if len(a) < 8 or len(b) < 8:
        return 0.0
    A, B = np.array(a, np.int64), np.array(b, np.int64)
    best = 0.0
    for s in range(-max_shift, max_shift + 1):
        x, y = (A[s:], B) if s >= 0 else (A, B[-s:])
        n = min(len(x), len(y))
        if n < 8:
            continue
        diff = np.bitwise_xor(x[:n], y[:n])
        same = 1.0 - sum(bin(int(v)).count("1") for v in diff) / (16 * n)
        best = max(best, same)
    return round(best, 3)


def self_repeat(fp: list[int], min_lag: int = 12) -> float:
    """How strongly the clip repeats itself (an audible loop) at lags of 3 s or more."""
    if len(fp) < 2 * min_lag:
        return 0.0
    A = np.array(fp, np.int64)
    best = 0.0
    for lag in range(min_lag, len(A) // 2 + 1):
        diff = np.bitwise_xor(A[lag:], A[:-lag])
        best = max(best, 1.0 - sum(bin(int(v)).count("1") for v in diff) / (16 * len(diff)))
    return round(best, 3)


def analyse(path: str) -> dict:
    """Every measurement the gate uses, from the audio actually in the file."""
    r = subprocess.run([FFMPEG, "-nostdin", "-hide_banner", "-nostats", "-i", path, "-vn", "-af",
                        f"ebur128=peak=true:framelog=quiet,astats=metadata=0,"
                        f"silencedetect=noise={GATE['dead_air_db']:g}dB:d=0.5,volumedetect",
                        "-f", "null", "-"], capture_output=True, text=True)
    err = r.stderr

    def num(pat, text=err):
        m = re.findall(pat, text)
        try:
            return float(m[-1]) if m else None
        except ValueError:
            return None
    overall = err.split("Overall", 1)[1] if "Overall" in err else ""
    dur = duration(path) or 0.0
    sil, start = [], None
    for line in err.splitlines():
        m = re.search(r"silence_start: (-?[\d.]+)", line)
        if m:
            start = max(0.0, float(m.group(1)))
        m = re.search(r"silence_end: (-?[\d.]+)", line)
        if m and start is not None:
            sil.append([round(start, 2), round(float(m.group(1)), 2)])
            start = None
    if start is not None:
        sil.append([round(start, 2), round(dur, 2)])
    out = {"lufs": num(r"\bI:\s+(-?[\d.]+|-inf) LUFS"), "lra_lu": num(r"LRA:\s+([\d.]+) LU"),
           "true_peak_db": num(r"Peak:\s+(-?[\d.]+|-inf) dBFS"),
           "mean_volume_db": num(r"mean_volume:\s+(-?[\d.]+) dB"),
           "rms_peak_db": num(r"RMS peak dB:\s+(-?[\d.]+|-inf)", overall),
           "rms_trough_db": num(r"RMS t\w+ dB:\s+(-?[\d.]+|-inf)", overall),
           "flat_factor": num(r"Flat factor:\s+(-?[\d.]+)", overall),
           "peak_count": num(r"Peak count:\s+(\d+)", overall),
           "silences": sil, "duration_s": round(dur, 2)}
    # dynamic range: loudest minus quietest short-term RMS window (astats); -inf trough = digital silence
    if out["rms_peak_db"] is not None:
        tr = out["rms_trough_db"] if out["rms_trough_db"] not in (None, float("-inf")) else -120.0
        out["dynamic_range_db"] = round(out["rms_peak_db"] - tr, 1)
    else:
        out["dynamic_range_db"] = None
    x2 = decode(path, 48000, 2)
    if x2 is None:
        out.update(clipped_samples=None, first_second_db=None, bands=None, centroid_hz=None,
                   fingerprint=[], self_repeat=0.0)
        return out
    peak = np.abs(x2).max(1) >= 0.999
    runs = np.diff(np.concatenate([[0], peak.astype(np.int8), [0]]))
    lens = np.nonzero(runs == -1)[0] - np.nonzero(runs == 1)[0]
    out["clipped_samples"] = int(lens[lens >= 3].sum())
    mono = x2.mean(1)
    del x2
    out["first_second_db"] = round(float(_frames_db(mono[:48000], 48000, 1.0)[0]), 1)
    x = mono[::3].astype(np.float32)          # 16 kHz is plenty for balance and prints
    sr = 16000
    P, f = _stft_power(x, sr)
    tot = P.sum() + 1e-12
    out["bands"] = {"low_lt_200hz": round(float(P[:, f < 200].sum() / tot), 3),
                    "mid_200_5000hz": round(float(P[:, (f >= 200) & (f < 5000)].sum() / tot), 3),
                    "high_gt_5000hz": round(float(P[:, f >= 5000].sum() / tot), 3)}
    out["centroid_hz"] = round(float((P * f[None, :]).sum() / tot), 0)
    fp = fingerprint(x, sr)
    out["fingerprint"] = fp
    out["self_repeat"] = self_repeat(fp)
    return out


def gate(m: dict, others: list[dict] | None = None, end_exempt: float = 0.0) -> dict:
    """-> {"passed", "checks": [{id, ok, value, rule}], "failed": [plain reasons]}. `others`: the
    week's other videos ({video, fingerprint}); `end_exempt`: seconds at the end (an ending card
    that fades out) where quiet is expected."""
    G = GATE
    checks = []

    def add(cid, ok, value, rule, why):
        checks.append({"id": cid, "ok": bool(ok), "value": value, "rule": rule, **({} if ok else {"why": why})})
    lufs = m.get("lufs")
    add("loudness", lufs is not None and abs(lufs - TARGET_LUFS) <= G["lufs_tol"], lufs,
        f"{TARGET_LUFS:g} LUFS +/- {G['lufs_tol']:g}",
        f"integrated loudness {lufs} LUFS is off the {TARGET_LUFS:g} target" if lufs is not None
        else "no loudness: the file has no measurable sound")
    tp = m.get("true_peak_db")
    add("true_peak", tp is not None and tp <= G["true_peak_max"], tp, f"<= {G['true_peak_max']:g} dBTP",
        f"true peak {tp} dBTP is too hot (distorts after platform re-encoding)")
    cl = m.get("clipped_samples")
    add("clipping", cl is not None and cl <= G["clipped_max"], cl, "no clipped runs (3+ samples at full scale)",
        f"{cl} clipped samples")
    dur = float(m.get("duration_s") or 0)
    dead = [s for s in (m.get("silences") or []) if (min(s[1], dur - end_exempt) - s[0]) >= G["dead_air_max_s"]]
    add("dead_air", not dead, dead, f"no stretch under {G['dead_air_db']:g} dB longer than {G['dead_air_max_s']:g} s",
        f"dead air at {', '.join(f'{a:g}-{b:g} s' for a, b in dead)}")
    fs = m.get("first_second_db")
    early = [s for s in (m.get("silences") or []) if s[0] < 1.0 and s[1] - s[0] >= 0.5]
    add("first_second", fs is not None and fs > G["first_second_min_db"] and not early, fs,
        f"first second above {G['first_second_min_db']:g} dB and no silence starting in it",
        "the first second is silent" if fs is None or fs <= G["first_second_min_db"] or early else "")
    lra = m.get("lra_lu")
    add("loudness_range", lra is not None and lra <= G["lra_max"], lra, f"LRA <= {G['lra_max']:g} LU",
        f"loudness range {lra} LU: it swings from loud to near-silent")
    dr = m.get("dynamic_range_db")
    add("dynamic_range", dr is not None and dr >= G["dynamic_range_min_db"], dr,
        f"astats RMS peak minus RMS trough >= {G['dynamic_range_min_db']:g} dB", f"dynamic range {dr} dB: squashed flat")
    b = m.get("bands") or {}
    bal_ok = bool(b) and b.get("mid_200_5000hz", 0) >= G["mid_share_min"] and \
        b.get("high_gt_5000hz", 1) <= G["high_share_max"] and b.get("low_lt_200hz", 1) <= G["low_share_max"]
    add("spectral_balance", bal_ok, b, f"mid >= {G['mid_share_min']:g}, high <= {G['high_share_max']:g}, "
        f"low <= {G['low_share_max']:g} of the energy",
        f"spectral balance off ({b}): " + ("hissy" if b.get("high_gt_5000hz", 0) > G["high_share_max"] else
                                           "boomy" if b.get("low_lt_200hz", 0) > G["low_share_max"] else "thin"))
    sr = m.get("self_repeat") or 0.0
    add("no_loop", sr <= G["loop_max"], sr, f"self-similarity at 3 s+ lags <= {G['loop_max']:g}",
        f"the sound repeats itself (loop similarity {sr})")
    fp = m.get("fingerprint") or []
    sims = sorted(((similarity(fp, o.get("fingerprint") or []), o.get("video")) for o in (others or [])
                   if o.get("fingerprint")), reverse=True)
    top = sims[0] if sims else (0.0, None)
    add("week_repeat", top[0] <= G["repeat_max"], {"most_similar": top[1], "similarity": top[0]},
        f"similarity to every other video this week <= {G['repeat_max']:g}",
        f"sounds the same as {top[1]} (similarity {top[0]})")
    failed = [c["why"] for c in checks if not c["ok"]]
    return {"passed": not failed, "checks": checks, "failed": failed}


def bed_measure(path: str, start: float = 0.0, seconds: float = 60.0) -> dict:
    """Measurements of a candidate music bed (an excerpt), for the sourcing step: everything
    analyse() gives plus onset density and spectral spread, from which a test recording, a long
    silence or one sustained sound can be told apart from music."""
    m = analyse(path)
    x = decode(path, 16000, 1)
    if x is None:
        m.update(onsets_per_s=None, spread_hz=None)
        return m
    x = x[int(start * 16000): int((start + seconds) * 16000), 0]
    P, f = _stft_power(x, 16000)
    L = np.log(P + 1e-9)
    flux = np.maximum(0, np.diff(L, axis=0)).sum(1)
    thr = flux.mean() + flux.std()
    hop_s = 512 / 16000
    peaks, last = 0, -1e9
    for i in range(1, len(flux) - 1):
        if flux[i] > thr and flux[i] >= flux[i - 1] and flux[i] >= flux[i + 1] and (i - last) * hop_s >= 0.1:
            peaks += 1
            last = i
    m["onsets_per_s"] = round(peaks / max(1.0, len(x) / 16000), 2)
    cen = (P * f[None, :]).sum(1) / (P.sum(1) + 1e-12)          # power centroid per frame (moves with the beat)
    m["centroid_cv"] = round(float(cen.std() / (cen.mean() + 1e-9)), 3)
    A = np.sqrt(P)                                              # magnitude: brightness as heard, not bass power
    m["brightness_hz"] = round(float((A * f[None, :]).sum() / (A.sum() + 1e-12)), 0)
    cm = (A * f[None, :]).sum(1) / (A.sum(1) + 1e-12)
    m["spread_hz"] = round(float(np.median(np.sqrt((A * (f[None, :] - cm[:, None]) ** 2).sum(1) / (A.sum(1) + 1e-12)))), 0)
    return m


# Calibrated 2026-11-18 on two references: the retired keyboard test clip (1.93 onsets/s, timbre
# change 0.37: must fail) and the lofi bed (2.92/s, 1.34: must pass); Commons ambient pads measured
# 0.06-0.35. Vorbis decoding can overshoot a few samples, so up to 50 clipped samples per minute pass.
BED_RULES = {"min_onsets_per_s": 2.2, "min_centroid_cv": 0.40, "max_clipped": 50,
             "max_silence_s": 1.5, "max_lra": 15.0}


def bed_problems(m: dict) -> list[str]:
    """Why a candidate bed is not good enough ([] = good). Measured, not judged by ear."""
    R, why = BED_RULES, []
    if m.get("lufs") is None or (m.get("mean_volume_db") or -99) <= SILENT_DB:
        return ["no measurable sound"]
    long_sil = [s for s in m.get("silences") or [] if s[1] - s[0] > R["max_silence_s"]]
    if long_sil:
        why.append(f"long silence ({long_sil[0][0]:g}-{long_sil[0][1]:g} s)")
    if (m.get("clipped_samples") or 0) > R["max_clipped"]:
        why.append(f"clips ({m['clipped_samples']} samples at full scale)")
    if (m.get("onsets_per_s") or 0) < R["min_onsets_per_s"] or (m.get("centroid_cv") or 0) < R["min_centroid_cv"]:
        why.append(f"dominated by one sustained sound (onsets {m.get('onsets_per_s')}/s, "
                   f"timbre change {m.get('centroid_cv')})")
    if (m.get("lra_lu") or 0) > R["max_lra"]:
        why.append(f"swings loud and quiet (LRA {m.get('lra_lu')} LU)")
    return why


def bed_mood(m: dict) -> str:
    """A mood tag from measurements: lively (busy), warm (dark timbre), bright, gentle."""
    if (m.get("onsets_per_s") or 0) >= 3.6:
        return "lively"
    br = m.get("brightness_hz") or 0
    if br < 1100:
        return "warm"
    if br > 2000:
        return "bright"
    return "gentle"


# -------------------------------------------------------------- history ----
def history_path_for(video: str) -> str:
    """One history for the whole account inside the repo; next to the video elsewhere (tests,
    dry runs). KDP_SOUND_HISTORY overrides."""
    env = os.environ.get("KDP_SOUND_HISTORY")
    if env:
        return env
    v = os.path.abspath(video)
    if os.path.commonpath([v, REPO]) == REPO:
        return os.path.join(REPO, "data", "sound", "history.jsonl")
    return os.path.join(os.path.dirname(v), "sound_history.jsonl")


def read_history(path: str, now: dt.datetime, exclude: str | None = None) -> list[dict]:
    """The last week's choices (newest row per video), without `exclude` (the video being made)."""
    rows = {}
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(r, dict) or not r.get("video"):
                    continue
                try:
                    at = dt.datetime.fromisoformat(str(r.get("at")).replace("Z", "+00:00"))
                except ValueError:
                    continue
                if now - at <= dt.timedelta(days=WEEK_DAYS) and r["video"] != exclude:
                    rows[r["video"]] = r
    except OSError:
        pass
    return list(rows.values())


def append_history(path: str, row: dict) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")


# ------------------------------------------------------------ director ----
def season_of(now: dt.datetime) -> str:
    return {12: "winter", 1: "winter", 2: "winter", 3: "spring", 4: "spring", 5: "spring",
            6: "summer", 7: "summer", 8: "summer"}.get(now.month, "autumn")


def load_scores(root: str = REPO) -> dict:
    """The Performance Reader's per-platform "sound" scores, or {} when there are none yet."""
    try:
        with open(os.path.join(root, "data", "performance", "angle_scores.json"), encoding="utf-8") as f:
            j = json.load(f)
        plats = j.get("platforms") or {}
        return {p: (k.get("sound") or {}) for p, k in plats.items() if isinstance(k, dict)}
    except (OSError, ValueError, AttributeError):
        return {}


def learned_share(default: float, scores: dict, platforms: list[str]) -> tuple[float, str]:
    """ASMR-only share moved by measured results; exactly `default` until both ASMR-only and a bed
    recipe are scored (300+ impressions each) on one of the video's platforms."""
    ratios = []
    for p in platforms or list(scores):
        s = scores.get(p) or {}
        a = s.get("asmr_only")
        bed = [v for k, v in s.items() if k.startswith("bed") and isinstance(v, dict) and v.get("verdict") != "too early to tell"]
        if isinstance(a, dict) and a.get("verdict") != "too early to tell" and bed:
            b = max(v.get("score") or 0 for v in bed)
            if (a.get("score") or 0) + b > 0:
                ratios.append((a.get("score") or 0) / ((a.get("score") or 0) + b))
    if not ratios:
        return default, f"default ASMR-only share {default:.2f} (no measured sound results yet)"
    r = float(np.clip(sum(ratios) / len(ratios), 0.2, 0.9))
    return round(r, 3), f"ASMR-only share {r:.2f}, learned from measured results (default {default:.2f})"


def _u(*parts) -> float:
    return zlib.crc32("|".join(str(p) for p in parts).encode()) / 2 ** 32


def direct(kind: str, video: str, lib: dict, has_lead: bool, context: dict | None, history: list[dict],
           now: dt.datetime, scores: dict | None = None, avoid: set | None = None, salt: int = 0) -> dict:
    """The Sound Director: -> {recipe: asmr_only|bed|silent, bed, bed_mood, key, reason, inputs}."""
    ctx = dict(context or {})
    plan = PLANS[kind]
    season = ctx.get("season") or season_of(now)
    platforms = [p for p in ctx.get("platforms") or [] if isinstance(p, str)]
    angle = str(ctx.get("angle") or "")
    week = now.isocalendar()
    share, share_why = learned_share(plan["asmr_share"], scores or {}, platforms)
    draw = round(_u(os.path.basename(video), f"{week[0]}-W{week[1]}", salt), 3)
    used = {h.get("bed") for h in history if h.get("bed")} | set(avoid or ())
    pool = {k: t for k, t in beds(lib).items() if k not in used}
    want = list(SEASON_MOODS.get(season, []))
    for pat, mood in ANGLE_MOODS:
        if angle and re.search(pat, angle, re.I):
            want.insert(0, mood)
    want = list(dict.fromkeys(want))
    inputs = {"type": kind, "angle": angle or None, "season": season, "platforms": platforms,
              "draw": draw, "asmr_share": share}
    if has_lead and (draw < share or not pool):
        why = (f"ASMR-only: draw {draw:.2f} < {share_why}" if draw < share else
               f"ASMR-only: every usable bed was already used this week ({len(beds(lib))} in the library)")
        return {"recipe": "asmr_only", "bed": None, "bed_mood": None, "key": "asmr_only",
                "reason": why + f"; season {season}", "inputs": inputs}
    if not pool:
        return {"recipe": "silent", "bed": None, "bed_mood": None, "key": "silent",
                "reason": "no strokes on screen and no unused licensed bed: nothing honest to play",
                "inputs": inputs}
    ranked = sorted(pool, key=lambda k: (next((i for i, m in enumerate(want) if m == pool[k].get("mood_tag")), 9),
                                         _u(k, video, week[1], salt)))
    pick = ranked[0]
    t = pool[pick]
    fit = t.get("mood_tag") in want
    why = (f"bed {t.get('title')!r} ({t.get('mood_tag')}): " +
           (f"draw {draw:.2f} >= {share_why}" if has_lead else "no strokes on screen, so a bed carries the video") +
           f"; season {season}{', angle ' + angle if angle else ''} prefers {'/'.join(want) or 'any'}"
           f"{'' if fit else ' (no unused bed of that mood, nearest taken)'}; not used in the last {WEEK_DAYS} days")
    return {"recipe": "bed", "bed": pick, "bed_mood": t.get("mood_tag"), "key": f"bed:{t.get('mood_tag')}",
            "reason": why, "inputs": inputs}


# ---------------------------------------------------------------- mixing ----
def flip_times(pages: int, hold: float = 1.35, flip: float = 0.65) -> list[float]:
    """Start of each page turn in render_flipthrough's timeline."""
    return [round(k * (hold + flip) + hold, 3) for k in range(max(0, pages - 1))]


def _offset(video: str, track_len: float, need: float, salt: int = 0) -> float:
    """Stable per-video start point in the music, so two videos don't open identically."""
    room = track_len - need - 0.5
    if room <= 1:
        return 0.0
    return round((zlib.crc32(f"{os.path.basename(video)}|{salt}".encode()) % int(room * 10)) / 10, 1)


def layers_for(kind: str, choice: dict) -> list[dict]:
    plan = PLANS[kind]
    out = [dict(x) for x in plan.get("lead", [])]
    if choice.get("recipe") == "bed" and choice.get("bed"):
        out.append({"track": choice["bed"], "lufs": plan.get("bed_lufs", BED_LUFS), "loop": True, "bed": True})
    return out


def build_mix(video: str, kind: str, lib: dict, events: list[float] | None, dur: float,
              variant: int | str | None = None, own: dict | None = None, layers: list[dict] | None = None,
              salt: int = 0):
    """-> (ffmpeg input args, filter_complex, used layers, problems). Pure: runs nothing."""
    if layers is None:
        layers = PLANS[kind].get("lead", [])
    inputs, chains, labels, used, problems = [], [], [], [], []
    for layer in layers:
        if layer.get("own") and layer.get("fallback") and not _own_ok((own or {}).get(layer["own"])):
            layer = layer["fallback"]
        name = layer.get("track") or f"own:{layer.get('own')}"
        t = (own or {}).get(layer["own"]) if layer.get("own") else lib.get(layer["track"])
        if t and (licence_ok(t) or not os.path.isfile(str(t.get("path")))):
            t = None                                    # never trust an unlicensed or missing file
        if not t:
            problems.append(f"{name} not usable; layer left out")
            continue
        if layer.get("events") and not events:
            continue
        idx = inputs.count("-i")                    # the mix pass has only audio inputs
        gain = layer["lufs"] - float(t.get("lufs") or layer["lufs"])
        fmt = "aformat=sample_rates=48000:channel_layouts=stereo"
        tlen = duration(t["path"]) or 0
        if layer.get("events"):
            a, b = layer["trim"]
            inputs += ["-i", t["path"]]
            n = len(events)
            outs = "".join(f"[e{idx}_{k}]" for k in range(n))
            chains.append(f"[{idx}:a]atrim={a}:{b},asetpts=PTS-STARTPTS,{fmt},volume={gain:.1f}dB,"
                          f"asplit={n}{outs}" if n > 1 else
                          f"[{idx}:a]atrim={a}:{b},asetpts=PTS-STARTPTS,{fmt},volume={gain:.1f}dB[e{idx}_0]")
            for k, at in enumerate(events):
                ms = max(0, int(round((at - 0.05) * 1000)))
                chains.append(f"[e{idx}_{k}]adelay={ms}|{ms}[d{idx}_{k}]")
                labels.append(f"[d{idx}_{k}]")
            used.append(dict(t, role_here="page turn on each flip", times=events))
        else:
            off = 0.0 if layer.get("own") else _offset(video + layer["track"], tlen, dur, salt)
            if layer.get("loop") and tlen < dur + off:
                inputs += ["-stream_loop", "-1"]
            inputs += ["-ss", f"{off}", "-i", t["path"]]
            hp = f"highpass=f={layer['highpass']}," if layer.get("highpass") else ""
            if layer.get("compress"):          # tame pencil clicks so the scratch itself can be heard
                hp += "acompressor=threshold=0.03:ratio=4:attack=3:release=120:makeup=4,"
            if layer.get("bed"):               # keep the bed out of the tool's band: it sits under, not on top
                hp += "equalizer=f=2200:t=q:w=1.2:g=-5,lowpass=f=9000,"
            fade_out = max(0.0, dur - 1.2)
            chains.append(f"[{idx}:a]atrim=0:{dur:.3f},asetpts=PTS-STARTPTS,{fmt},{hp}volume={gain:.1f}dB,"
                          f"afade=t=in:d={0.15 if layer.get('own') else 0.8},afade=t=out:st={fade_out:.2f}:d=1.2[l{idx}]")
            labels.append(f"[l{idx}]")
            used.append(dict(t, role_here="music bed (thin, under the tool)" if layer.get("bed") else t.get("role", "foley"),
                             start_s=off))
    if not labels:
        return inputs, "", used, problems
    fc = ";".join(chains)
    fc += f";{''.join(labels)}amix=inputs={len(labels)}:duration=longest:normalize=0," \
          f"atrim=0:{dur:.3f}[mix]"
    return inputs, fc, used, problems


def _render(video: str, inputs: list, fc: str, tmp: str, extra_db: float = 0.0,
            ceiling_drop: float = 0.0) -> tuple[str | None, str]:
    """Mix, normalise to the target and mux (video copied). -> (path or None, problem)."""
    pre = os.path.join(tmp, "pre.wav")
    r = subprocess.run([FFMPEG, "-nostdin", "-hide_banner", "-loglevel", "error", "-y", *inputs,
                        "-filter_complex", fc, "-map", "[mix]", "-ar", "48000", pre],
                       capture_output=True, text=True)
    if r.returncode:
        return None, f"mix failed: {r.stderr.strip()[-200:]}"
    m = _measure(pre)
    if m["lufs"] is None or m["mean_volume_db"] is None or m["mean_volume_db"] <= SILENT_DB:
        return None, "mix came out silent"
    gain = TARGET_LUFS - m["lufs"] + extra_db
    peak = (m["true_peak_db"] if m["true_peak_db"] is not None else m["max_volume_db"]) or 0.0
    gain = min(gain, TRUE_PEAK - peak + MAX_LIMIT_DB)  # the limiter takes at most MAX_LIMIT_DB off peaks
    ceiling = TRUE_PEAK - 0.5 - ceiling_drop            # lower on a re-mix when encoding overshot
    out = os.path.join(tmp, "out.mp4")
    r = subprocess.run([FFMPEG, "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-i", video, "-i", pre,
                        "-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy",
                        "-af", f"volume={gain:.2f}dB,alimiter=limit={10 ** (ceiling / 20):.3f}"
                               ":attack=2:release=60:level=false",
                        "-c:a", "aac", "-b:a", "160k", "-ar", "48000", "-shortest",
                        "-movflags", "+faststart", out], capture_output=True, text=True)
    if r.returncode or duration(out) is None:
        return None, f"mux failed: {r.stderr.strip()[-200:]}"
    return out, ""


def apply_sound(video: str, kind: str, events: list[float] | None = None, lib_dir: str = LIB_DIR,
                now: dt.datetime | None = None, variant: int | str | None = None,
                own: dict | None = None, context: dict | None = None, history_path: str | None = None,
                scores: dict | None = None) -> dict:
    """Choose, mix, measure and record the sound of `video` (in place) and write
    `<video>.sound.json`. Never raises for a sound problem: a failing video is "held" (or
    "silent_fallback") with the reason. -> the sidecar dict."""
    now = now or dt.datetime.now(dt.timezone.utc)
    side = {"by": SIDECAR_VERSION, "video": os.path.basename(video), "kind": kind,
            "made_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "status": "silent_fallback",
            "mood": None, "tracks": [], "problems": [], "platform_note": PLATFORM_NOTE}
    dur = duration(video)
    if dur is None:
        raise RuntimeError(f"video can't be read: {video}")
    hist_path = history_path or history_path_for(video)
    history = read_history(hist_path, now, exclude=os.path.basename(video))
    if kind not in PLANS:
        side["problems"].append(f"no sound plan for {kind!r}")
        tmp = ST.make_tmp_dir(".vsound_", os.path.dirname(os.path.abspath(video)))  # AK-114, AK-130
        try:
            return _finish(video, side, _silence(video, tmp), history, hist_path, now)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    lib, probs = load_library(lib_dir)
    side["problems"] += probs
    if scores is None:
        scores = load_scores()
    lead_ok = any((l.get("own") and _own_ok((own or {}).get(l["own"]))) or
                  (l.get("track") and l["track"] in lib) or
                  ((l.get("fallback") or {}).get("track") in lib) for l in PLANS[kind].get("lead", []))
    tmp = ST.make_tmp_dir(".vsound_", os.path.dirname(os.path.abspath(video)))  # AK-114, AK-130
    try:
        avoid, extra_db, attempts, out, g, choice = set(), 0.0, [], None, None, None
        drop = float(PLANS[kind].get("headroom_db", 0.0))       # AK-144: a plan may start with more headroom
        for attempt in range(3):            # first mix + up to two re-mixes
            choice = direct(kind, video, lib, lead_ok, context, history, now, scores, avoid, salt=attempt)
            if choice["recipe"] == "silent":
                break
            layers = layers_for(kind, choice)
            inputs, fc, used, probs = build_mix(video, kind, lib, events, dur, variant, own, layers, salt=attempt)
            for p in probs:
                if p not in side["problems"]:
                    side["problems"].append(p)
            if not fc:
                break
            out, why = _render(video, inputs, fc, tmp, extra_db, drop)
            if not out:
                side["problems"].append(why)
                break
            meas = analyse(out)
            g = gate(meas, history)
            attempts.append({"recipe": choice["key"], "bed": choice["bed"], "passed": g["passed"], "failed": g["failed"],
                             "ceiling_drop_db": round(drop, 1)})
            if g["passed"]:
                break
            ids = {c["id"] for c in g["checks"] if not c["ok"]}
            if ids & {"loudness"} and meas.get("lufs") is not None:
                extra_db += TARGET_LUFS - meas["lufs"]
            if ids & {"true_peak", "clipping"}:     # the encoder overshot: lower the ceiling and the level
                over = (meas.get("true_peak_db") or 0.0) - GATE["true_peak_max"]
                drop += max(1.0, over + 0.7)
                extra_db -= 0.5
            if ids & {"week_repeat", "spectral_balance", "no_loop"} and choice.get("bed"):
                avoid.add(choice["bed"])     # another bed next time
            if not ids & {"loudness", "week_repeat", "spectral_balance", "no_loop", "true_peak", "clipping"}:
                break                        # dead air / first second: a re-mix can't fix the picture
        side["choice"] = choice
        side["sound_recipe"] = {"key": (choice or {}).get("key", "silent"), "recipe": (choice or {}).get("recipe"),
                                "bed": (choice or {}).get("bed"), "bed_mood": (choice or {}).get("bed_mood"),
                                "lead": next((l.get("own") or l.get("track") for l in PLANS[kind].get("lead", [])), None)}
        side["attempts"] = attempts
        if not out or not choice or choice["recipe"] == "silent":
            side["problems"].append("no licensed sound usable; video kept silent and held")
            return _finish(video, side, _silence(video, tmp), history, hist_path, now)
        side["status"] = "mixed"
        bed_t = lib.get(choice["bed"]) if choice.get("bed") else None
        side["mood"] = PLANS[kind]["mood"] + (f", a thin {bed_t.get('mood_tag')} bed underneath" if bed_t else "")
        side["tracks"] = [{k: t.get(k) for k in ("id", "title", "artist", "role", "role_here", "mood",
                                                  "licence", "licence_url", "source_page", "sha256",
                                                  "start_s", "times") if t.get(k) is not None}
                          for t in used]
        return _finish(video, side, out, history, hist_path, now)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def robust_replace(src: str, dst: str, tries: int = 6, wait_s: float = 0.5, sleep=time.sleep) -> str:
    """Move src over dst on Windows, where a rename is refused (WinError 5/32) while another process
    (virus scan, indexer, a player or ffprobe) still holds either file for a moment, or when the old file's
    permissions refuse it (AK-114: the close-up video failed on 'vsound_*/out.mp4' -> the book's video).
    Retries the rename with a growing wait; then copies into dst's own folder (the copy takes that folder's
    permissions) and renames there; then overwrites dst in place. Returns how it was done; raises the last
    error only if every way failed."""
    last = None
    for i in range(tries):
        try:
            os.replace(src, dst)
            return "renamed" if i == 0 else f"renamed after {i} retr{'y' if i == 1 else 'ies'}"
        except PermissionError as e:
            last = e
            sleep(wait_s * (i + 1))
    side = dst + ".new"
    try:
        shutil.copyfile(src, side)
        for i in range(tries):
            try:
                os.replace(side, dst)
                return "copied next to it, then renamed"
            except PermissionError as e:
                last = e
                sleep(wait_s * (i + 1))
    except OSError as e:
        last = e
    finally:
        if os.path.exists(side):
            try:
                os.remove(side)
            except OSError:
                pass
    try:
        shutil.copyfile(src, dst)
        return "copied over it"
    except OSError as e:
        raise (last or e) from e


def _own_ok(t) -> bool:
    return isinstance(t, dict) and not licence_ok(t) and os.path.isfile(str(t.get("path")))


def _silence(video: str, tmp: str) -> str | None:
    """The video with a silent stereo track (what it had before AK-61), or None to leave it."""
    out = os.path.join(tmp, "silent.mp4")
    r = subprocess.run([FFMPEG, "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-i", video, "-f", "lavfi",
                        "-i", "anullsrc=r=48000:cl=stereo", "-map", "0:v:0", "-map", "1:a:0",
                        "-c:v", "copy", "-c:a", "aac", "-b:a", "96k", "-shortest",
                        "-movflags", "+faststart", out], capture_output=True, text=True)
    return out if r.returncode == 0 and duration(out) else None


def _finish(video: str, side: dict, new_file: str | None, history: list[dict] | None = None,
            hist_path: str | None = None, now: dt.datetime | None = None, end_exempt: float = 0.0) -> dict:
    if new_file:
        # AK-114: a rename keeps the file's permissions, and Windows may hold the file a moment
        how = robust_replace(new_file, video)
        if how != "renamed":
            side["moved"] = how
    m = analyse(video)
    side["loudness"] = {"lufs": m["lufs"], "true_peak_db": m["true_peak_db"],
                        "mean_volume_db": m["mean_volume_db"], "target_lufs": TARGET_LUFS}
    if side["status"] == "mixed" and (m["mean_volume_db"] is None or m["mean_volume_db"] <= SILENT_DB):
        side["status"] = "silent_fallback"
        side["problems"].append("final file measured silent")
    g = gate(m, history or [], end_exempt)
    side["measurements"] = {k: v for k, v in m.items() if k != "fingerprint"}
    side["gate"] = g
    if side["status"] == "mixed" and not g["passed"]:
        side["status"] = "held"
    side["fingerprint"] = m.get("fingerprint") or []
    side["video_sha256"] = sha256_file(video)
    write_sidecar(video, side)
    if hist_path and now is not None and side["status"] in ("mixed", "held"):
        append_history(hist_path, {"at": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "video": side["video"],
                                   "kind": side["kind"], "recipe": (side.get("sound_recipe") or {}).get("key"),
                                   "bed": (side.get("sound_recipe") or {}).get("bed"),
                                   "fingerprint": side["fingerprint"]})
    return side


def sidecar_path(video: str) -> str:
    return os.path.splitext(video)[0] + ".sound.json"


def write_sidecar(video: str, side: dict) -> None:
    p = sidecar_path(video)
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(side, f, indent=1, ensure_ascii=False)
    os.replace(tmp, p)


def read_sidecar(video: str) -> dict | None:
    try:
        with open(sidecar_path(video), encoding="utf-8") as f:
            s = json.load(f)
        return s if isinstance(s, dict) else None
    except (OSError, ValueError):
        return None


def cut_sound(base: str, cut: str, platform: str, end_exempt: float = 0.0,
              now: dt.datetime | None = None) -> dict:
    """AK-109: the sidecar of one platform cut of `base`: the base's recorded tracks and choice
    (only when the base's sidecar matches the base file) and the cut's own measurements and gate.
    Cuts of the same base are not compared with each other."""
    now = now or dt.datetime.now(dt.timezone.utc)
    b = read_sidecar(base)
    ok = bool(b) and os.path.isfile(base) and b.get("video_sha256") == sha256_file(base)
    side = {"by": SIDECAR_VERSION, "video": os.path.basename(cut), "cut_of": os.path.basename(base),
            "platform": platform, "made_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "kind": (b or {}).get("kind"), "status": (b or {}).get("status") if ok else "unknown",
            "mood": (b or {}).get("mood"), "tracks": (b or {}).get("tracks") or [] if ok else [],
            "choice": (b or {}).get("choice"), "sound_recipe": (b or {}).get("sound_recipe"),
            "problems": list((b or {}).get("problems") or []) if ok else
            ["the base clip's sound record is missing or for another version of it"],
            "platform_note": PLATFORM_NOTE}
    if ok and side["status"] == "held":
        side["status"] = "mixed"          # the cut is judged on its own measurements below
    others = [h for h in read_history(history_path_for(base), now, exclude=os.path.basename(base))]
    return _finish(cut, side, None, others, None, None, end_exempt)


def tame_peaks(video: str, over_db: float) -> str:
    """AK-202: re-encoding a cut (AAC) can push its true peak back over the gate (44 cuts withdrawn 8-11 Dec for
    "true peak -0.2 dBTP is too hot"). Limit the cut's own audio below the gate by the overshoot plus a margin,
    video stream copied, in place. -> problem ("" = done). Loudness moves well under the gate's tolerance."""
    ceiling = GATE["true_peak_max"] - max(0.0, float(over_db)) - 1.0
    tmp = video + ".peak.mp4"
    try:
        r = subprocess.run([FFMPEG, "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-i", video,
                            "-map", "0:v:0", "-map", "0:a:0", "-c:v", "copy",
                            "-af", f"alimiter=limit={10 ** (ceiling / 20):.4f}:attack=1:release=50:level=false",
                            "-c:a", "aac", "-b:a", "160k", "-ar", "48000", "-movflags", "+faststart", tmp],
                           capture_output=True, text=True)
        if r.returncode or duration(tmp) is None:
            return f"peak limiter failed: {r.stderr.strip()[-160:]}"
        os.replace(tmp, video)
        return ""
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def needs_resound(base: str) -> str:
    """'' when the base clip's sound is current (AK-109 gate, no retired track), else why not."""
    s = read_sidecar(base)
    if not s:
        return "no sound record"
    if s.get("video_sha256") != (sha256_file(base) if os.path.isfile(base) else None):
        return "sound record is for another version of the clip"
    if "gate" not in s:
        return "sound made before AK-109 (not measured)"
    retired = retired_ids()
    if any(t.get("id") in retired for t in s.get("tracks") or []):
        return "uses a retired track"
    return ""


def retired_ids(lib_dir: str = LIB_DIR) -> set:
    try:
        with open(os.path.join(lib_dir, "library.json"), encoding="utf-8") as f:
            return {t.get("id") for t in json.load(f).get("tracks", []) if isinstance(t, dict) and t.get("retired")}
    except (OSError, ValueError, AttributeError):
        return set()


def motion_signal(video: str, fps: float) -> np.ndarray:
    """Mean absolute frame-to-frame change (small grey frames) per frame: what moves on screen."""
    w, h = 54, 96
    r = subprocess.run([FFMPEG, "-nostdin", "-v", "error", "-i", video, "-vf", f"fps={fps:g},scale={w}:{h},format=gray",
                        "-f", "rawvideo", "-"], capture_output=True)
    a = np.frombuffer(r.stdout, np.uint8)
    n = a.size // (w * h)
    if r.returncode or n < 2:
        return np.zeros(0, np.float32)
    fr = a[: n * w * h].reshape(n, h, w).astype(np.float32)
    d = np.abs(np.diff(fr, axis=0)).mean((1, 2))
    return np.concatenate([[0.0], d]).astype(np.float32)


OWN_TOOL = {"video_marker": "marker", "video_calm": "marker", "video_closeup": "pencil", "video_bloom": "wash", "video_hands": "pencil",
            "video_timelapse": "pencil", "video_ai_hands": "pencil"}


def resound(video: str, kind: str, fps: float = 30.0, seed: int = 0, **kw) -> dict:
    """Re-sound an already-rendered clip: for own-sound formats the stroke signal comes from the
    clip's saved strokes (`<video>.strokes.npz`) or, failing that, from the motion on screen."""
    import stroke_sound as SS
    tool = OWN_TOOL.get(kind)
    own = None
    tmpd = ST.make_tmp_dir("vresound_")  # AK-130
    try:
        if tool:
            dur = duration(video) or 0.0
            sp = os.path.splitext(video)[0] + ".strokes.npz"
            src = "strokes saved at render"
            try:
                z = np.load(sp)
                act, spd, trn, fps = z["activity"], z["speed"], z["turns"], float(z["fps"])
            except (OSError, KeyError, ValueError):
                act, spd, trn = SS.activity_from_motion(motion_signal(video, fps))
                src = "motion on screen (clip made before strokes were saved)"
            wav = os.path.join(tmpd, f"{tool}.wav")
            write_wav(wav, SS.synth(tool, act, spd, trn, dur, seed or zlib.crc32(video.encode()) % 100000, fps))
            own = {tool: own_track(wav, f"{SS_TITLE[tool]}, synthesised from the {src}", "tools/stroke_sound.py")}
        return apply_sound(video, kind, own=own, **kw)
    finally:
        shutil.rmtree(tmpd, ignore_errors=True)


SS_TITLE = {"marker": "felt-tip marker on paper", "pencil": "pencil on paper", "wash": "soft marker wash"}


def write_wav(path: str, x: np.ndarray, sr: int = 48000) -> None:
    import wave
    pcm = (np.clip(x, -1, 1) * 32000).astype("<i2")
    with wave.open(path, "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(np.repeat(pcm[:, None], 2, 1).tobytes())


def save_strokes(video: str, activity, speed, turns, fps: float) -> None:
    """Keep the stroke signal next to the clip (a few KB) so it can be re-sounded without a re-render."""
    np.savez_compressed(os.path.splitext(video)[0] + ".strokes.npz", activity=np.asarray(activity, np.float32),
                        speed=np.asarray(speed, np.float32), turns=np.asarray(turns, np.float32), fps=float(fps))


# ----------------------------------------------------------- for reviewers ----
def audio_facts(video: str) -> dict:
    """What a reviewer needs to judge the sound, from the sidecar. Never trusts a sidecar written
    for a different version of the file. -> {"status": mixed|held|silent_fallback|unknown, ...}."""
    p = sidecar_path(video)
    try:
        with open(p, encoding="utf-8") as f:
            s = json.load(f)
        assert isinstance(s, dict)
    except FileNotFoundError:
        return {"status": "unknown", "problem": "no record of this video's sound (no .sound.json)"}
    except (OSError, ValueError, AssertionError):
        return {"status": "unknown", "problem": "the video's sound record is unreadable"}
    try:
        if s.get("video_sha256") != sha256_file(video):
            return {"status": "unknown", "problem": "the sound record is for a different version of the video"}
    except OSError:
        return {"status": "unknown", "problem": "the video file is missing"}
    loud = s.get("loudness") or {}
    tracks = [{k: t.get(k) for k in ("title", "artist", "role_here", "mood", "licence", "licence_url",
                                     "source_page")} for t in (s.get("tracks") or []) if isinstance(t, dict)]
    g = s.get("gate") if isinstance(s.get("gate"), dict) else None
    return {"status": s.get("status") if s.get("status") in ("mixed", "held", "silent_fallback") else "unknown",
            "mood": s.get("mood"), "tracks": tracks,
            "loudness_lufs": loud.get("lufs"), "true_peak_db": loud.get("true_peak_db"),
            "mean_volume_db": loud.get("mean_volume_db"),
            "recipe": (s.get("sound_recipe") or {}).get("key"),
            "choice_reason": (s.get("choice") or {}).get("reason"),
            "gate": {"passed": g.get("passed"), "failed": g.get("failed") or []} if g else None,
            "platform_note": s.get("platform_note"), "problems": s.get("problems") or []}


def licence_findings(facts: dict) -> tuple[list[str], list[str]]:
    """Deterministic guard on top of the AI: -> (reject reasons, escalations). A missing or unknown
    licence can never be approved."""
    rej, esc = [], []
    st = facts.get("status")
    if st == "unknown":
        esc.append(f"sound not checked: {facts.get('problem') or 'unknown'}")
        return rej, esc
    if st == "silent_fallback":
        esc.append("video has no sound (no licensed track was usable)")
        return rej, esc
    if not facts.get("tracks"):
        esc.append("video has sound but no track is recorded")
    for t in facts.get("tracks") or []:
        why = licence_ok(t)
        if why:
            rej.append(f"sound licence problem: {t.get('title') or '?'}: {why}")
    m = facts.get("mean_volume_db")
    if isinstance(m, (int, float)) and m <= SILENT_DB:
        esc.append("video sound measures as silent")
    return rej, esc


def gate_findings(facts: dict) -> list[str]:
    """AK-109: why the video goes back for its sound ([] = fine). Silent and failed-gate videos go
    back; a sidecar made before the gate existed is not judged here (licence_findings still is)."""
    st = facts.get("status")
    if st == "silent_fallback":
        return ["S1: the video has no sound (held by the sound step)"]
    g = facts.get("gate")
    if st in ("mixed", "held") and g and not g.get("passed"):
        return ["S1: sound fails its measured checks: " + "; ".join(g.get("failed") or ["see the sound record"])]
    return []


# ------------------------------------------------------------------- CLI ----
def resound_manifest(mdir: str, lib_dir: str = LIB_DIR) -> list[dict]:
    """Re-sound every video listed in <mdir>/manifest.json and record it on each asset."""
    mpath = os.path.join(mdir, "manifest.json")
    with open(mpath, encoding="utf-8") as f:
        man = json.load(f)
    done = []
    for a in man.get("assets", []):
        kind = a.get("type")
        if kind not in PLANS:
            continue
        v = os.path.join(mdir, a["path"].replace("\\", "/"))
        ev = (a.get("flip_times") or flip_times(len(a.get("design_ids") or []))
              if kind == "video_flipthrough" else None)
        side = resound(v, kind, events=ev, lib_dir=lib_dir, context={"platforms": a.get("platforms")})
        a["sound"] = summary(side)
        done.append(side)
        print(f"{os.path.basename(v)}: {side['status']}  {side['loudness']['lufs']} LUFS  "
              f"{(side.get('sound_recipe') or {}).get('key')}  "
              + (f"failed: {side['gate']['failed']}" if not side["gate"]["passed"] else "gate passed"))
    tmp = mpath + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(man, f, indent=2, ensure_ascii=False)
    os.replace(tmp, mpath)
    return done


def summary(side: dict) -> dict:
    return {"status": side["status"], "sidecar": os.path.basename(sidecar_path(side["video"])),
            "tracks": [{"id": t["id"], "licence": t["licence"]} for t in side["tracks"]],
            "lufs": side["loudness"]["lufs"], "recipe": (side.get("sound_recipe") or {}).get("key"),
            "gate_passed": bool((side.get("gate") or {}).get("passed"))}


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print(__doc__)
        sys.exit(2)
    res = resound_manifest(sys.argv[1])
    sys.exit(0 if res and all(s["status"] == "mixed" for s in res) else 1)
