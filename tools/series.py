#!/usr/bin/env python3
"""Series planning (AK-201 item 5): new books extend a recognisable series where the data supports it.

A series is defined once in config/brand_rules.yaml (`series:`): its KDP Series name, audience, art style,
trim, cover framing and title pattern. This module is the one place agents ask about it:

  fit(candidate)        which series a backlog candidate would join (by audience), and why
  support(root, sid)    the series' evidence: members published, and net units sold (data/archive.db kdp_sales)
  subtitle(sid, hook, designs)   the series subtitle: "<hook> - <series tail with the design count>"
  conform(subtitle, sid, designs) a brief's subtitle brought onto the pattern (the hook is kept)
  check(title, subtitle, concept) plain-words problems when a series book breaks the pattern

"Where the data supports it": fitting a series is a small plus on its own (the format, cover look and listing
pattern are already proven to print and pass review); a series whose books have SOLD is a bigger plus, and only
then may a near-duplicate of our own book go ahead as the series' next book instead of being rejected.

    python tools/series.py [--root PATH]      prints each series, its members and its evidence
"""
from __future__ import annotations

import argparse
import os
import re
import sqlite3
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
import brand_rules as BR  # noqa: E402

FIT_BONUS = 1.05        # fits a series: proven format/cover/listing pattern, less production risk
SOLD_BONUS = 1.15       # the series has sales: read-through from a book buyers already chose
SOLD_MIN_UNITS = 3      # "has sold" = at least this many net units across the series' own ASINs
FOLLOW_UP_MIN_UNITS = 10  # a near-copy of a member book may go ahead only past this (destroyer, 11 Dec)
KIDS = re.compile(r"\b(kids?|children|child|toddlers?|preschool\w*|boys|girls)\b", re.I)


def all_series() -> dict:
    s = BR.get("series") or {}
    return {k: v for k, v in s.items() if isinstance(v, dict) and v.get("name") and v.get("subtitle_tail")}


def get(sid: str | None) -> dict | None:
    return all_series().get(sid or "")


def audience_of(text) -> str:
    if isinstance(text, (list, tuple)):
        text = " ".join(map(str, text))
    return "kids" if KIDS.search(str(text or "")) else "adults"


def series_for(audience: str) -> str | None:
    for sid, s in all_series().items():
        if s.get("audience") == audience:
            return sid
    return None


def member_of(slug: str) -> str | None:
    for sid, s in all_series().items():
        if slug in (s.get("members") or []):
            return sid
    return None


def _norm(s) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(s or "").lower()).strip()


def support(root: str, sid: str) -> dict:
    """{members, published, titles, units, why}. Units are net units from the KDP sales import, matched by the
    members' own ASINs only (a title match could pick up another book's sales). titles = the members' titles,
    normalised, published or not, so a near-duplicate can be checked against THIS series."""
    import json
    s = get(sid) or {}
    members = list(s.get("members") or [])
    published, titles, asins = [], set(), set()
    for m in members:
        for name in ("live.json", "concept.json"):
            try:
                with open(os.path.join(root, "out", m, name), encoding="utf-8") as f:
                    d = json.load(f)
            except (OSError, ValueError):
                continue
            if not isinstance(d, dict):
                continue
            if d.get("title"):
                titles.add(_norm(d["title"]))
            if name == "live.json":
                published.append(m)
                if d.get("asin"):
                    asins.add(str(d["asin"]).strip().upper())
    units = 0
    db = os.path.join(root, "data", "archive.db")
    if os.path.exists(db) and asins:
        try:
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            try:
                for asin, n in con.execute("SELECT asin, net_units FROM kdp_sales"):
                    if asin and str(asin).strip().upper() in asins:
                        units += int(n or 0)
            finally:
                con.close()
        except sqlite3.Error:
            pass
    why = (f"{len(published)} book(s) live in '{s.get('name')}', {units} sold" if published
           else f"no book of '{s.get('name')}' is live yet")
    return {"members": members, "published": published, "titles": sorted(titles), "units": units, "why": why}


def follow_up_ok(sup: dict, dup_case: str) -> bool:
    """A near-duplicate objection may be waived only when the book it copies is a member of THIS series and the
    series has sold at least FOLLOW_UP_MIN_UNITS. dup_case is the Devil's Advocate text ("...our own 'Title'...")."""
    m = re.search(r"our own (['\"])(.+?)\1", str(dup_case or ""))
    return bool(m) and _norm(m.group(2)) in set(sup.get("titles") or []) \
        and int(sup.get("units") or 0) >= FOLLOW_UP_MIN_UNITS


def fit(cand: dict, root: str = ROOT, _support: dict | None = None) -> dict:
    """The series this backlog candidate would join, with the score factor the backlog applies."""
    aud = audience_of([cand.get("keyword"), cand.get("title"), cand.get("audience")])
    sid = series_for(aud)
    if not sid:
        return {"series": None, "factor": 1.0, "why": f"no {aud} series defined in config/brand_rules.yaml"}
    sup = _support if _support is not None else support(root, sid)
    sold = int(sup.get("units") or 0) >= SOLD_MIN_UNITS
    return {"series": sid, "name": get(sid)["name"], "sold": sold, "units": int(sup.get("units") or 0),
            "factor": SOLD_BONUS if sold else FIT_BONUS,
            "why": (f"extends '{get(sid)['name']}' ({sup['why']})")}


def tail(sid: str, designs: int) -> str:
    return get(sid)["subtitle_tail"].format(designs=designs)


def subtitle(sid: str, hook: str, designs: int) -> str:
    return f"{hook.strip()} - {tail(sid, designs)}"


def hook_of(subtitle_text: str) -> str:
    return str(subtitle_text or "").split(" - ")[0].strip()


def usable_hook(subtitle_text: str) -> bool:
    h = hook_of(subtitle_text)
    return bool(h) and not re.search(r"coloring book", h, re.I)


def followed(subtitle_text: str, sid: str | None, designs: int | None) -> bool:
    return bool(get(sid)) and str(subtitle_text or "").endswith(tail(sid, designs or 0))


def conform(subtitle_text: str, sid: str | None, designs: int | None) -> str:
    """Keep the brief's hook (the part before ' - '), replace the rest with the series tail."""
    if not get(sid) or not designs:
        return subtitle_text
    if not usable_hook(subtitle_text):
        return subtitle_text          # the brief wrote its own full subtitle with no hook: kept as written
    return subtitle(sid, hook_of(subtitle_text), designs)


def check(title: str, subtitle_text: str, c: dict) -> list[str]:
    sid = c.get("series_id")
    s = get(sid)
    if not sid:
        return []
    if not s:
        return [f"series {sid!r} is not defined in config/brand_rules.yaml"]
    p = []
    want = tail(sid, c.get("design_count") or 0)
    if not usable_hook(subtitle_text):
        return []        # the writer gave a whole subtitle, no hook: kept (never stall a book); followed() says so
    if not str(subtitle_text or "").endswith(want):
        p.append(f"subtitle does not follow the '{s['name']}' pattern (should end '{want}')")
    if s.get("style") and c.get("style_id") and c["style_id"] != s["style"]:
        p.append(f"art style {c['style_id']} is not the series' {s['style']}")
    return p


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--root", default=ROOT)
    a = ap.parse_args(argv)
    ss = all_series()
    if not ss:
        print("no series defined (config/brand_rules.yaml series:)")
        return 1
    for sid, s in ss.items():
        sup = support(a.root, sid)
        print(f"{sid}: {s['name']} [{s.get('audience')}, {s.get('style')}, {s.get('trim')}] - {sup['why']}")
        print(f"  subtitle pattern: <hook> - {s['subtitle_tail']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
