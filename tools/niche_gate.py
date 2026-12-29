#!/usr/bin/env python3
"""
Gate 1  —  niche scoring.

Decides whether a niche is worth spending one of the two weekly title slots on.

Three outcomes, never two:
    PASS               evidence supports entering this niche
    FAIL               evidence says don't
    INSUFFICIENT-DATA  we genuinely don't know

The third is not a soft fail. In month one it will be the COMMON answer,
because the rank archive has no history yet. Collapsing it into PASS
manufactures confidence; collapsing it into FAIL empties the backlog. It
gets its own verdict so neither happens quietly.

A failed or rate-limited lookup produces INSUFFICIENT-DATA. It must never
produce a filled-in guess — a confident-looking gate pass manufactured from
a broken request is the most dangerous failure mode in the system.

Budget (AK-27). Every request goes through tools/canopy_ledger.py under the
purpose "gate1" and is logged in data/archive.db before it is sent. The gate
refuses to start unless the whole assessment (n + 2 requests) fits in this
month's allowance, so a budget cut never leaves a half-paid assessment. It
stops before the ASIN lookups when the search returns too few listings to be
a real niche (the coherence check would reject it anyway), saving ~n requests.
Each run's ranked titles go into the `snapshots` archive, its verdict into
`gate1_results`, and its autocomplete answer into `autocomplete` (the Keyword
Scout reuses those for free).

Usage:
    python tools/niche_gate.py "cottagecore coloring book" [--n 10] [--json out.json]
    python tools/niche_gate.py "..." --no-ledger   # tests only: no budget, no archive
Reads CANOPY_KEY from the environment or from .env in the project root.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import statistics
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Callable

sys.path.insert(0, str(Path(__file__).resolve().parent))
import canopy_ledger as ledger  # noqa: E402

ENDPOINT = os.environ.get("CANOPY_ENDPOINT", "https://graphql.canopyapi.co/")

# Thresholds. These started as blog folklore and were partially corroborated
# by our own measurement on 2026-11-07 (AK-4): ~$200/month is ~64 copies at
# the $3.15 royalty, which the measured rank-to-sales curve places near
# Books rank 100k. They remain a HYPOTHESIS to be revised against our own
# published outcomes once we have >=10 titles of real data, not settled fact.
HIT_RANK = 100_000          # a title at or below this clears ~$200/month
VIABLE_RANK = 250_000       # still selling, below the hit bar
MOAT_RATINGS = 1_000        # an incumbent this established is not displaceable
MIN_PRICE = 7.99            # below this the royalty maths stops working
MIN_SELLING = 3             # niche needs this many titles at viable rank
MAX_MOATS = 2               # AK-97 (lead, 2026-11-16): 3+ entrenched incumbents = crowded out; agrees with the Devil's Advocate

# --- coherence guards -------------------------------------------------------
# Added 2026-11-07 after a live false positive: "brutalist architecture
# coloring book for seniors" PASSED on 3 "selling" titles that were simply
# generic colouring books Amazon returned by loose matching. When a phrase is
# too obscure, Amazon stops matching it and starts reaching, and the gate was
# scoring strangers as competitors. The tells were all present in the
# evidence and none were being checked.
MIN_LISTINGS = 45           # a thin result set means Amazon is reaching
MAX_MEDIAN_RANK = 400_000   # if the typical listing is this dead, it is not a niche


def gql(query: str, key: str, timeout: int = 60) -> dict:
    req = urllib.request.Request(
        ENDPOINT,
        data=json.dumps({"query": query}).encode(),
        headers={"Content-Type": "application/json", "API-KEY": key},
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def money(s) -> float | None:
    if not s:
        return None
    try:
        return float(str(s).replace("$", "").replace(",", "").strip())
    except ValueError:
        return None


def autocomplete_query(term: str) -> str:
    # Schema checked live 2026-11-07 (AK-27). The earlier form, with
    # alias:"stripbooks" and { suggestions }, failed GraphQL validation on every
    # call since AK-10, and the error was swallowed, so Gate 1 never had this signal.
    return ('{ amazonSearchAutocompleteResults(input:{domain: US, searchTerm:%s}) '
            '{ suggestion } }' % json.dumps(term))


def parse_autocomplete(d) -> list[str] | None:
    """Suggestions in Amazon's order, or None if the response is unusable. Never a guess."""
    if not isinstance(d, dict) or d.get("errors"):
        return None
    rows = (d.get("data") or {}).get("amazonSearchAutocompleteResults")
    if not isinstance(rows, list):
        return None
    out = []
    for r in rows:
        s = r.get("suggestion") if isinstance(r, dict) else None
        if isinstance(s, str) and s.strip():
            out.append(" ".join(s.lower().split()))
    return out


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def requests_needed(n: int) -> int:
    """Worst case for one assessment: autocomplete + search + n lookups."""
    return n + 2


def assess(keyword: str, key: str, n: int,
           call: Callable[[str, str], dict] | None = None) -> dict:
    """`call(query, label)` makes one request; defaults to a direct, unlogged gql()."""
    if call is None:
        def call(q: str, label: str) -> dict:
            return gql(q, key)
    out = {
        "keyword": keyword,
        "verdict": "INSUFFICIENT-DATA",
        "reasons": [],
        "evidence": {},
        "snapshots": [],
        "requests_used": 0,
    }

    def insufficient(why: str) -> dict:
        out["verdict"] = "INSUFFICIENT-DATA"
        out["reasons"].append(why)
        return out

    # ---- demand: what Amazon itself suggests for this phrase ---------------
    try:
        out["requests_used"] += 1
        d = call(autocomplete_query(keyword), "autocomplete")
        sugg = parse_autocomplete(d)
        if sugg is None:
            raise RuntimeError(f"unusable autocomplete response: {str(d)[:200]}")
        out["evidence"]["autocomplete"] = sugg[:12]
        out["evidence"]["autocomplete_count"] = len(sugg)
    except ledger.BudgetExceeded as e:
        out["requests_used"] -= 1
        out["evidence"]["autocomplete_error"] = str(e)
    except Exception as e:
        # Not fatal: autocomplete is a nice-to-have demand signal, not the gate.
        out["evidence"]["autocomplete_error"] = str(e)

    # ---- competition: who is already there ---------------------------------
    try:
        q = ('{ amazonProductSearchResults(input:{domain: US, searchTerm:%s}) '
             '{ productResults { results { asin title price { display } rating '
             'ratingsTotal } } } }' % json.dumps(keyword))
        out["requests_used"] += 1
        d = call(q, "search")
        if d.get("errors"):
            return insufficient(f"search returned errors: {d['errors'][:1]}")
        results = (((d.get("data") or {}).get("amazonProductSearchResults") or {})
                   .get("productResults") or {}).get("results") or []
    except ledger.BudgetExceeded as e:
        out["requests_used"] -= 1
        return insufficient(f"no Canopy budget for the search: {e}")
    except Exception as e:
        return insufficient(f"search request failed: {e}")

    if not results:
        return insufficient("search returned no results — keyword may be too narrow to assess")

    out["evidence"]["listings_returned"] = len(results)

    # ---- early coherence stop (AK-27): a thin result set is never a niche ----
    # The full coherence check below would return INSUFFICIENT-DATA for this
    # anyway; stopping here saves the n ASIN lookups it would have paid for.
    if len(results) < MIN_LISTINGS:
        out["verdict"] = "INSUFFICIENT-DATA"
        out["reasons"] = [
            f"only {len(results)} listings returned (expect >= {MIN_LISTINGS}); "
            "Amazon is loose-matching rather than finding a real niche",
            "Stopped before ranking competitors to save the Canopy budget. "
            "Narrow or rephrase the keyword."]
        return out

    # ---- rank the real competitors ----------------------------------------
    checked, failures = [], 0
    budget_cut = False
    for r in results[:n]:
        asin = r.get("asin")
        if not asin:
            continue
        try:
            q = ('{ amazonProduct(input:{asinLookup:{asin:%s}}) { asin title '
                 'bestSellerRankings { categoryName rank } ratingsTotal rating } }'
                 % json.dumps(asin))
            out["requests_used"] += 1
            d = call(q, asin)
            p = (d.get("data") or {}).get("amazonProduct")
            if not p:
                failures += 1
                continue
            br = p.get("bestSellerRankings") or []
            if isinstance(br, dict):
                br = [br]
            books = next((x["rank"] for x in br if x.get("categoryName") == "Books"), None)
            subs = [x for x in br if x.get("categoryName") != "Books"]
            best = min(subs, key=lambda x: x["rank"]) if subs else None
            row = {
                "observed_at": _now(),
                "asin": asin,
                "title": (p.get("title") or r.get("title") or "")[:140],
                "books_rank": books,
                "sub_category": (best or {}).get("categoryName"),
                "sub_rank": (best or {}).get("rank"),
                "ratings_total": p.get("ratingsTotal"),
                "rating": p.get("rating"),
                "price": (r.get("price") or {}).get("display"),
                "source": "canopy",
                "is_ours": False,
            }
            checked.append(row)
            out["snapshots"].append(row)
        except ledger.BudgetExceeded:
            out["requests_used"] -= 1   # refused before sending: not a request
            budget_cut = True
            break
        except Exception:
            failures += 1

    out["evidence"]["asins_checked"] = len(checked)
    out["evidence"]["lookup_failures"] = failures

    ranked = [c for c in checked if c["books_rank"] is not None]
    if budget_cut and len(ranked) < 5:
        return insufficient("the month's Gate 1 Canopy budget ran out mid-assessment")
    if len(ranked) < 5:
        return insufficient(
            f"only {len(ranked)} of {len(checked)} titles returned a rank "
            f"({failures} lookups failed) — not enough to judge the niche")

    ranks = sorted(c["books_rank"] for c in ranked)
    prices = [p for p in (money(c["price"]) for c in ranked) if p]
    selling = [c for c in ranked if c["books_rank"] <= VIABLE_RANK]
    hits = [c for c in ranked if c["books_rank"] <= HIT_RANK]
    moats = [c for c in ranked if (c["ratings_total"] or 0) >= MOAT_RATINGS]

    out["evidence"].update({
        "best_rank": ranks[0],
        "median_rank": int(statistics.median(ranks)),
        "titles_at_viable_rank": len(selling),
        "titles_at_hit_rank": len(hits),
        "entrenched_incumbents": len(moats),
        "median_price": round(statistics.median(prices), 2) if prices else None,
        "subcategories": sorted({c["sub_category"] for c in ranked if c["sub_category"]}),
    })

    # ---- coherence: are these results actually ABOUT the keyword? ---------
    # Run before scoring. A sample that is not a real niche cannot be judged
    # as one, so the honest answer is INSUFFICIENT-DATA, never PASS or FAIL.
    subs = [c["sub_category"] for c in ranked if c["sub_category"]]
    top_share = (max((subs.count(s) for s in set(subs)), default=0) / len(ranked)) if ranked else 0
    med_rank = int(statistics.median(ranks))
    out["evidence"]["dominant_subcategory_share"] = round(top_share, 2)

    incoherent = []
    if len(results) < MIN_LISTINGS:
        incoherent.append(f"only {len(results)} listings returned (expect >= {MIN_LISTINGS}); "
                          "Amazon is loose-matching rather than finding a real niche")
    if med_rank > MAX_MEDIAN_RANK:
        incoherent.append(f"median rank {med_rank:,} is beyond {MAX_MEDIAN_RANK:,}; "
                          "the typical listing here is not selling at all")
    # NOTE: a subcategory-concentration check was tried here and REMOVED.
    # Measured 2026-11-07: cottagecore (real) 0.25, adult coloring book (real)
    # 0.33, brutalist (fake) 0.50 — the fake niche scored HIGHER than both real
    # ones. A small set of unrelated books clusters by accident; a genuine niche
    # legitimately spans several subcategories. The metric was anti-correlated
    # with what it claimed to measure. Do not reintroduce it.

    if incoherent:
        out["verdict"] = "INSUFFICIENT-DATA"
        out["reasons"] = incoherent + [
            "A handful of ranked titles inside an incoherent result set are not "
            "this niche's competitors — they are unrelated books Amazon returned "
            "because the phrase matched nothing. Narrow or rephrase the keyword."]
        return out

    # ---- the verdict -------------------------------------------------------
    fails, passes = [], []

    if len(selling) < MIN_SELLING:
        fails.append(f"only {len(selling)} titles at viable rank (<= {VIABLE_RANK:,}); "
                     "demand is unproven, not merely uncontested")
    else:
        passes.append(f"{len(selling)} titles selling at viable rank — demand exists")

    if len(moats) > MAX_MOATS:
        fails.append(f"{len(moats)} titles with >= {MOAT_RATINGS:,} ratings; "
                     "a new entrant cannot displace that many entrenched incumbents")
    else:
        passes.append(f"only {len(moats)} entrenched incumbent(s) — room to enter")

    med_price = statistics.median(prices) if prices else None
    if med_price is None:
        fails.append("no prices returned — royalty maths cannot be checked")
    elif med_price < MIN_PRICE:
        fails.append(f"median price ${med_price:.2f} is below ${MIN_PRICE:.2f}; "
                     "the market will not accept a price that pays")
    else:
        passes.append(f"median price ${med_price:.2f} supports the royalty")

    if not hits:
        fails.append(f"no title in the sample reaches hit rank (<= {HIT_RANK:,}); "
                     "the ceiling here may be below what makes a slot worth spending")
    else:
        passes.append(f"{len(hits)} title(s) at hit rank — the ceiling is real")

    out["reasons"] = fails + passes
    out["verdict"] = "FAIL" if fails else "PASS"
    out["evidence"]["thresholds"] = {
        "hit_rank": HIT_RANK, "viable_rank": VIABLE_RANK,
        "moat_ratings": MOAT_RATINGS, "min_price": MIN_PRICE,
        "note": "Hypothesis, corroborated once on 8 titles. Revise against our "
                "own outcomes after >=10 published titles, not before.",
    }
    return out


def load_key() -> str | None:
    key = os.environ.get("CANOPY_KEY")
    if key:
        return key.strip()
    env = ledger.ROOT / ".env"
    if env.exists():
        for line in env.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line.startswith("CANOPY_KEY="):
                val = line.split("=", 1)[1].strip().strip('"').strip("'")
                if val and val != "your-canopy-api-key":
                    return val
    return None


def record(con, res: dict) -> None:
    """Archive what this run learned: ranks, the verdict, the autocomplete answer."""
    for r in res.get("snapshots", []):
        if r.get("books_rank") is None and r.get("sub_rank") is None:
            continue  # nothing observed; never write an empty observation
        con.execute("INSERT OR IGNORE INTO snapshots VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (r["observed_at"], r["asin"], r.get("title"), r.get("books_rank"),
                     r.get("sub_category"), r.get("sub_rank"), r.get("ratings_total"),
                     r.get("rating"), r.get("price"), "canopy-gate1", 0))
    sugg = res.get("evidence", {}).get("autocomplete")
    if sugg is not None and "autocomplete_error" not in res.get("evidence", {}):
        ledger.save_autocomplete(con, res["keyword"], "gate1", sugg)
    con.execute("INSERT INTO gate1_results VALUES (?,?,?,?,?,?)",
                (_now(), res["keyword"].strip().lower(), res["verdict"], res["requests_used"],
                 json.dumps(res["reasons"]), json.dumps(res["evidence"], default=str)))
    con.commit()


def main() -> int:
    ap = argparse.ArgumentParser(description="Gate 1 — niche scoring")
    ap.add_argument("keyword")
    ap.add_argument("--n", type=int, default=10, help="competitors to rank (1 request each)")
    ap.add_argument("--json", help="write the full result here")
    ap.add_argument("--db", type=Path, default=ledger.DEFAULT_DB)
    ap.add_argument("--no-ledger", action="store_true",
                    help="skip the budget ledger and the archive (tests only)")
    args = ap.parse_args()

    key = load_key()
    if not key:
        print("CANOPY_KEY is not set (environment or .env)")
        return 2

    if args.no_ledger:
        res = assess(args.keyword, key, args.n)
    else:
        if not args.db.exists():
            print(f"archive not found: {args.db}\n"
                  "load it first: python data/load_archive.py data/archive_snapshots.jsonl data/archive.db")
            return 2
        con = ledger.connect(args.db)
        try:
            left, need = ledger.remaining(con, "gate1"), requests_needed(args.n)
            if left < need:
                print(f"\n  NOT RUN: this assessment needs up to {need} Canopy requests and "
                      f"Gate 1 has {left} left this month.\n  {json.dumps(ledger.summary(con))}\n")
                return 3

            def call(q: str, label: str) -> dict:
                return ledger.spend(con, "gate1", lambda: gql(q, key), label=label,
                                    ok=lambda d: isinstance(d, dict) and not d.get("errors"))

            res = assess(args.keyword, key, args.n, call)
            record(con, res)
        finally:
            con.close()

    v = res["verdict"]
    print(f"\n  {v}   {res['keyword']!r}")
    print(f"  {res['requests_used']} API requests used\n")
    for k, val in res["evidence"].items():
        if k in ("thresholds", "autocomplete"):
            continue
        print(f"    {k}: {val}")
    if res["evidence"].get("autocomplete"):
        print(f"    autocomplete: {res['evidence']['autocomplete'][:6]}")
    print()
    for r in res["reasons"]:
        print(f"    - {r}")
    print()

    if args.json:
        with open(args.json, "w") as fh:
            json.dump(res, fh, indent=2)
        print(f"  -> {args.json}  ({len(res['snapshots'])} snapshots ready for the archive)\n")

    return 0 if v == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())
