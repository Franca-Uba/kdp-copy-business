#!/usr/bin/env python3
"""Render missing real-paper close-up videos while the laptop is quiet (AK-72).

A close-up takes about 5 minutes and a few hundred MB, and this laptop has 7.8 GB shared
with everything else. So this runner only renders when it is safe:

  * at least --need-mb of memory is Available (default 700), checked before EVERY video;
  * no AI job is running: it takes the shared AI lock (ai_runtime) for the length of one
    render, so a claude process and a render never run together. AI jobs simply wait
    their turn (their own lock wait is 15 minutes; a render is about 5);
  * one video at a time, and it stops at --until (default 07:30 local).

It only appends to a book's manifest (g6_paper_video is idempotent), and it is safe to run
again: books that already have their close-ups are skipped.

  python tools/agents/g6_paper_video_night.py [--root R] [--n 2] [--need-mb 700] [--until 07:30]
      [--book cottagecore-kitchen]

Exit: 0 everything wanted exists, 3 gave up waiting (memory or lock), 2 a render failed.
Log: data/logs/paper_video_night.log
"""
from __future__ import annotations

import argparse
import datetime as dt
import glob
import json
import os
import subprocess
import sys
import time

AGENTS = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(AGENTS))
sys.path.insert(0, AGENTS)
import ai_runtime as AI  # noqa: E402

KIND = "video_closeup"


def missing(manifest_path: str, n: int) -> int:
    """How many close-ups this book still needs. A manifest we can't read needs none: never guess."""
    try:
        with open(manifest_path, encoding="utf-8") as f:
            m = json.load(f)
        base = os.path.dirname(manifest_path)
        have = sum(1 for a in m["assets"] if isinstance(a, dict) and a.get("type") == KIND
                   and os.path.exists(os.path.join(base, str(a.get("path", "")))))
        return max(0, n - have)
    except (OSError, ValueError, KeyError, TypeError):
        return 0


def deadline(until: str, now: dt.datetime) -> dt.datetime:
    h, m = (int(x) for x in until.split(":"))
    end = now.replace(hour=h, minute=m, second=0, microsecond=0)
    return end if end > now else end + dt.timedelta(days=1)


def run(root: str, n: int, need_mb: int, until: str, book: str | None, poll_s: float = 60.0,
        mem=AI.mem_status, runner=subprocess.run, now=dt.datetime.now, sleep=time.sleep, log=print) -> int:
    pat = os.path.join(root, "out", book or "*", "marketing", "manifest.json")
    end = deadline(until, now())
    rc_all = 0
    while True:
        todo = [(p, missing(p, n)) for p in sorted(glob.glob(pat))]
        todo = [(p, k) for p, k in todo if k > 0]
        if not todo:
            log("nothing left to render")
            return rc_all
        if now() >= end:
            log(f"GAVE UP at {until}: {sum(k for _, k in todo)} close-up(s) still missing")
            return 3
        try:
            st = mem()
            avail = st["avail_mb"] if st else None
        except OSError:
            avail = None
        if avail is None or avail < need_mb:        # can't tell counts as "not enough"
            sleep(poll_s)
            continue
        if not AI.acquire(root, 0, 1500):           # an AI job is running: let it finish
            sleep(poll_s)
            continue
        try:
            p, k = todo[0]
            have = n - k
            log(f"rendering close-up {have + 1} of {n} for {os.path.basename(os.path.dirname(os.path.dirname(p)))}"
                f" with {avail} MB available")
            r = runner([sys.executable.replace("pythonw.exe", "python.exe"),
                        os.path.join(AGENTS, "g6_paper_video.py"), "--manifest", p, "--n", str(have + 1)],
                       cwd=root, capture_output=True, text=True, timeout=1500)
            log((r.stdout or "").strip()[-300:] or "(no output)")
            if r.returncode:
                log(f"FAILED (exit {r.returncode}): {(r.stderr or '').strip()[-300:]}")
                return 2
        except subprocess.TimeoutExpired:
            log("FAILED: the render took more than 25 minutes and was stopped")
            return 2
        finally:
            AI.release(root)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--root", default=REPO)
    ap.add_argument("--n", type=int, default=2)
    ap.add_argument("--need-mb", type=int, default=700)
    ap.add_argument("--until", default="07:30")
    ap.add_argument("--book", default=None)
    a = ap.parse_args(argv)
    try:
        deadline(a.until, dt.datetime.now())
    except ValueError:
        print(f"bad --until {a.until!r}, want HH:MM")
        return 2
    logp = os.path.join(a.root, "data", "logs", "paper_video_night.log")
    os.makedirs(os.path.dirname(logp), exist_ok=True)

    def log(msg: str) -> None:
        line = f"{dt.datetime.now().isoformat(timespec='seconds')} {msg}"
        with open(logp, "a", encoding="utf-8") as f:
            f.write(line + "\n")
        try:
            print(line, flush=True)
        except (OSError, ValueError, AttributeError):      # pythonw has no console
            pass

    log(f"start: n={a.n}, need {a.need_mb} MB, until {a.until}, book {a.book or 'all'}")
    return run(a.root, a.n, a.need_mb, a.until, a.book, log=log)


if __name__ == "__main__":
    sys.exit(main())
