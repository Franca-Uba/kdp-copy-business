"""Defaults with a veto window (AK-108). the owner's rule, 16 Nov 2026: "the only thing that should depend on me is money."

A non-money ask is no longer a question. It becomes a notice: "We'll <do X> on <date>. Reply no to stop."
The asking agent keeps the card on its own needs file and, on every run, passes it through `run()`:

    waiting  her window is still open: the card stays
    due      the window has passed (or she answered ✓ Done early): the agent's act() runs, the card goes
    vetoed   she answered no: nothing happens, the card goes
    changed  she wrote words ("Change: ..." or a note): the card stays, held, until she or a session decides
    broken   the card has no readable due time: it never fires (fail closed) and stays visible

Every outcome is written once to data/defaults/log.jsonl, which is the proof that a default really fired.
The same need id never fires twice (the log is checked first), so an agent that rebuilds its card on every
run cannot repeat the action.

What a default may never do, whatever the window says (CLAUDE.md hard rules): spend, accept terms, grant an
app permission, create or change an account, type a password or key, post to a new public account, touch KDP.
`card()` refuses those words in the action key, so a default cannot be built for them by mistake.

Prior art: Apache "lazy consensus" (a proposal goes ahead unless someone objects within 72 hours), and this
repo's AK-57 post veto window and the G8 reply veto window. Stdlib only.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import owner_answers as fa  # noqa: E402

TICKET = "AK-108"
LOG = Path("data") / "defaults" / "log.jsonl"
VETO_H = 48                                   # default window: two days
MIN_VETO_H = 4                                # never less notice than this
FORBIDDEN = re.compile(r"\b(spend|pay|buy|purchas|subscri|upgrad|trial|accept|terms|consent|grant|oauth|password|"
                       r"api ?key|secret|token|create ?account|delete ?account|account ?setting|login|sign ?in|kdp|"
                       r"publish ?book)")


def forbidden(action: str) -> bool:
    """Prefix match on the action key with _ - . turned into spaces (so 'spend_money' and 'accept-terms' match)."""
    return bool(FORBIDDEN.search(re.sub(r"[^a-z0-9]+", " ", str(action or "").lower())))


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _iso(t: dt.datetime) -> str:
    return t.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse(s) -> dt.datetime | None:
    if not isinstance(s, str) or not s:
        return None
    try:
        t = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)


def _day(t: dt.datetime) -> str:
    """'Wed 18 Nov' in the owner's time zone (Toronto)."""
    try:
        from zoneinfo import ZoneInfo
        t = t.astimezone(ZoneInfo("America/Toronto"))
    except Exception:
        pass
    return f"{t:%a} {t.day} {t:%b}, {t:%H:%M}"


PLACEHOLDER = re.compile(r"^\s*(none|null|nil|n/?a|undefined|tbd|-+|\.+)?\s*$", re.I)


def real_will(will, fallback: str) -> str:
    """AK-132: a default always says what will really happen. On 17 Nov a missing default printed as Python's
    None and the owner's card read "We'll None on Thu 19 Nov". Placeholder text gets the caller's fallback."""
    w = re.sub(r"\s+", " ", str(will if will is not None else "")).strip().rstrip(".")
    w = re.sub(r"(?i)^we'?ll\s+", "", w)
    return fallback if PLACEHOLDER.match(w) else w


def card(agent_id: str, need_id: str, will: str, *, action: str, why: str, ticket: str, now: dt.datetime | None = None,
         hours: float = VETO_H, due: dt.datetime | None = None, prev: list | None = None, blocks: list | None = None,
         task: str | None = None, **extra) -> dict:
    """A default card. `will` reads after "We'll" ("archive that email"). `action` is a short machine key.
    A card with the same id in `prev` keeps its first raised_at and due time, so rebuilding it never moves
    the deadline. Raises ValueError for an action a default may never take."""
    if not action or forbidden(action):
        raise ValueError(f"a default may not {action!r}: money, terms, accounts, keys and KDP stay with the owner")
    will = real_will(will, f"carry out the '{action}' step for {need_id}")
    now = now or _now()
    old = next((x for x in prev or [] if isinstance(x, dict) and x.get("id") == need_id
                and isinstance(x.get("default"), dict)), None)
    due_t = parse((old or {}).get("default", {}).get("due_at")) if old else None
    raised = (old or {}).get("raised_at") if old else None
    if due_t is None:
        due_t = due or now + dt.timedelta(hours=hours)
        due_t = max(due_t, now + dt.timedelta(hours=MIN_VETO_H))
        raised = _iso(now)
    item = {"id": need_id, "kind": "decision",
            "what": f"We'll {will} on {_day(due_t)} unless you say no",
            "where": "Nothing to do. To stop it, reply no on this card.",
            "why": why, "when": f"goes ahead {_day(due_t)}", "effort": "0 min (only if you want to stop it)",
            "blocks": blocks if blocks is not None else [agent_id], "ticket": ticket,
            "check": {"agent": agent_id}, "raised_at": raised or _iso(now), "due": f"{due_t:%Y-%m-%d}",
            "default": {"will": will, "action": action, "due_at": _iso(due_t), "veto": "reply no",
                        "rule": "only money depends on the owner (16 Nov 2026)", "since": TICKET}}
    if task:
        item["task"] = task
    item.update(extra)
    return item


def is_default(item) -> bool:
    return isinstance(item, dict) and isinstance(item.get("id"), str) and isinstance(item.get("default"), dict)


def status(item: dict, now: dt.datetime | None = None, answers: dict | None = None,
           root: Path | None = None) -> tuple[str, str]:
    """(outcome, why): waiting | due | vetoed | changed | broken. Never raises."""
    now = now or _now()
    if not is_default(item):
        return "broken", "not a default card"
    due_t = parse(item["default"].get("due_at"))
    if due_t is None:
        return "broken", "the card has no readable due time, so it never fires"
    if answers is None:
        answers = fa.load(root) if root is not None else {"latest": {}}
    r = (answers.get("latest") or {}).get(item["id"])
    ra = item.get("raised_at")
    if r and isinstance(ra, str) and str(r.get("at") or "") < ra:
        r = None                                             # an answer to an older card with the same id
    v = fa.verdict(r)
    if v == "no":
        return "vetoed", f"the owner said no ({str(r.get('text') or '')[:80]})"
    if v in ("change", "note"):
        return "changed", f"the owner wrote: {str(r.get('text') or '')[:120]}"
    if v == "done":
        return "due", "the owner said go ahead"
    if now >= due_t:
        return "due", f"no reply by {_iso(due_t)}"
    return "waiting", f"goes ahead {_iso(due_t)}"


def read_log(root: Path) -> list[dict]:
    p = Path(root) / LOG
    rows = []
    try:
        lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return rows
    for ln in lines:
        try:
            r = json.loads(ln)
        except ValueError:
            continue
        if isinstance(r, dict) and isinstance(r.get("need_id"), str):
            rows.append(r)
    return rows


def closed(root: Path, need_id: str) -> dict | None:
    """The log row that ended this default (fired or vetoed), or None while it is still open."""
    for r in reversed(read_log(root)):
        if r["need_id"] == need_id and r.get("outcome") in ("fired", "vetoed"):
            return r
    return None


def in_force(root: Path, need_id: str) -> bool:
    """True once this default has fired (and was not vetoed)."""
    r = closed(root, need_id)
    return bool(r and r.get("outcome") == "fired")


def vetoed(root: Path, need_id: str) -> bool:
    r = closed(root, need_id)
    return bool(r and r.get("outcome") == "vetoed")


def log(root: Path, agent_id: str, need_id: str, outcome: str, detail: str, now: dt.datetime | None = None,
        **extra) -> dict:
    row = {"at": _iso(now or _now()), "agent": agent_id, "need_id": need_id, "outcome": outcome,
           "detail": str(detail)[:400], **extra}
    p = Path(root) / LOG
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")
    return row


def run(root: Path, agent_id: str, items: list, act, now: dt.datetime | None = None, answers: dict | None = None,
        dry: bool = False) -> tuple[list, list, list]:
    """Pass an agent's needs items through the window. `act(item) -> (ok: bool, detail: str)` carries out
    one due default. Returns (items to keep, log rows written, acted records for owner_answers.record).
    Non-default items are returned untouched (settle them with owner_answers as before).
    A default that already fired or was vetoed is dropped and never acted on again.
    If act() fails or raises, the card stays and the failure is logged, so it is retried next run."""
    root = Path(root)
    now = now or _now()
    answers = fa.load(root) if answers is None else answers
    keep, rows, acted = [], [], []
    for it in items if isinstance(items, list) else []:
        if not is_default(it):
            keep.append(it)
            continue
        if closed(root, it["id"]):
            continue
        st, why = status(it, now, answers)
        r = answers.get("latest", {}).get(it["id"])
        rec = {"need_id": it["id"], "agent": agent_id, "what": it.get("what"), "answer_at": (r or {}).get("at"),
               "answer": str((r or {}).get("text") or "")[:300], "acted_at": _iso(now), "ticket": it.get("ticket")}
        if st == "vetoed":
            if not dry:
                rows.append(log(root, agent_id, it["id"], "vetoed", why, now, action=it["default"].get("action")))
            acted.append({**rec, "verdict": "no"})
            continue
        if st == "changed":
            keep.append({**it, "answer": {"at": (r or {}).get("at"), "verdict": "change", "text": rec["answer"],
                                          "note": "held: the default waits until her words are acted on"}})
            if r:
                acted.append({**rec, "verdict": "change"})
            continue
        it = repair(it)
        if st != "due":
            keep.append(it if st == "waiting" else {**it, "default": {**it["default"], "error": why}})
            continue
        if dry:
            keep.append(it)
            continue
        try:
            ok, detail = act(it)
        except Exception as ex:                                     # an act that crashes never loses the card
            ok, detail = False, f"{type(ex).__name__}: {str(ex)[:200]}"
        if ok:
            rows.append(log(root, agent_id, it["id"], "fired", f"{why}; {detail}", now,
                            action=it["default"].get("action")))
            if r:
                acted.append({**rec, "verdict": "done"})
        else:
            rows.append(log(root, agent_id, it["id"], "failed", f"{why}; {detail}", now,
                            action=it["default"].get("action")))
            due_t = parse(it["default"].get("due_at"))
            keep.append({**it, "when": f"was due {_day(due_t) if due_t else '?'}; not done yet: {str(detail)[:120]}",
                         "default": {**it["default"], "last_try": _iso(now), "error": str(detail)[:200]}})
    return keep, rows, acted


def repair(item: dict) -> dict:
    """AK-132: an old card whose 'will' was a placeholder ('None') is rewritten from its decision, keeping its id,
    window and due time, so the card the owner reads states the real action and date."""
    if not is_default(item):
        return item
    d = item["default"]
    w = str(d.get("will") if d.get("will") is not None else "")
    if not PLACEHOLDER.match(w) and "We'll None" not in str(item.get("what") or ""):
        return item
    dec = str(item.get("decision") or "").strip().rstrip("?.") or "this decision"
    will = real_will(w, f"have a session settle '{dec[:120]}' the way that needs nothing from you")
    due_t = parse(d.get("due_at"))
    when = _day(due_t) if due_t else "its due date"
    return {**item, "what": f"We'll {will} on {when} unless you say no", "default": {**d, "will": will}}


def summary(root: Path, agent_id: str | None = None) -> dict:
    """For an agent's state: how many defaults fired, were vetoed or failed."""
    rows = [r for r in read_log(root) if agent_id is None or r.get("agent") == agent_id]
    out = {k: sum(r.get("outcome") == k for r in rows) for k in ("fired", "vetoed", "failed")}
    out["latest"] = [{k: r.get(k) for k in ("at", "need_id", "outcome")} for r in rows[-5:]]
    return out


if __name__ == "__main__":                                          # python tools/agents/defaults.py [--root R]
    import argparse
    ap = argparse.ArgumentParser(description="List defaults and what happened to them")
    ap.add_argument("--root", default=str(Path(__file__).resolve().parents[2]))
    a = ap.parse_args()
    root = Path(a.root)
    ans = fa.load(root)
    for p in sorted((root / "data" / "needs").glob("*.json")):
        try:
            items = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        for it in items if isinstance(items, list) else []:
            if is_default(it):
                print(f"{p.stem:<22} {it['id']:<50} {status(it, answers=ans)[0]:<8} {it['default'].get('due_at')}")
    print(json.dumps(summary(root), indent=1))
