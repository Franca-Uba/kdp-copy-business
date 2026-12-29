"""Backlog -> book factory bridge (AK-53): turn an approved `ready` backlog candidate into the two files
the factory's concept stage feeds to G2 (`out/<book>/gate1.json` and `out/<book>/brief.json`), and mark
the candidate `in-production` in data/backlog.json.

    python tools/book_factory.py from-backlog mushroom-coloring-book --book-id toadstool-hollow \
        --plan data/plans/toadstool-hollow.json

Where each piece comes from (nothing is invented here, and no Canopy lookup is made):
- gate1.json: the candidate's recorded Gate 1 PASS. The verdict, reasons and evidence are read from
  data/archive.db `gate1_results` (clean UTF-8; the backlog copy can carry mojibake) and fall back to the
  backlog's `niche_evidence.gate1`. The competitor `snapshots` G2 needs are the archive rows that the same
  Gate 1 run wrote (source canopy-gate1, in the minutes before its timestamp). `reconstructed` says so,
  which makes the G2 agents report their honesty as "delayed", not "live".
- brief.json: the backlog seed (title, subtitle, summary, differentiation) plus the AI page plan in
  `--plan` (world, thread, audience, style, 50-55 page lines in sections, description, keyword seeds).
  A Claude session writes the plan, as for Book #1; the G2 Concept Writer's own checks run here first,
  so a weak plan is refused before anything is written.

Refuses (exit 2, nothing written) when: the candidate is missing, not `ready`, the backlog says HOLD,
Gate 1 is not a PASS, the competitor snapshots can't be found, the plan fails G2's checks, or the book
folder already has a different concept. Re-running for the same book is safe (idempotent).
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import sqlite3
import sys

TOOLS = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(TOOLS, "agents"))

BRAND_AUTHOR = "Kettle & Crayon"
SNAPSHOT_WINDOW_S = 600       # a Gate 1 run checks ~8 titles in about a minute; its rows sit just before `at`
MOJIBAKE = {"â€”": "—", "â€“": "–", "â€™": "’",
            "â€œ": "“", "â€\u009d": "”", "Â ": " "}


class Refusal(Exception):
    pass


def now() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _read(path: str, what: str):
    if not os.path.exists(path):
        raise Refusal(f"{what} not found: {path}")
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError) as e:
        raise Refusal(f"{what} is not valid JSON ({type(e).__name__}): {path}")


def _write(path: str, obj) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = f"{path}.tmp{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, indent=2, ensure_ascii=False)
        fh.write("\n")
    os.replace(tmp, path)


def demojibake(s):
    if isinstance(s, str):
        for bad, good in MOJIBAKE.items():
            s = s.replace(bad, good)
        return s
    if isinstance(s, list):
        return [demojibake(x) for x in s]
    if isinstance(s, dict):
        return {k: demojibake(v) for k, v in s.items()}
    return s


def find_candidate(backlog: dict, cid: str) -> dict:
    cands = backlog.get("candidates")
    if not isinstance(cands, list):
        raise Refusal("data/backlog.json has no candidates list (re-run g1_backlog.py run)")
    for c in cands:
        if isinstance(c, dict) and c.get("id") == cid:
            return c
    ids = ", ".join(str(c.get("id")) for c in cands if isinstance(c, dict) and c.get("status") == "ready")
    raise Refusal(f"no backlog candidate {cid!r} (ready ones: {ids or 'none'})")


def _ts(s: str) -> dt.datetime:
    return dt.datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)


def gate1_from_archive(db: str, keyword: str, at: str) -> tuple[dict | None, list[dict]]:
    """The recorded Gate 1 row (if any) and the competitor snapshots that run wrote."""
    if not os.path.exists(db):
        return None, []
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        row = con.execute("SELECT * FROM gate1_results WHERE keyword=? AND at=?", (keyword, at)).fetchone()
        lo = (_ts(at) - dt.timedelta(seconds=SNAPSHOT_WINDOW_S)).strftime("%Y-%m-%dT%H:%M:%SZ")
        rows = con.execute("SELECT * FROM snapshots WHERE source='canopy-gate1' AND observed_at BETWEEN ? AND ? "
                           "ORDER BY observed_at", (lo, at)).fetchall()
    except sqlite3.Error:
        return None, []
    finally:
        con.close()
    rec = None
    if row:
        try:
            rec = {"verdict": row["verdict"], "reasons": json.loads(row["reasons"] or "[]"),
                   "evidence": json.loads(row["evidence"] or "{}")}
        except ValueError:
            rec = None
    snaps, seen = [], set()
    for r in rows:
        if r["asin"] in seen:
            continue
        seen.add(r["asin"])
        snaps.append({k: r[k] for k in r.keys()})
    return rec, snaps


def build_gate1(cand: dict, db: str) -> dict:
    ng = ((cand.get("niche_evidence") or {}).get("gate1")) or {}
    if (cand.get("gate1_verdict") or ng.get("verdict")) != "PASS" or ng.get("verdict") != "PASS":
        raise Refusal(f"candidate {cand.get('id')!r} has no recorded Gate 1 PASS "
                      f"(verdict {ng.get('verdict') or cand.get('gate1_verdict')!r}); run Gate 1 first")
    kw, at = ng.get("keyword"), ng.get("at")
    if not kw or not at:
        raise Refusal("the backlog's Gate 1 record has no keyword or timestamp")
    try:
        _ts(at)
    except ValueError:
        raise Refusal(f"the backlog's Gate 1 timestamp {at!r} is not an ISO UTC time")
    rec, snaps = gate1_from_archive(db, kw, at)
    src = rec or {"verdict": ng["verdict"], "reasons": ng.get("reasons") or [], "evidence": ng.get("evidence") or {}}
    if src["verdict"] != "PASS":
        raise Refusal(f"the archive records Gate 1 for {kw!r} at {at} as {src['verdict']}, not PASS")
    if len(snaps) < 3:
        raise Refusal(f"only {len(snaps)} competitor snapshots from the {at} Gate 1 run in {db}; "
                      "G2 needs at least 3 (load the archive, or re-run Gate 1 with the lead's OK)")
    ev = demojibake(src["evidence"])
    ev.setdefault("asins_checked", len(snaps))
    return {"keyword": kw, "verdict": "PASS", "reasons": demojibake(src["reasons"]), "evidence": ev,
            "snapshots": snaps, "assessed": at[:10],
            "reconstructed": (f"rebuilt {now()[:10]} by the backlog bridge (AK-53) from the Gate 1 run of {at} "
                              f"({'data/archive.db gate1_results' if rec else 'data/backlog.json niche_evidence'} "
                              f"+ {len(snaps)} archive snapshots). No new Canopy lookups."),
            "backlog_id": cand.get("id")}


def find_seed(root: str, cand: dict) -> dict:
    p = os.path.join(root, "data", "backlog_seeds.json")
    if not os.path.exists(p):
        return {}
    try:
        seeds = _read(p, "backlog seeds").get("seeds") or []
    except (Refusal, AttributeError):
        return {}
    for s in seeds:
        if isinstance(s, dict) and (s.get("keyword") == cand.get("keyword") or s.get("title") == cand.get("title")):
            return s
    return {}


def build_brief(cand: dict, seed: dict, plan: dict, book_id: str) -> dict:
    if not isinstance(plan, dict):
        raise Refusal("the plan must be a JSON object")
    title = plan.get("title") or seed.get("title") or cand.get("title")
    subtitle = plan.get("subtitle") or seed.get("subtitle")
    if not title or not subtitle:
        raise Refusal("no title/subtitle: the backlog seed has none and the plan doesn't give one")
    brief = {"_written_by": plan.get("_written_by") or "AI page plan (Claude session) + backlog seed; "
                                                       "G2 validates it, it does not trust it.",
             "concept_id": plan.get("concept_id") or f"AK-C-{book_id}",
             "theme": plan.get("theme") or title,
             "title": title, "subtitle": subtitle,
             "differentiation_note": seed.get("differentiation") or cand.get("differentiation"),
             "concept_summary": seed.get("summary") or cand.get("concept_summary"),
             "text_ai_note": plan.get("text_ai_note") or seed.get("text_ai_note"),
             "why_slot": plan.get("why_slot") or f"Top of the backlog (score {cand.get('score')}), "
                                                 f"approved by the owner as the next book.",
             "backlog_id": cand.get("id")}
    # AK-201: the book joins the series the backlog matched it to (or its audience's series), unless the plan
    # says otherwise ("series_id": null keeps a one-off).
    if "series_id" not in plan:
        try:
            import series as SR
            sid = (cand.get("series") or {}).get("series") or SR.series_for(
                SR.audience_of([plan.get("audience"), cand.get("keyword"), title]))
            if SR.get(sid):
                brief.update(series_id=sid, series=SR.get(sid)["name"])
        except Exception:  # noqa: BLE001  a book without a series still gets made
            pass
    for k, v in plan.items():
        if k not in brief or k in ("theme",):
            brief[k] = v
    for k in ("world", "thread", "audience", "style", "sections", "description"):
        if not brief.get(k):
            raise Refusal(f"the plan is missing {k!r} (the AI half: world, thread, audience, style, "
                          "sections of page lines, description)")
    import g2_common as C
    import g2_concept_writer as W
    try:
        W.check_brief(brief)
    except C.Refusal as e:
        raise Refusal(f"G2 would refuse this plan: {e}")
    return {k: v for k, v in brief.items() if v is not None}


def from_backlog(root: str, cid: str, book_id: str, plan_path: str, db: str | None = None, log=print) -> dict:
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{1,80}", book_id or ""):
        raise Refusal(f"book id {book_id!r} must be lower-case letters, digits and dashes")
    bp = os.path.join(root, "data", "backlog.json")
    backlog = _read(bp, "data/backlog.json")
    if not isinstance(backlog, dict):
        raise Refusal("data/backlog.json is not a JSON object")
    cand = find_candidate(backlog, cid)
    prod = cand.get("production") or {}
    if cand.get("status") == "in-production" and prod.get("book_id") == book_id:
        log(f"{cid} is already in production as {book_id}; rewriting its files")
    elif cand.get("status") != "ready":
        raise Refusal(f"candidate {cid!r} is {cand.get('status')!r}, not 'ready' "
                      f"({'; '.join(cand.get('status_reasons') or []) or 'no reason recorded'})")
    if (backlog.get("hold") or {}).get("recommended"):
        raise Refusal(f"the backlog recommends HOLD: {(backlog['hold'] or {}).get('why', 'no reason')}")
    plan = _read(plan_path, "page plan")
    gate1 = build_gate1(cand, db or os.path.join(root, "data", "archive.db"))
    brief = build_brief(cand, find_seed(root, cand), plan, book_id)

    out = os.path.join(root, "out", book_id)
    cp = os.path.join(out, "concept.json")
    if os.path.exists(cp):
        try:
            have = _read(cp, "concept").get("concept_id")
        except (Refusal, AttributeError):
            have = None
        if have != brief["concept_id"]:
            raise Refusal(f"out/{book_id}/concept.json is a different concept ({have!r}); use another book id")
    _write(os.path.join(out, "gate1.json"), gate1)
    _write(os.path.join(out, "brief.json"), brief)
    scenes = plan.get("scenes")
    if isinstance(scenes, list) and scenes and not os.path.exists(os.path.join(out, "factory-scenes.txt")):
        with open(os.path.join(out, "scenes.txt"), "w", encoding="utf-8") as fh:
            fh.write(f"# {brief['title']} (backlog {cid}): planned scenes, then spares.\n")
            fh.write("\n".join(str(s).strip() for s in scenes if str(s).strip()) + "\n")

    cand["status"] = "in-production"
    cand["status_reasons"] = [f"approved; in the book factory as out/{book_id}/"]
    cand["production"] = {"book_id": book_id, "at": prod.get("at") or now(), "by": "backlog bridge (AK-53)"}
    _write(bp, backlog)
    log(f"{cid} -> out/{book_id}/gate1.json + brief.json ({sum(len(s['pages']) for s in brief['sections'])} "
        f"page lines, {len(gate1['snapshots'])} competitor snapshots); backlog status in-production")
    return {"gate1": gate1, "brief": brief}
