"""G0 Spend Tracker (AK-65): every paid item and subscription, and a reminder before each one renews.

the owner's rule (2026-11-12): every paid item is tracked and she is reminded before it renews,
without having to ask. The ledger is `data/spend/ledger.json` (one entry per service, free ones
included at $0). Field model copied from Wallos (name, price, currency, cycle, next payment,
"notify N days before", URL, notes, inactive) and the renewal roll-forward from hledger's periodic
rules (`~ yearly from 2026-11-12`). See docs/research/g0_spend_tracker.md.

Daily run (scheduled task "KDP Spend Tracker"):
  * writes data/state/g0_spend_tracker.json: monthly and yearly totals in CAD, next renewals;
  * writes data/needs/g0_spend_tracker.json: a "renew or cancel?" card 30 days and 7 days before
    each renewal, and at once for any paid item whose auto-renew is unknown;
  * answered cards are dropped through owner_answers.settle (card ids carry the renewal date, so
    next year's renewal gets a fresh card);
  * optional: a Gmail *draft* reminder in the business inbox 7 days before a renewal. Never sent.

Recording a spend (any session or agent, one command):
  python tools/agents/g0_spend_tracker.py add --name "..." --vendor "..." --account "..." \
      --amount 18.44 --currency CAD --period yearly --purchased 2026-11-12 --auto-renew check \
      --manage-url "..." --reason "..." --ticket AK-8
  python tools/agents/g0_spend_tracker.py set <id> auto_renew on      # change one field
  python tools/agents/g0_spend_tracker.py list                        # what's tracked

Stdlib only. Reads no secrets except, for the optional draft, the Gmail keys the Email Agent uses.
"""
from __future__ import annotations

import argparse
import calendar
import datetime as dt
import json
import os
import re
import sys
import tempfile

AGENTS_DIR = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(AGENTS_DIR))
if AGENTS_DIR not in sys.path:
    sys.path.insert(0, AGENTS_DIR)
import owner_answers as fa  # noqa: E402

AGENT_ID = "g0_spend_tracker"
NAME = "Spend Tracker"
TICKET = "AK-65"
LEDGER_REL = os.path.join("data", "spend", "ledger.json")
DRAFTS_REL = os.path.join("data", "spend", "drafts.json")
PERIODS = ("monthly", "yearly", "one-time", "free")
STATUSES = ("active", "cancelled")
WARN_DAYS = (30, 7)
MAILBOX = "brand@example.com"
ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,60}$")
CUR_RE = re.compile(r"^[A-Z]{3}$")


# ------------------------------------------------------------------ small helpers
def _today() -> dt.date:
    return dt.date.today()


def _now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _date(s) -> dt.date | None:
    if not isinstance(s, str):
        return None
    try:
        return dt.date.fromisoformat(s)
    except ValueError:
        return None


def _write_json(path: str, obj) -> None:
    d = os.path.dirname(os.path.abspath(path))
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            json.dump(obj, f, indent=2, ensure_ascii=False)
            f.write("\n")
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.remove(tmp)
        raise


def _read_json(path: str):
    """(obj, error) - error is None, 'missing' or a short reason."""
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f), None
    except FileNotFoundError:
        return None, "missing"
    except (OSError, ValueError) as e:
        return None, f"{type(e).__name__}: {str(e)[:120]}"


def add_months(d: dt.date, n: int) -> dt.date:
    m = d.month - 1 + n
    y, m = d.year + m // 12, m % 12 + 1
    return dt.date(y, m, min(d.day, calendar.monthrange(y, m)[1]))


def step(d: dt.date, period: str) -> dt.date:
    return add_months(d, 12 if period == "yearly" else 1)


def money(x: float) -> str:
    return f"CA${x:,.2f}"


def nice(d: dt.date) -> str:
    return f"{d.day} {d.strftime('%b %Y')}"


# ------------------------------------------------------------------ ledger
def empty_ledger() -> dict:
    return {"version": 1, "home_currency": "CAD", "fx_to_cad": {"CAD": 1.0},
            "fx_note": "Approximate rates, used only when an entry has no amount_cad", "items": []}


def validate_item(it, fx: dict) -> list[str]:
    """Problems with one entry ([] = fine). Deliberately strict: a wrong entry must not look right."""
    if not isinstance(it, dict):
        return ["entry is not an object"]
    p = []
    if not isinstance(it.get("id"), str) or not ID_RE.match(it["id"]):
        p.append("id missing or not lower-case-with-dashes")
    for k in ("name", "vendor"):
        if not isinstance(it.get(k), str) or not it[k].strip():
            p.append(f"{k} missing")
    period = it.get("period")
    if period not in PERIODS:
        p.append(f"period must be one of {', '.join(PERIODS)}")
    if it.get("status", "active") not in STATUSES:
        p.append("status must be active or cancelled")
    amt = it.get("amount")
    if not isinstance(amt, (int, float)) or isinstance(amt, bool) or amt < 0:
        p.append("amount missing or negative")
    cur = it.get("currency")
    if not isinstance(cur, str) or not CUR_RE.match(cur):
        p.append("currency missing (use a 3-letter code such as CAD or USD)")
    elif "amount_cad" not in it and cur not in fx:
        p.append(f"no amount_cad and no exchange rate for {cur}")
    if "amount_cad" in it and (not isinstance(it["amount_cad"], (int, float)) or it["amount_cad"] < 0):
        p.append("amount_cad is not a number")
    if it.get("purchased") is not None and _date(it.get("purchased")) is None:
        p.append("purchased is not a YYYY-MM-DD date")
    if period in ("monthly", "yearly"):
        if _date(it.get("next_renewal")) is None:
            p.append("next_renewal missing or not a YYYY-MM-DD date")
        if isinstance(amt, (int, float)) and amt > 0 and it.get("auto_renew") not in (True, False, "check", None):
            p.append("auto_renew must be true, false or \"check\"")
    if period == "free" and isinstance(amt, (int, float)) and amt > 0:
        p.append("a free item can't have an amount")
    return p


def cad(it: dict, fx: dict) -> tuple[float, bool]:
    """(amount in CAD, approximate?)."""
    if isinstance(it.get("amount_cad"), (int, float)):
        return float(it["amount_cad"]), False
    if it.get("currency") == "CAD":
        return float(it["amount"]), False
    return round(float(it["amount"]) * float(fx[it["currency"]]), 2), True


def load_ledger(root: str) -> tuple[dict | None, str | None]:
    led, err = _read_json(os.path.join(root, LEDGER_REL))
    if err:
        return None, "ledger file is missing" if err == "missing" else f"ledger can't be read ({err})"
    if not isinstance(led, dict) or not isinstance(led.get("items"), list):
        return None, "ledger is not an object with an items list"
    fx = led.get("fx_to_cad")
    if not isinstance(fx, dict) or not all(isinstance(v, (int, float)) for v in fx.values()):
        return None, "fx_to_cad is not a table of numbers"
    return led, None


# ------------------------------------------------------------------ the daily run
def effective_renewal(it: dict, today: dt.date) -> tuple[dt.date, list[dt.date]]:
    """(next renewal on or after today, renewal dates already passed). hledger-style roll-forward."""
    d, passed = _date(it["next_renewal"]), []
    while d < today and len(passed) < 120:
        passed.append(d)
        d = step(d, it["period"])
    return d, passed


def _card(item_id: str, suffix: str, **kw) -> dict:
    base = {"id": f"{AGENT_ID}-{item_id}-{suffix}", "blocks": [AGENT_ID], "ticket": kw.pop("ticket", TICKET),
            "task": "spending"}
    base.update(kw)
    return base


def where_of(it: dict) -> str:
    url = it.get("manage_url") or it["vendor"]
    acct = it.get("account")
    return f"{url} (log in as {acct})" if acct else url


def plan(led: dict, today: dt.date, answers: dict | None = None) -> dict:
    """Pure: ledger + date -> {needs, rows, problems, totals}. No files touched."""
    fx = led["fx_to_cad"]
    needs, rows, problems = [], [], []
    yearly = one_time_year = 0.0
    approx = False
    latest = (answers or {}).get("latest", {})
    for n, it in enumerate(led["items"]):
        errs = validate_item(it, fx)
        if errs:
            label = it.get("id") or it.get("name") if isinstance(it, dict) else f"entry {n + 1}"
            problems.append({"entry": label or f"entry {n + 1}", "problems": errs})
            continue
        status = it.get("status", "active")
        amount, is_approx = cad(it, fx)
        row = {"id": it["id"], "name": it["name"], "vendor": it["vendor"], "period": it["period"],
               "amount_cad": amount, "status": status, "auto_renew": it.get("auto_renew"),
               "verified": it.get("verified", True), "ticket": it.get("ticket")}
        rows.append(row)
        if status != "active":
            continue
        tk = it.get("ticket") or TICKET
        if it["period"] == "one-time" and (_date(it.get("purchased")) or today).year == today.year:
            one_time_year += amount
        for td in it.get("todo") or []:
            if isinstance(td, dict) and td.get("id") and td.get("what") and not td.get("done"):
                needs.append(_card(it["id"], f"todo-{td['id']}", what=td["what"], where=td.get("where") or where_of(it),
                                   why=td.get("why") or f"Keeps {it['name']} working", when="before the due date",
                                   effort=td.get("effort", "5 min"), kind="account", ticket=tk,
                                   **({"due": td["due"]} if _date(td.get("due")) else {})))
        if it["period"] not in ("monthly", "yearly"):
            continue
        approx |= is_approx
        yearly += amount * (12 if it["period"] == "monthly" else 1)
        if amount <= 0:
            continue                                    # free tiers never need a renewal card
        nxt, passed = effective_renewal(it, today)
        row["next_renewal"] = nxt.isoformat()
        days = (nxt - today).days
        row["days_left"] = days
        ar = it.get("auto_renew")
        price = money(amount) + (" (approx.)" if is_approx else "")
        if ar not in (True, False):
            needs.append(_card(it["id"], "autorenew", what=f"Check whether auto-renew is on for {it['name']}",
                               where=where_of(it), kind="info", effort="2 min", ticket=tk,
                               why=f"It renews {nice(nxt)} for about {price}. Knowing stops a surprise charge or a lapse",
                               when="this week"))
        if passed:
            last = passed[-1]
            if ar is True:
                needs.append(_card(it["id"], f"charged-{last.isoformat()}",
                                   what=f"Check that {it['vendor']} charged about {price} for {it['name']} on {nice(last)}",
                                   where=where_of(it), kind="money", effort="2 min", ticket=tk,
                                   why="Auto-renew was on, so it should have renewed. Then update the ledger date",
                                   when="this week"))
            else:
                needs.append(_card(it["id"], f"lapsed-{last.isoformat()}",
                                   what=f"{it['name']} was due to renew on {nice(last)}: did it lapse?",
                                   where=where_of(it), kind="decision", effort="5 min", ticket=tk, due=today.isoformat(),
                                   why="Auto-renew wasn't confirmed on. Renew it, or say it can be marked cancelled",
                                   when="today"))
        window = next((w for w in sorted(WARN_DAYS) if 0 <= days <= w), None)
        if window is not None:
            rid = f"renew-{nxt.isoformat()}-{window}"
            card = _card(it["id"], rid, what=f"Renew or cancel {it['name']}? It renews {nice(nxt)} for about {price}",
                         where=where_of(it), kind="money", effort="2 min", ticket=tk, due=nxt.isoformat(),
                         why=it.get("reason") or "A paid item is about to renew",
                         when=f"before {nice(nxt)}")
            card["how"] = ("Done = keep it" + (" (it renews by itself)" if ar is True else ", and renew it")
                           + ". No = cancel it: turn off auto-renew there")
            needs.append(card)
            if fa.verdict(latest.get(card["id"])) == "no":
                needs.append(_card(it["id"], f"cancel-{nxt.isoformat()}",
                                   what=f"Turn off auto-renew for {it['name']} (you said cancel)",
                                   where=where_of(it), kind="account", effort="3 min", ticket=tk,
                                   due=nxt.isoformat(), why=f"Otherwise it charges about {price} on {nice(nxt)}",
                                   when=f"before {nice(nxt)}"))
    upcoming = sorted((r for r in rows if r.get("next_renewal")), key=lambda r: r["next_renewal"])
    return {"needs": needs, "rows": rows, "problems": problems, "approx": approx,
            "totals": {"yearly_cad": round(yearly, 2), "monthly_cad": round(yearly / 12, 2),
                       "one_time_cad_this_year": round(one_time_year, 2)},
            "next_renewals": [{k: r[k] for k in ("id", "name", "next_renewal", "days_left", "amount_cad", "auto_renew")}
                              for r in upcoming[:5]]}


# ------------------------------------------------------------------ optional Gmail draft
def draft_reminders(root: str, led: dict, p: dict, today: dt.date, client=None) -> dict:
    """Leave one Gmail draft (never sent) per renewal inside 7 days. Returns {'made': n, 'note': str}."""
    due = [r for r in p["rows"] if r.get("days_left") is not None and 0 <= r["days_left"] <= 7]
    if not due:
        return {"made": 0, "note": "nothing renews within 7 days"}
    if client is None:
        if "GMAIL_REFRESH_TOKEN" not in fa.env_names(root):
            return {"made": 0, "note": "Gmail not connected; the dashboard card is the reminder"}
        try:
            import g6_publishers as P           # imported only when a draft is due: keeps the daily run light
            import g8_email_agent as G
            client = G.GmailClient(P.load_env(os.path.join(root, ".env")))
        except Exception as e:                  # noqa: BLE001 - never let email break the ledger run
            return {"made": 0, "note": f"Gmail unavailable ({type(e).__name__})"}
    import base64
    import email.message
    path = os.path.join(root, DRAFTS_REL)
    log, _ = _read_json(path)
    log = log if isinstance(log, dict) else {}
    made = 0
    for r in due:
        key = f"{r['id']}@{r['next_renewal']}"
        if key in log:
            continue
        em = email.message.EmailMessage()
        em["To"] = MAILBOX
        em["Subject"] = f"Reminder: {r['name']} renews {r['next_renewal']} (about {money(r['amount_cad'])})"
        em.set_content(f"{r['name']} ({r['vendor']}) renews on {r['next_renewal']} for about {money(r['amount_cad'])}.\n"
                       f"Auto-renew: {r['auto_renew']}.\n\nKeep it or cancel it: answer the card on the dashboard.\n"
                       f"This is a draft left by the Spend Tracker. It was not sent.\n")
        raw = base64.urlsafe_b64encode(em.as_bytes()).decode()
        try:
            st, d = client.api("POST", "/drafts", body={"message": {"raw": raw}})
        except Exception as e:                  # noqa: BLE001
            return {"made": made, "note": f"Gmail draft failed ({type(e).__name__})"}
        if st == 200 and isinstance(d, dict) and d.get("id"):
            log[key] = {"draft_id": d["id"], "at": _now_iso()}
            made += 1
    if made:
        _write_json(path, log)
    return {"made": made, "note": f"{made} reminder draft(s) left in {MAILBOX}" if made else "drafts already made"}


# ------------------------------------------------------------------ run + state
def run(root: str = REPO, today: dt.date | None = None, email: bool = True, gmail_client=None) -> dict:
    today = today or _today()
    state_p = os.path.join(root, "data", "state", f"{AGENT_ID}.json")
    needs_p = os.path.join(root, "data", "needs", f"{AGENT_ID}.json")
    state = {"agent_id": AGENT_ID, "name": NAME, "group": "G0", "kind": "code", "status": "LIVE", "ticket": TICKET,
             "last_run": _now_iso(), "inputs": [LEDGER_REL.replace(os.sep, "/"), "data/inbox/replies.jsonl"],
             "outputs": [{"label": "Spend ledger", "path": LEDGER_REL.replace(os.sep, "/"), "kind": "json"}],
             "quality": {"checked_by": "tests/test_g0_spend_tracker.py", "score": None,
                         "note": "amounts are what was entered; unverified entries are flagged"}}
    led, err = load_ledger(root)
    if err:
        # Keep the existing reminder cards: a broken ledger must never silently erase them.
        state.update(last_result="FAILED", honesty="not yet checked", metrics={},
                     reason=f"Can't check renewals: {err}. Reminder cards from the last good run are kept")
        _write_json(state_p, state)
        return state
    answers = fa.load(root)
    p = plan(led, today, answers)
    keep, acted = fa.settle(root, AGENT_ID, p["needs"], answers=answers)
    fa.record(root, acted)
    _write_json(needs_p, keep)
    mail = draft_reminders(root, led, p, today, gmail_client) if email else {"made": 0, "note": "email off"}
    paid = [r for r in p["rows"] if r["amount_cad"] > 0 and r["status"] == "active"]
    unverified = [r["name"] for r in p["rows"] if r["verified"] is not True]
    t = p["totals"]
    nxt = next((r for r in p["next_renewals"] if r["amount_cad"] > 0), None)
    reason = (f"{len(paid)} paid item(s), about {money(t['yearly_cad'])} a year"
              + (f". Next renewal: {nxt['name']} on {nxt['next_renewal']}" if nxt else ""))
    if p["problems"]:
        reason += f". {len(p['problems'])} ledger entr{'y' if len(p['problems']) == 1 else 'ies'} need fixing"
    state.update(
        last_result="FAILED" if p["problems"] else "OK",
        honesty="live" if not unverified and not p["approx"] else "not yet checked",
        reason=reason,
        metrics={"yearly_cad": t["yearly_cad"], "monthly_cad": t["monthly_cad"],
                 "one_time_cad_this_year": t["one_time_cad_this_year"], "paid_items": len(paid),
                 "tracked_items": len(p["rows"]), "unverified_items": len(unverified),
                 "open_reminders": len(keep), "ledger_problems": len(p["problems"]),
                 "email_drafts_made": mail["made"]},
        next_renewals=p["next_renewals"], items=p["rows"], problems=p["problems"], unverified=unverified,
        totals_note="Totals in CAD. Recurring only (yearly + 12 x monthly); one-time spends shown separately"
                    + ("; some amounts converted at approximate rates" if p["approx"] else ""),
        email=mail, answers=fa.summary(root, AGENT_ID))
    _write_json(state_p, state)
    return state


# ------------------------------------------------------------------ CLI: add / set / list
def _slug(s: str) -> str:
    return re.sub(r"-+", "-", re.sub(r"[^a-z0-9]+", "-", s.lower())).strip("-")[:60] or "item"


def add_entry(root: str, entry: dict) -> dict:
    """Validate and append one entry. Raises ValueError with a plain message on bad input."""
    path = os.path.join(root, LEDGER_REL)
    led, err = load_ledger(root)
    if err == "ledger file is missing":
        led = empty_ledger()
    elif err:
        raise ValueError(f"won't write: {err}. Fix {LEDGER_REL} first")
    entry = {k: v for k, v in entry.items() if v is not None}
    entry.setdefault("id", _slug(f"{entry.get('vendor', '')}-{entry.get('name', '')}"))
    entry.setdefault("status", "active")
    if entry.get("period") in ("monthly", "yearly") and "next_renewal" not in entry and _date(entry.get("purchased")):
        entry["next_renewal"] = step(_date(entry["purchased"]), entry["period"]).isoformat()
    entry.setdefault("added", _today().isoformat())
    probs = validate_item(entry, led["fx_to_cad"])
    if probs:
        raise ValueError("; ".join(probs))
    if any(isinstance(i, dict) and i.get("id") == entry["id"] for i in led["items"]):
        raise ValueError(f"an entry with id {entry['id']} already exists: use `set` to change it")
    led["items"].append(entry)
    _write_json(path, led)
    return entry


def set_field(root: str, item_id: str, field: str, value: str) -> dict:
    led, err = load_ledger(root)
    if err:
        raise ValueError(err)
    conv = {"on": True, "true": True, "off": False, "false": False, "check": "check"}
    val = conv.get(value.lower(), value) if field in ("auto_renew", "verified") else value
    if field in ("amount", "amount_cad"):
        val = float(value)
    for it in led["items"]:
        if isinstance(it, dict) and it.get("id") == item_id:
            new = {**it, field: val}
            probs = validate_item(new, led["fx_to_cad"])
            if probs:
                raise ValueError("; ".join(probs))
            it[field] = val
            _write_json(os.path.join(root, LEDGER_REL), led)
            return it
    raise ValueError(f"no entry with id {item_id}")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--root", default=REPO)
    sub = ap.add_subparsers(dest="cmd")
    r = sub.add_parser("run", help="daily check (default)")
    r.add_argument("--no-email", action="store_true")
    r.add_argument("--today", help="YYYY-MM-DD (testing)")
    r.add_argument("--log")
    a = sub.add_parser("add", help="record a spend or a new service")
    for f in ("name", "vendor", "account", "currency", "period", "purchased", "next-renewal", "manage-url",
              "reason", "ticket", "id", "notes"):
        a.add_argument(f"--{f}")
    a.add_argument("--amount", type=float, required=True)
    a.add_argument("--amount-cad", type=float)
    a.add_argument("--auto-renew", choices=["on", "off", "check"])
    a.add_argument("--unverified", action="store_true", help="mark as not yet confirmed")
    s = sub.add_parser("set", help="change one field of an entry")
    s.add_argument("id")
    s.add_argument("field")
    s.add_argument("value")
    sub.add_parser("list")
    ns = ap.parse_args(argv)
    try:
        if ns.cmd == "add":
            e = add_entry(ns.root, {
                "id": ns.id, "name": ns.name, "vendor": ns.vendor, "account": ns.account, "amount": ns.amount,
                "currency": ns.currency.upper() if ns.currency else None, "amount_cad": ns.amount_cad,
                "period": ns.period, "purchased": ns.purchased, "next_renewal": ns.next_renewal,
                "auto_renew": {"on": True, "off": False, "check": "check"}.get(ns.auto_renew),
                "manage_url": ns.manage_url, "reason": ns.reason, "ticket": ns.ticket, "notes": ns.notes,
                "verified": False if ns.unverified else True})
            print(f"Added {e['id']}. Also log it on Jira AK-8. Reminders appear on the next daily run.")
            return 0
        if ns.cmd == "set":
            set_field(ns.root, ns.id, ns.field, ns.value)
            print(f"Updated {ns.id}.{ns.field}")
            return 0
        if ns.cmd == "list":
            led, err = load_ledger(ns.root)
            if err:
                print(err)
                return 1
            for it in led["items"]:
                if isinstance(it, dict):
                    print(f"{it.get('id', '?'):40} {it.get('period', '?'):9} {it.get('amount', '?')} "
                          f"{it.get('currency', '?')}  next={it.get('next_renewal', '-')}  {it.get('status', 'active')}")
            return 0
        today = _date(getattr(ns, "today", None)) if getattr(ns, "today", None) else None
        st = run(ns.root, today=today, email=not getattr(ns, "no_email", False))
        line = f"{st['last_run']} {st['last_result']} {st['reason']}"
        if getattr(ns, "log", None):
            os.makedirs(os.path.dirname(os.path.abspath(ns.log)), exist_ok=True)
            with open(ns.log, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        else:
            print(line)
        return 0 if st["last_result"] == "OK" else 1
    except ValueError as e:
        print(f"Not saved: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
