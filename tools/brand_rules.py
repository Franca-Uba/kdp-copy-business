#!/usr/bin/env python3
"""
One brand rules file for every agent (AK-201): config/brand_rules.yaml.

Agents' checks read their lists and limits from here, so two agents can't disagree about the palette, a banned word
or a platform limit: the file settles it. Use:

    import brand_rules as BR
    BR.hits("health_banned", text)        # -> ["anxiety", ...]  (claims.<name> or banned_hooks.<name>)
    BR.patterns("supply_marks")           # -> list of regex strings
    BR.get("look.ai_look_notes")          # -> "advice"
    BR.palette()                          # -> {"tomato": (229, 72, 56), ...}
    BR.platform_limits()                  # -> {"pinterest": {...}, ...}

If the file is missing, unreadable or fails validation, the built-in copy below is used (the same rules as shipped)
and `BR.source()` says why, so a broken edit never lets copy through unchecked and never crashes an agent.

    python tools/brand_rules.py            # validate the file; exit 1 if it falls back
"""
from __future__ import annotations

import os
import re
import sys

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
PATH = os.path.join(ROOT, "config", "brand_rules.yaml")

_CACHE: dict = {}


def _builtin() -> dict:
    """Minimal copy of the shipped rules: used only when the YAML can't be read. Keep in step with the file
    (tests/test_brand_rules.py checks that the file contains everything here)."""
    return {
        "version": 0,
        "claims": {
            "health_banned": [r"\bcure[sd]?\b", r"\bheal(s|ing|ed)?\b", r"\btreat(s|ment|ing)?\b",
                              r"\btherap(y|ies|eutic|ist)\b", r"\banxiety\b", r"\bdepress(ion|ed)?\b", r"\bptsd\b",
                              r"\badhd\b", r"\bmental[- ]health\b", r"\bclinically\b", r"\bmedical\b", r"\bdiagnos",
                              r"\binsomnia\b", r"\bstress\w*\b", r"\bde-?stress\w*\b", r"\banti[- ]?stress\b",
                              r"\bpanic\b", r"\btrauma\b", r"\bdoctor", r"\bproven\b", r"\bself[- ]care\b",
                              r"\bmindful\w*\b", r"\bmeditat\w*\b", r"\bcalms? (your|the) (mind|nerves)\b",
                              r"\brelieves?\b", r"\brelief\b"],
            "health_near_miss": [r"\bwell[- ]?being\b", r"\bwellness\b", r"\bsoothing\b", r"\bsleep\b",
                                 r"\bmental\b", r"\bworr(y|ies)\b", r"\bburn[- ]?out\b"],
            "unverifiable": [r"\bbest[- ]?sell", r"#\s?1\b", r"\bnumber one\b", r"\baward", r"\bguarantee"],
            "hand_made": [r"\bhand[- ]?drawn\b", r"\bhand[- ]?illustrated\b", r"\bno\s+ai\b", r"\bai[- ]free\b"],
            "competitors": [r"\bcoco\s*wyo\b", r"\bbobbie\s*goods\b"],
            "ip_marks": [r"\bdisney\b", r"\bpixar\b", r"\bmarvel\b", r"\bharry\s*potter\b"],
            "supply_marks": [r"\bcrayola\b", r"\bprismacolor\b", r"\bcopic\b", r"\bsharpie\b"],
        },
        "banned_hooks": {"hard_sell": [r"\bshop now\b", r"\bbuy now\b", r"\blimited time\b", r"\bhurry\b"],
                         "ai_filler": [r"\bunleash\b", r"\bdelve\b", r"\bunlock\b"]},
        "look": {"palette_version": "kc-marker/1", "ai_look_notes": "advice",
                 "palette": {"tomato": [229, 72, 56], "marigold": [247, 171, 32], "butter": [250, 214, 52],
                             "leaf": [92, 176, 72], "sage": [70, 150, 100], "teal": [32, 158, 160],
                             "cornflower": [66, 124, 214], "plum": [140, 82, 178], "berry": [214, 60, 120],
                             "blush": [242, 120, 140], "terracotta": [196, 98, 52], "chestnut": [150, 88, 54]}},
        "art": {},
        "platforms": {"pinterest": {"title": 100, "text": 490, "alt_text": 500, "hashtags": 0},
                      "tiktok": {"text": 2200, "hashtags": 4, "on_screen_text": 60},
                      "instagram": {"text": 2150, "hashtags": 4, "alt_text": 500, "first_line": 125},
                      "youtube_shorts": {"title": 100, "text": 4900, "hashtags": 3}},
        "standing_rules": [],
    }


def validate(d) -> list[str]:
    """Reasons the file can't be trusted ([] = fine). Every pattern must compile; the palette must be RGB triples."""
    if not isinstance(d, dict):
        return ["not a mapping"]
    out = []
    for section in ("claims", "banned_hooks"):
        sec = d.get(section)
        if not isinstance(sec, dict) or not sec:
            out.append(f"{section} missing")
            continue
        for name, pats in sec.items():
            if not isinstance(pats, list) or not all(isinstance(p, str) for p in pats):
                out.append(f"{section}.{name} is not a list of patterns")
                continue
            for p in pats:
                try:
                    re.compile(p)
                except re.error as e:
                    out.append(f"{section}.{name}: bad pattern {p!r} ({e})")
    if not (d.get("claims") or {}).get("health_banned"):
        out.append("claims.health_banned is empty")
    pal = ((d.get("look") or {}).get("palette")) or {}
    if not isinstance(pal, dict) or not pal:
        out.append("look.palette missing")
    else:
        for k, v in pal.items():
            if not (isinstance(v, list) and len(v) == 3 and all(isinstance(c, int) and 0 <= c <= 255 for c in v)):
                out.append(f"look.palette.{k} is not an RGB triple")
    if not isinstance(d.get("platforms"), dict):
        out.append("platforms missing")
    # A misspelt or invented list name would silently check nothing: only the known names are allowed.
    base = _builtin()
    for section in ("claims", "banned_hooks"):
        for name in (d.get(section) or {}) if isinstance(d.get(section), dict) else ():
            if name not in base[section]:
                out.append(f"{section}.{name} is not a known list (known: {', '.join(sorted(base[section]))})")
    return out


def _with_floor(d: dict) -> list[str]:
    """The built-in rules are a floor (destroyer, 11 Dec): the file may ADD patterns and lists, never remove
    them. A list dropped, emptied or cut short gets the built-in patterns back; platform limits fall back key by
    key. Returns what had to be put back, so the CLI and the dashboard can say the file lost rules."""
    base, back = _builtin(), []
    for section in ("claims", "banned_hooks"):
        sec = d.setdefault(section, {})
        for name, pats in base[section].items():
            have = list(sec.get(name) or [])
            miss = [p for p in pats if p not in have]
            if miss:
                back.append(f"{section}.{name}: {len(miss)} built-in pattern(s) put back")
            sec[name] = have + miss
    plats = d.get("platforms") if isinstance(d.get("platforms"), dict) else {}
    for pl, lim in base["platforms"].items():
        got = plats.get(pl) if isinstance(plats.get(pl), dict) else {}
        fixed = {k: (got[k] if isinstance(got.get(k), int) and not isinstance(got.get(k), bool) else v)
                 for k, v in lim.items()}
        if fixed != {k: got.get(k) for k in lim}:
            back.append(f"platforms.{pl}: built-in limit(s) used")
        plats[pl] = {**got, **fixed}
    d["platforms"] = plats
    return back


def load(path: str | None = None, *, fresh: bool = False) -> dict:
    """The rules as a dict, with "_source" saying where they came from. Never raises."""
    path = path or PATH
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        mtime = None
    key = (path, mtime)
    if not fresh and key in _CACHE:
        return _CACHE[key]
    why = None
    data = None
    if mtime is None:
        why = f"{os.path.relpath(path, ROOT)} not found"
    else:
        try:
            import yaml  # PyYAML (requirements.txt)
            with open(path, encoding="utf-8") as fh:
                data = yaml.safe_load(fh)
            bad = validate(data)
            if bad:
                why = "invalid: " + "; ".join(bad[:3])
                data = None
        except Exception as e:  # noqa: BLE001  missing PyYAML, a syntax error: fall back, never crash
            why = f"unreadable ({type(e).__name__}: {str(e)[:120]})"
            data = None
    if data is None:
        data = _builtin()
        data["_source"] = f"built-in rules ({why})"
    else:
        data["_source"] = os.path.relpath(path, ROOT).replace("\\", "/")
        data["_floor"] = _with_floor(data)
    _CACHE.clear()
    _CACHE[key] = data
    return data


def source() -> str:
    return load()["_source"]


def get(dotted: str, default=None):
    cur = load()
    for part in dotted.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return default
        cur = cur[part]
    return cur


def patterns(name: str) -> list[str]:
    """claims.<name> or banned_hooks.<name>; [] for an unknown name."""
    d = load()
    for section in ("claims", "banned_hooks"):
        sec = d.get(section) or {}
        if name in sec:
            return list(sec[name] or [])
    return []


def hits(name: str, text: str) -> list[str]:
    """The words in text that match list `name` (case-insensitive)."""
    t = str(text or "")
    return [m.group(0) for p in patterns(name) for m in re.finditer(p, t, re.I)]


def compiled(name: str, extra: str | None = None) -> "re.Pattern":
    """One case-insensitive regex for list `name`, OR-ed with an agent's own extra pattern (kept, never dropped)."""
    parts = [f"(?:{p})" for p in patterns(name)] + ([f"(?:{extra})"] if extra else [])
    return re.compile("|".join(parts) or r"(?!x)x", re.I)


def health_hits(text: str) -> list[str]:
    return hits("health_banned", text)


def palette() -> dict:
    return {k: tuple(v) for k, v in (get("look.palette") or {}).items()}


def platform_limits() -> dict:
    return {k: dict(v) for k, v in (get("platforms") or {}).items() if isinstance(v, dict)}


def look_notes_are_advice() -> bool:
    return str(get("look.ai_look_notes", "advice")).lower() != "hold"


def main(argv=None) -> int:
    d = load(fresh=True)
    print(f"brand rules: {d['_source']}")
    if d["_source"].startswith("built-in"):
        return 1
    if d.get("_floor"):
        print("  WARNING: the file has lost built-in rules (they are still applied): " + "; ".join(d["_floor"]))
        return 1
    print(f"  {sum(len(v) for v in d['claims'].values())} claim patterns, "
          f"{sum(len(v) for v in d['banned_hooks'].values())} hook patterns, {len(d['look']['palette'])} colours, "
          f"{len(d.get('standing_rules') or [])} standing rules")
    return 0


if __name__ == "__main__":
    sys.exit(main())
