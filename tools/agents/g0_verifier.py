"""G0 Verifier (AK-24): checks every agent's files against docs/AGENT-CONTRACT.md.

A gate, not a report (research: docs/research/g0_verifier.md). For each agent it checks
  - data/state/<id>.json   schema, enums, timestamps, that inputs/outputs exist
  - data/needs/<id>.json   schema, kinds, ids, money items pointing at AK-8
  - tests/test_<id>.py     exists and has at least one broken-input test
and writes a `quality` block back into that agent's state file (only if the file is
readable; a corrupt file is reported, never rewritten). Every verdict is also kept in
data/state/g0_verifier.json, because agents rewrite their own state on every run.

    python tools/agents/g0_verifier.py                 # check all, write quality blocks
    python tools/agents/g0_verifier.py --dry-run       # check, write nothing
    python tools/agents/g0_verifier.py --agent g2_concept_writer --run-tests
    python tools/agents/g0_verifier.py --json          # print the full report

Exit codes: 0 every agent PASS or WARN, 1 at least one FAIL, 2 bad usage.
Stdlib only. Never raises on bad input: bad input is what it exists to catch.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
AGENT_ID = "g0_verifier"

STATE_REQUIRED = ("agent_id", "name", "group", "kind", "status", "reason", "ticket", "last_run",
                  "last_result", "inputs", "outputs", "metrics", "quality", "honesty")
KINDS = ("code", "AI", "you")
STATUSES = ("LIVE", "PARTLY BUILT", "WAITING", "BEING BUILT", "NOT BUILT YET")
RESULTS = ("OK", "FAILED", "SKIPPED", None)
HONESTY = ("live", "delayed", "not yet checked", "simulated")
GROUPS = tuple(f"G{i}" for i in range(8))
NEED_REQUIRED = ("id", "what", "where", "why", "when", "effort", "blocks", "ticket", "kind")
NEED_KINDS = ("account", "decision", "money", "approval", "info")
ID_RE = re.compile(r"^g[0-7]_[a-z0-9_]+$")
TICKET_RE = re.compile(r"^AK-\d+$")
BROKEN_TEST_RE = re.compile(r"def test_\w*(broken|bad|corrupt|missing|invalid|malformed|empty|refuse|garbage|wrong)\w*",
                            re.I)
TEST_TIMEOUT_S = 900


def utcnow() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def iso(t: dt.datetime) -> str:
    return t.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(s) -> dt.datetime | None:
    if not isinstance(s, str):
        return None
    try:
        t = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else None  # a time without a zone is ambiguous: reject


def read_json(path: Path):
    """(data, error). Never raises."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None, "missing"
    except OSError as e:
        return None, f"unreadable: {e}"
    except UnicodeDecodeError as e:  # raised by read_text, not json.loads (caught by a broken-input test)
        return None, f"not UTF-8 text: {e.reason}"
    try:
        return json.loads(text), None
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        return None, f"not valid JSON: {e}"


def write_json_atomic(path: Path, data) -> None:
    """Temp file then rename, per the contract."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
            f.write("\n")
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


class Report:
    def __init__(self, agent_id: str):
        self.agent_id = agent_id
        self.checks = 0
        self.errors: list[str] = []
        self.warnings: list[str] = []

    def check(self, ok: bool, msg: str, severity: str = "error") -> bool:
        self.checks += 1
        if not ok:
            (self.errors if severity == "error" else self.warnings).append(msg)
        return ok

    @property
    def verdict(self) -> str:
        return "FAIL" if self.errors else ("WARN" if self.warnings else "PASS")

    @property
    def score(self) -> float:
        if not self.checks:
            return 0.0
        failed = len(self.errors) + 0.5 * len(self.warnings)
        return round(max(0.0, 1 - failed / self.checks), 2)

    def note(self) -> str:
        if self.errors:
            return f"{len(self.errors)} problem(s): " + "; ".join(self.errors[:3])
        if self.warnings:
            return f"passes, {len(self.warnings)} warning(s): " + "; ".join(self.warnings[:3])
        return f"all {self.checks} checks pass"

    def as_dict(self) -> dict:
        return {"agent_id": self.agent_id, "verdict": self.verdict, "score": self.score, "checks": self.checks,
                "errors": self.errors, "warnings": self.warnings, "note": self.note()}


def _rel_exists(root: Path, p) -> bool:
    if not isinstance(p, str) or not p.strip():
        return False
    p = re.sub(r"\s+\(.*\)\s*$", "", p.strip())  # agents annotate paths: "data/archive.db (gate1_results)"
    path = Path(p)
    return (path if path.is_absolute() else root / path).exists()


def check_state(root: Path, agent_id: str, r: Report, now: dt.datetime) -> dict | None:
    """Returns the parsed state when it is a JSON object (so quality can be written), else None."""
    path = root / "data" / "state" / f"{agent_id}.json"
    data, err = read_json(path)
    if not r.check(err is None, f"state file {err}"):
        return None
    if not r.check(isinstance(data, dict), "state file is not a JSON object"):
        return None
    missing = [k for k in STATE_REQUIRED if k not in data]
    r.check(not missing, f"state missing fields: {', '.join(missing)}")
    r.check(data.get("agent_id") == agent_id, f"agent_id {data.get('agent_id')!r} does not match file name")
    r.check(isinstance(data.get("name"), str) and data["name"].strip() != "", "name is empty")
    r.check(data.get("group") in GROUPS, f"group {data.get('group')!r} is not G0-G7")
    if isinstance(data.get("group"), str) and data.get("group") in GROUPS:
        r.check(agent_id[:2] == data["group"].lower(), f"agent_id prefix does not match group {data['group']}",
                "warning")
    r.check(data.get("kind") in KINDS, f"kind {data.get('kind')!r} not one of {KINDS}")
    status = data.get("status")
    r.check(status in STATUSES, f"status {status!r} not one of {STATUSES}")
    r.check(isinstance(data.get("reason"), str) and data["reason"].strip() != "", "reason is empty")
    r.check(isinstance(data.get("ticket"), str) and bool(TICKET_RE.match(data["ticket"])),
            f"ticket {data.get('ticket')!r} is not AK-<n>")
    r.check(data.get("last_result") in RESULTS, f"last_result {data.get('last_result')!r} not one of OK/FAILED/SKIPPED/null")
    lr = data.get("last_run")
    if lr is not None:
        t = parse_iso(lr)
        if r.check(t is not None, f"last_run {lr!r} is not an ISO time with a zone"):
            r.check(t <= now + dt.timedelta(minutes=5), f"last_run {lr} is in the future")
    if status == "LIVE":
        r.check(lr is not None, "LIVE but has never run (last_run is null)")
        r.check(data.get("last_result") != "FAILED", "LIVE but the last run FAILED", "warning")
    r.check(data.get("honesty") in HONESTY, f"honesty {data.get('honesty')!r} not one of {HONESTY}")
    if status == "LIVE" and data.get("honesty") == "simulated":
        r.warnings.append("LIVE but its data is labelled simulated")
    inputs = data.get("inputs")
    if r.check(isinstance(inputs, list), "inputs is not a list"):
        gone = [p for p in inputs if not _rel_exists(root, p)]
        r.check(not gone, f"inputs not found: {', '.join(map(str, gone[:3]))}", "warning")
    outputs = data.get("outputs")
    if r.check(isinstance(outputs, list), "outputs is not a list"):
        bad = [o for o in outputs if not (isinstance(o, dict) and {"label", "path", "kind"} <= o.keys())]
        r.check(not bad, f"{len(bad)} output(s) lack label/path/kind")
        gone = [o.get("path") for o in outputs if isinstance(o, dict) and "path" in o and not _rel_exists(root, o["path"])]
        r.check(not gone, f"outputs not found: {', '.join(map(str, gone[:3]))}")
        for o in outputs:
            if isinstance(o, dict) and o.get("kind") == "json" and _rel_exists(root, o.get("path")):
                p = Path(o["path"])
                _, e = read_json(p if p.is_absolute() else root / p)
                r.check(e is None, f"output {o['path']} {e}")
    metrics = data.get("metrics")
    if r.check(isinstance(metrics, dict), "metrics is not an object"):
        nonnum = [k for k, v in metrics.items() if isinstance(v, bool) or not isinstance(v, (int, float, type(None)))]
        r.check(not nonnum, f"metrics not numeric (the dashboard charts them): {', '.join(nonnum[:3])}", "warning")
    q = data.get("quality")
    if r.check(isinstance(q, dict), "quality is not an object"):
        # an agent must not grade itself: a score here without our checked_at means it was self-assigned
        if q.get("score") is not None and not q.get("checked_at") and agent_id != AGENT_ID:
            r.warnings.append("quality.score was set by the agent itself, not by the verifier")
    return data


def check_needs(root: Path, agent_id: str, r: Report) -> int:
    path = root / "data" / "needs" / f"{agent_id}.json"
    data, err = read_json(path)
    if not r.check(err is None, f"needs file {err} (an agent with no needs writes [])"):
        return 0
    if not r.check(isinstance(data, list), "needs file is not a JSON list"):
        return 0
    seen = set()
    for i, n in enumerate(data):
        tag = f"need #{i + 1}"
        if not r.check(isinstance(n, dict), f"{tag} is not an object"):
            continue
        tag = f"need {n.get('id', '#' + str(i + 1))!r}"
        missing = [k for k in NEED_REQUIRED if k not in n]
        r.check(not missing, f"{tag} missing: {', '.join(missing)}")
        empty = [k for k in ("id", "what", "where", "why", "when", "effort")
                 if k in n and not (isinstance(n[k], str) and n[k].strip())]
        r.check(not empty, f"{tag} has empty text in: {', '.join(empty)}")
        r.check(n.get("kind") in NEED_KINDS, f"{tag} kind {n.get('kind')!r} not one of {NEED_KINDS}")
        r.check(isinstance(n.get("blocks"), list), f"{tag} blocks is not a list")
        r.check(isinstance(n.get("ticket"), str) and bool(TICKET_RE.match(n.get("ticket") or "")),
                f"{tag} ticket {n.get('ticket')!r} is not AK-<n>")
        nid = n.get("id")
        r.check(nid not in seen, f"{tag} id is duplicated")
        seen.add(nid)
        if isinstance(nid, str):
            r.check(nid.startswith(agent_id), f"{tag} id should start with {agent_id}", "warning")
        if n.get("kind") == "money":
            text = json.dumps(n)
            r.check("AK-8" in text, f"{tag} is a money item but does not point at AK-8", "warning")
    return len(data)


def check_tests(root: Path, agent_id: str, r: Report, run: bool) -> str:
    path = root / "tests" / f"test_{agent_id}.py"
    if not r.check(path.exists(), f"no tests/test_{agent_id}.py"):
        return "missing"
    try:
        src = path.read_text(encoding="utf-8", errors="replace")
    except OSError as e:
        r.check(False, f"tests unreadable: {e}")
        return "unreadable"
    r.check(bool(BROKEN_TEST_RE.search(src)), "tests have no broken-input case (test_*broken/bad/corrupt/missing...)")
    if not run:
        return "not run"
    try:
        p = subprocess.run([sys.executable, "-m", "unittest", "-q", str(path.relative_to(root))], cwd=root,
                           capture_output=True, text=True, timeout=TEST_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        r.check(False, f"tests timed out after {TEST_TIMEOUT_S}s")
        return "timeout"
    r.check(p.returncode == 0, "tests fail: " + (p.stderr.strip().splitlines() or ["?"])[-1])
    return "pass" if p.returncode == 0 else "fail"


def discover(root: Path) -> list[str]:
    ids = set()
    for sub in ("state", "needs"):
        d = root / "data" / sub
        if d.is_dir():
            ids |= {p.stem for p in d.glob("*.json")}
    return sorted(ids)


def verify_agent(root: Path, agent_id: str, now: dt.datetime, run_tests: bool = False) -> tuple[Report, dict | None, dict]:
    r = Report(agent_id)
    extra = {}
    if not r.check(bool(ID_RE.match(agent_id)), f"file name {agent_id!r} is not g<0-7>_<name>"):
        return r, None, extra
    state = check_state(root, agent_id, r, now)
    extra["needs"] = check_needs(root, agent_id, r)
    extra["tests"] = check_tests(root, agent_id, r, run_tests)
    return r, state, extra


def quality_block(r: Report, now: dt.datetime) -> dict:
    return {"checked_by": AGENT_ID, "score": r.score, "verdict": r.verdict, "note": r.note(), "checked_at": iso(now)}


def write_quality(root: Path, agent_id: str, r: Report, now: dt.datetime) -> bool:
    """Patch only the quality key; re-read just before writing so a fresh agent write is not lost."""
    path = root / "data" / "state" / f"{agent_id}.json"
    data, err = read_json(path)
    if err or not isinstance(data, dict) or data.get("agent_id") != agent_id:
        return False  # never rewrite a file we could not read cleanly
    data["quality"] = quality_block(r, now)
    write_json_atomic(path, data)
    return True


def run(root: Path, agents: list[str] | None = None, dry_run: bool = False, run_tests: bool = False,
        now: dt.datetime | None = None) -> dict:
    now = now or utcnow()
    ids = agents or discover(root)
    results = []
    for aid in ids:
        if aid == AGENT_ID:
            continue  # checked last, after our own state is written
        r, state, extra = verify_agent(root, aid, now, run_tests)
        written = False if dry_run or state is None else write_quality(root, aid, r, now)
        results.append({**r.as_dict(), **extra, "quality_written": written})
    counts = {v: sum(1 for x in results if x["verdict"] == v) for v in ("PASS", "WARN", "FAIL")}
    report = {"checked_at": iso(now), "agents": results, "counts": counts}
    if not dry_run:
        write_own_state(root, report, now)
        write_json_atomic(root / "data" / "needs" / f"{AGENT_ID}.json", [])
        # finally verify ourselves with the same rules
        r, state, extra = verify_agent(root, AGENT_ID, now, False)
        if state is not None:
            write_quality(root, AGENT_ID, r, now)
        report["self"] = r.as_dict()
    return report


def write_own_state(root: Path, report: dict, now: dt.datetime) -> None:
    c = report["counts"]
    n = len(report["agents"])
    failing = [a["agent_id"] for a in report["agents"] if a["verdict"] == "FAIL"]
    reason = (f"checked {n} agents: {c['PASS']} pass, {c['WARN']} warn, {c['FAIL']} fail"
              + (f" ({', '.join(failing[:4])})" if failing else ""))
    state = {
        "agent_id": AGENT_ID, "name": "Verifier", "group": "G0", "kind": "code", "status": "LIVE",
        "reason": reason, "ticket": "AK-24", "last_run": iso(now),
        "last_result": "OK",  # the verifier ran; agents failing is a finding, not a verifier failure
        "inputs": ["docs/AGENT-CONTRACT.md", "data/state/", "data/needs/"],
        "outputs": [{"label": "Verdicts per agent", "path": f"data/state/{AGENT_ID}.json", "kind": "json"}],
        "metrics": {"agents_checked": n, "pass": c["PASS"], "warn": c["WARN"], "fail": c["FAIL"]},
        "quality": {"checked_by": AGENT_ID, "score": None, "note": "self-check pending"},
        "honesty": "live",
        "verdicts": {a["agent_id"]: {k: a[k] for k in ("verdict", "score", "note", "errors", "warnings")}
                     for a in report["agents"]},
    }
    write_json_atomic(root / "data" / "state" / f"{AGENT_ID}.json", state)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--root", type=Path, default=ROOT)
    ap.add_argument("--agent", action="append", help="check only this agent_id (repeatable)")
    ap.add_argument("--dry-run", action="store_true", help="write nothing")
    ap.add_argument("--run-tests", action="store_true", help="also run each agent's tests (slow)")
    ap.add_argument("--json", action="store_true", help="print the full report as JSON")
    try:
        a = ap.parse_args(argv)
    except SystemExit as e:
        return 2 if e.code else 0
    if not a.root.is_dir():
        print(f"no such folder: {a.root}", file=sys.stderr)
        return 2
    rep = run(a.root, a.agent, a.dry_run, a.run_tests)
    if a.json:
        print(json.dumps(rep, indent=2))
    else:
        if not rep["agents"]:
            print("no agent state or needs files found in data/state or data/needs")
        for x in rep["agents"]:
            print(f"{x['verdict']:4}  {x['score']:.2f}  {x['agent_id']}: {x['note']}")
        c = rep["counts"]
        print(f"-- {c['PASS']} pass, {c['WARN']} warn, {c['FAIL']} fail")
    return 1 if rep["counts"]["FAIL"] else 0


if __name__ == "__main__":
    sys.exit(main())
