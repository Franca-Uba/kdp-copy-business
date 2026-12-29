#!/usr/bin/env python3
"""G1 Seed Writer (AK-99): the AI half of the backlog, refreshed from live research on a schedule.

Before AK-99, `data/backlog_seeds.json` (one concept summary + angle per niche) was written once by a
Claude session and never refreshed. Now a headless Claude job (tools/agents/ai_runtime.py, Sonnet, P2
"daily work") rewrites it from what the research agents and our own results say today.

Generator + critic (docs/research/g1_seed_writer.md):
  1. Code builds a research DIGEST. Every fact has a source id, e.g. `trend:hearts`, `scout:cat coloring book`,
     `gate1:mushroom coloring book`, `posts:pinterest/angle/cosy_season`, `sales:Cottagecore Kitchen`.
     Sources: Trend Watcher (data/trends/themes.json), Keyword Scout (data/scout/candidates.json),
     Gate 1 verdicts (data/archive.db), Creative Intel (data/intel/*.json), the Performance Reader's post
     scores (data/performance/angle_scores.json), the Outcome Sampler's sales (data/state/g7_outcome_sampler.json),
     the current backlog and our own catalogue.
  2. The model proposes seeds (and scout keywords not worth a Gate 1 lookup), each citing digest ids.
  3. Code refuses anything ungrounded (a cited id that isn't in the digest, or no research source at all),
     banned wording (health, sales, brands), unprintable formats, near-duplicates of our own books, and
     tampering with locked seeds (a niche in production, published, or with a Gate 1 PASS keeps its seed
     word for word: backlog_bridge reads it).
  4. Nothing valid -> the old file stays. The job is skipped when the digest hasn't changed and the seeds are
     younger than REFRESH_DAYS, so it costs no usage on a quiet day.

    python tools/agents/g1_seed_writer.py run    [--root R] [--force] [--dry-run]
    python tools/agents/g1_seed_writer.py digest [--root R]        # print the digest the model would get

Never calls Canopy, never touches Amazon or KDP. Exit 0 = seeds written or nothing to do, 1 = failed.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import sqlite3
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))
import g0_devils_advocate as da  # noqa: E402
import g1_backlog as BL  # noqa: E402
from g0_verifier import iso, read_json, utcnow, write_json_atomic  # noqa: E402

ROOT = HERE.parents[1]
AGENT_ID = "g1_seed_writer"
TICKET = "AK-99"
PRIORITY = 2                    # usage governor class: daily work
REFRESH_DAYS = 7                # re-ask the model at least weekly even if research is quiet
MIN_SEEDS, MAX_SEEDS = 3, 10
MAX_SKIPS = 15
MAX_KIDS_SEEDS = 2              # AK-144: kids seeds per answer
BRIEF = ROOT / "docs" / "agents" / f"{AGENT_ID}.md"
RESEARCH_PREFIXES = ("trend:", "scout:", "gate1:", "intel:", "rising:")
SEED_FIELDS = ("keyword", "theme", "title", "subtitle", "summary", "differentiation", "sources", "why")

SCHEMA = {
    "type": "object",
    "required": ["seeds", "skip", "note"],
    "properties": {
        "seeds": {"type": "array", "items": {
            "type": "object",
            "required": list(SEED_FIELDS) + ["evergreen"],
            "properties": {
                "keyword": {"type": "string"}, "theme": {"type": "string"}, "evergreen": {"type": "boolean"},
                "title": {"type": "string"}, "subtitle": {"type": "string"}, "summary": {"type": "string"},
                "differentiation": {"type": "string"}, "text_ai_note": {"type": "string"},
                "sources": {"type": "array", "items": {"type": "string"}}, "why": {"type": "string"}}}},
        "skip": {"type": "array", "items": {
            "type": "object", "required": ["keyword", "why", "sources"],
            "properties": {"keyword": {"type": "string"}, "why": {"type": "string"},
                           "sources": {"type": "array", "items": {"type": "string"}}}}},
        "note": {"type": "string"},
    },
}


# ---------------------------------------------------------------- digest

def _list(path: Path, key: str) -> list[dict]:
    items, _ = BL.load_list(path, key)
    return items


def _num(v):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def build_digest(root: Path, today: dt.date) -> tuple[dict, list[str]]:
    """Compact, source-tagged facts. Each fact is {"id", ...}. Missing inputs become warnings, never a crash."""
    d, warn = root / "data", []
    facts: dict[str, list[dict]] = {k: [] for k in
                                    ("trends", "rising", "scout", "gate1", "intel", "posts", "sales", "backlog", "ours")}

    themes, w = BL.load_list(d / "trends" / "themes.json", "themes")
    warn += [w] if w else []
    for t in themes[:20]:
        if t.get("theme"):
            facts["trends"].append({"id": f"trend:{BL.norm(t['theme'])}", "theme": t["theme"], "moment": t.get("moment"),
                                    "status": t.get("status"), "score": _num(t.get("score")),
                                    "publish_by": t.get("publish_by"), "window_end": t.get("window_end"),
                                    "amazon_confirmed": t.get("amazon_confirmed")})
    tw, _ = read_json(d / "trends" / "themes.json")
    for k in ((tw or {}).get("unmapped_rising_keywords") or [])[:10] if isinstance(tw, dict) else []:
        kw = k.get("keyword") if isinstance(k, dict) else k
        if isinstance(kw, str) and kw.strip():
            facts["rising"].append({"id": f"rising:{BL.norm(kw)}", "keyword": kw})

    scout, w = BL.load_list(d / "scout" / "candidates.json", "candidates")
    warn += [w] if w else []
    for s in scout[:30]:
        if s.get("keyword"):
            facts["scout"].append({"id": f"scout:{BL.norm(s['keyword'])}", "keyword": s["keyword"],
                                   "score": _num(s.get("score")), "reasons": (s.get("reasons") or [])[:2]})

    gate1, w = BL.load_gate1(d / "archive.db")
    warn += [w] if w else []
    for h, g in gate1.items():
        ev = g.get("evidence") or {}
        facts["gate1"].append({"id": f"gate1:{h}", "keyword": g["keyword"], "verdict": g["verdict"], "at": str(g["at"])[:10],
                               **{k: ev.get(k) for k in ("best_rank", "median_rank", "titles_at_viable_rank",
                                                         "entrenched_incumbents", "median_price") if k in ev},
                               "reasons": [str(r)[:120] for r in (g.get("reasons") or [])[:2]]})

    for p in sorted((d / "intel").glob("*.json")) if (d / "intel").is_dir() else []:
        if p.name in ("weights.json",) or p.name.startswith("youtube_"):
            continue
        j, err = read_json(p)
        if err or not isinstance(j, dict):
            warn.append(f"intel/{p.name}: {err or 'not an object'}")
            continue
        niche = j.get("niche") or {}
        facts["intel"].append({"id": f"intel:{p.stem}", "niche": niche.get("title") or p.stem,
                               "trend_terms": (j.get("trend_terms") or [])[:8] if isinstance(j.get("trend_terms"), list) else [],
                               "manual_terms": (j.get("manual_terms") or [])[:8] if isinstance(j.get("manual_terms"), list) else [],
                               "honesty": j.get("honesty")})

    ang, err = read_json(d / "performance" / "angle_scores.json")
    if err:
        warn.append(f"angle_scores.json: {err}")
    for plat, by in ((ang or {}).get("platforms") or {}).items() if isinstance(ang, dict) else []:
        for dim, vals in (by or {}).items() if isinstance(by, dict) else []:
            for name, v in (vals or {}).items() if isinstance(vals, dict) else []:
                if isinstance(v, dict) and v.get("verdict") and v.get("verdict") != "too early to tell":
                    facts["posts"].append({"id": f"posts:{plat}/{dim}/{name}", "verdict": v["verdict"],
                                           "posts": v.get("posts"), "rate": _num(v.get("rate"))})
    if isinstance(ang, dict) and not facts["posts"]:
        facts["posts"].append({"id": "posts:all", "verdict": "too early to tell for every angle",
                               "note": "under 300 impressions per angle so far"})

    samp, err = read_json(d / "state" / "g7_outcome_sampler.json")
    if err:
        warn.append(f"g7_outcome_sampler state: {err}")
    for t in (samp or {}).get("titles") or [] if isinstance(samp, dict) else []:
        if isinstance(t, dict) and t.get("title"):
            facts["sales"].append({"id": f"sales:{t['title']}", "days_live": t.get("days_live"),
                                   "copies_total": t.get("copies_total"), "rank": t.get("rank")})

    bl, err = read_json(d / "backlog.json")
    if err:
        warn.append(f"backlog.json: {err}")
    for c in ((bl or {}).get("candidates") or [])[:30] if isinstance(bl, dict) else []:
        if isinstance(c, dict) and c.get("keyword"):
            facts["backlog"].append({"id": f"backlog:{c.get('id')}", "keyword": c["keyword"], "status": c.get("status"),
                                     "score": c.get("score"), "why": (c.get("status_reasons") or [""])[0][:160]})

    for o in BL.own_catalogue(root):
        facts["ours"].append({"id": f"ours:{o['title']}", "title": o["title"], "theme": o.get("theme")})

    digest = {"today": str(today), "facts": facts}
    return digest, warn


def digest_ids(digest: dict) -> set[str]:
    return {f["id"] for fs in digest["facts"].values() for f in fs}


STABLE = {"trends": ("status", "publish_by"), "rising": (), "scout": (), "gate1": ("verdict", "at"),
          "intel": ("trend_terms", "manual_terms"), "posts": ("verdict",), "sales": ("copies_total",), "ours": ()}


def digest_hash(digest: dict) -> str:
    """Changes only when the research says something new (not when a score drifts by a day or the backlog re-sorts)."""
    proj = {k: sorted(json.dumps([f["id"]] + [f.get(x) for x in keep], default=str)
                      for f in digest["facts"].get(k, [])) for k, keep in STABLE.items()}
    body = json.dumps(proj, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(body.encode("utf-8")).hexdigest()[:16]


# ---------------------------------------------------------------- locks + checks

def locked_seeds(old: list[dict], backlog: dict | None, gate1: dict) -> list[dict]:
    """Seeds the model may not touch: their niche is in production / published, or has a Gate 1 PASS."""
    status = {BL.head(c.get("keyword") or ""): c.get("status") for c in (backlog or {}).get("candidates") or []
              if isinstance(c, dict)}
    out = []
    for s in old:
        h = BL.head(s.get("keyword") or "")
        g = gate1.get(h)
        if status.get(h) in ("in-production", "published") or (g and g.get("verdict") == "PASS"):
            out.append(s)
    return out


def check_seed(s: dict, ids: set[str], ours: list[dict], locked_heads: set[str]) -> list[str]:
    import g2_common as C
    probs = []
    for k in SEED_FIELDS:
        if not s.get(k):
            probs.append(f"missing {k}")
    if probs:
        return probs
    kw = str(s["keyword"])
    if "coloring book" not in BL.norm(kw):
        probs.append(f"keyword {kw!r} is not an Amazon coloring-book search phrase")
    if len(kw) > 80:
        probs.append("keyword longer than 80 characters")
    if BL.UNPRINTABLE.search(kw):
        probs.append(f"KDP cannot print {BL.UNPRINTABLE.search(kw).group(0)}")
    if BL.head(kw) in locked_heads:
        probs.append(f"{kw!r} is a locked niche (in production, published or Gate 1 PASS); its seed is kept as is")
    srcs = [x for x in s["sources"] if isinstance(x, str)]
    bad = [x for x in srcs if x not in ids]
    if bad:
        probs.append(f"cites sources not in the digest: {bad[:3]}")
    if not any(x.startswith(RESEARCH_PREFIXES) for x in srcs if x in ids):
        probs.append("cites no research source (trend, scout, gate1, intel or rising keyword)")
    text = " ".join(str(s.get(k, "")) for k in ("keyword", "theme", "title", "subtitle", "summary", "differentiation"))
    words = C.banned_wording(text, sales=True, brands=True)
    if words:
        probs.append(f"banned wording {words[:4]}")
    if BL.audience(kw) == "kids":      # AK-144: the kids range (docs/research/ak144_new_content_types.md)
        if BL.head(kw) != BL.norm(kw).replace("coloring books", "coloring book"):
            probs.append(f"kids keyword must be the broad phrase {BL.head(kw)!r} (put the ages in the subtitle)")
        if re.search(r"\badults?\b", f"{s['title']} {s['subtitle']}", re.I):
            probs.append("a kids seed says 'adults' in its title or subtitle")
        if not re.search(r"\bages?\s*4\s*(?:-|to)\s*8\b", str(s["subtitle"]), re.I):
            probs.append("a kids seed must say 'Ages 4-8' in the subtitle (the line weight and detail follow the age)")
    if len(str(s["summary"])) < 60:
        probs.append("summary too thin (say the world in a sentence or two)")
    if len(str(s["differentiation"])) < 60:
        probs.append("differentiation too thin (why a buyer picks this over what ranks)")
    concept = {"concept_id": f"SEED-{BL.slug(kw)}", "title": s["title"], "subtitle": s["subtitle"],
               "description": s["summary"], "keywords": [kw], "theme": s["theme"]}
    dup = [o for o in da.check_duplicates(concept, ours) if o["severity"] == "high"]
    if dup:
        probs.append(f"near-duplicate of our own book: {dup[0]['evidence'][:120]}")
    return probs


def check_answer(ans: dict, ids: set[str], ours: list[dict], locked_heads: set[str], scout_kws: set[str],
                 taken: set[str] | None = None, rejected: list | None = None) -> tuple[list[dict], list[dict], list[str]]:
    """-> (valid seeds, valid skips, dropped reasons). `rejected` collects (seed, problems) worth one fix call."""
    seeds, skips, dropped, heads = [], [], [], set(taken or ())
    if not isinstance(ans, dict):
        return [], [], ["the answer is not an object"]
    raw = ans.get("seeds") if isinstance(ans.get("seeds"), list) else []
    # a niche the model proposed as a seed is never skipped, even if that seed fails the checks (AK-99 live run:
    # a Valentine seed dropped for one word must not bury the Valentine keywords too)
    proposed = {BL.head(str(x.get("keyword") or "")) for x in raw if isinstance(x, dict)}
    for s in raw[:MAX_SEEDS * 2]:
        if not isinstance(s, dict):
            dropped.append("a seed that is not an object")
            continue
        p = check_seed(s, ids, ours, locked_heads)
        h = BL.head(str(s.get("keyword") or ""))
        if not p and h in heads:
            p = ["two seeds for the same niche"]
        if not p and BL.audience(h) == "kids" and sum(BL.audience(x) == "kids" for x in heads) >= MAX_KIDS_SEEDS:
            p = [f"more than {MAX_KIDS_SEEDS} kids seeds (AK-144: the kids range shares Gate 1 with the adult books)"]
        if p:
            dropped.append(f"{s.get('keyword')!r}: " + "; ".join(p))
            if rejected is not None and h not in locked_heads and h not in heads:
                rejected.append((s, p))
            continue
        heads.add(h)
        seeds.append({k: s[k] for k in SEED_FIELDS + ("evergreen", "text_ai_note") if k in s})
    for k in (ans.get("skip") if isinstance(ans.get("skip"), list) else [])[:MAX_SKIPS * 2]:
        if not isinstance(k, dict) or not k.get("keyword") or not k.get("why"):
            dropped.append("a skip without keyword or reason")
            continue
        kw = BL.norm(k["keyword"])
        if kw not in scout_kws:
            dropped.append(f"skip {k['keyword']!r}: not a Keyword Scout candidate")
            continue
        if BL.head(kw) in heads or BL.head(kw) in locked_heads or BL.head(kw) in proposed:
            dropped.append(f"skip {k['keyword']!r}: same niche as a seed")
            continue
        srcs = [x for x in (k.get("sources") or []) if isinstance(x, str) and x in ids]
        skips.append({"keyword": kw, "why": str(k["why"])[:200], "sources": srcs})
    return seeds[:MAX_SEEDS], skips[:MAX_SKIPS], dropped


# ---------------------------------------------------------------- run

def task_text(digest_name: str, today: dt.date, locked: list[dict]) -> str:
    lk = ", ".join(repr(s.get("keyword")) for s in locked) or "none"
    return (f"Today is {today}. Read `{digest_name}` (the research digest). Propose {MIN_SEEDS}-{MAX_SEEDS} backlog "
            f"seeds for the next colouring books and list Keyword Scout keywords not worth a Gate 1 lookup. "
            f"Locked niches (do not propose these): {lk}. Cite digest ids in every `sources` list. "
            "Answer with the JSON object only.")


def paths(root: Path) -> dict:
    d = root / "data"
    return {"seeds": d / "backlog_seeds.json", "prev": d / "backlog_seeds.prev.json",
            "digest": d / "seed_writer" / "digest.json", "log": d / "seed_writer" / "runs.jsonl",
            "state": d / "state" / f"{AGENT_ID}.json", "needs": d / "needs" / f"{AGENT_ID}.json"}


def _append(p: Path, row: dict) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")


def run(root: Path = ROOT, now: dt.datetime | None = None, force: bool = False, dry_run: bool = False,
        job=None) -> dict:
    """job(root, agent_id, job_id, brief, task, schema, files=, check=, priority=) -> ai_runtime.run_job result."""
    now = now or utcnow()
    today = now.date()
    P = paths(root)
    if job is None:
        import ai_runtime as AI
        job = AI.run_job
    digest, warns = build_digest(root, today)
    ids, h = digest_ids(digest), digest_hash(digest)
    old_doc, err = read_json(P["seeds"]) if P["seeds"].exists() else ({}, None)
    if err or not isinstance(old_doc, dict):
        warns.append(f"backlog_seeds.json unreadable ({err or 'not an object'}); treated as empty")
        old_doc = {}
    old = [s for s in old_doc.get("seeds") or [] if isinstance(s, dict)]
    gate1, _ = BL.load_gate1(root / "data" / "archive.db")
    backlog, _ = read_json(root / "data" / "backlog.json")
    locked = locked_seeds(old, backlog if isinstance(backlog, dict) else None, gate1)
    locked_heads = {BL.head(s.get("keyword") or "") for s in locked}
    ours = BL.own_catalogue(root)
    scout_kws = {BL.norm(f["keyword"]) for f in digest["facts"]["scout"]}

    research_n = sum(len(digest["facts"][k]) for k in ("trends", "scout", "gate1", "intel", "rising"))
    base = {"digest_hash": h, "facts": {k: len(v) for k, v in digest["facts"].items()}, "warnings": warns}
    if research_n == 0:
        return finish(P, now, "FAILED", "No research to work from: trends, scout, Gate 1 and intel are all empty "
                      "or unreadable. Seeds left as they were.", base, old_doc, dry_run)
    age = None
    if old_doc.get("generated_at"):
        try:
            age = (now - dt.datetime.fromisoformat(str(old_doc["generated_at"]).replace("Z", "+00:00"))).days
        except ValueError:
            age = None
    if not force and old_doc.get("digest_hash") == h and age is not None and age < REFRESH_DAYS:
        return finish(P, now, "SKIPPED", f"Research unchanged since {str(old_doc['generated_at'])[:10]}; "
                      f"seeds kept (next forced refresh after {REFRESH_DAYS} days).", base, old_doc, dry_run, ai_called=False)

    write_json_atomic(P["digest"], digest)
    res = job(str(root), AGENT_ID, f"seeds-{now:%Y-%m-%dT%H%M}", str(BRIEF), task_text("digest.json", today, locked),
              SCHEMA, files={"digest.json": str(P["digest"])}, priority=PRIORITY,
              check=lambda a: _whole_answer_problems(a, ids, ours, locked_heads, scout_kws))
    base["ai"] = {k: res.get(k) for k in ("status", "why", "model", "attempts", "cost_usd", "duration_ms")}
    if not res.get("ok"):
        status = "SKIPPED" if res.get("status") in ("off", "deferred", "capped", "usage_limit") or \
            str(res.get("why") or "").startswith("low memory") else "FAILED"   # waiting for memory is not a failure
        return finish(P, now, status, f"AI not run or no usable answer ({res.get('status')}: {str(res.get('why'))[:160]}). "
                      "Seeds left as they were.", base, old_doc, dry_run)
    rejected: list = []
    seeds, skips, dropped = check_answer(res.get("answer") or {}, ids, ours, locked_heads, scout_kws, rejected=rejected)
    if rejected and len(seeds) < MAX_SEEDS:      # one targeted fix call for seeds that failed a check
        fixed = fix_seeds(root, job, now, rejected, P, ids, ours, locked_heads, scout_kws,
                          taken={BL.head(x["keyword"]) for x in seeds})
        base["fix"] = {k: fixed.get(k) for k in ("status", "kept", "dropped")}
        seeds += fixed.get("seeds", [])[:MAX_SEEDS - len(seeds)]
    base["dropped"] = dropped
    if len(seeds) < 1:
        return finish(P, now, "FAILED", f"Every AI seed failed the checks ({len(dropped)} dropped). Seeds left as they were.",
                      base, old_doc, dry_run)
    doc = {"written_by": f"{AGENT_ID} (AK-99): Claude {res.get('model')} headless, from research digest {h}; "
                         "code checks every seed (grounded sources, wording, duplicates) before it is kept",
           "rules": old_doc.get("rules") or ("One seed per niche. Keyword = the Amazon search phrase Gate 1 will test. "
                                             "No medical claims, no trademarks, no overlap with our own catalogue."),
           "generated_at": iso(now), "digest_hash": h, "note": str((res.get("answer") or {}).get("note", ""))[:400],
           "locked": [s.get("keyword") for s in locked],
           "seeds": locked + seeds, "skip": skips}
    return finish(P, now, "OK", f"{len(seeds)} new seeds from research ({len(locked)} locked kept), "
                  f"{len(skips)} scout keywords marked not worth Gate 1, {len(dropped)} AI items dropped by the checks.",
                  base, doc, dry_run, wrote=True, old_doc=old_doc)


def fix_seeds(root: Path, job, now, rejected: list, P: dict, ids, ours, locked_heads, scout_kws, taken: set) -> dict:
    """Send the failed seeds back once with the code's problems. Keeps only fixes that pass the same checks."""
    pack = {"fix_these": [{"seed": s, "problems": p} for s, p in rejected[:MAX_SEEDS]]}
    write_json_atomic(P["digest"].with_name("fix.json"), pack)
    task = ("Read `fix.json` and `digest.json`. Each seed in fix.json failed a code check; the problems are listed. "
            "Return the corrected seeds in `seeds` (same niche and keyword unless the keyword itself is the problem), "
            "with `skip` empty and a one-line `note`. Answer with the JSON object only.")
    res = job(str(root), AGENT_ID, f"seeds-fix-{now:%Y-%m-%dT%H%M}", str(BRIEF), task, SCHEMA,
              files={"digest.json": str(P["digest"]), "fix.json": str(P["digest"].with_name("fix.json"))},
              priority=PRIORITY, check=lambda a: _whole_answer_problems(a, ids, ours, locked_heads, scout_kws))
    if not res.get("ok"):
        return {"status": res.get("status"), "seeds": [], "kept": 0}
    seeds, _, dropped = check_answer(res.get("answer") or {}, ids, ours, locked_heads, scout_kws, taken=taken)
    return {"status": "ok", "seeds": seeds, "kept": len(seeds), "dropped": dropped}


def _whole_answer_problems(a, ids, ours, locked_heads, scout_kws) -> list[str]:
    """Retry trigger inside ai_runtime: only when NOTHING usable came back (partial answers are kept)."""
    if not isinstance(a, dict):
        return ["answer is not an object"]
    seeds, _, dropped = check_answer(a, ids, ours, locked_heads, scout_kws)
    return [] if seeds else (["no seed passed the checks: " + " | ".join(dropped[:5])] if dropped else ["no seeds"])


def finish(P: dict, now: dt.datetime, result: str, reason: str, info: dict, doc: dict, dry_run: bool,
           wrote: bool = False, old_doc: dict | None = None, ai_called: bool | None = None) -> dict:
    out = {"result": result, "reason": reason, "info": info, "wrote": wrote and not dry_run}
    if dry_run:
        out["seeds"] = doc.get("seeds")
        return out
    if wrote:
        if old_doc:
            write_json_atomic(P["prev"], old_doc)
        write_json_atomic(P["seeds"], doc)
    _append(P["log"], {"at": iso(now), "result": result, "reason": reason, **{k: info.get(k) for k in
                       ("digest_hash", "dropped", "fix") if info.get(k) is not None},
                       "ai": info.get("ai")})
    seeds = [s for s in (doc or {}).get("seeds") or [] if isinstance(s, dict)]
    uses_ai = bool(info.get("ai") and info["ai"].get("status") == "ok")
    state = {"agent_id": AGENT_ID, "name": "Seed Writer", "group": "G1", "kind": "AI", "status": "LIVE",
             "ai": True, "ai_what": "language model (Claude Sonnet, headless) writes backlog seeds from the research "
                                    "digest; code refuses ungrounded or banned seeds",
             "uses_ai": uses_ai, "reason": reason, "ticket": TICKET, "last_run": iso(now), "last_result": result,
             "inputs": ["data/trends/themes.json", "data/scout/candidates.json", "data/archive.db (gate1_results)",
                        "data/intel/", "data/performance/angle_scores.json", "data/state/g7_outcome_sampler.json",
                        "data/backlog.json"],
             "outputs": [{"label": "Backlog seeds", "path": "data/backlog_seeds.json", "kind": "json"},
                         {"label": "Research digest the AI read", "path": "data/seed_writer/digest.json", "kind": "json"}],
             "metrics": {"seeds": len(seeds), "seeds_locked": len((doc or {}).get("locked") or []),
                         "skips": len((doc or {}).get("skip") or []), "dropped": len(info.get("dropped") or []),
                         **{f"facts_{k}": v for k, v in (info.get("facts") or {}).items()}},
             "research_sources": sorted({x for s in seeds for x in s.get("sources") or []})[:40],
             "seed_sources": [{"keyword": s.get("keyword"), "title": s.get("title"), "sources": s.get("sources") or [],
                               "why": s.get("why")} for s in seeds],
             "warnings": info.get("warnings") or [],
             "seeds_generated_at": (doc or {}).get("generated_at"),
             "quality": {"checked_by": "g0_verifier", "score": None, "note": "not yet checked"},
             "honesty": "live" if result == "OK" else ("delayed" if seeds else "not yet checked")}
    if ai_called is False:
        state["uses_ai"] = False
    write_json_atomic(P["state"], state)
    if not P["needs"].exists():
        write_json_atomic(P["needs"], [])
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--root", type=Path, default=ROOT)
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--force", action="store_true", help="ask the model even if research is unchanged")
    r.add_argument("--dry-run", action="store_true")
    sub.add_parser("digest")
    a = ap.parse_args(argv)
    if a.cmd == "digest":
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass
        d, w = build_digest(a.root, utcnow().date())
        print(json.dumps({"digest": d, "warnings": w}, indent=1, ensure_ascii=False, default=str))
        return 0
    out = run(a.root, force=a.force, dry_run=a.dry_run)
    print(f"{out['result']}: {out['reason']}")
    return 0 if out["result"] in ("OK", "SKIPPED") else 1


if __name__ == "__main__":
    sys.exit(main())
