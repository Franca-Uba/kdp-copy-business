#!/usr/bin/env python3
"""AK-109: the sound of the tool on paper, synthesised from the strokes on screen (own work).

The lead sound of every colour-along video (docs/research/g6_sound.md: "asmr" is the third most
common title word among colouring videos over 1M views; the tool on paper is the sound). Method:
friction sound as band-limited noise whose level follows the stroke speed, with stick-slip squeak
for felt tips (Farnell, "Designing Sound", friction chapter), plus paper tooth and a room tone.

  marker   felt tip: a soft, broad drag (~1.2 kHz) and short stick-slip squeaks at turns,
           a cap pulled off at the start and clicked back on at the end
  pencil   graphite: a narrower, brighter scratch (2.7-4.9 kHz by hardness), hatching rate
           from the stroke speed, dense paper grain, the pencil set down at the start
  wash     the colour-bloom animation: a gentle, low marker wash that follows how fast colour
           spreads on screen (no squeaks), a cap click at the start

Every stroke gets its own small pitch, level and timing offset (seeded), so nothing loops.
Input: per-frame `activity` (0/1 tool on paper), `speed` (pixels per frame) and `turns` (1 where
the stroke reverses). A video with no strokes gives room tone only, never an error.
"""
from __future__ import annotations

import math

import numpy as np

SR = 48000
TOOLS = ("marker", "pencil", "wash")
# centre Hz, band width (log-sigma), squeak rate per stroke-second, grain rate per second
VOICES = {"marker": (1250.0, 0.80, 0.55, 90.0),
          "pencil": (3800.0, 0.50, 0.0, 420.0),
          "wash": (900.0, 0.85, 0.0, 40.0)}


def _band(rng, n: int, centre: float, width: float, low_shelf: float = 0.0) -> np.ndarray:
    spec = np.fft.rfft(rng.standard_normal(n).astype(np.float32))
    f = np.fft.rfftfreq(n, 1 / SR)
    lf = np.log(np.maximum(f, 1.0))
    g = np.exp(-((lf - math.log(centre)) ** 2) / (2 * width ** 2))
    if low_shelf:
        g = g + low_shelf * np.exp(-((lf - math.log(centre * 0.33)) ** 2) / (2 * 0.5 ** 2))
    x = np.fft.irfft(spec * g, n).astype(np.float32)
    return x / (np.abs(x).max() + 1e-6)


def _smooth(x: np.ndarray, k: int) -> np.ndarray:
    k = max(1, int(k))
    return np.convolve(x, np.ones(k, np.float32) / k, mode="same").astype(np.float32)


def strokes(activity: np.ndarray) -> list[tuple[int, int]]:
    """(first frame, end frame) of each run of tool-on-paper frames."""
    a = np.concatenate([[0], (np.asarray(activity) > 0).astype(np.int8), [0]])
    d = np.diff(a)
    return list(zip(np.nonzero(d == 1)[0].tolist(), np.nonzero(d == -1)[0].tolist()))


def _click(rng, n: int, at: float, kind: str) -> np.ndarray:
    """A short percussive event at `at` seconds: cap off/on (plastic) or pencil set down (wood)."""
    out = np.zeros(n, np.float32)
    i = int(at * SR)
    if i >= n - 10 or i < 0:
        return out
    L = min(n - i, int(0.09 * SR))
    t = np.arange(L) / SR
    snap = rng.standard_normal(L).astype(np.float32) * np.exp(-t / 0.0025)
    if kind == "cap_off":        # a pop: bright snap then a hollow body resonance
        body = np.sin(2 * math.pi * 640 * t) * np.exp(-t / 0.018) * 0.6
        tail = np.sin(2 * math.pi * 1450 * t) * np.exp(-t / 0.008) * 0.3
    elif kind == "cap_on":       # a click: shorter, higher
        body = np.sin(2 * math.pi * 980 * t) * np.exp(-t / 0.010) * 0.5
        tail = np.sin(2 * math.pi * 2600 * t) * np.exp(-t / 0.004) * 0.3
    else:                        # pencil laid on paper: soft wooden tick
        body = np.sin(2 * math.pi * 1180 * t) * np.exp(-t / 0.012) * 0.45
        tail = 0.0
    out[i:i + L] = 0.55 * snap + body + tail
    return out


def synth(tool: str, activity, speed, turns, seconds: float, seed: int, fps: float,
          hardness: float = 1.0) -> np.ndarray:
    """Mono float32 in -1..1, `seconds` long. `hardness` scales the pencil's pitch (0.7 soft .. 1.3 hard)."""
    if tool not in VOICES:
        raise ValueError(f"unknown tool {tool!r} (one of {', '.join(TOOLS)})")
    rng = np.random.default_rng(seed)
    n = int(round(seconds * SR))
    act = np.asarray(activity, np.float32)
    spd = np.asarray(speed, np.float32) if speed is not None else act.copy()
    trn = np.asarray(turns, np.float32) if turns is not None else np.zeros_like(act)
    nf = len(act)
    room = _smooth(rng.standard_normal(n).astype(np.float32), 48) * 0.012     # quiet room, never dead air
    if nf == 0 or n == 0:
        return np.clip(room, -1, 1)
    centre, width, squeak_rate, grain_rate = VOICES[tool]
    if tool == "pencil":
        centre *= float(np.clip(hardness, 0.6, 1.4))
    # three pitch voices; each stroke mixes them with its own weights -> per-stroke pitch variation
    pitches = (0.93, 1.0, 1.07)
    voices = [_band(rng, n, centre * p, width, 0.35 if tool != "pencil" else 0.0) for p in pitches]
    t = np.arange(n) / SR
    fr = np.clip((t * fps).astype(int), 0, nf - 1)
    sp = np.clip(spd / (np.percentile(spd[act > 0], 90) + 1e-6 if (act > 0).any() else 1.0), 0, 1.5)
    gate = act.copy()
    weights = np.zeros((3, nf), np.float32)
    level = np.zeros(nf, np.float32)
    runs = strokes(act)
    for a, b in runs:
        w = rng.dirichlet((2.0, 2.0, 2.0)).astype(np.float32)
        weights[:, a:b] = w[:, None]
        level[a:b] = float(np.clip(rng.normal(1.0, 0.12), 0.7, 1.3))
        jitter = int(rng.integers(0, 2))                    # 0-1 frame (0-40 ms) later onset
        if jitter and b - a > 2:
            gate[a:a + jitter] = 0.0
    # frame-rate envelopes -> sample rate, softened so stroke edges don't click
    k = int(SR * (0.03 if tool == "wash" else 0.018))
    env_f = gate * level * (0.45 + 0.55 * np.clip(sp, 0, 1)) + (0.45 * trn if tool == "marker" else 0.0)
    env = _smooth(env_f[fr], k)
    if tool == "pencil":   # hatching: level swings with each back-and-forth, rate from the speed
        rate = 3.8 + 2.6 * np.clip(sp[fr], 0, 1)
        phase = 2 * math.pi * np.cumsum(rate) / SR
        env *= 0.35 + 0.65 * np.abs(np.sin(phase + 0.5 * np.sin(2 * math.pi * 0.6 * t)))
    tex = 0.7 + 0.3 * _smooth(rng.standard_normal(n).astype(np.float32), SR // 60) * 6.0     # paper tooth
    tex = np.clip(tex, 0.3, 1.3)
    body = np.zeros(n, np.float32)
    for v in range(3):
        body += voices[v] * _smooth(weights[v][fr], k)
    out = 0.34 * body * env * tex
    # paper grain: sparse tiny clicks, denser when moving fast
    lam = grain_rate * env / max(1e-6, float(env.max() or 1.0)) / SR
    hits = (rng.random(n) < lam).astype(np.float32) * rng.uniform(0.3, 1.0, n).astype(np.float32)
    grain = np.convolve(hits, np.exp(-np.arange(int(0.003 * SR)) / (0.0008 * SR)).astype(np.float32),
                        mode="same")                         # soft ticks, not hard clicks (they overshoot in AAC)
    hp = grain - _smooth(grain, 12)
    out += (0.06 if tool == "pencil" else 0.035) * hp
    # felt-tip stick-slip squeaks: short pitched chirps, mostly at turns, a few mid-stroke
    if squeak_rate > 0:
        cand = set(np.nonzero(trn > 0)[0].tolist())
        stroke_s = float(act.sum()) / fps
        for _ in range(rng.poisson(squeak_rate * stroke_s * 0.5)):
            if runs:
                a, b = runs[int(rng.integers(0, len(runs)))]
                cand.add(int(rng.integers(a, max(a + 1, b))))
        for f0 in sorted(cand):
            if rng.random() > 0.6:
                continue
            i0 = int(f0 / fps * SR + rng.integers(0, int(0.03 * SR)))
            L = int(rng.uniform(0.04, 0.12) * SR)
            if i0 + L >= n:
                continue
            tt = np.arange(L) / SR
            f = rng.uniform(1700, 3100) * (1 + 0.04 * np.sin(2 * math.pi * rng.uniform(18, 30) * tt))
            ph = 2 * math.pi * np.cumsum(f) / SR
            shape = np.sin(math.pi * tt / tt[-1]) ** 2
            out[i0:i0 + L] += 0.05 * rng.uniform(0.5, 1.0) * np.sin(ph) * shape
    # the tool arriving and leaving
    if runs:
        first, last = runs[0][0] / fps, runs[-1][1] / fps
        if tool == "pencil":
            out += 0.5 * _click(rng, n, max(0.03, first - 0.12), "tap")
        else:
            out += 0.6 * _click(rng, n, max(0.03, min(first - 0.25, 0.3)), "cap_off")
            if tool == "marker":
                out += 0.55 * _click(rng, n, min(seconds - 0.2, last + 0.35), "cap_on")
    return np.clip(out + room, -1, 1).astype(np.float32)


def activity_from_growth(T: np.ndarray, seconds: float, fps: float, edge: float) -> tuple:
    """For the colour bloom: per frame, how much colour is arriving (pixels whose reveal time falls
    in the frame's window). -> (activity, speed) with speed normalised to 0..25."""
    v = np.asarray(T, np.float64).ravel()
    v = v[np.isfinite(v)]
    nfr = int(round(seconds * fps))
    if v.size == 0 or nfr == 0:
        return np.zeros(nfr, np.float32), np.zeros(nfr, np.float32)
    h, _ = np.histogram(v, bins=nfr, range=(0, seconds))
    g = np.convolve(h.astype(np.float64), np.ones(max(1, int(edge * fps))), mode="same")
    g = g / (g.max() + 1e-9)
    act = (g > 0.04).astype(np.float32)
    return act, (25.0 * g).astype(np.float32)


def activity_from_motion(motion: np.ndarray) -> tuple:
    """For clips rendered before AK-109 (no strokes saved): per-frame motion energy on screen as
    the stroke signal. -> (activity, speed, turns)."""
    m = np.asarray(motion, np.float32)
    if m.size == 0:
        return m, m, m
    thr = max(0.25, float(np.percentile(m, 35)))
    act = (m > thr).astype(np.float32)
    spd = 25.0 * np.clip(m / (np.percentile(m, 95) + 1e-6), 0, 1.2)
    turns = np.zeros_like(m)
    d = np.diff(m, prepend=m[:1])
    turns[(d < -np.percentile(np.abs(d), 92)) & (act > 0)] = 1.0     # a sharp slow-down reads as a turn
    return act, spd.astype(np.float32), turns
