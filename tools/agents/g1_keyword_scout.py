#!/usr/bin/env python3
"""
G1 Keyword Scout (AK-27): a ranked list of candidate keywords for Gate 1.

Method, copied from how KDP keyword tools and researchers work (see
docs/research/g1_keyword_scout.md), without scraping anything:

  1. Expand seed themes through Amazon's autocomplete, via Canopy's
     amazonSearchAutocompleteResults ("alphabet soup", but a short modifier
     list instead of a-z, because each expansion is one paid request).
  2. Treat "Amazon suggests this phrase, and high in the list" as the demand
     signal. It is a proxy, not a search volume; we have no volume source and
     do not invent one.
  3. Leave competition to Gate 1, which measures it on real ranks.

Budget. Every request goes through tools/canopy_ledger.py as purpose "scout"
(15 a month). At most --max requests per run (default 6). Every answer is
cached in data/archive.db; a term is not re-queried within 30 days, and Gate
1's own autocomplete answers are reused for free. With no budget or no key the
Scout still ranks from the cache and says so (honesty "delayed").

Exclusions: trademarked characters and brands (IP takedown risk), and phrases
that imply a health claim (CLAUDE.md: no medical claims).

Checked by: the Gate 1 pass rate of the keywords it ranked first.

    python tools/agents/g1_keyword_scout.py               # normal run
    python tools/agents/g1_keyword_scout.py --dry-run     # plan only, spend nothing
    python tools/agents/g1_keyword_scout.py --seed "mushroom" --seed "frog"
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sqlite3
import sys
import tempfile
from pathlib import Path
from typing import Callable

TOOLS = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(TOOLS))
import canopy_ledger as ledger  # noqa: E402
import niche_gate  # noqa: E402  (shares the autocomplete query and parser with Gate 1)

ROOT = TOOLS.parent
AGENT_ID = "g1_keyword_scout"
TICKET = "AK-27"
ENDPOINT = os.environ.get("CANOPY_ENDPOINT", "https://graphql.canopyapi.co/")

CACHE_DAYS = 30            # don't pay twice for the same expansion within this
POOL_DAYS = 60             # autocomplete answers older than this are not ranked
JUDGED_DAYS = 90           # a keyword Gate 1 judged this recently is not re-proposed
MAX_CONSECUTIVE_FAILURES = 3
MIN_JUDGED_FOR_SCORE = 5   # below this many judged picks, the pass rate is "not yet checked"

DEFAULT_THEMES = [
    "cottagecore", "cozy", "mushroom", "botanical", "cat", "bold and easy",
    "witchy", "farmhouse", "kawaii food", "ocean", "birds", "garden",
    "vintage", "frog", "bookish",
]
MODIFIERS = ["", " for adults", " for", " with", " easy", " for kids"]

# Brands and characters: listing them invites an IP takedown. Lower-case, matched as words.
TRADEMARKS = [
    "disney", "marvel", "pokemon", "pokémon", "bluey", "barbie", "harry potter",
    "star wars", "hello kitty", "sanrio", "kuromi", "minecraft", "frozen", "paw patrol",
    "taylor swift", "stitch", "grinch", "peppa", "sonic", "mario", "lego", "spiderman",
    "spider-man", "batman", "superman", "cocomelon", "stranger things", "squishmallow",
    "my little pony", "care bears", "snoopy", "peanuts", "garfield", "looney tunes",
    "scooby", "sesame street", "roblox", "fortnite", "naruto", "one piece", "sailor moon",
    "studio ghibli", "ghibli", "totoro", "winnie the pooh", "moana", "encanto",
]
# Phrases that only make sense with a health claim. Copy may say relaxing/cosy/unwind.
HEALTH_TERMS = [
    "anxiety", "stress relief", "stress relieving", "therapy", "therapeutic", "depression",
    "adhd", "autism", "dementia", "alzheimer", "alzheimers", "ptsd", "grief", "mental health",
    "healing",
]
GENERIC_WORDS = set("""coloring colouring book books for adults adult kids kid women men the and
with a an of girls boys teens teen toddlers toddler ages age easy simple large print big
pages page relaxation relaxing to in on edition gift gifts year old olds 2 3 4 5 6 7 8 9 10 12
"""
.split())


def now_dt() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def iso(t: dt.datetime) -> str:
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def norm(s: str) -> str:
    return re.sub(r"\s+", " ", str(s).strip().lower())


def has_term(phrase: str, terms: list[str]) -> str | None:
    for t in terms:
        if re.search(r"(?<![a-z])" + re.escape(t) + r"(?![a-z])", phrase):
            return t
    return None


# ---------------------------------------------------------------- inputs ---

def trend_themes(path: Path) -> list[str]:
    """Themes the Trend Watcher (AK-28) currently rates as rising. Missing or broken = none."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        items = data.get("themes", []) if isinstance(data, dict) else []
        out = []
        for t in items:
            if isinstance(t, dict) and isinstance(t.get("theme"), str) and t.get("feed_scout", True):
                out.append(norm(t["theme"]))
        return [t for t in out if t][:10]
    except (OSError, ValueError):
        return []


def seed_term(theme: str) -> str:
    theme = norm(theme)
    return theme if re.search(r"colou?ring", theme) else f"{theme} coloring book"


# ----------------------------------------------------------------- fetch ---

def canopy_autocomplete(term: str, key: str) -> dict:
    return niche_gate.gql(niche_gate.autocomplete_query(term), key)


parse_suggestions = niche_gate.parse_autocomplete


# ------------------------------------------------------------------ plan ---

def cached_terms(con: sqlite3.Connection, since: str) -> set[str]:
    return {r[0] for r in con.execute("SELECT term FROM autocomplete WHERE at >= ?", (since,))}


def plan(con: sqlite3.Connection, themes: list[str], limit: int, t: dt.datetime) -> list[str]:
    """Up to `limit` expansions not paid for in the last CACHE_DAYS. Trend themes first,
    then the theme expanded least recently, so the seed list rotates."""
    if limit <= 0:
        return []
    fresh = cached_terms(con, iso(t - dt.timedelta(days=CACHE_DAYS)))
    last = {}
    for theme in themes:
        base = seed_term(theme)
        row = con.execute("SELECT MAX(at) FROM autocomplete WHERE term LIKE ?",
                          (base + "%",)).fetchone()
        last[theme] = row[0] or ""
    order = sorted(range(len(themes)), key=lambda i: (last[themes[i]] != "", last[themes[i]], i))
    out = []
    # breadth first: the bare seed of every theme before any theme's modifiers
    for mod in MODIFIERS:
        for i in order:
            term = seed_term(themes[i]) + mod
            if term not in fresh and term not in out:
                out.append(term)
            if len(out) >= limit:
                return out
    return out


# ----------------------------------------------------------------- score ---

def rank(con: sqlite3.Connection, t: dt.datetime, trend: list[str]) -> tuple[list[dict], list[dict]]:
    since = iso(t - dt.timedelta(days=POOL_DAYS))
    pool: dict[str, dict] = {}
    for term, raw in con.execute("SELECT term, suggestions FROM autocomplete WHERE at >= ? "
                                 "ORDER BY at", (since,)):
        try:
            sugg = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(sugg, list) or not sugg:
            continue
        n = len(sugg)
        for i, s in enumerate(sugg):
            if not isinstance(s, str):
                continue
            s = norm(s)
            c = pool.setdefault(s, {"keyword": s, "weight": 0.0, "sources": set(), "best_position": i + 1})
            if term in c["sources"]:
                continue  # the same expansion cached twice counts once
            c["sources"].add(term)
            c["weight"] += 1 - i / n
            c["best_position"] = min(c["best_position"], i + 1)

    judged = {}
    for kw, verdict, at in con.execute("SELECT keyword, verdict, at FROM gate1_results "
                                       "WHERE at >= ? ORDER BY at",
                                       (iso(t - dt.timedelta(days=JUDGED_DAYS)),)):
        judged[norm(kw)] = (verdict, at)

    ranked, excluded = [], []
    for c in pool.values():
        kw = c["keyword"]
        if not re.search(r"colou?ring", kw):
            continue  # not a colouring-book search; out of scope, not worth listing
        tm = has_term(kw, TRADEMARKS)
        if tm:
            excluded.append({"keyword": kw, "why": f"trademark: {tm}"})
            continue
        hm = has_term(kw, HEALTH_TERMS)
        if hm:
            excluded.append({"keyword": kw, "why": f"health claim: {hm}"})
            continue
        reasons, factor = [], 1.0
        words = [w for w in re.findall(r"[a-z0-9']+", kw) if w not in GENERIC_WORDS]
        if not words:
            factor *= 0.2
            reasons.append("too broad: no theme word")
        hit = next((th for th in trend if th and th in kw), None)
        if hit:
            factor *= 1.25
            reasons.append(f"rising theme: {hit}")
        reasons.insert(0, f"suggested by {len(c['sources'])} expansion(s), best position {c['best_position']}")
        entry = {
            "keyword": kw,
            "score": round(c["weight"] * factor, 3),
            "appearances": len(c["sources"]),
            "best_position": c["best_position"],
            "sources": sorted(c["sources"])[:3],
            "reasons": reasons,
            "status": "ready for Gate 1",
        }
        if kw in judged:
            v, at = judged[kw]
            entry["status"] = f"judged {v} {at[:10]}"
        else:
            # "mushroom coloring book for adults" is the same niche as a judged
            # "mushroom coloring book": Gate 1 would pay ~9 requests to re-judge it.
            parent = next((j for j in judged if has_term(kw, [j])), None)
            if parent:
                entry["status"] = f"variant of {parent} (judged {judged[parent][0]})"
        ranked.append(entry)
    ranked.sort(key=lambda e: (e["status"] != "ready for Gate 1", -e["score"], e["keyword"]))
    for i, e in enumerate(ranked, 1):
        e["rank"] = i
    excluded.sort(key=lambda e: e["keyword"])
    return ranked, excluded


def pick_quality(con: sqlite3.Connection) -> dict:
    """How did the Scout's top picks fare at Gate 1? Only picks Gate 1 judged later count."""
    rows = con.execute("SELECT keyword, MIN(at) FROM scout_picks GROUP BY keyword").fetchall()
    judged = []
    for kw, first in rows:
        v = con.execute("SELECT verdict FROM gate1_results WHERE keyword=? AND at>=? "
                        "ORDER BY at LIMIT 1", (kw, first)).fetchone()
        if v:
            judged.append(v[0])
    # INSUFFICIENT-DATA counts as not passed: the pick still spent Gate 1's budget.
    return {"picks": len(rows), "judged": len(judged), "passed": judged.count("PASS"),
            "insufficient": judged.count("INSUFFICIENT-DATA"),
            "pass_rate": round(judged.count("PASS") / len(judged), 2)
            if len(judged) >= MIN_JUDGED_FOR_SCORE else None}


# ------------------------------------------------------------------ write --

def write_json_atomic(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(obj, fh, indent=2, ensure_ascii=False)
            fh.write("\n")
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def rel(p: Path) -> str:
    try:
        return p.resolve().relative_to(ROOT).as_posix()
    except ValueError:
        return str(p)


# -------------------------------------------------------------------- run --

def run(db: Path, state_dir: Path, needs_dir: Path, out_path: Path, trends_path: Path,
        themes: list[str] | None = None, max_requests: int = 6, picks: int = 5,
        dry_run: bool = False, key: str | None = None,
        fetch: Callable[[str, str], dict] = canopy_autocomplete,
        t: dt.datetime | None = None) -> dict:
    t = t or now_dt()
    if not db.exists():
        raise FileNotFoundError(f"archive not found: {db}")
    con = ledger.connect(db)
    con.execute("CREATE TABLE IF NOT EXISTS scout_picks (at TEXT NOT NULL, keyword TEXT NOT NULL, "
                "rank INTEGER, score REAL)")
    trend = trend_themes(trends_path)
    all_themes = list(dict.fromkeys([*trend, *[norm(x) for x in (themes or DEFAULT_THEMES) if norm(x)]]))

    left = ledger.remaining(con, "scout")
    todo = plan(con, all_themes, min(max_requests, left), t)
    log = {"planned": todo, "made": 0, "failed": 0, "notes": []}
    if not key and todo and not dry_run:
        log["notes"].append("CANOPY_KEY not set; ranked from cache only")
        todo = []
    if left == 0:
        log["notes"].append("scout budget for this month is used; ranked from cache only")

    if not dry_run:
        streak = 0
        for term in todo:
            try:
                d = ledger.spend(con, "scout", lambda: fetch(term, key), label=term,
                                 ok=lambda r: parse_suggestions(r) is not None)
                log["made"] += 1
                sugg = parse_suggestions(d)
            except ledger.BudgetExceeded as e:
                log["notes"].append(str(e))
                break
            except Exception as e:  # network, HTTP, bad JSON: logged by the ledger
                log["made"] += 1
                sugg = None
                log["notes"].append(f"{term}: {type(e).__name__}")
            if sugg is None:
                log["failed"] += 1
                streak += 1
                if streak >= MAX_CONSECUTIVE_FAILURES:
                    log["notes"].append(f"stopped after {streak} failures in a row")
                    break
                continue
            streak = 0
            ledger.save_autocomplete(con, term, "scout", sugg)

    ranked, excluded = rank(con, t, trend)
    ready = [e for e in ranked if e["status"] == "ready for Gate 1"]
    if not dry_run:
        for e in ready[:picks]:
            con.execute("INSERT INTO scout_picks VALUES (?,?,?,?)", (iso(t), e["keyword"], e["rank"], e["score"]))
        con.commit()
    quality = pick_quality(con)
    budget = ledger.summary(con)
    con.close()

    result = {
        "generated_at": iso(t),
        "method": "Amazon autocomplete via Canopy; score = sum over expansions of (1 - position/len), "
                  "x0.2 if no theme word, x1.25 if a rising theme. A demand proxy, not search volume.",
        "next_for_gate1": [e["keyword"] for e in ready[:picks]],
        "candidates": ranked[:60],
        "excluded": excluded[:40],
        "run": log,
    }
    if dry_run:
        return result

    write_json_atomic(out_path, result)

    if log["made"] and log["failed"] == log["made"]:
        last_result, status, reason = "FAILED", "PARTLY BUILT", "every Canopy request failed this run"
    elif not ranked:
        last_result, status = "SKIPPED", "WAITING"
        reason = "nothing to rank yet: no key or budget, and no cached autocomplete"
    else:
        last_result, status = "OK", "LIVE"
        reason = f"{len(ready)} keywords ready for Gate 1; top: {ready[0]['keyword']}" if ready else \
                 "every candidate has already been judged by Gate 1"
    honesty = "live" if log["made"] > log["failed"] else ("delayed" if ranked else "not yet checked")

    state = {
        "agent_id": AGENT_ID,
        "name": "Keyword Scout",
        "group": "G1",
        "kind": "code",
        "status": status,
        "reason": reason,
        "ticket": TICKET,
        "last_run": iso(t),
        "last_result": last_result,
        "inputs": ["data/archive.db (autocomplete, gate1_results)", rel(trends_path)],
        "outputs": [{"label": "Ranked keywords for Gate 1", "path": rel(out_path), "kind": "json"}],
        "metrics": {
            "candidates_ranked": len(ranked),
            "ready_for_gate1": len(ready),
            "excluded": len(excluded),
            "requests_this_run": log["made"],
            "failed_this_run": log["failed"],
            "scout_requests_month": budget["scout"]["used"],
            "scout_cap_month": budget["scout"]["cap"],
            "gate1_requests_month": budget["gate1"]["used"],
            "canopy_requests_month": budget["total"]["used"],
            "canopy_cap_month": budget["total"]["cap"],
            "picks_judged": quality["judged"],
            "picks_passed": quality["passed"],
        },
        "quality": {
            "checked_by": "gate1",
            "score": quality["pass_rate"],
            "note": (f"Gate 1 passed {quality['passed']} of {quality['judged']} judged picks"
                     if quality["pass_rate"] is not None else
                     f"not yet checked: Gate 1 has judged {quality['judged']} of the Scout's picks "
                     f"(need {MIN_JUDGED_FOR_SCORE})"),
        },
        "honesty": honesty,
    }
    write_json_atomic(state_dir / f"{AGENT_ID}.json", state)

    needs = []
    if not key and not ranked:
        needs.append({
            "id": f"{AGENT_ID}-canopy-key",
            "what": "Put your Canopy API key in .env as CANOPY_KEY=...",
            "where": "the .env file in the kdp-business folder",
            "why": "The Scout and Gate 1 cannot ask Amazon's autocomplete without it",
            "when": "before the next niche search",
            "effort": "2 min",
            "blocks": [AGENT_ID],
            "ticket": TICKET,
            "kind": "info",
        })
    write_json_atomic(needs_dir / f"{AGENT_ID}.json", needs)
    result["state"] = state
    return result


def load_key() -> str | None:
    key = os.environ.get("CANOPY_KEY")
    if key:
        return key.strip()
    env = ROOT / ".env"
    if env.exists():
        for line in env.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line.startswith("CANOPY_KEY="):
                val = line.split("=", 1)[1].strip().strip('"').strip("'")
                if val and val != "your-canopy-api-key":
                    return val
    return None


def main() -> int:
    ap = argparse.ArgumentParser(description="G1 Keyword Scout")
    ap.add_argument("--db", type=Path, default=ledger.DEFAULT_DB)
    ap.add_argument("--seed", action="append", help="theme to expand (repeatable); default: built-in list")
    ap.add_argument("--max", type=int, default=6, help="max Canopy requests this run")
    ap.add_argument("--picks", type=int, default=5, help="how many to hand to Gate 1")
    ap.add_argument("--dry-run", action="store_true", help="show the plan, spend nothing, write nothing")
    ap.add_argument("--log", type=Path, help="append all output here (used by the scheduler)")
    a = ap.parse_args()
    if a.log:
        a.log.parent.mkdir(parents=True, exist_ok=True)
        fh = open(a.log, "a", encoding="utf-8", buffering=1)
        sys.stdout = sys.stderr = fh
        print(f"--- {dt.datetime.now(dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')} ---")
    if a.max < 0 or a.picks < 1:
        print("--max must be >= 0 and --picks >= 1")
        return 2
    try:
        res = run(a.db, ROOT / "data" / "state", ROOT / "data" / "needs",
                  ROOT / "data" / "scout" / "candidates.json", ROOT / "data" / "trends" / "themes.json",
                  themes=a.seed, max_requests=a.max, picks=a.picks, dry_run=a.dry_run, key=load_key())
    except FileNotFoundError as e:
        print(f"{e}\nload it first: python data/load_archive.py data/archive_snapshots.jsonl data/archive.db")
        return 2
    r = res["run"]
    if a.dry_run:
        print(f"would make {len(r['planned'])} request(s):")
        for term in r["planned"]:
            print(f"  {term}")
    else:
        print(f"{r['made']} request(s), {r['failed']} failed. {' '.join(r['notes'])}".strip())
    print("next for Gate 1:")
    for k in res["next_for_gate1"]:
        print(f"  {k}")
    if res["excluded"]:
        print(f"excluded {len(res['excluded'])}, e.g. {res['excluded'][0]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
