#!/usr/bin/env python3
"""G2 Concept Writer, AI stage (AK-99): the page plan for the next book, drafted by AI from the top of the backlog.

Before AK-99 the creative brief behind every concept (world, thread, audience, style, 50-55 page lines,
description) was written by hand in a Claude session. Now a headless Claude job (ai_runtime, Sonnet, P2)
drafts it from:
  - the top backlog candidate (data/backlog.json): `ready` first; when none is ready, the best seeded
    `needs-gate1` candidate, so the plan is waiting the day Gate 1 passes (a draft never skips Gate 1);
  - its backlog seed (data/backlog_seeds.json, written by the AI Seed Writer from research) and the
    research ids the seed cites;
  - its niche evidence: Gate 1 numbers when there are any, Scout reasons, the season window;
  - our own titles (so it doesn't repeat them).

The draft is never trusted. Before it is kept:
  1. G2 Concept Writer's own checks (via backlog_bridge.build_brief -> g2_concept_writer.check_brief):
     50-55 designs, no duplicate or near-duplicate pages, balanced sections, banned wording, required fields.
  2. Devil's Advocate checks on the provisional concept: differentiation, policy, near-duplicate of our books,
     and saturation when Gate 1 evidence exists. A high-severity objection is a refusal.
  3. Differentiator against Gate 1's competitor titles and our catalogue, when the candidate has a Gate 1
     PASS with competitor snapshots. Until then the plan is marked "waits for Gate 1".
  4. The Verifier checks this agent's state and needs files after the run.
A failing draft is retried once with the problems; then nothing is written.

Output: data/plans/<candidate id>.json, the `--plan` file `book_factory.py from-backlog` reads. Each plan
carries `research_sources` (what the idea came from) for the dashboard. Nothing is published or spent.

    python tools/agents/g2_concept_ai.py run   [--root R] [--force] [--dry-run]
    python tools/agents/g2_concept_ai.py daily [--root R]   # Seed Writer -> Backlog -> Concept AI (the task)
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import sys
import traceback
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))
import g0_devils_advocate as da  # noqa: E402
import g1_backlog as BL  # noqa: E402
from g0_verifier import iso, read_json, utcnow, write_json_atomic  # noqa: E402

ROOT = HERE.parents[1]
AGENT_ID = "g2_concept_ai"
TICKET = "AK-99"
PRIORITY = 2
BRIEF = ROOT / "docs" / "agents" / f"{AGENT_ID}.md"
STYLE_KEYS = ("line_weight", "detail", "layout")
import g2_differentiator as _D  # noqa: E402
ANGLES = sorted(_D.AXES)          # the only angles the Differentiator can check (AK-99 fix, 17 Nov)

SCHEMA = {
    "type": "object",
    "required": ["theme", "world", "thread", "audience", "style", "angle", "sections", "description",
                 "keyword_seeds", "cover_scenes", "why_this_plan"],
    "properties": {
        "title": {"type": "string"}, "subtitle": {"type": "string"}, "theme": {"type": "string"},
        "world": {"type": "string"}, "thread": {"type": "string"},
        "audience": {"type": "array", "items": {"type": "string"}},
        "style": {"type": "object", "required": list(STYLE_KEYS),
                  "properties": {k: {"type": "string"} for k in STYLE_KEYS}},
        # no "enum": one stray label would fail the schema and lose the whole plan; the brief lists ANGLES and
        # problems() normalises anything else into theme_notes
        "angle": {"type": "array", "items": {"type": "string"}},
        "theme_notes": {"type": "array", "items": {"type": "string"}},
        "sections": {"type": "array", "items": {"type": "object", "required": ["name", "pages"],
                                                "properties": {"name": {"type": "string"},
                                                               "pages": {"type": "array", "items": {"type": "string"}}}}},
        "description": {"type": "string"},
        "keyword_seeds": {"type": "array", "items": {"type": "string"}},
        "cover_scenes": {"type": "array", "items": {"type": "string"}},
        "text_ai_note": {"type": "string"},
        "why_this_plan": {"type": "string"},
    },
}


def _h(obj) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()[:16]


def find_seed(seeds: list[dict], cand: dict) -> dict:
    for s in seeds:
        if BL.head(s.get("keyword") or "") == BL.head(cand.get("keyword") or "") or \
                (s.get("title") and s.get("title") == cand.get("title")):
            return s
    return {}


def pick_target(backlog: dict, seeds: list[dict]) -> tuple[dict | None, dict, str]:
    """-> (candidate, seed, mode) ; mode 'ready' or 'draft' (waits for Gate 1)."""
    cands = [c for c in backlog.get("candidates") or [] if isinstance(c, dict) and c.get("keyword")]
    for mode, status in (("ready", "ready"), ("draft", "needs-gate1")):
        for c in cands:
            if c.get("status") != status:
                continue
            s = find_seed(seeds, c)
            if s.get("summary") and s.get("title") and s.get("subtitle"):
                return c, s, mode
    return None, {}, ""


def evidence_for(cand: dict) -> dict:
    g = ((cand.get("niche_evidence") or {}).get("gate1")) or {}
    return {"gate1": ({"verdict": g.get("verdict"), "at": str(g.get("at"))[:10],
                       "evidence": g.get("evidence"), "reasons": g.get("reasons")} if g else None),
            "demand_note": (cand.get("niche_evidence") or {}).get("why"),
            "timing": cand.get("timing"), "score": cand.get("score"), "status": cand.get("status"),
            "status_reasons": cand.get("status_reasons"), "variants": cand.get("variants")}


def example_excerpt(root: Path) -> dict | None:
    """A format example only (section names + 2 lines each) from an earlier plan."""
    for p in sorted((root / "data" / "plans").glob("*.json")) if (root / "data" / "plans").is_dir() else []:
        j, err = read_json(p)
        if err or not isinstance(j, dict) or not isinstance(j.get("sections"), list) or j.get("_by") == AGENT_ID:
            continue
        return {"_note": "FORMAT EXAMPLE from another book. Do not reuse its subjects, names or wording.",
                "style": j.get("style"), "audience": j.get("audience"),
                "sections": [{"name": s.get("name"), "pages_example": (s.get("pages") or [])[:2],
                              "page_count": len(s.get("pages") or [])} for s in j["sections"] if isinstance(s, dict)]}
    return None


def clean_angles(plan: dict) -> dict:
    """Only angles the Differentiator can check stay angles; anything else becomes a theme note (AK-99 fix)."""
    plan = dict(plan)
    angles, notes = _D.normalise_angles(plan.get("angle"))
    plan["angle"] = angles
    extra = [str(n["label"]) for n in notes if not n["why"].startswith("same claim")]
    if extra or plan.get("theme_notes") is not None:
        old = plan.get("theme_notes") if isinstance(plan.get("theme_notes"), list) else []
        plan["theme_notes"] = sorted({*map(str, old), *extra})
    return plan


def problems(plan, cand: dict, seed: dict, ours: list[dict]) -> tuple[list[str], dict | None, list[dict]]:
    """Code checks on one draft -> (problems, brief, Devil's Advocate objections)."""
    import backlog_bridge as BB
    if not isinstance(plan, dict):
        return ["the answer is not a JSON object"], None, []
    plan = clean_angles(plan)
    try:
        brief = BB.build_brief(cand, seed, plan, cand["id"])
    except BB.Refusal as e:
        return [str(e)], None, []
    concept = {"concept_id": brief["concept_id"], "title": brief["title"], "subtitle": brief["subtitle"],
               "description": brief.get("description", ""), "keywords": brief.get("keyword_seeds") or [cand["keyword"]],
               "differentiation": seed.get("differentiation"), "theme": brief.get("theme"),
               "text_ai_note": brief.get("text_ai_note", "")}
    g = ((cand.get("niche_evidence") or {}).get("gate1")) or None
    objs = (da.check_saturation({"verdict": g["verdict"], "evidence": g.get("evidence") or {},
                                 "reasons": g.get("reasons") or []}) if g else [])
    objs += da.check_differentiation(concept) + da.check_policy(concept) + da.check_duplicates(concept, ours)
    objs = [o for o in objs if not (o["angle"] == "policy" and o["severity"] == "low")]
    high = [o for o in objs if o["severity"] == "high"]
    return [f"Devil's Advocate: {o['case']} ({o['evidence'][:140]})" for o in high], brief, objs


def differentiator(root: Path, cand: dict, brief: dict, today: dt.date) -> dict:
    """Runs only with a real Gate 1 PASS + competitor snapshots; otherwise says why not."""
    import backlog_bridge as BB
    import g2_concept_writer as W
    import g2_differentiator as D
    try:
        g = BB.build_gate1(cand, str(root / "data" / "archive.db"))
    except Exception as e:  # noqa: BLE001  no Gate 1 yet is information, not a crash
        return {"ran": False, "verdict": None, "why": f"waits for Gate 1: {str(e)[:200]}"}
    try:
        concept = W.build_concept(g, brief, W.check_brief(brief), str(today))
        d = D.assess(concept, D.competitor_titles(g), D.load_catalogue(root / "data" / "g2" / "catalogue.jsonl"))
        return {"ran": True, "verdict": d["verdict"], "reasons": d["reasons"][:3], "open_angles": d.get("angle_open")}
    except Exception as e:  # noqa: BLE001
        # AK-113: with Gate 1 in hand, a refusal is a verdict on the plan. It used to be filed as "waits for
        # Gate 1", so a plan the Differentiator refused was still promoted to ready-for-factory.
        return {"ran": True, "verdict": "BLOCK", "reasons": [f"refused: {str(e)[:200]}"]}


def run(root: Path = ROOT, now: dt.datetime | None = None, force: bool = False, dry_run: bool = False,
        job=None) -> dict:
    now = now or utcnow()
    if job is None:
        import ai_runtime as AI
        job = AI.run_job
    d = root / "data"
    backlog, err = read_json(d / "backlog.json")
    if err or not isinstance(backlog, dict):
        return finish(root, now, "FAILED", f"backlog.json unreadable ({err or 'not an object'}); nothing drafted.", {}, dry_run)
    seeds_doc, err = read_json(d / "backlog_seeds.json")
    seeds = [s for s in ((seeds_doc or {}).get("seeds") or []) if isinstance(s, dict)] if isinstance(seeds_doc, dict) else []
    cand, seed, mode = pick_target(backlog, seeds)
    if not cand:
        return finish(root, now, "SKIPPED", "No ready or seeded needs-gate1 candidate in the backlog; nothing to draft.",
                      {}, dry_run)
    out_path = d / "plans" / f"{cand['id']}.json"
    inputs_hash = _h({"seed": seed, "gate1": evidence_for(cand)["gate1"], "keyword": cand["keyword"]})
    ours = BL.own_catalogue(root)
    if out_path.exists() and not force:
        old, err = read_json(out_path)
        if err or not isinstance(old, dict) or old.get("_by") != AGENT_ID:   # hand-written or unreadable: never ours to replace
            return finish(root, now, "SKIPPED", f"{out_path.name} exists and was not written by this agent; "
                          "it is not replaced (move it aside to let the AI redraft).",
                          {"candidate": cand, "plan_path": out_path, "mode": mode}, dry_run, ai_called=False)
        if old.get("_inputs_hash") == inputs_hash:
            p, _, _ = problems(old, cand, seed, ours)
            if not p:
                return finish(root, now, "SKIPPED", f"Plan for {cand['title']!r} is current and still passes the checks.",
                              {"candidate": cand, "plan_path": out_path, "plan": old, "mode": mode}, dry_run,
                              ai_called=False)
        # AK-97: Gate 1 just passed for a draft we wrote while it waited, and its seed is unchanged. The page plan
        # does not depend on the verdict, so promote it with the code checks (G2, Devil's Advocate, Differentiator)
        # instead of spending a new AI call: a seasonal slot should not wait on the weekly usage limit.
        draft_hash = _h({"seed": seed, "gate1": None, "keyword": cand["keyword"]})
        if mode == "ready" and old.get("status") == "draft-waits-for-gate1" and old.get("_inputs_hash") == draft_hash:
            p, brief, objs = problems(old, cand, seed, ours)
            if not p:
                diff = differentiator(root, cand, brief, now.date())
                info = {"candidate": cand, "mode": mode, "plan_path": out_path, "differentiator": diff,
                        "ai": {"status": "not called", "why": "draft promoted after Gate 1 PASS (AK-97)"}}
                if diff.get("verdict") == "BLOCK":
                    return finish(root, now, "FAILED", f"Differentiator BLOCKS the draft for {cand['title']!r}: "
                                  f"{'; '.join(diff['reasons'])[:160]}", info, dry_run, ai_called=False)
                gate = ["gate1:" + BL.head(cand["keyword"])] if evidence_for(cand)["gate1"] else []
                plan = dict(old)
                plan.update({"_inputs_hash": inputs_hash, "status": "ready-for-factory",
                             "_promoted_at": iso(now),
                             "_promoted": "AK-97: Gate 1 PASS; the AI draft was unchanged, so it was promoted by "
                                          "the code checks without a new AI call",
                             "research_sources": sorted(set((old.get("research_sources") or []) + gate)),
                             "checks": {"g2_concept_writer": "PASS",
                                        "devils_advocate": {"verdict": da.verdict(objs), "p_not_hit": da.forecast(objs),
                                                            "objections": [f"{o['severity']}: {o['case']}"
                                                                           for o in objs][:6]},
                                        "differentiator": diff}})
                info["plan"] = plan
                return finish(root, now, "OK", f"Plan for {cand['title']!r} promoted to ready-for-factory after Gate 1 "
                              f"PASS (no new AI call); G2 PASS, Devil's Advocate {da.verdict(objs)}, Differentiator "
                              f"{diff.get('verdict') or 'not run'}.", info, dry_run, write_plan=True, ai_called=False)

    job_dir = d / "concept_ai"
    pack = {"candidate": {"id": cand["id"], "keyword": cand["keyword"], "title": cand.get("title"), "mode": mode},
            "seed": seed, "niche_evidence": evidence_for(cand),
            "research_digest_ids": seed.get("sources") or [],
            "own_titles": [o["title"] for o in ours], "format_example": example_excerpt(root),
            "rules": {"designs": "50-55 page lines in total", "sections": "3-5 sections, each at least 15% of pages",
                      "page_line": "subject + setting + one detail, at least 3 content words, all different pictures",
                      "style_keys": list(STYLE_KEYS), "spelling": "US English",
                      "banned": "no health or calm-the-mind claims, no 'stress', no sales claims (best, free, #1), "
                                "no brands or other artists' names"}}
    write_json_atomic(job_dir / "job.json", pack)
    task = (f"Read `job.json`. Draft the page plan for the colouring book {cand.get('title')!r} "
            f"(keyword {cand['keyword']!r}). Mode: {mode}. Answer with the JSON object only.")
    res = job(str(root), AGENT_ID, f"plan-{cand['id']}-{now:%Y%m%dT%H%M}", str(BRIEF), task, SCHEMA,
              files={"job.json": str(job_dir / "job.json")}, priority=PRIORITY,
              check=lambda a: problems(a, cand, seed, ours)[0])
    info = {"candidate": cand, "mode": mode, "plan_path": out_path,
            "ai": {k: res.get(k) for k in ("status", "why", "model", "attempts", "cost_usd", "duration_ms")}}
    if not res.get("ok"):
        st = "SKIPPED" if res.get("status") in ("off", "deferred", "capped", "usage_limit") or \
            str(res.get("why") or "").startswith("low memory") else "FAILED"   # waiting for memory is not a failure
        return finish(root, now, st, f"No plan for {cand['title']!r}: {res.get('status')} ({str(res.get('why'))[:160]}).",
                      info, dry_run)
    plan = clean_angles(res["answer"])
    p, brief, objs = problems(plan, cand, seed, ours)
    if p:   # ai_runtime already retried once with these problems
        return finish(root, now, "FAILED", f"Draft for {cand['title']!r} refused: {p[0][:180]}", info, dry_run)
    diff = differentiator(root, cand, brief, now.date()) if mode == "ready" else \
        {"ran": False, "verdict": None, "why": "waits for Gate 1 (opens " + str(BL.GATE1_NOT_BEFORE) + ")"}
    if diff.get("verdict") == "BLOCK":
        return finish(root, now, "FAILED", f"Differentiator BLOCKS the draft for {cand['title']!r}: "
                      f"{'; '.join(diff['reasons'])[:160]}", info | {"differentiator": diff}, dry_run)
    gate = (["gate1:" + BL.head(cand["keyword"])] if evidence_for(cand)["gate1"] else [])
    plan.update({"_by": AGENT_ID, "_written_by": f"{AGENT_ID} (AK-99): Claude {res.get('model')} headless, from the backlog "
                                                 "seed and its research; G2 and the Devil's Advocate checked it",
                 "_generated_at": iso(now), "_inputs_hash": inputs_hash, "backlog_id": cand["id"],
                 "status": "ready-for-factory" if mode == "ready" else "draft-waits-for-gate1",
                 "research_sources": sorted(set((seed.get("sources") or []) + gate)),
                 "research_why": seed.get("why"),
                 "checks": {"g2_concept_writer": "PASS",
                            "devils_advocate": {"verdict": da.verdict(objs), "p_not_hit": da.forecast(objs),
                                                "objections": [f"{o['severity']}: {o['case']}" for o in objs][:6]},
                            "differentiator": diff}})
    info |= {"plan": plan, "differentiator": diff}
    return finish(root, now, "OK", f"Plan for {cand['title']!r} ({mode}): {sum(len(s['pages']) for s in plan['sections'])} "
                  f"designs in {len(plan['sections'])} sections; G2 PASS, Devil's Advocate {da.verdict(objs)}, "
                  f"Differentiator {diff.get('verdict') or 'waits for Gate 1'}.", info, dry_run, write_plan=True)


def finish(root: Path, now: dt.datetime, result: str, reason: str, info: dict, dry_run: bool,
           write_plan: bool = False, ai_called: bool | None = None) -> dict:
    out = {"result": result, "reason": reason, "plan": info.get("plan"), "mode": info.get("mode")}
    if dry_run:
        return out
    d = root / "data"
    if write_plan:
        write_json_atomic(info["plan_path"], info["plan"])
    plan, cand = info.get("plan") or {}, info.get("candidate") or {}
    rel = info["plan_path"].relative_to(root).as_posix() if info.get("plan_path") else None
    state = {"agent_id": AGENT_ID, "name": "Concept Writer (AI)", "group": "G2", "kind": "AI", "status": "LIVE",
             "ai": True, "ai_what": "language model (Claude Sonnet, headless) drafts the page plan from the backlog seed "
                                    "and its research; G2, Devil's Advocate and Differentiator rules check it",
             "uses_ai": bool((info.get("ai") or {}).get("status") == "ok") and ai_called is not False,
             "reason": reason, "ticket": TICKET, "last_run": iso(now), "last_result": result,
             "inputs": ["data/backlog.json", "data/backlog_seeds.json", "data/archive.db (gate1_results)"],
             "outputs": ([{"label": f"Plan: {plan.get('title') or cand.get('title')}", "path": rel, "kind": "json"}]
                         if rel and (write_plan or (info["plan_path"].exists())) else []),
             "metrics": {"plans_written": 1 if write_plan else 0,
                         "designs": sum(len(s.get("pages") or []) for s in plan.get("sections") or []) or None},
             "concept": ({"backlog_id": cand.get("id"), "title": plan.get("title") or cand.get("title"),
                          "keyword": cand.get("keyword"), "status": plan.get("status"), "mode": info.get("mode"),
                          "research_sources": plan.get("research_sources") or [], "research_why": plan.get("research_why"),
                          "checks": plan.get("checks")} if cand else None),
             "ai_run": info.get("ai"),
             "quality": {"checked_by": "g0_verifier", "score": None, "note": "not yet checked"},
             "honesty": "live" if result == "OK" else "not yet checked"}
    write_json_atomic(d / "state" / f"{AGENT_ID}.json", state)
    if not (d / "needs" / f"{AGENT_ID}.json").exists():
        write_json_atomic(d / "needs" / f"{AGENT_ID}.json", [])
    try:   # the Verifier checks our files against the contract (stdlib, fast; tests not re-run here)
        import g0_verifier as V
        r, st, _ = V.verify_agent(root, AGENT_ID, now, False)
        if st is not None:
            V.write_quality(root, AGENT_ID, r, now)
        out["verifier"] = r.as_dict().get("verdict")
    except Exception as e:  # noqa: BLE001
        out["verifier"] = f"not run ({type(e).__name__})"
    return out


def daily(root: Path = ROOT, now: dt.datetime | None = None, job=None, log=print) -> int:
    """The scheduled task: research -> seeds -> backlog -> plan. Each step runs even if an earlier one failed."""
    import g1_seed_writer as SW
    rc = 0
    for name, fn in (("Seed Writer", lambda: SW.run(root, now=now, job=job)),
                     ("Backlog", lambda: {"result": "OK", "reason": "backlog rebuilt: " +
                                          json.dumps(BL.run(root, now=now)["counts"])}),
                     ("Concept AI", lambda: run(root, now=now, job=job))):
        try:
            r = fn()
            log(f"{iso(utcnow())} {name}: {r['result']}: {r['reason']}")
            rc = rc or (1 if r["result"] == "FAILED" else 0)
        except Exception as e:  # noqa: BLE001
            log(f"{iso(utcnow())} {name}: CRASH {type(e).__name__}: {e}\n{traceback.format_exc()[-800:]}")
            rc = 1
    return rc


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--root", type=Path, default=ROOT)
    ap.add_argument("--log", type=Path, help="append output here (for pythonw tasks)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--force", action="store_true")
    r.add_argument("--dry-run", action="store_true")
    sub.add_parser("daily")
    a = ap.parse_args(argv)
    fh = open(a.log, "a", encoding="utf-8") if a.log else None

    def log(msg):
        print(msg, file=fh or sys.stdout, flush=True)
    try:
        if a.cmd == "daily":
            return daily(a.root, log=log)
        out = run(a.root, force=a.force, dry_run=a.dry_run)
        log(f"{out['result']}: {out['reason']}")
        return 0 if out["result"] in ("OK", "SKIPPED") else 1
    finally:
        if fh:
            fh.close()


if __name__ == "__main__":
    sys.exit(main())
