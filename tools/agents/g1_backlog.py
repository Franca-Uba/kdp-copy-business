#!/usr/bin/env python3
"""G1 Backlog Builder (AK-47): the ranked queue of vetted concepts, the front half of the
two-speed funnel (AK-5, HANDOVER §5). KDP allows 2 new paperbacks a week; the backlog is
what lets the HOLD rule skip a weak concept without losing the week.

Kind: code. It writes no concepts and calls no API by itself. It joins what the other
agents already produce (reuse, not rewrite):

  data/archive.db  gate1_results  Gate 1 verdicts (tools/niche_gate.py)   -> niche evidence
  data/scout/candidates.json      Keyword Scout (AK-27)                   -> candidate keywords
  data/trends/themes.json         Trend Watcher (AK-28)                   -> seasonal timing
  data/backlog_seeds.json         concept summaries + angles, refreshed by the AI Seed Writer (AK-99,
                                  g1_seed_writer.py) from the research below; plus its "skip" list
  data/g2/catalogue.jsonl, examples/, out/, data/slot_ledger.jsonl        -> our own titles
  g0_devils_advocate checks       saturation, differentiation, policy, near-duplicates

    python tools/agents/g1_backlog.py run   [--today YYYY-MM-DD] [--root PATH]
    python tools/agents/g1_backlog.py gate1 [--live] [--max 3] [--today YYYY-MM-DD]

`gate1` is the daily task (tools/install_backlog_schedule.ps1): it runs Gate 1 on the top `needs-gate1`
candidates within the Canopy gate1 budget (tools/canopy_ledger.py: pay-as-you-go since AK-97, hard cap
US$5 a month). A keyword it already tried is not tried again for GATE1_RETRY_DAYS, so a failing lookup
cannot drain the month. Without --live it only prints the plan.

Statuses: ready | needs-gate1 | needs-concept | rejected | in-production | published.
Ready = Gate 1 PASS within GATE1_FRESH_DAYS + a concept summary + no high-severity objection.
Score 0-100 (ICE-style, uncalibrated, written down so it can be graded later):
    100 * (0.5 demand + 0.3 timing + 0.2 differentiation) * confidence * risk
Research and reasoning: docs/research/g1_backlog.md.
Exit codes: 0 = at least one ready candidate, 3 = HOLD recommended, 1 = bad input.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import sqlite3
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))
import g0_devils_advocate as da  # noqa: E402  reuse its four checks and forecast
import series as SR  # noqa: E402  AK-201: series planning (config/brand_rules.yaml series:)
from g0_verifier import iso, read_json, utcnow, write_json_atomic  # noqa: E402

ROOT = HERE.parents[1]
AGENT_ID = "g1_backlog"
TICKET = "AK-47"
GATE1_N = 7                       # competitors per Gate 1 run, as used live on 2026-11-08
GATE1_REQUESTS = GATE1_N + 2      # niche_gate.requests_needed(GATE1_N); kept in sync by a test
GATE1_FRESH_DAYS = 90             # an older PASS must be re-checked before a slot is spent on it
GATE1_NOT_BEFORE = dt.date(2026, 11, 16)  # AK-97: Canopy pay-as-you-go approved 2026-11-15; check the 22 now
GATE1_RETRY_DAYS = 30             # a keyword Gate 1 already ran on waits this long before another try
TARGET_READY = (3, 5)
STATUSES = ("ready", "needs-gate1", "needs-concept", "rejected", "in-production", "published")
UNPRINTABLE = re.compile(r"\b(spiral|wire[- ]?o|ring[- ]?bound|hardback spiral|board book)\b", re.I)
# AK-144: the kids range is its own audience. A kids phrasing ("ocean coloring book for kids 3-5",
# "birds coloring book for toddlers") is one kids candidate per theme, never a variant of the adult book,
# and Gate 1 checks the broad "<theme> coloring book for kids" phrase: on our own data both narrow
# toddler/age-band phrasings came back INSUFFICIENT-DATA (16 and 32 listings, AK-144).
_KIDS = (r"kids?|children|child|toddlers?|preschool(?:ers)?|boys|girls|"
         r"ages?\s*\d+(?:\s*(?:-|to)\s*\d+)?\+?|\d+\s*(?:-|to)\s*\d+(?:\s*(?:years?|yrs?))?(?:\s*olds?)?|"
         r"\d+\s*years?\s*olds?")
KIDS_WORDS = re.compile(rf"\b(?:{_KIDS})(?!\w)")
KIDS_STRIP = re.compile(rf"(?:\s+(?:for|aged?))*\s+(?:{_KIDS})(?!\w)")
KIDS_GATE1_PER_RUN = 1          # AK-144: the Canopy budget is shared; adults keep at least 2 of the 3 daily checks
VARIANT_TAIL = re.compile(r"\s+(for (adults|kids|seniors|women|teens|girls|boys)|bold( and easy)?|"
                          r"large print|easy|simple|adults?)\b.*$")


# ---------------------------------------------------------------- helpers

def norm(s) -> str:
    return re.sub(r"\s+", " ", str(s or "").lower().replace("colouring", "coloring")).strip()


def slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", norm(s)).strip("-")[:60]


def audience(keyword) -> str:
    """'kids' for a children's phrasing (kids, toddler, ages 4-8, 3-5, 8 year old), else 'adults'."""
    return "kids" if KIDS_WORDS.search(norm(keyword)) else "adults"


def head(keyword: str) -> str:
    """'mushroom coloring book for adults' -> 'mushroom coloring book' (same niche, one candidate).
    AK-144: 'ocean coloring books for kids 3-5' -> 'ocean coloring book for kids' (its own audience)."""
    k = norm(keyword)
    k = re.sub(r"\bvalentine'?s(?: day)?\b", "valentine", k)   # AK-97: one Valentine niche, however it is phrased
    if audience(k) == "kids":   # the theme words stay whole ("bold and easy"), only the kids words go
        k = re.sub(r"\s+", " ", KIDS_STRIP.sub("", " " + k)).strip().replace("coloring books", "coloring book")
        k = re.sub(r"\s+(for|aged?)$", "", k)
        return f"{k} for kids" if k else "coloring book for kids"
    m = re.match(r"(.*?coloring books?)\b(.*)$", k)
    if not m:
        return k
    return VARIANT_TAIL.sub("", m.group(1) + m.group(2)).strip().replace("coloring books", "coloring book")


def gate1_command(keyword: str) -> str:
    return (f'python tools/niche_gate.py "{keyword}" --n {GATE1_N} '
            f'--json data/gate1/{slug(keyword)}.json')


def load_gate1(db: Path) -> tuple[dict, str | None]:
    """Latest verdict per head keyword. Read-only: never creates the database."""
    if not db.exists():
        return {}, f"{db.name} missing: no Gate 1 verdicts available"
    try:
        con = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)
        try:
            rows = con.execute("select at, keyword, verdict, reasons, evidence from gate1_results order by at").fetchall()
        finally:
            con.close()
    except sqlite3.Error as e:
        return {}, f"{db.name}: gate1_results unreadable ({e})"
    out = {}
    for at, kw, verdict, reasons, evidence in rows:
        try:
            ev = json.loads(evidence) if evidence else {}
            rs = json.loads(reasons) if reasons else []
        except (TypeError, ValueError):
            ev, rs = {}, ["evidence column unreadable"]
        out[head(kw)] = {"at": at, "keyword": kw, "verdict": str(verdict or "").upper(),
                         "reasons": rs if isinstance(rs, list) else [str(rs)],
                         "evidence": ev if isinstance(ev, dict) else {}}
    return out, None


def load_list(path: Path, key: str) -> tuple[list, str | None]:
    data, err = read_json(path)
    if err:
        return [], f"{path.name}: {err}"
    items = data.get(key) if isinstance(data, dict) else None
    if not isinstance(items, list):
        return [], f"{path.name}: no '{key}' list"
    return [x for x in items if isinstance(x, dict)], None


def own_catalogue(root: Path) -> list[dict]:
    """Our titles: the G2 catalogue (titles registered by g2_title_subtitle) plus whatever the
    Devil's Advocate already counts (slot ledger, examples/, out/)."""
    ours = da.own_titles(root, "__backlog__", [])
    cat = root / "data" / "g2" / "catalogue.jsonl"
    if cat.exists():
        for ln in cat.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                c = json.loads(ln)
            except ValueError:
                continue
            if isinstance(c, dict) and c.get("title"):
                ours.append({"source": "data/g2/catalogue.jsonl", "id": str(c.get("concept_id") or c["title"]),
                             "title": str(c["title"]), "keywords": c.get("keywords") or [],
                             "text": da.concept_text(c), "theme": c.get("theme")})
    return ours


def factory_started(root: Path) -> dict[str, str]:
    """{backlog candidate id: 'out/<book>/'} for every book the factory started from the backlog."""
    out = {}
    for fp in sorted((root / "out").glob("*/factory.json")) if (root / "out").is_dir() else []:
        try:
            src = (json.loads(fp.read_text(encoding="utf-8")).get("source") or {}).get("backlog_id")
        except (OSError, ValueError, AttributeError):
            continue
        if isinstance(src, str) and src:
            out[src] = f"out/{fp.parent.name}/"
    return out


def published_titles(root: Path) -> set[str]:
    out, voided, recs = set(), set(), []
    p = root / "data" / "slot_ledger.jsonl"
    if p.exists():
        for ln in p.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                d = json.loads(ln)
            except ValueError:
                continue
            if isinstance(d, dict):
                recs.append(d)
                if d.get("kind") == "void":
                    voided.add(d.get("ref"))
    for d in recs:
        if d.get("kind") in ("publish", "submit") and d.get("id") not in voided and d.get("title"):
            out.add(norm(d["title"]))
    return out


def hold_tripwire(root: Path, now: dt.datetime) -> dict:
    """AK-5: two HOLDs in a row means Gate 1 is broken. Read from the slot ledger (AK-18)."""
    try:
        import slot_ledger as sl
        s = sl.summary(root / "data" / "slot_ledger.jsonl", now=now)
    except Exception as e:  # the ledger must never crash the backlog
        return {"holds_in_a_row": None, "tripped": False, "note": f"slot ledger unreadable: {e}"}
    if not s.get("ok"):
        return {"holds_in_a_row": None, "tripped": False, "note": "slot ledger damaged: " + "; ".join(s["errors"])[:200]}
    n = len(s.get("streak") or [])
    return {"holds_in_a_row": n, "tripped": bool(s.get("tripped")),
            "note": ("Two HOLDs in a row: Gate 1 is broken. Fix the gate before holding again (AK-5)."
                     if s.get("tripped") else f"{n} HOLD(s) in a row; the tripwire is at 2.")}


# ---------------------------------------------------------------- scoring

def timing_for(text: str, themes: list[dict], today: dt.date) -> dict:
    """Best Trend Watcher theme whose word appears in the candidate. None matched = evergreen."""
    words = set(re.findall(r"[a-z']+", norm(text)))
    best = None
    for t in themes:
        name = norm(t.get("theme"))
        if not name or not set(name.split()) <= words | {w.rstrip("s") for w in words}:
            continue
        pub = da_date(t.get("publish_by"))
        end = da_date(t.get("window_end"))
        if pub and pub >= today:
            score, why = max(0.2, min(1.0, float(t.get("score") or 0) + 0.4)), \
                f"{t.get('moment') or name}: publish by {pub}, {(pub - today).days} days away (Trend Watcher)"
        elif end and end >= today:
            score, why = 0.0, f"{t.get('moment') or name}: past its publish-by date {pub}; a book now lands after the peak"
        else:
            score, why = 0.0, f"{name}: season over"
        cand = {"theme": name, "score": round(score, 2), "why": why, "publish_by": str(pub) if pub else None,
                "missed": score == 0.0, "_end": end or dt.date.max}
        # the soonest season decides: "cozy winter" in November is a winter book, not an autumn-2027 one
        if best is None or cand["_end"] < best["_end"]:
            best = cand
    if best:
        best.pop("_end")
    return best or {"theme": None, "score": 0.5, "why": "evergreen (no seasonal theme matched)", "publish_by": None,
                    "missed": False}


def da_date(s):
    try:
        return dt.date.fromisoformat(str(s)[:10])
    except (TypeError, ValueError):
        return None


def demand_for(g: dict | None, scout_score: float | None) -> tuple[float, float, str]:
    """(demand 0-1, confidence 0-1, why)."""
    if g and g["verdict"] == "PASS":
        ev = g["evidence"]
        viable = ev.get("titles_at_viable_rank") or 0
        hits = ev.get("titles_at_hit_rank")
        d = 0.5 * min(1.0, viable / GATE1_N)
        d += 0.5 if isinstance(hits, int) and 2 <= hits <= 5 else 0.35 if isinstance(hits, int) and hits >= 6 else 0.25
        return round(d, 2), 1.0, f"Gate 1 PASS {g['at'][:10]}: {viable} viable, {hits} at hit rank, best rank {ev.get('best_rank')}"
    s = scout_score if isinstance(scout_score, (int, float)) else 0.0
    return round(0.3 + 0.2 * min(1.0, s), 2), 0.5, \
        "unproven until Gate 1 runs" + (f"; Keyword Scout autocomplete score {s:.2f}" if s else "")


def score(demand: float, timing: float, diff_ok: float, confidence: float, p_not_hit: float) -> float:
    risk = max(0.0, min(1.0, (1 - p_not_hit) / (1 - da.BASE_P_NOT_HIT)))
    return round(100 * (0.5 * demand + 0.3 * timing + 0.2 * diff_ok) * confidence * risk, 1)


# ---------------------------------------------------------------- candidates

def gather(seeds: list[dict], scout: list[dict], gate1: dict, themes: list[dict]) -> dict:
    """One entry per head keyword. Seeds carry the concept; the other sources add keywords."""
    cands: dict[str, dict] = {}

    def add(kw, source, **extra):
        h = head(kw)
        if not h:
            return
        # AK-144: a kids candidate is checked on the broad phrase; the narrow phrasings stay as variants
        first = h if audience(kw) == "kids" else norm(kw)
        c = cands.setdefault(h, {"keyword": first, "head": h, "sources": [], "variants": []})
        if source not in c["sources"]:
            c["sources"].append(source)
        if norm(kw) != c["keyword"] and norm(kw) not in c["variants"]:
            c["variants"].append(norm(kw))
        for k, v in extra.items():
            if v is not None and k not in c:
                c[k] = v

    for s in seeds:
        if s.get("keyword"):
            add(s["keyword"], "seed", seed=s)
    for s in scout:
        if s.get("keyword"):
            add(s["keyword"], "keyword scout", scout_score=s.get("score"))
    for h, g in gate1.items():
        add(g["keyword"], "gate1_results")
    # in-window seasonal themes become candidates even before the Scout expands them,
    # one per moment ("hearts" and "valentine" are both Valentine's Day)
    covered = {norm(t.get("moment") or t.get("theme")) for t in themes for c in cands.values()
               if norm(t.get("theme")) and norm(t.get("theme")) in c["head"]}
    for t in themes:
        moment = norm(t.get("moment") or t.get("theme"))
        if t.get("feed_scout") and t.get("theme") and moment not in covered:
            kw = t["theme"] if "coloring" in norm(t["theme"]) else f"{t['theme']} coloring book"
            add(kw, "trend watcher")
            covered.add(moment)
    return cands


def assess(c: dict, gate1: dict, themes: list[dict], ours: list[dict], published: set[str],
           today: dt.date, skips: dict | None = None, series_support: dict | None = None) -> dict:
    seed = c.get("seed") or {}
    g = gate1.get(c["head"])
    title = seed.get("title") or c["keyword"].title()
    concept = {"concept_id": f"BL-{slug(c['head'])}", "title": title, "subtitle": seed.get("subtitle", ""),
               "description": seed.get("summary", ""), "keywords": [c["keyword"]] + c["variants"],
               "differentiation": seed.get("differentiation"), "text_ai_note": seed.get("text_ai_note", "")}
    objs = (da.check_saturation({"verdict": g["verdict"], "evidence": g["evidence"], "reasons": g["reasons"]})
            if g else [])
    objs += da.check_differentiation(concept) + da.check_policy(concept) + da.check_duplicates(concept, ours)
    objs = [o for o in objs if not (o["angle"] == "policy" and o["severity"] == "low")]  # text note is a G2 job
    p = da.forecast(objs)
    timing = timing_for(" ".join([c["keyword"], title, seed.get("theme", "")]), themes, today)
    demand, conf, demand_why = demand_for(g, c.get("scout_score"))
    diff_ok = 1.0 if seed.get("differentiation") else 0.0
    sc = score(demand, timing["score"], diff_ok, conf, p)
    # AK-201: a book that extends one of our series ranks a little higher (proven format, cover and listing
    # pattern); a series that has SOLD ranks higher still, and only then may a near-copy of our own book go ahead
    # as that series' next book (the near-duplicate rule's own "revisit" condition).
    ser = {"series": None, "factor": 1.0}
    try:
        sid = SR.series_for(SR.audience_of([c["keyword"], title]))
        if sid:
            ser = SR.fit({"keyword": c["keyword"], "title": title}, _support=(series_support or {}).get(sid)
                         or {"units": 0, "why": "no evidence read"})
    except Exception as e:  # noqa: BLE001  series is a ranking nudge; never break the backlog
        ser = {"series": None, "factor": 1.0, "why": f"series not read ({type(e).__name__})"}
    sc = round(min(100.0, sc * ser["factor"]), 1)
    if ser.get("sold"):   # only a copy of a book IN this series, and only past the series' sales threshold
        sup_s = (series_support or {}).get(ser["series"]) or {}
        follow = [o for o in objs if o["angle"] == "near-duplicate" and o["severity"] == "high"
                  and SR.follow_up_ok(sup_s, o["case"])]
        objs = [o for o in objs if o not in follow]
        if follow:
            ser["follow_up_of"] = follow[0]["case"]

    status, reasons = None, []
    if norm(title) in published:
        status, reasons = "published", ["already published (slot ledger)"]
    dup = [o for o in objs if o["angle"] == "near-duplicate" and o["severity"] == "high"]
    in_prod = [o for o in ours if norm(o["title"]) == norm(title)]
    if not status and in_prod:
        status, reasons = "in-production", [f"our own title, in production ({in_prod[0]['source']})"]
    rejection = []          # AK-97: every rejection carries a plain reason, its evidence, who decided, and when to revisit

    def reject(rule: str, text: str, evidence: str, by: str, revisit: str) -> None:
        reasons.append(text)
        rejection.append({"rule": rule, "reason": text, "evidence": evidence, "by": by, "revisit": revisit})

    if not status:
        if UNPRINTABLE.search(c["keyword"]):
            fmt = UNPRINTABLE.search(c["keyword"]).group(0)
            reject("unprintable", f"KDP cannot print this format ({fmt} binding)",
                   f"the keyword asks for '{fmt}'; KDP paperbacks are perfect-bound only", "code (g1_backlog UNPRINTABLE)",
                   "never: KDP does not offer this binding")
        for o in dup:
            own = o['case'].split('our own ')[1].split(':')[0] if 'our own ' in o['case'] else o['case']
            reject("near-duplicate", f"near-duplicate of our own {own}: {o['evidence'].split(' with ')[0]}",
                   f"{o['case']} ({o['evidence']}); it would compete with our own book for the same searches",
                   "Devil's Advocate check_duplicates (code)",
                   "as a series follow-up once our own book has sales; a different world/title clears the check")
        if g and g["verdict"] == "FAIL":
            reject("gate1-fail", f"Gate 1 FAIL {g['at'][:10]}: " + "; ".join(map(str, g["reasons"]))[:200],
                   json.dumps(g.get("evidence"))[:300], "Gate 1 (tools/niche_gate.py, Canopy data)",
                   f"after {GATE1_RETRY_DAYS} days if the niche changes")
        for o in objs:
            if o["angle"] == "policy" and o["severity"] == "high":
                reject("policy", f"policy: {o['case']} ({o['evidence']})", o["evidence"],
                       "Devil's Advocate check_policy (code)", "only with the wording changed")
        if timing["missed"] and not seed.get("evergreen"):
            reject("missed-season", f"missed the season: {timing['why']}",
                   f"Trend Watcher theme '{timing['theme']}' publish-by {timing.get('publish_by')} vs today {today}",
                   "Trend Watcher dates (code)",
                   "next year's window: it comes back by itself when the Trend Watcher lists the next season")
        sk = (skips or {}).get(norm(c["keyword"]))
        if sk and c["sources"] == ["keyword scout"]:   # AK-99: only a bare Scout keyword; never a seed or a Gate 1 result
            reject("seed-writer-skip", f"Seed Writer: not worth a Gate 1 lookup ({str(sk.get('why') or '')[:160]})",
                   f"Keyword Scout term only (no seed, no Gate 1 result); the Seed Writer's skip list says: "
                   f"{str(sk.get('why') or '')[:200]}", "Seed Writer (AI, Sonnet) skip list in data/backlog_seeds.json",
                   "when the Seed Writer drops it from its skip list (it re-reads the research weekly)")
        if reasons:
            status = "rejected"
    if not status:
        fresh = g and g["verdict"] == "PASS" and da_date(g["at"]) and (today - da_date(g["at"])).days <= GATE1_FRESH_DAYS
        if not fresh:
            status = "needs-gate1"
            reasons.append("no Gate 1 result yet" if not g else
                           f"Gate 1 {g['verdict'] or 'result'} from {g['at'][:10]} is not a fresh PASS")
        elif not seed.get("summary"):
            status = "needs-concept"
            reasons.append("Gate 1 passed; no concept summary yet (the Seed Writer adds it to data/backlog_seeds.json)")
        elif da.verdict(objs) == "OBJECT":
            status = "rejected"
            for o in objs:
                if o["severity"] == "high":
                    reject("devils-advocate", f"Devil's Advocate objects: {o['case']}", o.get("evidence") or "",
                           "Devil's Advocate (code)", "when the objection is answered in the seed")
        else:
            status = "ready"
            reasons.append("Gate 1 PASS, concept written, no high-severity objection")

    out = {"id": slug(c["head"]), "keyword": c["keyword"], "audience": audience(c["head"]),
           "variants": c["variants"][:6], "sources": c["sources"],
           "title": title, "status": status, "status_reasons": reasons, "score": sc, "series": ser,
           **({"rejection": rejection} if status == "rejected" else {}),
           "score_parts": {"demand": demand, "timing": timing["score"], "differentiation": diff_ok,
                           "confidence": conf, "p_not_hit": p},
           "niche_evidence": {"gate1": g, "why": demand_why},
           "gate1_verdict": (g["verdict"] if g and g["verdict"] in ("PASS", "FAIL") else "INSUFFICIENT-DATA"),
           "timing": timing,
           "concept_summary": seed.get("summary"), "differentiation": seed.get("differentiation"),
           "research": ({"sources": seed.get("sources") or [], "why": seed.get("why")} if seed.get("sources") else None),
           "devils_advocate": {"verdict": da.verdict(objs), "p_not_hit": p, "objections": objs,
                               "full_review": f"python tools/agents/g0_devils_advocate.py review <concept.json>"}}
    if status == "needs-gate1":
        out["gate1_command"] = gate1_command(c["keyword"])
        out["gate1_requests"] = GATE1_REQUESTS
    return out


# ---------------------------------------------------------------- run

def paths(root: Path) -> dict:
    d = root / "data"
    return {"db": d / "archive.db", "scout": d / "scout" / "candidates.json", "themes": d / "trends" / "themes.json",
            "seeds": d / "backlog_seeds.json", "backlog": d / "backlog.json",
            "state": d / "state" / f"{AGENT_ID}.json", "needs": d / "needs" / f"{AGENT_ID}.json"}


def load_previous(p: Path, now: dt.datetime) -> tuple[dict, str | None]:
    """The old backlog only carries history (gate1 runs, first_seen). Corrupt = set aside, rebuild."""
    if not p.exists():
        return {}, None
    data, err = read_json(p)
    if not err and isinstance(data, dict) and isinstance(data.get("candidates"), list):
        return data, None
    aside = p.with_name(f"backlog.corrupt-{now.strftime('%Y%m%dT%H%M%SZ')}.json")
    try:
        p.replace(aside)
    except OSError:
        aside = None
    return {}, f"backlog.json was unreadable ({err or 'wrong shape'}); set aside as {aside.name if aside else '(could not move)'} and rebuilt"


def run(root: Path = ROOT, today: dt.date | None = None, now: dt.datetime | None = None,
        db: Path | None = None, write: bool = True) -> dict:
    now = now or utcnow()
    today = today or now.date()
    P = paths(root)
    db = db or P["db"]
    warnings = []
    prev, w = load_previous(P["backlog"], now)
    if w:
        warnings.append(w)
    gate1, w = load_gate1(db)
    warnings += [w] if w else []
    scout, w = load_list(P["scout"], "candidates")
    warnings += [w] if w else []
    themes, w = load_list(P["themes"], "themes")
    warnings += [w] if w else []
    seeds, w = load_list(P["seeds"], "seeds")
    warnings += [w] if w else []
    skip_list, _ = load_list(P["seeds"], "skip")   # AK-99 Seed Writer: scout keywords not worth a lookup (optional)
    skips = {norm(k["keyword"]): k for k in skip_list if k.get("keyword")}
    ours = own_catalogue(root)
    pub = published_titles(root)

    sup = {}
    for sid in SR.all_series():                  # AK-201: each series' evidence, read once per run
        try:
            sup[sid] = SR.support(str(root), sid)
        except Exception as e:  # noqa: BLE001
            warnings.append(f"series {sid}: evidence not read ({type(e).__name__})")
    cands = [assess(c, gate1, themes, ours, pub, today, skips, sup)
             for c in gather(seeds, scout, gate1, themes).values()]
    # AK-97: a book the factory started from a candidate is in production from that moment, even before its
    # concept.json exists (the factory writes it on the book's first run).
    started = factory_started(root)
    for c in cands:
        if c["id"] in started and c["status"] not in ("published", "in-production"):
            c["status"], c["status_reasons"] = "in-production", [f"started by the book factory as {started[c['id']]}"]
            c.pop("rejection", None)
    for o in ours:  # our own titles show as in-production / published rows
        if not any(norm(c["title"]) == norm(o["title"]) for c in cands):
            cands.append({"id": slug(o["title"]), "keyword": None, "title": o["title"], "sources": [o["source"]],
                          "status": "published" if norm(o["title"]) in pub else "in-production",
                          "status_reasons": [f"our own title ({o['source']})"], "score": None})
    first_seen = {c.get("id"): c.get("first_seen") for c in prev.get("candidates", []) if isinstance(c, dict)}
    for c in cands:
        c["first_seen"] = first_seen.get(c["id"]) or iso(now)
    order = {"ready": 0, "needs-concept": 1, "needs-gate1": 2, "in-production": 3, "published": 4, "rejected": 5}
    cands.sort(key=lambda c: (order[c["status"]], -(c["score"] or 0), c["id"]))
    ready = [c for c in cands if c["status"] == "ready"]
    queue = [c for c in cands if c["status"] == "needs-gate1"]
    for i, c in enumerate(ready, 1):
        c["rank"] = i
    for i, c in enumerate(queue, 1):
        c["gate1_rank"] = i

    trip = hold_tripwire(root, now)
    hold = None
    if not ready:
        rej = [c for c in cands if c["status"] == "rejected"]
        why = (f"No concept is ready: {len(queue)} wait for Gate 1 (next run {next_gate1_day(today, now)}), "
               f"{len(rej)} rejected.")
        if rej and not queue:
            why = "Every candidate was rejected: " + "; ".join(f"{c['title']}: {c['status_reasons'][0]}" for c in rej[:4])
        if not cands or all(c["status"] in ("in-production", "published") for c in cands):
            why = "The backlog has no candidates (no seeds, no Scout picks, no Gate 1 results)."
        hold = {"recommended": True, "reason": why}
    if trip["tripped"]:
        hold = {**(hold or {"recommended": bool(not ready)}), "tripwire": trip["note"]}

    backlog = {"generated_at": iso(now), "agent": AGENT_ID, "ticket": TICKET, "today": str(today),
               "method": ("score = 100*(0.5 demand + 0.3 timing + 0.2 differentiation) * confidence * risk; "
                          "risk from the Devil's Advocate forecast. Uncalibrated (docs/research/g1_backlog.md)."),
               "ready_target": list(TARGET_READY), "hold": hold, "tripwire": trip,
               "counts": {s: sum(1 for c in cands if c["status"] == s) for s in STATUSES},
               "next_gate1": {"not_before": str(next_gate1_day(today, now)), "requests_each": GATE1_REQUESTS,
                              "candidates": [c["keyword"] for c in queue[:3]]},
               "gate1_runs": prev.get("gate1_runs", []), "warnings": warnings, "candidates": cands}
    if write:
        write_json_atomic(P["backlog"], backlog)
        write_state(P, backlog, now)
        write_needs(P, backlog)
    return backlog


def next_gate1_day(today: dt.date, now: dt.datetime) -> dt.date:
    """The day the daily Gate 1 task next runs (09:15 local; roughly, by UTC date)."""
    start = max(today, GATE1_NOT_BEFORE)
    return start if start > today or now.hour < 15 else start + dt.timedelta(days=1)


def recently_tried(b: dict, today: dt.date) -> set[str]:
    """Keywords Gate 1 ran on in the last GATE1_RETRY_DAYS (from the backlog's own run history)."""
    out = set()
    for r in b.get("gate1_runs") or []:
        d = da_date(str((r or {}).get("at") or "")[:10]) if isinstance(r, dict) else None
        if d and (today - d).days < GATE1_RETRY_DAYS:
            out |= {norm(x.get("keyword")) for x in r.get("ran") or [] if isinstance(x, dict)}
    return out


def write_state(P: dict, b: dict, now: dt.datetime) -> None:
    ready = [c for c in b["candidates"] if c["status"] == "ready"]
    top = [c for c in b["candidates"] if c["status"] in ("ready", "needs-gate1", "needs-concept")][:3]
    n_ready = len(ready)
    reason = (f"HOLD recommended: {b['hold']['reason']}" if b["hold"] and b["hold"].get("recommended") else
              f"{n_ready} ready, {b['counts']['needs-gate1']} waiting for Gate 1 on {b['next_gate1']['not_before']}")
    write_json_atomic(P["state"], {
        "agent_id": AGENT_ID, "name": "Backlog Builder", "group": "G1", "kind": "code",
        "status": "LIVE", "reason": reason[:240], "ticket": TICKET, "last_run": iso(now),
        "last_result": "OK",
        "inputs": ["data/archive.db (gate1_results)", "data/scout/candidates.json", "data/trends/themes.json",
                   "data/backlog_seeds.json", "data/g2/catalogue.jsonl", "data/slot_ledger.jsonl"],
        "outputs": [{"label": "Concept backlog", "path": "data/backlog.json", "kind": "json"}],
        "metrics": {"ready": n_ready, **{f"status_{k.replace('-', '_')}": v for k, v in b["counts"].items()},
                    "hold_recommended": 1 if b["hold"] and b["hold"].get("recommended") else 0,
                    "holds_in_a_row": b["tripwire"].get("holds_in_a_row"),
                    **{f"top{i}_score": c["score"] for i, c in enumerate(top, 1)}},
        "top3": [{"rank": i, "title": c["title"], "status": c["status"], "score": c["score"]}
                 for i, c in enumerate(top, 1)],
        "charts": {"by_status": {"type": "bar", "data": b["counts"]},
                   "top3": {"type": "bar", "data": {c["title"]: c["score"] for c in top}}},
        "warnings": b["warnings"],
        "quality": {"checked_by": "g0_devils_advocate", "score": None,
                    "note": "code checks only; the written pre-mortem runs at selection"},
        "honesty": "live",
    })


def write_needs(P: dict, b: dict) -> None:
    """At most one card: the top ready concept, which the book factory starts by itself when its 2-book
    buffer drops (AK-97). The card id names the candidate, so a 'no' only ever skips that one.
    24 Nov: a default with a veto (defaults.py), so the dashboard shows it under "Happening unless you say
    no" with one No button. As a plain decision it showed under Decisions with a Done button, and the owner
    had to ask what it wanted from her. After its window the card closes; the factory still honours a 'no'
    on this id until it starts the book."""
    import defaults as D
    ready = [c for c in b["candidates"] if c["status"] == "ready"]
    root = Path(P["needs"]).parents[2]
    try:
        prev = json.loads(Path(P["needs"]).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        prev = []
    items = []
    if ready:
        c = ready[0]
        alt = [x["title"] for x in b["candidates"] if x["status"] in ("ready", "needs-gate1")][1:3]
        items.append(D.card(
            AGENT_ID, f"{AGENT_ID}-approve-{c['id']}",
            f"make '{c['title']}' the next book (the factory starts it when fewer than 2 books are waiting)",
            action="queue_next_book",
            why=(f"It is the top concept that has passed Gate 1 ({c['niche_evidence']['why']}). "
                 f"Score {c['score']}. If you say no, the factory takes the next ready one "
                 f"({', '.join(alt) or 'none yet'}) instead."),
            ticket=TICKET, prev=prev if isinstance(prev, list) else [], blocks=[AGENT_ID, "g0_book_factory"],
            task="next-concept"))
        items, _, _ = D.run(root, AGENT_ID, items,
                            lambda it: (True, "next in line; the factory starts it when a slot frees"))
    write_json_atomic(P["needs"], items)


# ---------------------------------------------------------------- daily Gate 1 (AK-97)

def default_runner(cmd: list[str], cwd: Path) -> int:
    return subprocess.run(cmd, cwd=str(cwd), timeout=1800).returncode


def gate1(root: Path = ROOT, live: bool = False, max_n: int = 3, today: dt.date | None = None,
          remaining: int | None = None, runner=default_runner, now: dt.datetime | None = None,
          db: Path | None = None) -> dict:
    """Run Gate 1 on the top needs-gate1 candidates not tried in GATE1_RETRY_DAYS, inside the gate1 budget."""
    now = now or utcnow()
    today = today or now.date()
    P = paths(root)
    b = run(root, today=today, now=now, db=db)
    month = today.strftime("%Y-%m")
    tried = recently_tried(b, today)
    waiting = [c for c in b["candidates"] if c["status"] == "needs-gate1"]
    plan, n_kids = [], 0
    for c in waiting:          # AK-144: at most KIDS_GATE1_PER_RUN kids keywords per run (shared Canopy budget)
        if norm(c["keyword"]) in tried or len(plan) >= max(0, max_n):
            continue
        if c.get("audience") == "kids":
            if n_kids >= KIDS_GATE1_PER_RUN:
                continue
            n_kids += 1
        plan.append(c)
    res = {"month": month, "planned": [c["keyword"] for c in plan], "ran": [], "skipped": None}
    if today < GATE1_NOT_BEFORE:
        res["skipped"] = f"not before {GATE1_NOT_BEFORE}"
    elif not plan:
        res["skipped"] = ("no candidate needs Gate 1" if not waiting else
                          f"all {len(waiting)} waiting were tried in the last {GATE1_RETRY_DAYS} days")
    if res["skipped"] or not live:
        res["dry_run"] = not live
        return res
    if remaining is None:
        import canopy_ledger as ledger
        con = ledger.connect(db or P["db"])
        try:
            remaining = ledger.remaining(con, "gate1")
        finally:
            con.close()
    for c in plan:
        if remaining < GATE1_REQUESTS:
            res["stopped"] = f"gate1 budget left {remaining} < {GATE1_REQUESTS} needed"
            break
        (root / "data" / "gate1").mkdir(parents=True, exist_ok=True)
        cmd = [sys.executable, "tools/niche_gate.py", c["keyword"], "--n", str(GATE1_N),
               "--json", f"data/gate1/{slug(c['keyword'])}.json"]
        rc = runner(cmd, root)
        remaining -= GATE1_REQUESTS
        res["ran"].append({"keyword": c["keyword"], "exit": rc})
    b = run(root, today=today, now=now, db=db)  # pick up the new verdicts
    b["gate1_runs"] = (b.get("gate1_runs") or [])[-60:]
    b["gate1_runs"].append({"month": month, "at": iso(now), "live": True, **{k: res[k] for k in ("ran",)},
                            **({"stopped": res["stopped"]} if "stopped" in res else {})})
    write_json_atomic(P["backlog"], b)
    return res


# ---------------------------------------------------------------- CLI

def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--root", type=Path, default=ROOT)
    ap.add_argument("--today", help="YYYY-MM-DD, for a what-if run")
    ap.add_argument("--log", type=Path, help="append output here (scheduler)")
    ap.add_argument("--db", type=Path, help="archive.db (default: <root>/data/archive.db)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run")
    g = sub.add_parser("gate1")
    g.add_argument("--live", action="store_true", help="really call Canopy (default: print the plan)")
    g.add_argument("--max", type=int, default=3, help="most keywords to check in this run")
    a = ap.parse_args(argv)
    today = da_date(a.today) if a.today else None
    if a.today and not today:
        print(f"bad --today {a.today!r}", file=sys.stderr)
        return 1
    if a.log:
        a.log.parent.mkdir(parents=True, exist_ok=True)
        sys.stdout = sys.stderr = open(a.log, "a", encoding="utf-8")
        print(f"--- {iso(utcnow())} g1_backlog {a.cmd}")
    if a.cmd == "gate1":
        print(json.dumps(gate1(a.root, live=a.live, max_n=a.max, today=today, db=a.db), indent=2))
        return 0
    b = run(a.root, today=today, db=a.db)
    for c in b["candidates"]:
        if c["status"] in ("ready", "needs-gate1", "needs-concept"):
            print(f"{c['status']:13} {c['score']:5}  {c['title']}  [{c['keyword']}]")
    print(f"counts: {b['counts']}")
    for w in b["warnings"]:
        print(f"warning: {w}")
    if b["hold"] and b["hold"].get("recommended"):
        print(f"HOLD recommended: {b['hold']['reason']}")
    if b["tripwire"]["tripped"]:
        print(f"TRIPWIRE: {b['tripwire']['note']}")
    return 3 if b["hold"] and b["hold"].get("recommended") else 0


if __name__ == "__main__":
    sys.exit(main())
