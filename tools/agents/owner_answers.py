"""the owner's answers -> the agent that asked (AK-52).

The dashboard saves each answer to data/inbox/replies.jsonl ({"need_id", "at", "text", "done"}).
Until AK-52 nothing read them back, so agents kept asking for things she had already done.
This module is the one place that turns her answers into what an agent should do with each of
its own needs items. Every agent that writes a needs file passes its items through `settle`
before writing; the G0 Desk Lead's daily run calls `deliver_all` so agents with a hand-written
needs file (or one that hasn't run since) get their answers too.

What an answer means (the latest answer per item wins; duplicates collapse):
  done + plain text / no text  -> "done": the item is resolved and dropped from the needs file.
                                 If the item has a `check` ({"env": [...]} or {"file": ...}) the fact
                                 is checked first: met -> "confirmed"; not met -> stays open, flagged.
  done + "no ..."              -> "no": a decision answered no. Resolved; the agent records the no.
  "change ..." / "[post] Change: ..." -> "change": stays open, her words attached for the agent.
  "[post] Approved"            -> "note": one post approved; the Content Writer closes the ask when all are.
  not done, with text          -> "note": stays open, her words attached (she wrote but didn't close it).
  no answer                    -> untouched.
Answers for item ids no agent lists are reported as `orphans`, never applied.

Dropping a resolved item is what moves it on the dashboard from "answered, waiting for the agent
to act" to "✓ acted on" (AK-41). Each acted answer is recorded once in data/answers/acted.json,
keyed by item id + answer time, so re-runs never double-count.

Never treat an answer as permission to spend: this module only closes or annotates asks.

    python tools/agents/owner_answers.py            # print what each agent has waiting (read-only)
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
REPLIES = Path("data/inbox/replies.jsonl")
LEDGER = Path("data/answers/acted.json")
POST_RE = re.compile(r"^\[([^\]]+)\]\s*(Approved|Change:|Stop\b:?)\s*(.*)$", re.S)  # Stop: AK-57 veto
NO_RE = re.compile(r"^\s*(no|nope|not now|don'?t|do not|reject(ed)?)\b", re.I)
CHANGE_RE = re.compile(r"^\s*(change|changes|redo|please change|fix)\b", re.I)


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _write_atomic(p: Path, data) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, p)


def _read_json(p: Path):
    try:
        return json.loads(p.read_text(encoding="utf-8")), None
    except FileNotFoundError:
        return None, "missing"
    except (OSError, ValueError) as e:
        return None, type(e).__name__


# ------------------------------------------------------------------ reading

def load(root: Path) -> dict:
    """{'latest': need_id -> reply, 'rows': [...in file order], 'bad': n unreadable lines, 'error': str|None}."""
    out = {"latest": {}, "rows": [], "bad": 0, "error": None}
    p = Path(root) / REPLIES
    if not p.exists():
        return out
    try:
        lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as e:
        out["error"] = type(e).__name__
        return out
    for ln in lines:
        if not ln.strip():
            continue
        try:
            r = json.loads(ln)
        except ValueError:
            out["bad"] += 1
            continue
        if not isinstance(r, dict) or not isinstance(r.get("need_id"), str) or not r["need_id"]:
            out["bad"] += 1
            continue
        out["rows"].append(r)
        out["latest"][r["need_id"]] = r       # file order: the newest answer wins
    return out


def verdict(reply: dict | None) -> str | None:
    """'done' | 'no' | 'change' | 'note' | None (see module doc)."""
    if not reply:
        return None
    text = str(reply.get("text") or "")
    m = POST_RE.match(text)
    if m:   # one post in the AK-51 gallery: never closes the whole ask on its own
        return "note" if m.group(2) == "Approved" else "change"
    if CHANGE_RE.match(text):
        return "change"
    if reply.get("done") is True:
        return "no" if NO_RE.match(text) else "done"
    return "note" if text.strip() else None


def post_reviews(rows: list[dict], need_id: str) -> dict[str, dict]:
    """AK-51 gallery answers: post_id -> {'ok': bool, 'stop': bool, 'text', 'at'}; the latest per post wins.
    '[post_id] Stop' (AK-57 veto window) holds a post without asking for a rewrite.
    A whole-week approval (done, no [post] prefix) is returned under the key '*'."""
    out: dict[str, dict] = {}
    for r in rows:
        if r.get("need_id") != need_id:
            continue
        text = str(r.get("text") or "")
        m = POST_RE.match(text)
        if m:
            out[m.group(1)] = {"ok": m.group(2) == "Approved", "stop": m.group(2).startswith("Stop"),
                               "text": m.group(3).strip(), "at": r.get("at")}
        elif r.get("done") is True and verdict(r) == "done":
            out["*"] = {"ok": True, "text": text, "at": r.get("at")}
    return out


def env_names(root: Path) -> set[str]:
    """Key NAMES in .env (values are never read into anything we keep)."""
    names = set()
    try:
        for ln in (Path(root) / ".env").read_text(encoding="utf-8", errors="replace").splitlines():
            k, sep, v = ln.partition("=")
            k = k.strip()
            if sep and k and not k.startswith("#") and v.strip():
                names.add(k)
    except OSError:
        pass
    return names


# A fact asked for as a .env key that really lives somewhere else (AK-52: the Pinterest claim tag
# went into site/books.json and is served in the live page head, so .env never got the key).
ALT_FACTS = {"PINTEREST_SITE_VERIFY": ("site/books.json", "pinterest_verify")}


def alt_fact(root: Path, env_key: str) -> str:
    """'pinterest_verify in site/books.json' when the equivalent fact is present, else ''."""
    if env_key not in ALT_FACTS:
        return ""
    path, key = ALT_FACTS[env_key]
    data, err = _read_json(Path(root) / path)
    v = data.get(key) if isinstance(data, dict) else None
    ok = isinstance(v, str) and re.fullmatch(r"[A-Za-z0-9_-]{8,}", v.strip() or "") is not None
    return f"{key} in {path}" if ok else ""


def check_fact(root: Path, item: dict, env: set[str] | None = None) -> tuple[bool | None, str]:
    """(met?, what) for an item's optional `check`; (None, '') when there is nothing to check."""
    c = item.get("check")
    if not isinstance(c, dict):
        return None, ""
    if c.get("env"):
        keys = [str(k) for k in c["env"] if isinstance(k, str)]
        env = env_names(root) if env is None else env
        missing, found = [], []
        for k in keys:
            if k in env:
                found.append(f"{k} in .env")
            elif alt_fact(root, k):
                found.append(alt_fact(root, k))
            else:
                missing.append(k)
        return (not missing), (f"{', '.join(missing)} not in .env" if missing else "; ".join(found))
    if c.get("file"):
        f = (Path(root) / str(c["file"])).resolve()
        ok = f.is_relative_to(Path(root).resolve()) and f.exists()
        return ok, f'{c["file"]} {"exists" if ok else "is missing"}'
    return None, ""


# ------------------------------------------------------------------ acting

def settle(root: Path, agent_id: str, items: list, answers: dict | None = None, env: set[str] | None = None,
           now: str | None = None) -> tuple[list, list]:
    """Apply the owner's answers to one agent's needs items.
    Returns (items to keep, acted records). Kept items get `answer` attached when she wrote something.
    Broken items (not a dict / no id) are kept as they are: this function never loses an ask."""
    answers = load(root) if answers is None else answers
    now = now or _now()
    keep, acted = [], []
    for it in items if isinstance(items, list) else []:
        if not isinstance(it, dict) or not isinstance(it.get("id"), str):
            keep.append(it)
            continue
        r = answers["latest"].get(it["id"])
        ra = it.get("raised_at")              # AK-67: a recurring card raised again ignores older answers
        if r and isinstance(ra, str) and str(r.get("at") or "") < ra:
            r = None
        v = verdict(r)
        if v is None:
            keep.append(it)
            continue
        rec = {"need_id": it["id"], "agent": agent_id, "what": it.get("what"), "answer_at": r.get("at"),
               "answer": str(r.get("text") or "")[:300], "verdict": v, "acted_at": now, "ticket": it.get("ticket")}
        if v in ("done", "no"):
            met, what = check_fact(root, it, env) if v == "done" else (None, "")
            if met is False:
                keep.append({**it, "answer": {"at": r.get("at"), "verdict": "unconfirmed", "text": rec["answer"],
                                              "note": f"the owner answered done, but {what}"}})
                acted.append({**rec, "verdict": "unconfirmed", "note": what})
                continue
            acted.append({**rec, "verdict": "confirmed" if met else v, **({"note": what} if met else {})})
            continue                                   # resolved: dropped from the needs file
        keep.append({**it, "answer": {"at": r.get("at"), "verdict": v, "text": rec["answer"]}})
        acted.append(rec)
    return keep, acted


def record(root: Path, acted: list, by: str | None = None) -> int:
    """Add acted records to data/answers/acted.json once each (key: need_id + answer time). Returns new count.
    Each record is also the asker's receipt (AK-87): `acted_at` is when it was received and `by` who read it,
    the asking agent itself unless another step (the Desk Lead, the lead session's relay) delivered it."""
    if not acted:
        return 0
    p = Path(root) / LEDGER
    led, err = _read_json(p)
    if not isinstance(led, dict) or not isinstance(led.get("acted"), dict):
        led = {"acted": {}}
    n = 0
    for a in acted:
        k = f'{a["need_id"]}@{a.get("answer_at")}'
        old = led["acted"].get(k)
        if old and old.get("verdict") == a.get("verdict"):
            continue
        a = {**a, "by": a.get("by") or by or a.get("agent")}
        if old and old.get("acted_at"):          # the first receipt time stays; a later verdict only updates it
            a = {**a, "received_at": old.get("received_at") or old["acted_at"]}
        led["acted"][k] = a
        n += 1
    if n:
        led["updated"] = _now()
        _write_atomic(p, led)
    return n


def summary(root: Path, agent_id: str) -> dict:
    """What an agent puts in its state: how many of the owner's answers it has acted on, and the latest few."""
    led, _ = _read_json(Path(root) / LEDGER)
    rows = [a for a in ((led or {}).get("acted") or {}).values() if isinstance(a, dict) and a.get("agent") == agent_id] \
        if isinstance(led, dict) else []
    rows.sort(key=lambda a: str(a.get("acted_at") or ""), reverse=True)
    return {"acted_on": len(rows),
            "latest": [{k: a.get(k) for k in ("need_id", "verdict", "answer_at", "acted_at")} for a in rows[:5]]}


def latest_acted(root: Path, need_id: str) -> dict | None:
    led, _ = _read_json(Path(root) / LEDGER)
    rows = [a for a in ((led or {}).get("acted") or {}).values()
            if isinstance(a, dict) and a.get("need_id") == need_id] if isinstance(led, dict) else []
    return max(rows, key=lambda a: str(a.get("answer_at") or ""), default=None)


def apply_to_files(root: Path, agent_id: str, answers: dict | None = None, now: str | None = None,
                   dry: bool = False, by: str | None = None) -> dict:
    """Settle one agent's needs file in place and note the result in its state file's `answers` block.
    Only the needs list and the `answers` key are touched; the agent's own text is left to the agent."""
    root = Path(root)
    np_ = root / "data" / "needs" / f"{agent_id}.json"
    items, err = _read_json(np_)
    if err or not isinstance(items, list):
        return {"agent": agent_id, "error": err or "not a list", "acted": []}
    # AK-87: a card a build/ticket session asked is answered by that session (relayed by the lead session),
    # never quietly closed by the Desk Lead on its behalf, so "received" on the card stays true.
    mine = [x for x in items if not (isinstance(x, dict) and asker(x, agent_id)["kind"] == "session")]
    held = [x for x in items if x not in mine]
    keep, acted = settle(root, agent_id, mine, answers, now=now)
    keep = keep + held
    changed = json.dumps(keep, sort_keys=True) != json.dumps(items, sort_keys=True)
    if not dry:
        if changed:
            _write_atomic(np_, keep)
        record(root, acted, by=by)
        sp = root / "data" / "state" / f"{agent_id}.json"
        st, serr = _read_json(sp)
        if isinstance(st, dict) and acted:
            st["answers"] = summary(root, agent_id)
            _write_atomic(sp, st)
    return {"agent": agent_id, "acted": acted, "changed": changed, "open": len(keep)}


def deliver_all(root: Path, dry: bool = False, now: str | None = None) -> dict:
    """The Desk Lead step: every agent's needs file gets its answers. Reports orphans and bad lines."""
    root = Path(root)
    answers = load(root)
    listed, per_agent, errors = set(), [], {}
    nd = root / "data" / "needs"
    for p in sorted(nd.glob("*.json")) if nd.is_dir() else []:
        data, err = _read_json(p)
        if isinstance(data, list):
            listed |= {x["id"] for x in data if isinstance(x, dict) and isinstance(x.get("id"), str)}
        r = apply_to_files(root, p.stem, answers, now=now, dry=dry, by="g0_desk_lead")
        if r.get("error"):
            errors[p.stem] = r["error"]
        elif r["acted"]:
            per_agent.append(r)
    led, _ = _read_json(root / LEDGER)
    done_before = {a.get("need_id") for a in ((led or {}).get("acted") or {}).values()
                   if isinstance(a, dict)} if isinstance(led, dict) else set()
    orphans = sorted(k for k, r in answers["latest"].items()
                     if k not in listed and k not in done_before and not k.startswith("dashboard-"))
    return {"agents": per_agent, "acted": sum(len(r["acted"]) for r in per_agent),
            "resolved": sum(1 for r in per_agent for a in r["acted"] if a["verdict"] in ("done", "no", "confirmed")),
            "orphans": orphans, "bad_lines": answers["bad"], "error": answers["error"], "unreadable": errors}


# ------------------------------------------------------------------ AK-87: who asked, receipt, trail, session relay

SESSION_AGENTS = {"g0_lead_session"}              # needs files written by build/ticket sessions, not by a script
JOB_AGENTS = {"g0_run_monitor"}                   # the dashboard's own checks (a scheduled job, not an agent)
SESSION_ID_RE = re.compile(r"^local_[0-9a-f-]{8,}$")
NOT_PICKED_UP_H = 24
CLOSED_VERDICTS = ("done", "confirmed", "no")
GUARD = ("This answer is NOT permission to spend money, post anything public, accept terms or change an "
         "account unless the owner says so explicitly in chat. Never type or store a password.")


def asker(item: dict, agent_id: str) -> dict:
    """Who asked: {'kind': 'agent'|'job'|'session', 'id', 'session', 'ticket'}.
    A card is a session's when it names one ("session": "local_...") or sits in a session needs file."""
    it = item if isinstance(item, dict) else {}
    sid = str(it.get("session") or "")
    ticket = str(it.get("ticket") or "")
    if SESSION_ID_RE.match(sid) or agent_id in SESSION_AGENTS:
        return {"kind": "session", "id": agent_id, "session": sid if SESSION_ID_RE.match(sid) else "", "ticket": ticket}
    if agent_id in JOB_AGENTS:
        return {"kind": "job", "id": agent_id, "session": "", "ticket": ticket}
    return {"kind": "agent", "id": agent_id, "session": "", "ticket": ticket}


def ledger_rows(root: Path) -> dict:
    """'need_id@answer_at' -> acted/receipt record ({} when the ledger is missing or damaged)."""
    led, _ = _read_json(Path(root) / LEDGER)
    rows = led.get("acted") if isinstance(led, dict) else None
    return {k: v for k, v in rows.items() if isinstance(v, dict)} if isinstance(rows, dict) else {}


def _ts(x) -> dt.datetime | None:
    try:
        t = dt.datetime.fromisoformat(str(x).replace("Z", "+00:00"))
        return t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)
    except (TypeError, ValueError):
        return None


def trail(reply: dict | None, receipt: dict | None, listed: bool, now: dt.datetime, kind: str = "agent") -> dict:
    """The card's status trail: sent -> received -> acted on / done.
    {'stage': 'none'|'sent'|'received'|'acted'|'done'|'gone', 'sent_at', 'received_at', 'by', 'verdict', 'late'}.
    `listed`: the asker still lists the card. `late`: sent over NOT_PICKED_UP_H hours ago and never received.
    `kind` 'job': the dashboard's own check, which reads replies.jsonl itself on every page load.
    'gone': the card was removed but nobody recorded reading the answer (shown as such, never as done)."""
    if not reply:
        return {"stage": "none", "late": False}
    out = {"stage": "sent", "sent_at": reply.get("at"), "late": False, "verdict": None, "received_at": None,
           "by": None, "auto": reply.get("by") == "needs_checks"}
    if not receipt and kind == "job":
        receipt = {"by": "dashboard", "acted_at": reply.get("at"), "verdict": verdict(reply)}
    if receipt:
        # records from before AK-87 have no `by`: who read it is unknown (often the Desk Lead), so no name is claimed
        out.update(stage="received", received_at=receipt.get("received_at") or receipt.get("acted_at"),
                   by=receipt.get("by"), agent=receipt.get("agent"), verdict=receipt.get("verdict"))
        if receipt.get("verdict") in CLOSED_VERDICTS:
            out["stage"] = "done"
        elif not listed:
            out["stage"] = "acted"
    elif not listed and out["auto"]:
        out["stage"] = "done"                       # closed by its own check: nobody has to pick it up
    elif not listed:
        out["stage"] = "gone"
    else:
        t = _ts(reply.get("at"))
        out["late"] = bool(t and (now - t).total_seconds() > NOT_PICKED_UP_H * 3600)
    return out


def session_cards(root: Path) -> list[tuple[str, dict]]:
    """(agent_id, item) for every open card a session asked."""
    out = []
    nd = Path(root) / "data" / "needs"
    for p in sorted(nd.glob("*.json")) if nd.is_dir() else []:
        data, _ = _read_json(p)
        for x in data if isinstance(data, list) else []:
            if isinstance(x, dict) and isinstance(x.get("id"), str) and asker(x, p.stem)["kind"] == "session":
                out.append((p.stem, x))
    return out


def _safe_text(text: str) -> str:
    """Never relay anything shaped like a credential (same rule as the dashboard's Send guard)."""
    try:
        if str(ROOT / "tools") not in sys.path:
            sys.path.insert(0, str(ROOT / "tools"))
        from dashboard import looks_like_secret     # noqa: E402
    except Exception:
        def looks_like_secret(t: str) -> bool:
            return bool(re.search(r"[A-Za-z0-9+/_=-]{32,}|(pass(word)?|token|secret|api[ _-]?key)\s*[:=]", t, re.I))
    return "(hidden: it looked like a password or key)" if looks_like_secret(text) else text


def session_pending(root: Path) -> list[dict]:
    """Answers waiting for a session, oldest first: what the lead session relays with send_message."""
    answers, led, out = load(root), ledger_rows(root), []
    for agent_id, it in session_cards(root):
        r = answers["latest"].get(it["id"])
        ra = it.get("raised_at")
        if not r or (isinstance(ra, str) and str(r.get("at") or "") < ra) or verdict(r) is None:
            continue
        if f'{it["id"]}@{r.get("at")}' in led:
            continue
        a, v = asker(it, agent_id), verdict(r)
        text = _safe_text(str(r.get("text") or ""))
        msg = (f'the owner answered your dashboard card "{it.get("what")}" ({it["id"]}, {a["ticket"] or "no ticket"}) '
               f'at {r.get("at")}: ' + (f'"{text}"' if text else "(no words)")
               + (" and pressed Done, so the ask is closed." if v in CLOSED_VERDICTS else ".") + f" {GUARD}")
        out.append({"need_id": it["id"], "agent": agent_id, "session": a["session"], "ticket": a["ticket"],
                    "answer_at": r.get("at"), "verdict": v, "message": msg})
    return sorted(out, key=lambda x: str(x["answer_at"]))


def ack(root: Path, need_id: str, answer_at: str, by: str, how: str = "relayed by the lead session",
        now: str | None = None) -> dict:
    """A session (or the lead relaying to it) records that it received an answer. A closing answer also
    drops the card from its needs file, so Done closes it everywhere. Unknown card or answer -> error, no write."""
    if not str(by or "").strip():
        return {"ok": False, "error": "say who received it (--by)"}
    answers = load(root)
    r = next((x for x in reversed(answers["rows"]) if x.get("need_id") == need_id and str(x.get("at")) == answer_at), None)
    if r is None:
        return {"ok": False, "error": f"no answer to {need_id} at {answer_at}"}
    hit = next(((a, it) for a, it in session_cards(root) if it["id"] == need_id), None)
    if hit is None:
        return {"ok": False, "error": f"{need_id} is not an open session card"}
    agent_id, it = hit
    keep, acted = settle(root, agent_id, [it], {"latest": {need_id: r}, "rows": [r], "bad": 0, "error": None}, now=now)
    for a in acted:
        a.update(by=str(by).strip()[:80], how=str(how)[:120])
    n = record(root, acted)
    if not keep:                                    # closed: off the session's needs file now
        np_ = Path(root) / "data" / "needs" / f"{agent_id}.json"
        items, _ = _read_json(np_)
        if isinstance(items, list):
            _write_atomic(np_, [x for x in items if not (isinstance(x, dict) and x.get("id") == need_id)])
    return {"ok": True, "recorded": n, "closed": not keep, "verdict": acted[0]["verdict"] if acted else None}


def _cli(argv: list[str]) -> int:
    """`sessions [--json]`: answers waiting for build/ticket sessions. `ack NEED_ID ANSWER_AT --by WHO`."""
    import argparse
    ap = argparse.ArgumentParser(prog="owner_answers.py")
    ap.add_argument("cmd", choices=["sessions", "ack"])
    ap.add_argument("need_id", nargs="?")
    ap.add_argument("answer_at", nargs="?")
    ap.add_argument("--by", default="")
    ap.add_argument("--how", default="relayed by the lead session")
    ap.add_argument("--root", default=str(ROOT))
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    root = Path(a.root)
    if a.cmd == "sessions":
        rows = session_pending(root)
        if a.json:
            print(json.dumps(rows, indent=1, ensure_ascii=False))
        else:
            for x in rows:
                print(f'{x["session"] or "(lead session)"}  {x["need_id"]}  {x["answer_at"]}\n  {x["message"]}')
            if not rows:
                print("No answers waiting for a session.")
        return 0
    if not (a.need_id and a.answer_at):
        print("usage: ack NEED_ID ANSWER_AT --by <session id or name>")
        return 2
    res = ack(root, a.need_id, a.answer_at, a.by, a.how)
    print(json.dumps(res))
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] in ("sessions", "ack"):
        sys.exit(_cli(sys.argv[1:]))
    rep = deliver_all(Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT, dry=True)
    for r in rep["agents"]:
        for a in r["acted"]:
            print(f'{r["agent"]:24} {a["verdict"]:12} {a["need_id"]}')
    print(f'{rep["acted"]} answer(s) to act on, {len(rep["orphans"])} orphan(s), {rep["bad_lines"]} bad line(s)')
