#!/usr/bin/env python3
"""G7 daily run (AK-56): sales tracking and the kill rule, every day, on their own.

Until AK-56 nothing ran the three G7 agents, so a KDP report dropped in the inbox
was never imported and the kill rule was never re-scored. This runs them in
dependency order, in one process (the laptop has little free RAM):

  1. g7_outcome_sampler import   - imports anything in data/kdp_reports/inbox/
  2. g7_scorekeeper              - HIT / NOT HIT per title, kill rule
  3. g7_threshold_tuner          - gate threshold proposals (only after 10 outcomes)
  4. g7_growth_lead              - the buyer's path end to end: the one bottleneck, next 3 actions (AK-88)

Each agent rewrites its own data/state and data/needs file. Until a book is live
every step is an honest no-op: the inbox is empty (SKIPPED), there is no title to
score (WAITING), there are no outcomes to tune on (WAITING). Nothing here touches
KDP or the network, and nothing calls Canopy.

    python tools/g7_daily.py [--root DIR] [--log FILE]

Exit 0 = every step ran (a KILL verdict is a result, not a failure); 1 = a step failed.
Scheduled by tools/install_g7_schedule.ps1 ("KDP G7 sales daily").
"""
from __future__ import annotations

import argparse
import datetime as dt
import io
import sys
import traceback
from contextlib import redirect_stdout
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "tools" / "agents"))

import g7_outcome_sampler  # noqa: E402
import g7_scorekeeper  # noqa: E402
import g7_threshold_tuner  # noqa: E402
import g7_growth_lead  # noqa: E402

# (agent_id, module, argv after the common --db/--state/--needs, exit codes that are results)
STEPS = [
    ("g7_outcome_sampler", g7_outcome_sampler, ["import"], {0}),
    ("g7_scorekeeper", g7_scorekeeper, [], {0, 3}),          # 3 = kill rule says KILL
    ("g7_threshold_tuner", g7_threshold_tuner, [], {0}),
    ("g7_growth_lead", g7_growth_lead, [], {0}),             # AK-88: last, so it reads today's sales state
]


def run(root: Path, log=print) -> int:
    data = root / "data"
    g7_outcome_sampler.REPORTS = data / "kdp_reports"    # the inbox follows --root too
    bad = 0
    for aid, mod, extra, ok in STEPS:
        common = ["--db", str(data / "archive.db"), "--state", str(data / "state" / f"{aid}.json"),
                  "--needs", str(data / "needs" / f"{aid}.json")]
        buf = io.StringIO()
        try:
            with redirect_stdout(buf):
                rc = mod.main(common + extra)
        except SystemExit as e:          # argparse refusing its input
            rc = e.code if isinstance(e.code, int) else 2
        except Exception:
            rc = 1
            buf.write(traceback.format_exc())
        out = [ln for ln in buf.getvalue().splitlines() if ln.strip()]
        log(f"  {aid}: exit {rc}: {out[0] if out else '(no output)'}"[:300])
        if rc not in ok:
            bad += 1
            for ln in out[-6:]:
                log("    " + ln[:300])
    return 1 if bad else 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="G7 daily run (AK-56)")
    ap.add_argument("--root", type=Path, default=REPO, help="the folder holding data/ (tests use a temp copy)")
    ap.add_argument("--log", type=Path, help="append a dated line per step to this file")
    a = ap.parse_args(argv)
    lines: list[str] = []

    def log(s: str) -> None:
        lines.append(s)
        print(s)

    log(f"=== G7 daily {dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds')}")
    rc = run(a.root, log)
    log(f"=== {'OK' if rc == 0 else 'FAILED'}")
    if a.log:
        a.log.parent.mkdir(parents=True, exist_ok=True)
        with open(a.log, "a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
    return rc


if __name__ == "__main__":
    sys.exit(main())
