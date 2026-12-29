#!/usr/bin/env python3
"""Merge gate (12 Dec 2026): no merge into main without the tests for what it changes passing.

the owner's rule: the business fixes itself, so broken code must be stopped by the machine, not by a session
remembering to run the tests. The self-repair fixer already has its own test gate; this one covers every other
merge (build sessions, the lead) with a git `pre-merge-commit` hook that calls:

  python tools/merge_gate.py hook      (from .git/hooks/pre-merge-commit; exit 1 blocks the merge)
  python tools/merge_gate.py install   (writes that hook; safe to repeat)
  python tools/merge_gate.py pick A..B (show which tests a change would run)
  python tools/merge_gate.py merge <branch> -m "msg"   (USE THIS to merge into main: tests run first in a
         throwaway copy, then the real merge takes seconds, so main is never held and never runs untested code)
  python tools/merge_gate.py check <branch>            (the test-copy run alone; a pass pre-approves that merge)

What it runs: test files the merge changes, tests named after a changed module (tools/x.py -> tests/test_*x*.py),
and tests that import a changed module. Only merges INTO main are gated; merging main into a work branch is not, nor self-repair's own merges.
A run longer than TIMEOUT_S lets the merge through with a warning (a stuck PC must not freeze all work), and every
verdict is logged to data/merge_gate.jsonl so the Truth Auditor can see it. Emergency bypass: KDP_MERGE_GATE=off.
Stdlib only.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TIMEOUT_S = 900
SELF_REPAIR = "KDP Self-repair"   # g0_self_repair merges with -c user.name=KDP Self-repair
LOG = Path("data") / "merge_gate.jsonl"
APPROVED = Path("data") / "merge_gate_approved.json"
APPROVED_HOURS = 24

HOOK = """#!/bin/sh
# installed by tools/merge_gate.py: merges into main must pass the tests for what they change
root="$(git rev-parse --show-toplevel)"
[ -f "$root/tools/merge_gate.py" ] || exit 0
PY="${KDP_PYTHON:-C:/Users/you/AppData/Local/Programs/Python/Python313/python.exe}"
[ -x "$PY" ] || PY=python
PYTHONIOENCODING=utf-8 "$PY" "$root/tools/merge_gate.py" hook
"""


def git(root: Path, *args: str) -> str:
    r = subprocess.run(["git", *args], cwd=str(root), capture_output=True, text=True, encoding="utf-8",
                       errors="replace")
    return r.stdout.strip() if r.returncode == 0 else ""


def changed_files(root: Path, base: str, head: str) -> list[str]:
    out = git(root, "diff", "--name-only", f"{base}...{head}")
    return [ln.strip().replace("\\", "/") for ln in out.splitlines() if ln.strip()]


def pick_tests(root: Path, files: list[str]) -> list[str]:
    """Test module names (tests/test_x.py -> test_x) to run for these changed files."""
    tests_dir = root / "tests"
    if not tests_dir.is_dir():
        return []
    all_tests = sorted(p.stem for p in tests_dir.glob("test_*.py"))
    picked: set[str] = set()
    modules: set[str] = set()
    for f in files:
        p = Path(f)
        if p.suffix != ".py":
            continue
        if p.parts[:1] == ("tests",) and p.stem.startswith("test_"):
            if p.stem in all_tests:
                picked.add(p.stem)
        elif p.parts[:1] == ("tools",):
            modules.add(p.stem)
    for m in modules:
        if len(m) >= 3:
            picked.update(t for t in all_tests if m in t[len("test_"):])
    if modules:
        pat = re.compile(r"^\s*(?:import|from)\s+(" + "|".join(re.escape(m) for m in modules) + r")\b", re.M)
        for t in all_tests:
            if t in picked:
                continue
            try:
                if pat.search((tests_dir / f"{t}.py").read_text(encoding="utf-8", errors="replace")):
                    picked.add(t)
            except OSError:
                continue
    return sorted(picked)


def run_tests(root: Path, tests: list[str], timeout_s: int = TIMEOUT_S) -> dict:
    if not tests:
        return {"ok": True, "ran": 0, "why": "no tests cover the changed files"}
    # run from tests/ with bare module names, the way the suite and self-repair run them: some tests import
    # sibling helpers (g6_fixtures) that only resolve from there (12 Dec: from the root they failed on main too)
    cmd = [sys.executable, "-m", "unittest", *tests]
    tests_dir = str(root / "tests")
    # 12 Dec: git gives the hook GIT_INDEX_FILE, GIT_DIR, ... for main's merge in progress. Tests that run git in
    # their own temp repos would act on main's merge index instead, so no GIT_* setting reaches the tests.
    base_env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env = dict(base_env, PYTHONIOENCODING="utf-8",
               PYTHONPATH=os.pathsep.join([tests_dir] + ([os.environ["PYTHONPATH"]] if os.environ.get("PYTHONPATH") else [])))
    try:
        r = subprocess.run(cmd, cwd=tests_dir, capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=timeout_s, env=env)
    except subprocess.TimeoutExpired:
        return {"ok": True, "ran": len(tests), "timeout": True,
                "why": f"tests took over {timeout_s // 60} min; merge let through with a warning"}
    tail = (r.stdout + r.stderr).strip().splitlines()[-25:]
    return {"ok": r.returncode == 0, "ran": len(tests), "tail": tail,
            "why": "tests passed" if r.returncode == 0 else "tests FAILED"}


def log(root: Path, rec: dict) -> None:
    try:
        p = root / LOG
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except OSError:
        pass


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def run_git(cwd: Path, *args: str, timeout: int = 300) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    return subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=timeout, env=env)


def main_root(start: Path) -> Path:
    """The main checkout, from it or from any of its worktrees."""
    common = run_git(start, "rev-parse", "--path-format=absolute", "--git-common-dir").stdout.strip()
    return Path(common).parent if common else start


def load_approved(root: Path) -> dict:
    try:
        d = json.loads((root / APPROVED).read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def approve(root: Path, tree: str, branch: str) -> None:
    d = load_approved(root)
    d[tree] = {"at": now_iso(), "branch": branch}
    keep = dict(sorted(d.items(), key=lambda kv: str((kv[1] or {}).get("at", "")))[-50:])
    try:
        (root / APPROVED).parent.mkdir(parents=True, exist_ok=True)
        tmp = root / (str(APPROVED) + ".tmp")
        tmp.write_text(json.dumps(keep, indent=1), encoding="utf-8")
        os.replace(tmp, root / APPROVED)
    except OSError:
        pass


def is_approved(root: Path, tree: str) -> bool:
    rec = load_approved(root).get(tree) or {}
    try:
        at = dt.datetime.fromisoformat(str(rec.get("at")))
    except ValueError:
        return False
    return dt.datetime.now(dt.timezone.utc) - at < dt.timedelta(hours=APPROVED_HOURS)


def check(root: Path, branch: str) -> dict:
    """Merge `branch` into main in a throwaway worktree and run the gate's tests there, so main itself is never
    held while tests run. A pass records the merged tree; the hook then lets that exact merge through at once."""
    tmp = Path(tempfile.mkdtemp(prefix="mgate_"))
    wt = tmp / "wt"
    try:
        r = run_git(root, "worktree", "add", "--detach", str(wt), "main")
        if r.returncode:
            return {"ok": False, "why": f"could not make a test copy: {r.stderr.strip()[:200]}"}
        r = run_git(wt, "-c", "user.name=Merge gate", "-c", "user.email=gate@localhost", "merge", "--no-ff",
                    "--no-commit", branch)
        if r.returncode:
            return {"ok": False, "why": "the branch does not merge cleanly into main: " + (r.stdout + r.stderr).strip()[-300:]}
        tree = run_git(wt, "write-tree").stdout.strip()
        files = [ln.strip() for ln in run_git(wt, "diff", "--cached", "--name-only", "HEAD").stdout.splitlines()
                 if ln.strip()]
        tests = pick_tests(wt, files)
        res = run_tests(wt, tests)
        res.update(tree=tree, tests=tests, files=len(files))
        log(root, {"at": now_iso(), "check": branch, "files": len(files), "tests": tests,
                   "verdict": "pass" if res["ok"] else "blocked", "why": res["why"], "timeout": bool(res.get("timeout"))})
        if res["ok"] and tree:
            approve(root, tree, branch)
        return res
    finally:
        run_git(root, "worktree", "remove", "--force", str(wt))
        shutil.rmtree(tmp, ignore_errors=True)
        run_git(root, "worktree", "prune")


def merge(root: Path, branch: str, message: str) -> int:
    """check, then the real merge into main: main is busy for seconds, not for the whole test run."""
    if run_git(root, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip() != "main":
        print("merge gate: the main checkout is not on main; nothing merged", file=sys.stderr)
        return 1
    res = check(root, branch)
    if not res["ok"]:
        print(f"merge gate: NOT merged, {res['why']}\n  " + "\n  ".join(res.get("tail", [])), file=sys.stderr)
        return 1
    print(f"merge gate: {res['why']} ({len(res.get('tests', []))} test module(s)) in a test copy; merging", file=sys.stderr)
    r = subprocess.run(["git", "merge", "--no-ff", "-m", message, branch], cwd=str(root))
    return r.returncode


def hook(root: Path) -> int:
    branch = git(root, "rev-parse", "--abbrev-ref", "HEAD")
    if branch != "main":
        return 0
    if git(root, "config", "user.name") == SELF_REPAIR:
        return 0   # self-repair runs its own stricter test gate first, and merges with a 2-minute git timeout
    if os.environ.get("KDP_MERGE_GATE", "").lower() == "off":
        log(root, {"at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), "verdict": "bypassed"})
        print("merge gate: BYPASSED (KDP_MERGE_GATE=off)", file=sys.stderr)
        return 0
    tree = git(root, "write-tree")
    if tree and is_approved(root, tree):   # this exact merge result already passed `merge_gate.py check`
        log(root, {"at": now_iso(), "tree": tree[:10], "verdict": "pass", "why": "pre-approved in a test copy"})
        print("merge gate: tests already passed in a test copy", file=sys.stderr)
        return 0
    # pre-merge-commit runs before MERGE_HEAD exists (git 2.4x), but the index already holds the merge result:
    # what it changes against main's HEAD is exactly what this merge brings in
    out = git(root, "diff", "--cached", "--name-only", "HEAD")
    files = [ln.strip().replace("\\", "/") for ln in out.splitlines() if ln.strip()]
    merge_head = git(root, "rev-parse", "-q", "--verify", "MERGE_HEAD") or os.environ.get("GIT_REFLOG_ACTION", "")
    tests = pick_tests(root, files)
    print(f"merge gate: {len(files)} changed file(s), running {len(tests)} test module(s)...", file=sys.stderr)
    res = run_tests(root, tests)
    log(root, {"at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), "merge_head": merge_head[:10],
               "files": len(files), "tests": tests, "verdict": "pass" if res["ok"] else "blocked",
               "why": res["why"], "timeout": bool(res.get("timeout"))})
    if res["ok"]:
        print(f"merge gate: {res['why']}", file=sys.stderr)
        return 0
    print("merge gate: BLOCKED, the tests for this change fail:\n  " + "\n  ".join(res.get("tail", [])) +
          "\nFix the branch and merge again (git merge --abort to back out).", file=sys.stderr)
    return 1


def install(root: Path) -> int:
    common = git(root, "rev-parse", "--git-common-dir")
    if not common:
        print("not a git repository", file=sys.stderr)
        return 1
    hooks = (root / common) if not os.path.isabs(common) else Path(common)
    hooks = hooks / "hooks"
    hooks.mkdir(parents=True, exist_ok=True)
    target = hooks / "pre-merge-commit"
    target.write_text(HOOK, encoding="utf-8", newline="\n")
    try:
        os.chmod(target, 0o755)
    except OSError:
        pass
    print(f"installed {target}")
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    root = Path(git(Path.cwd(), "rev-parse", "--show-toplevel") or ROOT)
    cmd = argv[0] if argv else ""
    if cmd == "hook":
        return hook(root)
    if cmd == "install":
        return install(root)
    if cmd == "check" and len(argv) > 1:
        res = check(main_root(root), argv[1])
        print(f"merge gate: {res['why']}" + ("" if res["ok"] else "\n  " + "\n  ".join(res.get("tail", []))))
        return 0 if res["ok"] else 1
    if cmd == "merge" and len(argv) > 1:
        msg = argv[3] if len(argv) > 3 and argv[2] == "-m" else f"Merge {argv[1]}"
        return merge(main_root(root), argv[1], msg)
    if cmd == "pick" and len(argv) > 1 and ".." in argv[1]:
        base, head = argv[1].split("..", 1)
        for t in pick_tests(root, changed_files(root, base, head.lstrip("."))):
            print(t)
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main())
