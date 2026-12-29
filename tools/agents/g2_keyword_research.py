#!/usr/bin/env python3
"""G2 Keyword Researcher (AK-134): a book's 7 KDP keyword boxes and 3 categories from REAL Canopy search data.

Kind: code. Replaces "candidates, not checked against search data" (AK-95 keyword audit) with phrases Amazon's
own search box completes for this book's seed terms, plus the categories real competitors rank in.

    python tools/agents/g2_keyword_research.py plan  out/<book>            seeds and cost; spends nothing
    python tools/agents/g2_keyword_research.py run   out/<book> [--live] [--max 10] [--apply] [--kit]
    python tools/agents/g2_keyword_research.py live-books cottagecore-kitchen toadstool-hollow   (main checkout)

Data (all real, nothing guessed):
  * Amazon autocomplete for each seed (Canopy `amazonSearchAutocompleteResults`, 1 request per seed). Amazon
    lists the most-searched completions first, so a phrase's position is its demand signal. It is a rank,
    not a search volume, and this agent never says "N searches a month".
  * Competitor categories: the sub-categories real ranked competitors sit in, from the Gate 1 results already
    in data/gate1/ (no new requests), matched to the book by shared words.
Spend (canopy_ledger): purpose "keywords", cap 40 a month, default 10 per book, about US$0.10 per book at
pay-as-you-go. Every request is logged in `canopy_requests` BEFORE it goes out. A seed already fetched in the
last 45 days (any purpose) is read from the cache and costs nothing. No key, no budget, or a failed lookup:
the agent still produces its answer from cache and marks every box "not seen in search" rather than guessing.

Truth guard (reused from g2_keyword_category): every word in a box must describe >= 3 pages or the theme, so a
brand ("nina muir"), an audience the book isn't for ("kids") or a place it doesn't show never gets in. Banned
health / sales / brand wording is refused. No bot touches KDP: the output is a file the owner reads and types.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sqlite3
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
TOOLS = HERE.parent
ROOT = TOOLS.parent
for _p in (str(HERE), str(TOOLS)):
    if _p not in sys.path:
        sys.path.insert(0, _p)
import canopy_ledger as ledger  # noqa: E402
import g2_common as C  # noqa: E402
import g2_keyword_category as KC  # noqa: E402
import niche_gate  # noqa: E402

META = {"agent_id": "g2_keyword_research", "name": "Keyword Researcher", "kind": "code", "ticket": "AK-134"}
PURPOSE = "keywords"
MAX_PER_BOOK = 10
CACHE_DAYS = 45
BOX_CHARS = 50
N_BOXES = 7
FAIL_ABORT = 3                       # consecutive bad responses before the agent stops spending


# Words that fill scene captions without being something a shopper searches for.
FILLER = set("""beside above below behind across inside outside under over near around along between through
with from into onto upon sits stands lined rests hangs filled full small large little tiny old new open closed
sunny corner shelf rack""".split())


class ResearchError(ValueError):
    pass


# ------------------------------------------------------------------------------------------ seeds
def seeds(c: dict, limit: int = MAX_PER_BOOK) -> list[str]:
    """Seed searches, best first: the theme, then the words the book's own pages are most about."""
    for k in ("theme", "page_plan"):
        if not c.get(k):
            raise ResearchError(f"concept is missing {k!r}")
    out: list[str] = []

    def add(s: str) -> None:
        s = KC.clean(s)
        if s and s not in out:
            out.append(s)

    theme = KC.clean(str(c["theme"]))
    add(f"{theme} coloring book")
    for k in c.get("keywords") or []:                  # the plan's own phrases are better seeds than word counts
        k = " ".join(w for w in KC.clean(str(k)).split() if w not in ("coloring", "book", "books", "pages"))
        if 2 <= len(k.split()) <= 4:
            add(f"{k} coloring book")
    freq: dict[str, int] = {}
    for p in c["page_plan"]:
        if not isinstance(p, dict):
            continue
        for t in KC.kw_tokens(str(p.get("subject", ""))):
            if t not in C.STOP and t not in C.GENERIC and t not in FILLER and len(t) > 3:
                freq[t] = freq.get(t, 0) + 1
    top = [t for t, n in sorted(freq.items(), key=lambda x: (-x[1], x[0])) if n >= KC.TOPIC_MIN_PAGES]
    for t in sorted(KC.kw_tokens(theme) - C.STOP - C.GENERIC):
        add(f"{t} coloring book")
    for t in top:
        add(f"{t} coloring book")
    add(f"cozy {theme} coloring book for adults")
    return out[:max(0, limit)]


# ------------------------------------------------------------------------------------------ data
def cached(con: sqlite3.Connection, term: str, today: dt.date) -> list[str] | None:
    since = (today - dt.timedelta(days=CACHE_DAYS)).isoformat()
    row = con.execute("SELECT suggestions FROM autocomplete WHERE term=? AND substr(at,1,10)>=? "
                      "ORDER BY at DESC LIMIT 1", (term, since)).fetchone()
    if not row:
        return None
    try:
        v = json.loads(row[0])
    except ValueError:
        return None
    return [s for s in v if isinstance(s, str) and s.strip()] if isinstance(v, list) else None


def gather(con, seed_list: list[str], key: str | None, max_requests: int, *, fetch=None,
           today: dt.date | None = None) -> dict:
    """seed -> suggestions (Amazon's order). Cache first, then the ledger, never past `max_requests`."""
    today = today or dt.date.today()
    res = {"suggestions": {}, "requests": 0, "cached": 0, "skipped": [], "errors": []}
    fails = 0
    for term in seed_list:
        hit = cached(con, term, today)
        if hit is not None:
            res["suggestions"][term] = hit
            res["cached"] += 1
            continue
        if not (key or fetch):
            res["skipped"].append(f"{term}: no Canopy key or not a live run")
            continue
        if res["requests"] >= max_requests:
            res["skipped"].append(f"{term}: this book's {max_requests}-request limit is used")
            continue
        if fails >= FAIL_ABORT:
            res["skipped"].append(f"{term}: stopped after {FAIL_ABORT} bad responses in a row")
            continue
        call = fetch or (lambda t=term: niche_gate.gql(niche_gate.autocomplete_query(t), key))
        try:
            raw = ledger.spend(con, PURPOSE, call, label=term,
                               ok=lambda r: niche_gate.parse_autocomplete(r) is not None)
        except ledger.BudgetExceeded as e:
            res["skipped"].append(f"{term}: {e}")
            break
        except Exception as e:                  # noqa: BLE001  (the ledger already counted it)
            res["requests"] += 1
            fails += 1
            res["errors"].append(f"{term}: {type(e).__name__}: {str(e)[:100]}")
            continue
        res["requests"] += 1
        sugg = niche_gate.parse_autocomplete(raw)
        if sugg is None:
            fails += 1
            res["errors"].append(f"{term}: unusable response")
            continue
        fails = 0
        ledger.save_autocomplete(con, term, PURPOSE, sugg)
        res["suggestions"][term] = sugg
    return res


def related_cached(con: sqlite3.Connection, c: dict, today: dt.date, exclude: set[str]) -> dict[str, list[str]]:
    """Free real data: suggestions Gate 1 / Scout / earlier runs already bought, for searches that share a
    content word with this book's theme or title. Amazon completes head terms ("garden coloring book") far more
    often than niche phrases, so most of the evidence for a book sits under its neighbours' seeds."""
    core = (KC.kw_tokens(" ".join([str(c.get("theme", "")), str(c.get("title", ""))])) - C.GENERIC - C.STOP)
    since = (today - dt.timedelta(days=CACHE_DAYS)).isoformat()
    out: dict[str, list[str]] = {}
    for term, sugg in con.execute("SELECT term, suggestions FROM autocomplete WHERE substr(at,1,10)>=? ORDER BY at", (since,)):
        if term in exclude or not (KC.kw_tokens(term) & core):
            continue
        try:
            v = json.loads(sugg)
        except ValueError:
            continue
        if isinstance(v, list) and v:
            out[term] = [x for x in v if isinstance(x, str) and x.strip()]
    return out


def demand(suggestions: dict[str, list[str]]) -> dict[str, dict]:
    """phrase -> {score, seeds, best_pos}. Score = sum of 1/position over every seed that completes to it."""
    out: dict[str, dict] = {}
    for seed, lst in suggestions.items():
        for pos, s in enumerate(lst):
            p = KC.clean(s)
            if not p or p == seed:                 # the seed itself is what we typed, not a finding
                continue
            d = out.setdefault(p, {"score": 0.0, "seeds": [], "best_pos": pos + 1})
            d["score"] += 1.0 / (pos + 1)
            d["seeds"].append(seed)
            d["best_pos"] = min(d["best_pos"], pos + 1)
    return out


def modifiers(c: dict, sugg: dict[str, list[str]], category_words: set[str]) -> list[dict]:
    """What shoppers add to a head search, from the real completions: the words after the seed, counted across
    every seed. `covered` = already in this book's title, subtitle or categories (so already working for it)."""
    covered = KC.kw_tokens(f"{c.get('title', '')} {c.get('subtitle', '')}") | category_words
    truth = KC.Truth(c, None)
    seen: dict[str, dict] = {}
    for seed, lst in sugg.items():
        base = KC.kw_tokens(seed)
        for pos, ph in enumerate(lst):
            for w in KC.clean(ph).split():
                t = KC.kw_tokens(w)
                if not t or w.isdigit() or t <= base or t & (C.STOP | C.GENERIC | {"coloring", "book"}):
                    continue
                d = seen.setdefault(w, {"word": w, "count": 0, "best_position": pos + 1,
                                        "example": ph, "covered": bool(t & covered), "true_of_book": not truth.why_not(w)})
                d["count"] += 1
                d["best_position"] = min(d["best_position"], pos + 1)
    return sorted(seen.values(), key=lambda d: (-d["count"], d["best_position"], d["word"]))[:14]


# ------------------------------------------------------------------------------------------ boxes
def _new_words(phrase: str, covered: set[str]) -> list[str]:
    seen, out = set(), []
    for w in phrase.split():
        for t in KC.kw_tokens(w):
            if t not in covered and t not in C.GENERIC and t not in C.STOP and t not in seen:
                seen.add(t)
                out.append(w)
    return out


def pick_boxes(c: dict, dem: dict[str, dict], brief: dict, category_words: set[str]) -> tuple[list[dict], list[dict]]:
    truth = KC.Truth(c, brief.get("keyword_terms"))
    covered = KC.kw_tokens(f"{c.get('title', '')} {c.get('subtitle', '')}") | category_words
    pool, rejected = [], []
    for p, d in dem.items():
        why = KC.reject_reason(p, truth)
        if why:
            rejected.append({"phrase": p, "why": why, "score": round(d["score"], 3)})
        else:
            pool.append((p, d))
    pool.sort(key=lambda x: (-x[1]["score"], len(x[0]), x[0]))
    boxes: list[dict] = []
    cov = set(covered)
    for p, d in pool:
        if len(boxes) >= N_BOXES:
            break
        words = _new_words(p, cov)
        toks = KC.kw_tokens(" ".join(words))
        if not words or not toks:
            continue
        if any(toks <= KC.kw_tokens(b["box"]) or KC.kw_tokens(b["box"]) <= toks for b in boxes):
            continue
        box = " ".join(words)
        if len(box) > BOX_CHARS:
            continue
        cov |= toks
        boxes.append({"box": box, "searched_as": [p], "evidence": "autocomplete", "best_position": d["best_pos"],
                      "seeds": d["seeds"][:3], "score": round(d["score"], 3)})
    # use leftover characters: add the next-best real phrases' new words while they fit in the same box
    used = {p for b in boxes for p in b["searched_as"]}
    for b in boxes:
        for p, d in pool:
            if p in used or len(b["searched_as"]) >= 3:
                continue
            extra = _new_words(p, cov)
            toks = KC.kw_tokens(" ".join(extra))
            if not extra or not toks:
                continue
            cand = f"{b['box']} {' '.join(extra)}"
            if len(cand) <= BOX_CHARS:
                b["box"], cov = cand, cov | toks
                b["searched_as"].append(p)
                used.add(p)
    return boxes, rejected


def fill_from_plan(boxes: list[dict], c: dict, brief: dict, category_words: set[str]) -> list[dict]:
    """Too little search data (no key, budget gone): top up from the AK-32 picker, labelled as NOT seen in search."""
    if len(boxes) >= N_BOXES:
        return boxes
    have: set[str] = set()
    for b in boxes:
        have |= KC.kw_tokens(b["box"])
    truth = KC.Truth(c, brief.get("keyword_terms"))
    for k in c.get("keywords") or []:
        if len(boxes) >= N_BOXES:
            break
        p = KC.clean(str(k))
        if KC.reject_reason(p, truth):
            continue
        covered = KC.kw_tokens(f"{c.get('title', '')} {c.get('subtitle', '')}") | category_words | have
        words = _new_words(p, covered)
        if not words or len(" ".join(words)) > BOX_CHARS:
            continue
        have |= KC.kw_tokens(" ".join(words))
        boxes.append({"box": " ".join(words), "searched_as": [p], "evidence": "plan only: not seen in search",
                      "best_position": None, "seeds": [], "score": 0.0})
    return boxes


# ------------------------------------------------------------------------------------------ categories
def gate1_files(data_dir: Path) -> list[dict]:
    out = []
    for f in sorted(Path(data_dir).glob("gate1/*.json")):
        try:
            g = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(g, dict) and isinstance(g.get("snapshots"), list) and g.get("keyword"):
            out.append(g)
    return out


def related_gate1(c: dict, files: list[dict], limit: int = 3) -> list[dict]:
    drop = C.GENERIC | C.STOP
    core = KC.kw_tokens(" ".join([str(c.get("theme", "")), str(c.get("world", "")), str(c.get("title", ""))])) - drop
    scored = []
    for g in files:
        shared = (KC.kw_tokens(str(g["keyword"])) & core) - drop
        if shared:
            scored.append((-len(shared), str(g["keyword"]), g))
    return [g for _, _, g in sorted(scored, key=lambda x: (x[0], x[1]))[:limit]]


def categories(c: dict, files: list[dict]) -> dict:
    rel = related_gate1(c, files)
    snaps = [s for g in rel for s in g["snapshots"] if isinstance(s, dict)]
    chosen, unmapped = KC.pick_categories(c, {"snapshots": snaps})
    best: dict[str, int] = {}
    for s in snaps:
        sc, r = s.get("sub_category"), s.get("sub_rank")
        if sc and isinstance(r, int):
            best[sc] = min(best.get(sc, r), r)
    return {"chosen": chosen, "from_gate1": [g["keyword"] for g in rel], "competitors_used": len(snaps),
            "best_sub_rank": best, "unmapped_competitor_categories": unmapped,
            "evidence": ("competitors in stored Gate 1 results" if snaps else
                         "no stored competitor data matched: chosen from this book's pages only")}


# ------------------------------------------------------------------------------------------ run
def research(book_dir: Path, *, con, key: str | None, live: bool, max_requests: int = MAX_PER_BOOK,
             data_dir: Path | None = None, fetch=None, today: dt.date | None = None) -> dict:
    cp = Path(book_dir) / "concept.json"
    c = C.load_json(cp, "concept")
    if not c.get("title") or not isinstance(c.get("page_plan"), list) or not c["page_plan"]:
        raise ResearchError(f"{cp} has no title or page_plan")
    brief_p = Path(book_dir) / "brief.json"
    brief: dict = {}
    if brief_p.exists():
        try:
            brief = json.loads(brief_p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            brief = {}
        brief = brief if isinstance(brief, dict) else {}
    max_requests = max(0, min(int(max_requests), MAX_PER_BOOK, ledger.remaining(con, PURPOSE)))
    sl = seeds(c, MAX_PER_BOOK)
    g = gather(con, sl, key if live else None, max_requests, fetch=fetch if live else None, today=today)
    extra = related_cached(con, c, today or dt.date.today(), set(g["suggestions"]))
    dem = demand({**extra, **g["suggestions"]})
    cats = categories(c, gate1_files(data_dir or ROOT / "data"))
    cat_words: set[str] = set()
    for x in cats["chosen"]:
        cat_words |= KC.kw_tokens(x["path"].split(" > ")[-1])
    mods = modifiers(c, {**extra, **g["suggestions"]}, cat_words)
    boxes, rejected = pick_boxes(c, dem, brief, cat_words)
    real = len(boxes)
    boxes = fill_from_plan(boxes, c, brief, cat_words)
    return {"schema": "g2.keyword_research/v1", "title": c["title"], "at": C.now_iso(), "live": bool(live),
            "seeds": sl, "related_cached_searches": sorted(extra), "requests_made": g["requests"], "from_cache": g["cached"], "skipped": g["skipped"],
            "errors": g["errors"], "boxes": boxes, "boxes_from_search": real, "modifiers": mods, "categories": cats,
            "rejected": rejected[:40], "ledger": ledger.summary(con)["keywords"],
            "note": "Position = how early Amazon's search box completes the phrase (a rank, not a search volume)."}


def kit_md(r: dict) -> str:
    L = [f"# Keywords and categories from real search data: {r['title']}", "",
         f"Made {r['at'][:10]}. {r['requests_made']} Canopy lookup(s) this run, "
         f"{r['from_cache']} read from the saved cache. Seeds searched: "
         + ", ".join(f"`{s}`" for s in r["seeds"]) + ".", "",
         "**How to read this.** Amazon's search box finishes what shoppers type. The earlier a phrase appears, the "
         "more shoppers type it. 'Position 1' is the top suggestion. It is a ranking, not a monthly search count.", "",
         "## The 7 keyword boxes", "",
         "Type each box exactly as shown. Words already in your title, subtitle or categories are left out on purpose: "
         "Amazon pools all of them, so repeating a word wastes room.", "",
         "| Box | Type this | Shoppers search it as | Evidence |", "|---|---|---|---|"]
    for i, b in enumerate(r["boxes"], 1):
        ev = (f"Amazon suggested it at position {b['best_position']}" if b["best_position"]
              else "from the plan only, **not seen in search**")
        L.append(f"| {i} | `{b['box']}` ({len(b['box'])}/50) | "
                 + "; ".join(f"`{p}`" for p in b["searched_as"]) + f" | {ev} |")
    for i in range(len(r["boxes"]) + 1, N_BOXES + 1):
        L.append(f"| {i} | (leave empty) | | no honest phrase left |")
    if r.get("boxes_from_search", 0) == 0:
        L[L.index("## The 7 keyword boxes")] = "## The 7 keyword boxes (no search evidence found: keep or change, your call)"
        i = L.index("| Box | Type this | Shoppers search it as | Evidence |")
        L[i:i] = ["**Honest result.** Amazon's search box only completes short, common searches. For this book's specific "
                 "phrases it returned nothing, so no new phrase has search evidence behind it. These boxes are the plan's "
                 "own, only with words already in your title or subtitle removed. Nobody has measured them either way.", ""]
    mods = r.get("modifiers") or []
    if mods:
        L += ["", "## What shoppers really add to these searches", "",
              "Counted from Amazon's own completions of the searches above and of related searches we already had.", "",
              "| Word | Seen in | Best position | Already in your title/subtitle/categories? | True of this book? |",
              "|---|---|---|---|---|"]
        for m in mods:
            L.append(f"| {m['word']} | {m['count']} search(es), e.g. `{m['example']}` | {m['best_position']} | "
                     f"{'yes' if m['covered'] else '**no**'} | {'yes' if m['true_of_book'] else 'no: leave out'} |")
        L += ["", "A word marked **no** in the 4th column and **yes** in the 5th is a real, searched word you could add to a box. "
              "Only add a word if it is honestly true of the book."]
    L += ["", "## Categories (KDP allows 3)", ""]
    for x in r["categories"]["chosen"]:
        L.append(f"- `{x['path']}`  \n  {x['why']}")
    srcs = ", ".join(r["categories"]["from_gate1"])
    L += ["", f"Evidence: {r['categories']['evidence']}" + (f" ({srcs})." if srcs else "."), "",
          "KDP's category picker may show the path in pieces. Pick the closest path if one isn't shown word for word.", ""]
    if r["skipped"] or r["errors"]:
        L += ["## Not checked", ""] + [f"- {s}" for s in r["skipped"] + r["errors"]] + [""]
    return "\n".join(L)


def apply_to_concept(cp: Path, r: dict) -> None:
    c = C.load_json(cp, "concept")
    boxes = [b["box"] for b in r["boxes"]]
    if len(boxes) < N_BOXES:
        raise ResearchError(f"only {len(boxes)} honest boxes; refusing to overwrite the concept's 7")
    c["keywords"] = boxes[:N_BOXES]
    cats = [x["path"] for x in r["categories"]["chosen"]]
    if len(cats) >= 2:
        c["categories"] = cats[:2]
        c["category_3"] = cats[2] if len(cats) > 2 else c.get("category_3", "")
    c["keyword_research"] = {k: r[k] for k in ("at", "live", "seeds", "requests_made", "from_cache",
                                               "boxes_from_search", "boxes")}
    c.setdefault("pipeline", {})["g2_keyword_research"] = dt.date.today().isoformat()
    C.write_json_atomic(cp, c)


def load_key(root: Path = ROOT) -> str | None:
    k = os.environ.get("CANOPY_KEY")
    if k:
        return k.strip()
    env = Path(root) / ".env"
    if env.exists():
        for line in env.read_text(encoding="utf-8").splitlines():
            if line.strip().startswith("CANOPY_KEY="):
                v = line.split("=", 1)[1].strip().strip("\"'")
                if v and v != "your-canopy-api-key":
                    return v
    return None


def run_book(book_dir: str, *, live=False, max_requests=MAX_PER_BOOK, apply=False, kit=False,
             db: Path | None = None, key: str | None = None, data_dir: Path | None = None) -> dict:
    bd = Path(book_dir)
    con = ledger.connect(db or ledger.DEFAULT_DB)
    try:
        r = research(bd, con=con, key=key if key is not None else load_key(), live=live,
                     max_requests=max_requests, data_dir=data_dir)
    finally:
        con.close()
    C.write_json_atomic(bd / "keyword-research.json", r)
    if kit and (bd / "listing-kit").is_dir():
        (bd / "listing-kit" / "keyword-research.md").write_text(kit_md(r), encoding="utf-8")
    if apply:
        apply_to_concept(bd / "concept.json", r)
    return r


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("plan", "run"):
        p = sub.add_parser(name)
        p.add_argument("book_dir")
        p.add_argument("--max", type=int, default=MAX_PER_BOOK)
        p.add_argument("--db", type=Path, default=None)
        p.add_argument("--data-dir", type=Path, default=None, help="folder holding gate1/ (default: this repo data/)")
        if name == "run":
            p.add_argument("--live", action="store_true", help="spend Canopy requests (else cache only)")
            p.add_argument("--apply", action="store_true", help="write keywords/categories into concept.json")
            p.add_argument("--kit", action="store_true", help="write listing-kit/keyword-research.md")
    lb = sub.add_parser("live-books")
    lb.add_argument("slugs", nargs="+")
    lb.add_argument("--max", type=int, default=MAX_PER_BOOK)
    a = ap.parse_args(argv)
    if a.cmd == "plan":
        c = C.load_json(Path(a.book_dir) / "concept.json", "concept")
        con = ledger.connect(a.db or ledger.DEFAULT_DB)
        sl, today = seeds(c, a.max), dt.date.today()
        need = [s for s in sl if cached(con, s, today) is None]
        print(f"{len(sl)} seeds, {len(need)} need a Canopy request "
              f"(US${len(need) * ledger.PRICE_USD:.2f} at most); keywords budget left: {ledger.remaining(con, PURPOSE)}")
        for s in sl:
            print(f"  {'LIVE  ' if s in need else 'cached'}  {s}")
        return 0
    if a.cmd == "live-books":
        runs = [(s, ROOT / "out" / s) for s in a.slugs]
    else:
        runs = [(a.book_dir, Path(a.book_dir))]
    for name, d in runs:
        if a.cmd == "live-books":
            r = run_book(str(d), live=True, max_requests=a.max, kit=True)
        else:
            r = run_book(str(d), live=a.live, max_requests=a.max, apply=a.apply, kit=a.kit, db=a.db,
                         data_dir=a.data_dir)
        print(f"{name}: {len(r['boxes'])} boxes ({r['boxes_from_search']} seen in search), "
              f"{r['requests_made']} requests, {r['from_cache']} cached")
        for i, b in enumerate(r["boxes"], 1):
            print(f"  {i}. {b['box']:<50} [{b['evidence']}]")
    C.write_state(META, result="OK", reason=f"{len(runs)} book(s) researched", inputs=[],
                  outputs=[], metrics={"books": len(runs)}, honesty="live")
    return 0


def _cli(argv=None) -> int:
    try:
        return main(argv)
    except (C.Refusal, ResearchError) as e:
        print(f"REFUSED ({META['name']}): {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(_cli())
