"""Money view for the dashboard (Today's "Money" box and the Cost page's usage block). Stdlib only, never raises.

Every number comes from data/spend/ledger.json (what was bought, when it renews) or a live meter (Canopy's paid
lookups in data/archive.db, fal.ai use in data/g6/ai_video_spend.jsonl). Nothing is typed in by hand: Canopy's
price per lookup and monthly cap can be set on the ledger item (`unit_price`, `monthly_cap`); the defaults below are
the rates the owner agreed on 15 Nov 2026 (US$0.01 a paid lookup, hard cap US$5 a month).
"""
from __future__ import annotations

import datetime as dt
import json
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "agents"))
try:
    import g0_spend_tracker as st
except Exception:          # the dashboard must still render without it
    st = None

CANOPY_UNIT_USD = 0.01
CANOPY_CAP_USD = 5.0
RECENT_DAYS = 60


def _num(x, default=0.0) -> float:
    return float(x) if isinstance(x, (int, float)) and not isinstance(x, bool) else default


def _date(s) -> dt.date | None:
    try:
        return dt.date.fromisoformat(str(s)[:10])
    except ValueError:
        return None


def canopy_months(root: Path) -> tuple[dict | None, str]:
    """{'2026-12': paid lookups} from the request log, or (None, why). A missing table is 'unknown', never 0."""
    p = root / "data" / "archive.db"
    try:
        con = sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True, timeout=3)
        try:
            rows = con.execute("SELECT substr(at,1,7), COUNT(*) FROM canopy_requests WHERE paid=1 GROUP BY 1").fetchall()
        finally:
            con.close()
        return {m: int(n) for m, n in rows if m}, ""
    except (sqlite3.Error, OSError) as ex:
        return None, f"request log unreadable ({type(ex).__name__})"


def fal_used_usd(root: Path) -> float | None:
    p = root / "data" / "g6" / "ai_video_spend.jsonl"
    try:
        lines = p.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    tot = 0.0
    for ln in lines:
        try:
            d = json.loads(ln)
        except ValueError:
            continue
        if isinstance(d, dict) and d.get("status") == "submitted":
            tot += _num(d.get("usd"))
    return round(tot, 2)


def _month_key(d: dt.date) -> str:
    return f"{d.year}-{d.month:02d}"


def collect(root: Path, today: dt.date | None = None) -> dict:
    today = today or dt.date.today()
    out = {"ok": False, "why": "", "recent": [], "next": [], "month": {"label": today.strftime("%B"), "by_cur": {}, "cad": 0.0,
           "accrued": []}, "usage": []}
    if st is None:
        out["why"] = "the spend tracker code can't be loaded"
        return out
    led, err = st.load_ledger(str(root))
    if err or led is None:
        out["why"] = err or "ledger unreadable"
        return out
    out["ok"] = True
    fx = led["fx_to_cad"]
    cm, cwhy = canopy_months(root)
    mkey = _month_key(today)
    by_cur: dict[str, float] = {}
    cad_total = 0.0

    def add_month(amount: float, cur: str, cad_amt: float):
        nonlocal cad_total
        by_cur[cur] = round(by_cur.get(cur, 0) + amount, 2)
        cad_total += cad_amt

    def to_cad(amount: float, cur: str) -> float:
        return amount * _num(fx.get(cur), 1.0 if cur == "CAD" else 0.0)

    for it in led["items"]:
        if not isinstance(it, dict) or it.get("status") == "cancelled" or not it.get("name"):
            continue
        name, cur = str(it["name"]), str(it.get("currency") or "CAD")
        period = str(it.get("period") or "")
        amt = _num(it.get("amount"))
        vendor = str(it.get("vendor") or "").lower()
        notes = str(it.get("notes") or "").lower()
        bought = _date(it.get("purchased"))
        usage_based = vendor == "canopy" and period == "monthly" or "usage-based" in notes
        if period == "free":
            continue
        # ---- usage-based items: real amounts from a live meter
        if usage_based and vendor == "canopy":
            unit, cap = _num(it.get("unit_price"), CANOPY_UNIT_USD), _num(it.get("monthly_cap"), CANOPY_CAP_USD)
            u = {"name": name, "currency": "USD", "unit": unit, "cap": cap, "months": [], "why": cwhy}
            if cm is not None:
                for m in sorted(cm)[-6:]:
                    u["months"].append({"month": m, "n": cm[m], "usd": round(min(cm[m] * unit, cap), 2)})
            out["usage"].append(u)
            nxt = None
            if it.get("next_renewal") and _date(it["next_renewal"]):
                nxt, _ = st.effective_renewal(it, today)
            bday = (_date(it.get("next_renewal")) or _date(it.get("purchased")) or today.replace(day=1)).day
            if cm is not None:
                for mm in u["months"]:                       # a finished month is billed on the next billing day
                    y, mo = int(mm["month"][:4]), int(mm["month"][5:])
                    if mm["month"] >= mkey:
                        continue
                    when = st.add_months(dt.date(y, mo, 1), 1).replace(day=1)
                    when = when.replace(day=min(bday, 28))
                    if mm["usd"] > 0 and 0 <= (today - when).days <= RECENT_DAYS:
                        out["recent"].append({"date": when, "name": f"{name} · {mm['month']} usage", "amount": mm["usd"],
                                              "currency": "USD", "kind": "usage"})
                cur_m = next((x for x in u["months"] if x["month"] == mkey), None)
                so_far = cur_m["usd"] if cur_m else 0.0
                add_month(so_far, "USD", to_cad(so_far, "USD"))
                out["month"]["accrued"].append({"name": name, "amount": so_far, "currency": "USD", "cap": cap})
                if nxt:
                    out["next"].append({"date": nxt, "name": name, "amount": so_far, "currency": "USD", "kind": "usage",
                                        "cap": cap, "known": True})
            elif nxt:
                out["next"].append({"date": nxt, "name": name, "amount": None, "currency": "USD", "kind": "usage", "known": False})
            continue
        if vendor == "fal.ai":
            used = fal_used_usd(root)
            out["usage"].append({"name": name, "currency": cur, "prepaid": amt, "used": used, "why": "" if used is not None else "use log unreadable"})
        # ---- ordinary charges from the ledger
        if amt > 0 and bought:
            if 0 <= (today - bought).days <= RECENT_DAYS:
                out["recent"].append({"date": bought, "name": name, "amount": amt, "currency": cur, "kind": "paid"})
            if _month_key(bought) == mkey and bought <= today:
                add_month(amt, cur, st.cad(it, fx)[0] if st else to_cad(amt, cur))
        if period in ("monthly", "yearly") and it.get("next_renewal") and _date(it.get("next_renewal")):
            try:
                nxt, passed = st.effective_renewal(it, today)
            except Exception:
                continue
            for pd_ in passed:                               # a renewal that fell earlier this month is already charged
                if amt > 0 and _month_key(pd_) == mkey:
                    add_month(amt, cur, st.cad(it, fx)[0])
                if amt > 0 and 0 <= (today - pd_).days <= RECENT_DAYS:
                    out["recent"].append({"date": pd_, "name": f"{name} (renewal)", "amount": amt, "currency": cur, "kind": "paid"})
            out["next"].append({"date": nxt, "name": name, "amount": amt if amt > 0 else None, "currency": cur,
                                "kind": "paid", "known": amt > 0})
    out["recent"].sort(key=lambda x: x["date"], reverse=True)
    out["next"].sort(key=lambda x: x["date"])
    out["month"]["by_cur"] = by_cur
    out["month"]["cad"] = round(cad_total, 2)
    return out
