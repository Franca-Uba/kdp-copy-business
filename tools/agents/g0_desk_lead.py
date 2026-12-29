"""G0 Desk Lead (AK-26): the daily run that moves work along and keeps "Needs you" current.

Research and design: docs/research/g0_desk_lead.md. Plain code, no AI, no framework.
Scheduled by tools/install_desk_lead.ps1 ("KDP Desk Lead daily", 08:00, catches up after boot).

Each run, in order (each step isolated: one crashing step is reported, the rest still run):
  1. Verifier   - re-checks every agent against the contract (g0_verifier.run)
  2. Agents     - stale LIVE agents (no run in 8 days) and FAILED last runs
  3. Slots      - free slots, reset countdown and HOLD tripwire (slot_ledger.summary)
  4. Backlog    - finds concept files, gives each new one a code-only Devil's Advocate review,
                  ranks the eligible ones, and picks up to the free slots within the WIP limit (2)
  5. HOLD rule  - nothing eligible and under 48 h to reset -> HOLD likely this week
  6. Answers    - hands each of the owner's answers to the agent that asked (owner_answers, AK-52):
                  resolved asks leave its needs file, "change"/"no"/notes are attached for the agent
  6b. Needs     - gathers every agent's needs, drops ones the owner has answered as done
  7. Summary    - data/daily/YYYY-MM-DD.md, plus its own state and needs files

It never writes the slot ledger, never touches KDP, never spends. Running it twice in one day
does not duplicate reviews or picks.

    python tools/agents/g0_desk_lead.py              # the daily run
    python tools/agents/g0_desk_lead.py --dry-run    # print the summary, write nothing
Exit codes: 0 ok, 1 a step crashed (see summary), 2 bad usage.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import sys
import traceback
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))
import g0_devils_advocate as da  # noqa: E402
import g0_verifier as ver  # noqa: E402
import owner_answers as fa  # noqa: E402
from g0_verifier import iso, read_json, utcnow, write_json_atomic  # noqa: E402

ROOT = HERE.parents[1]
AGENT_ID = "g0_desk_lead"
WIP_LIMIT = 2            # one week's slots (KDP: 2 new paperbacks a week)
STALE_DAYS = 8           # a weekly agent that has not run in 8 days has missed a run
HOLD_WARN_HOURS = 48
SELECTION = Path("data/desk_lead/selection.json")
DAILY = Path("data/daily")
NEED_ORDER = {"money": 0, "approval": 1, "decision": 2, "account": 3, "info": 4}


def load_slot_ledger():
    try:
        import slot_ledger  # tools/slot_ledger.py (AK-18)
        return slot_ledger
    except Exception:  # noqa: BLE001  missing or broken module is reported, not fatal
        return None


# ------------------------------------------------------------------ steps

def step_verifier(root, now, dry):
    rep = ver.run(root, dry_run=dry, now=now)
    fails = [a for a in rep["agents"] if a["verdict"] == "FAIL"]
    return {"counts": rep["counts"], "fails": [{"agent_id": a["agent_id"], "note": a["note"]} for a in fails]}


def step_agents(root, now, _dry):
    out = {"by_status": {}, "stale": [], "failed": [], "unreadable": []}
    d = root / "data" / "state"
    for p in sorted(d.glob("*.json")) if d.is_dir() else []:
        s, err = read_json(p)
        if err or not isinstance(s, dict):
            out["unreadable"].append(p.stem)
            continue
        if p.stem == AGENT_ID:
            continue
        st = s.get("status", "?")
        out["by_status"][st] = out["by_status"].get(st, 0) + 1
        t = ver.parse_iso(s.get("last_run"))
        if st == "LIVE" and t and now - t > dt.timedelta(days=STALE_DAYS):
            out["stale"].append({"agent_id": p.stem, "ticket": s.get("ticket"), "days": (now - t).days})
        if s.get("last_result") == "FAILED":
            out["failed"].append({"agent_id": p.stem, "ticket": s.get("ticket"), "reason": s.get("reason")})
    return out


def step_slots(root, now, _dry):
    sl = load_slot_ledger()
    if sl is None:
        return {"ok": False, "error": "tools/slot_ledger.py missing or broken", "left": None}
    s = sl.summary(root / "data" / "slot_ledger.jsonl", now=now)
    pb = s["formats"].get("paperback", {})
    return {"ok": s["ok"], "error": "; ".join(s["errors"])[:200] if not s["ok"] else None,
            "left": pb.get("left") if s["ok"] else None, "tripped": s["tripped"],
            "hours_to_reset": round(s["until_reset"].total_seconds() / 3600, 1), "reset": iso(s["reset"]),
            "tracking": s.get("tracking_from") is not None,
            "used_titles": [e["title"] for e in sl.live(sl.load(root / "data" / "slot_ledger.jsonl")[0])
                            if e.get("title")] if s["ok"] else []}


def find_concepts(root):
    paths = set(root.glob("examples/**/concept*.json")) | set(root.glob("out/**/concept*.json"))
    d = root / "data" / "state"
    for p in d.glob("*.json") if d.is_dir() else []:  # concepts agents list as outputs
        s, err = read_json(p)
        if err or not isinstance(s, dict) or not isinstance(s.get("outputs"), list):
            continue
        for o in s["outputs"]:
            if isinstance(o, dict) and isinstance(o.get("path"), str) and "concept" in o["path"].lower() \
                    and o["path"].endswith(".json"):
                q = Path(o["path"])
                q = q if q.is_absolute() else root / q
                if q.exists():
                    paths.add(q)
    out, seen = [], set()
    for p in sorted(paths, key=str):
        c, err = da.load_concept(p)
        if err or c["concept_id"] in seen:
            continue
        seen.add(c["concept_id"])
        out.append((p, c))
    return out


def step_backlog(root, now, dry, slots):
    recs, _ = da.read_record(root)
    latest = {}
    for r in recs:
        latest[r["concept_id"]] = r
    used = {t.strip().lower() for t in (slots or {}).get("used_titles", [])}
    sel_path = root / SELECTION
    sel, err = read_json(sel_path)
    picks = sel.get("picks", []) if isinstance(sel, dict) and isinstance(sel.get("picks"), list) else []
    if err not in (None, "missing"):
        picks = []  # a damaged selection file is rebuilt, and said so
    in_progress = [p for p in picks if isinstance(p, dict) and str(p.get("title", "")).strip().lower() not in used]
    reviewed_now, rows = [], []
    for path, c in find_concepts(root):
        if c["title"].strip().lower() in used:
            continue  # already published / drafted
        if c["concept_id"] not in latest:
            try:
                res = da.review(root, path, None, dry_run=dry, now=now)
                latest[c["concept_id"]] = res
                reviewed_now.append(c["concept_id"])
            except ValueError:
                continue
        r = latest[c["concept_id"]]
        niche = da.niche_from_concept(c) or {}
        diff = c.get("differentiation") if isinstance(c.get("differentiation"), dict) else {}
        why_not = []
        if niche.get("verdict") == "FAIL":
            why_not.append("Gate 1 FAIL")
        if diff.get("verdict") not in (None, "PASS"):
            why_not.append(f"Differentiator {diff.get('verdict')}")
        if r.get("verdict") == "OBJECT":
            why_not.append("Devil's Advocate OBJECT")
        rows.append({"concept_id": c["concept_id"], "title": c["title"], "path": str(path.relative_to(root))
                     if path.is_relative_to(root) else str(path), "p_not_hit": float(r.get("p_not_hit", 1.0)),
                     "verdict": r.get("verdict"), "best_rank": (niche.get("evidence") or {}).get("best_rank"),
                     "eligible": not why_not, "why_not": why_not})
    rows.sort(key=lambda x: (not x["eligible"], x["p_not_hit"], x["best_rank"] or 10 ** 9, x["title"]))
    picked_ids = {p.get("concept_id") for p in in_progress}
    left = (slots or {}).get("left")
    room = max(0, min(left if isinstance(left, int) else 0, WIP_LIMIT - len(in_progress)))
    new_picks = []
    for row in rows:
        if room <= 0:
            break
        if row["eligible"] and row["concept_id"] not in picked_ids:
            new_picks.append({"concept_id": row["concept_id"], "title": row["title"], "path": row["path"],
                              "picked_at": iso(now), "p_not_hit": row["p_not_hit"]})
            room -= 1
    picks_now = in_progress + new_picks
    if not dry and (new_picks or len(picks_now) != len(picks) or err not in (None, "missing")):
        write_json_atomic(sel_path, {"updated": iso(now), "wip_limit": WIP_LIMIT, "picks": picks_now})
    return {"concepts": rows, "eligible": sum(r["eligible"] for r in rows), "reviewed_now": reviewed_now,
            "in_progress": picks_now, "new_picks": new_picks, "wip_full": len(picks_now) >= WIP_LIMIT,
            "selection_damaged": err not in (None, "missing")}


def hold_rule(slots, backlog):
    if not slots or not slots.get("ok") or slots.get("left") in (None, 0):
        return None
    if backlog and backlog.get("in_progress"):
        return None
    if backlog and backlog["eligible"] == 0 and slots["hours_to_reset"] <= HOLD_WARN_HOURS:
        return (f"HOLD likely: {slots['left']} slot(s) free, nothing in the backlog passes, and the week resets in "
                f"{slots['hours_to_reset']:.0f} h. Publishing nothing is the rule (AK-5).")
    return None


NEED_STOP = set("a an the and or of for to on in it its your our one then so tell claude us we me this that with "
                 "from into as at by be is are new free".split())
# Generic action words don't tell two actions apart: "Create a Pinterest business account" and "Create a TikTok
# account ... Business account" overlapped 50% on these alone and were wrongly merged (real run, 2026-11-08).
NEED_GENERIC = set("create make set up sign account accounts business professional creator connect approve add get "
                   "open switch check page pages api key token once yes no apply access".split())
SAME_ACTION = 0.5   # word overlap (same kind) above which two needs are one real-world action


def need_words(text) -> set[str]:
    """Distinctive words only: the thing acted on (pinterest, cloudflare...), not the verb or 'account'."""
    return {w for w in re.findall(r"[a-z0-9]+", str(text or "").lower())
            if w not in NEED_STOP and w not in NEED_GENERIC and len(w) > 1}


def read_replies(root):
    """need_id -> latest reply (done true/false). Junk lines are skipped."""
    out = {}
    rp = root / "data" / "inbox" / "replies.jsonl"
    if rp.exists():
        for ln in rp.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                d = json.loads(ln)
            except json.JSONDecodeError:
                continue
            if isinstance(d, dict) and isinstance(d.get("need_id"), str):
                out[d["need_id"]] = d
    return out


def merge_needs(raw):
    """Group items that are the same real-world action (CLAUDE.md: one item, every agent in `blocks`).
    Same action = an explicit `same_as`, or the same kind with >= 50% word overlap in `what`."""
    groups = []
    for n in raw:
        w = need_words(n["what"])
        home = None
        for g in groups:
            if n.get("same_as") in g["ids"] or g["key"] == n.get("same_as") or any(
                    x.get("same_as") == n["id"] for x in g["items"]):
                home = g
                break
            if g["kind"] == n.get("kind") and w and len(w & g["words"]) / len(w | g["words"]) >= SAME_ACTION:
                home = g
                break
        if home is None:
            groups.append({"key": n["id"], "kind": n.get("kind"), "words": w, "ids": [n["id"]], "items": [n]})
        else:
            home["ids"].append(n["id"])
            home["items"].append(n)
    merged = []
    for g in groups:
        first = g["items"][0]
        best = max(g["items"], key=lambda x: len(str(x.get("where") or "")) + len(str(x.get("why") or "")))
        blocks = sorted({b for x in g["items"] for b in (x.get("blocks") or []) if isinstance(b, str)}
                        | {x["from"] for x in g["items"]})
        merged.append({"id": g["key"], "ids": g["ids"], "what": first["what"], "where": best.get("where"),
                       "why": best.get("why"), "when": first.get("when"), "effort": first.get("effort"),
                       "ticket": first.get("ticket"), "kind": first.get("kind"), "blocks": blocks,
                       "from": sorted({x["from"] for x in g["items"]})})
    return merged


def step_answers(root, now, dry):
    """Route the owner's answers to their agents (AK-52). Dry run reports what would happen."""
    return fa.deliver_all(root, dry=dry, now=iso(now))


def step_needs(root, now, dry):
    replies = read_replies(root)
    raw, bad = [], []
    d = root / "data" / "needs"
    for p in sorted(d.glob("*.json")) if d.is_dir() else []:
        data, err = read_json(p)
        if err or not isinstance(data, list):
            bad.append(p.stem)
            continue
        for n in data:
            if isinstance(n, dict) and isinstance(n.get("id"), str) and n.get("what") and n.get("done") is not True:
                raw.append({**n, "from": p.stem})
    merged = merge_needs(raw)
    open_items, done_now = [], []
    for m in merged:
        reply = next((replies[i] for i in m["ids"] if i in replies and replies[i].get("done") is True), None)
        if reply:
            done_now.append({**m, "status": "done", "done_at": reply.get("at") or iso(now), "how": "the owner replied done"})
        else:
            open_items.append({**m, "status": "open"})
    open_items.sort(key=lambda n: (NEED_ORDER.get(n.get("kind"), 9), str(n.get("when") or ""), n["id"]))

    # history: an item that was open before and is gone now was resolved by its agent
    digest_path = root / "data" / "desk_lead" / "needs.json"
    prev, _ = read_json(digest_path)
    prev_open = [x for x in (prev.get("open") or [])] if isinstance(prev, dict) else []
    prev_done = [x for x in (prev.get("done") or [])] if isinstance(prev, dict) else []
    live_ids = {i for m in merged for i in m["ids"]}
    def how_gone(x):
        acted = [fa.latest_acted(root, i) for i in (x.get("ids") or [x.get("id")]) if isinstance(i, str)]
        return "the owner replied done" if any(a and a.get("verdict") in ("done", "no", "confirmed") for a in acted)             else "no longer listed by any agent"
    gone = [{**x, "status": "done", "done_at": iso(now), "how": how_gone(x)}
            for x in prev_open if isinstance(x, dict) and not (set(x.get("ids") or [x.get("id")]) & live_ids)]
    done_ids = {x.get("id") for x in done_now + gone}
    history = done_now + gone + [x for x in prev_done if isinstance(x, dict) and x.get("id") not in done_ids
                                 and not (set(x.get("ids") or []) & {i for o in open_items for i in o["ids"]})]
    digest = {"updated": iso(now), "open": open_items, "done": history[:50],
              "merged": [{"id": m["id"], "ids": m["ids"]} for m in merged if len(m["ids"]) > 1]}
    if not dry:
        write_json_atomic(digest_path, digest)
    return {"items": open_items, "answered": len(done_now), "resolved_now": len(gone),
            "merged": digest["merged"], "unreadable": bad, "raw_count": len(raw)}


def own_needs(root, backlog):
    """Only what the owner alone can do: publish a picked book whose handoff package is ready."""
    out = []
    for p in (backlog or {}).get("in_progress", []):
        cid = p.get("concept_id", "")
        for cand in (root / "out" / cid / "handoff" / "00-CHECKLIST.md", root / "out" / "handoff" / cid / "00-CHECKLIST.md"):
            if cand.exists():
                out.append({"id": f"{AGENT_ID}-publish-{da.safe(cid)}", "what": f"Publish \"{p['title']}\" on KDP",
                            "where": f"kdp.amazon.com, following {cand.relative_to(root).as_posix()}",
                            "why": "The handoff package is complete; no bot touches KDP", "when": "this KDP week",
                            "effort": "15 min", "blocks": ["g5_slot_ledger"], "ticket": "AK-26", "kind": "approval"})
                break
    return out


# ------------------------------------------------------------------ summary

def summary_md(now, res, errors):
    day = now.astimezone(dt.timezone.utc).strftime("%Y-%m-%d")
    L = [f"# Desk Lead - {day}", ""]
    needs = (res.get("needs") or {}).get("items", [])
    L += ["## Needs you", ""]
    L += [f"- **{n['what']}** - {n.get('where') or '?'} - {n.get('why') or ''} - by {n.get('when') or '?'} "
          f"({n.get('effort') or '?'}, {n.get('ticket') or '?'})" for n in needs[:10]] or ["- Nothing today."]
    if len(needs) > 10:
        L.append(f"- ...and {len(needs) - 10} more on the dashboard.")
    nd = res.get("needs") or {}
    for m in nd.get("merged", []):
        L.append(f"- (merged duplicates: {', '.join(m['ids'])} are one action)")
    if nd.get("answered") or nd.get("resolved_now"):
        L.append(f"- Done since last run: {nd.get('answered', 0)} answered by you, {nd.get('resolved_now', 0)} resolved.")
    an = res.get("answers") or {}
    if an.get("acted"):
        L.append(f"- Your answers handed to their agents: {an['acted']} ({an['resolved']} closed; the rest "
                 "are change requests or notes the agent still has to act on).")
    s = res.get("slots") or {}
    L += ["", "## This KDP week", ""]
    if not s.get("ok"):
        L.append(f"- Slot ledger unreadable: {s.get('error')}")
    else:
        L.append(f"- {s['left']} of 2 paperback slots free; resets in {s['hours_to_reset']:.0f} h.")
        if s.get("tripped"):
            L.append("- **Two HOLDs in a row: the tripwire has tripped. Fix Gate 1 before holding again.**")
    if res.get("hold"):
        L.append(f"- {res['hold']}")
    b = res.get("backlog") or {}
    if b:
        L.append(f"- Backlog: {len(b['concepts'])} concept(s), {b['eligible']} eligible; in progress "
                 f"{len(b['in_progress'])}/{WIP_LIMIT}.")
        L += [f"- Picked today: **{p['title']}** ({p['p_not_hit']:.0%} chance of no hit, per the Devil's Advocate)"
              for p in b["new_picks"]]
        L += [f"- Not eligible: {r['title']} - {', '.join(r['why_not'])}" for r in b["concepts"] if not r["eligible"]][:5]
        if b.get("selection_damaged"):
            L.append("- The selection file was damaged and has been rebuilt.")
    problems = []
    v = res.get("verifier") or {}
    problems += [f"{f['agent_id']} fails the contract: {f['note']}" for f in v.get("fails", [])]
    a = res.get("agents") or {}
    problems += [f"{x['agent_id']} has not run in {x['days']} days ({x['ticket']})" for x in a.get("stale", [])]
    problems += [f"{x['agent_id']} last run FAILED ({x['ticket']}): {x['reason']}" for x in a.get("failed", [])]
    problems += [f"{x} state file unreadable" for x in a.get("unreadable", [])]
    problems += [f"needs file unreadable: {x}" for x in (res.get("needs") or {}).get("unreadable", [])]
    if an.get("bad_lines"):
        problems.append(f"{an['bad_lines']} unreadable line(s) in data/inbox/replies.jsonl (skipped)")
    if an.get("orphans"):
        problems.append(f"answers for items no agent lists: {', '.join(an['orphans'][:5])}")
    problems += [f"Desk Lead step '{k}' crashed: {e}" for k, e in errors.items()]
    L += ["", "## Problems", ""] + ([f"- {p}" for p in problems] or ["- None found."])
    if a.get("by_status"):
        L += ["", "## Agents", "", "- " + ", ".join(f"{k} {v}" for k, v in sorted(a["by_status"].items()))]
    return "\n".join(L) + "\n", problems


def run(root: Path, dry_run: bool = False, now: dt.datetime | None = None) -> dict:
    now = now or utcnow()
    res, errors = {}, {}

    def do(name, fn, *args):
        try:
            res[name] = fn(root, now, dry_run, *args)
        except Exception as e:  # noqa: BLE001  isolate steps: report, keep going
            errors[name] = f"{type(e).__name__}: {e}"
            res[name] = None
            res.setdefault("_tracebacks", {})[name] = traceback.format_exc(limit=3)

    do("verifier", step_verifier)
    do("agents", step_agents)
    do("slots", step_slots)
    do("backlog", step_backlog, res.get("slots"))
    res["hold"] = hold_rule(res.get("slots"), res.get("backlog"))
    do("answers", step_answers)
    do("needs", step_needs)
    md, problems = summary_md(now, res, errors)
    res.update({"summary": md, "problems": problems, "errors": errors})
    if not dry_run:
        day = now.astimezone(dt.timezone.utc).strftime("%Y-%m-%d")
        out = root / DAILY / f"{day}.md"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(md, encoding="utf-8")
        res["summary_path"] = out.relative_to(root).as_posix()
        write_json_atomic(root / "data" / "needs" / f"{AGENT_ID}.json", own_needs(root, res.get("backlog")))
        write_state(root, now, res)
        # grade ourselves directly: ver.run() would rewrite the verifier's state with only this one agent
        r, state, _ = ver.verify_agent(root, AGENT_ID, now)
        if state is not None:
            ver.write_quality(root, AGENT_ID, r, now)
    return res


def write_state(root, now, res):
    b, s, n = res.get("backlog") or {}, res.get("slots") or {}, res.get("needs") or {}
    bits = [f"{len(n.get('items', []))} need(s) for the owner"]
    if s.get("ok"):
        bits.append(f"{s['left']} slot(s) free")
    if b:
        bits.append(f"{b['eligible']} eligible concept(s), {len(b['in_progress'])} in progress")
    if res["errors"]:
        bits.append(f"{len(res['errors'])} step(s) crashed")
    state = {
        "agent_id": AGENT_ID, "name": "Desk Lead", "group": "G0", "kind": "code", "status": "LIVE",
        "reason": "; ".join(bits), "ticket": "AK-26", "last_run": iso(now),
        "last_result": "FAILED" if res["errors"] else "OK",
        "inputs": [p for p in ("data/state", "data/needs", "data/slot_ledger.jsonl", "data/inbox/replies.jsonl",
                               "data/devils_advocate/record.jsonl") if (root / p).exists()],
        "outputs": [{"label": "Today's summary", "path": res["summary_path"], "kind": "md"}]
                   + ([{"label": "Needs you, merged", "path": "data/desk_lead/needs.json", "kind": "json"}]
                      if (root / "data/desk_lead/needs.json").exists() else [])
                   + ([{"label": "Picked for this week", "path": SELECTION.as_posix(), "kind": "json"}]
                      if (root / SELECTION).exists() else []),
        "metrics": {"needs_open": len(n.get("items", [])), "slots_left": s.get("left") if s.get("ok") else None,
                    "concepts": len(b.get("concepts", [])), "eligible": b.get("eligible"),
                    "in_progress": len(b.get("in_progress", [])), "problems": len(res["problems"]),
                    "steps_crashed": len(res["errors"]),
                    "answers_routed": (res.get("answers") or {}).get("acted", 0)},
        "quality": {"checked_by": "g0_verifier", "score": None, "note": "not yet checked"},
        "honesty": "live",
        "hold_warning": res.get("hold"),
        "errors": res["errors"],
    }
    write_json_atomic(root / "data" / "state" / f"{AGENT_ID}.json", state)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--root", type=Path, default=ROOT)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--log", type=Path, help="append a one-line run record here (the scheduler uses it)")
    try:
        a = ap.parse_args(argv)
    except SystemExit as e:
        return 2 if e.code else 0
    if not a.root.is_dir():
        print(f"no such folder: {a.root}", file=sys.stderr)
        return 2
    def log(line):
        if a.log:
            a.log.parent.mkdir(parents=True, exist_ok=True)
            with a.log.open("a", encoding="utf-8") as f:
                f.write(f"{iso(utcnow())} {line}\n")

    try:
        res = run(a.root, a.dry_run)
    except Exception:  # noqa: BLE001  under pythonw there is no console: the log is the only record
        log("CRASHED " + traceback.format_exc().replace("\n", " | "))
        return 1
    log(f"problems={len(res['problems'])} errors={json.dumps(res['errors'])}")
    if sys.stdout is not None:  # pythonw has no stdout
        try:  # a cp1252 pipe crashed on the "→" in a real needs item (2026-11-08): never let printing fail the run
            sys.stdout.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass
        print(res["summary"])
    return 1 if res["errors"] else 0


if __name__ == "__main__":
    sys.exit(main())
