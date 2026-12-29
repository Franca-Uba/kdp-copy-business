"""Shared helpers for the four G2 concept agents (AK-29..32).

Owned by the G2 session. Holds what all four agents need identically:
atomic state/needs writing per docs/AGENT-CONTRACT.md, the banned-wording
lists, and the word-overlap maths used for near-duplicate checks.

KDP rules referenced here are dated in docs/research/g2_kdp_rules.md.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))
from marketing_assets import medical_claims  # noqa: E402  one shared health-claim list

TRIM = "8.5 x 11 in"
LIST_PRICE = 9.99
DESIGNS_MIN, DESIGNS_MAX = 50, 55
FLAT_BAND_MAX_PAGES = 110          # large trim, $2.84 flat up to 110 pages (HANDOVER §3)
AUTHOR_DEFAULT = "LEAVE AS YOUR KDP ACCOUNT NAME"


class Refusal(Exception):
    """Input that the agent will not turn into output. Message says why."""


# --------------------------------------------------------------- files ----
def data_root() -> Path:
    """Where data/state and data/needs live. Tests point this elsewhere."""
    return Path(os.environ.get("KDP_DATA_ROOT", ROOT / "data"))


def write_json_atomic(path: str | os.PathLike, obj) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(obj, fh, indent=2, ensure_ascii=False)
            fh.write("\n")
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def load_json(path: str | os.PathLike, what: str) -> dict:
    """Read a JSON object or refuse with a plain reason (never a traceback)."""
    p = Path(path)
    if not p.exists():
        raise Refusal(f"{what} not found: {p}")
    try:
        obj = json.loads(p.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        raise Refusal(f"{what} is not valid JSON ({p}): {e}") from None
    if not isinstance(obj, dict):
        raise Refusal(f"{what} must be a JSON object, got {type(obj).__name__}")
    return obj


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def write_state(meta: dict, *, result: str, reason: str, inputs: list[str],
                outputs: list[dict], metrics: dict, honesty: str) -> Path:
    state = {
        "agent_id": meta["agent_id"], "name": meta["name"], "group": "G2",
        # Built and runnable. A refusal is the agent working correctly on bad
        # input, so status stays LIVE; last_result carries OK/FAILED.
        "kind": meta["kind"], "status": "LIVE",
        "ai": bool(meta.get("ai", False)), "ai_what": meta.get("ai_what", "code (rules): no AI model"),  # AK-59
        "reason": reason, "ticket": meta["ticket"], "last_run": now_iso(),
        "last_result": result, "inputs": inputs, "outputs": outputs,
        "metrics": metrics,
        "quality": {"checked_by": "g0_verifier", "score": None, "note": "not yet checked"},
        "honesty": honesty,
    }
    p = data_root() / "state" / f"{meta['agent_id']}.json"
    write_json_atomic(p, state)
    return p


def write_needs(agent_id: str, needs: list[dict]) -> Path:
    p = data_root() / "needs" / f"{agent_id}.json"
    write_json_atomic(p, needs)
    return p


def honesty_of(gate1: dict | None) -> str:
    if not gate1:
        return "not yet checked"
    if gate1.get("reconstructed"):
        return "delayed"
    return "live"


# --------------------------------------------------------------- words ----
STOP = set("""a an and the of for with in on at to by from or as is are be this that
these those your you our its it into over under up out all any each every""".split())

GENERIC = {"coloring", "colouring", "color", "colour", "book", "adult", "page",
           "design", "notebook", "journal", "gift", "for"}


def stem(w: str) -> str:
    w = w.lower()
    if len(w) > 4 and w.endswith("ies"):
        return w[:-3] + "y"
    if len(w) > 3 and w.endswith("s") and not w.endswith("ss"):
        return w[:-1]
    return w


def words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+(?:'[a-z]+)?", text.lower())


def content_tokens(text: str) -> set[str]:
    return {stem(w) for w in words(text) if w not in STOP}


def jaccard(a: set, b: set) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


# --------------------------------------------------------- banned copy ----
# Our rule (CLAUDE.md) is stricter than many competitors: anything that implies
# a health effect is out, including "stress" in any form.
EXTRA_HEALTH = [r"\bstress\w*\b", r"\bmindful\w*\b", r"\bcalm(s|ing)? (your|the) mind\b",
                r"\bwell-?being\b", r"\bmeditat\w*\b", r"\bheal\w*\b", r"\brelief\b"]

try:  # AK-201: the brand rules file is the one health list (it already holds every word above)
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    import brand_rules as _BR
    EXTRA_HEALTH = sorted(set(EXTRA_HEALTH) | set(_BR.patterns("health_banned")))
except Exception:  # noqa: BLE001
    pass

SALES = [r"\bbest-?sell\w*\b", r"\bbest seller\b", r"#\s?1\b", r"\bnumber one\b",
         r"\bfree\b", r"\bsale\b", r"\bdiscount\w*\b", r"\blimited time\b",
         r"\bnew release\b", r"\btoday only\b", r"\bbest\b", r"\btop[- ]rated\b"]

BRANDS = [r"\bkindle\w*\b", r"\bkdp\b", r"\bamazon\b", r"\baudible\b", r"\bprime\b",
          r"\bdisney\b", r"\bmarvel\b", r"\bpok[eé]mon\b", r"\bcrayola\b",
          r"\bprismacolor\b", r"\bcoco ?wyo\b", r"\bbasford\b", r"\bdover\b",
          r"\bhello kitty\b", r"\bsanrio\b", r"\bbarbie\b", r"\bharry potter\b",
          r"\bghibli\b", r"\blego\b", r"\bstar wars\b", r"\bbluey\b", r"\bsnoopy\b",
          r"\bpeppa\b", r"\bminecraft\b", r"\broblox\b", r"\bsquishmallow\w*\b"]

UK_SPELLINGS = {"colour": "color", "colouring": "coloring", "colours": "colors",
                "cosy": "cozy", "cosier": "cozier", "favourite": "favorite",
                "centre": "center", "grey": "gray", "organise": "organize",
                "relaxing colour": "relaxing color", "jewellery": "jewelry",
                "mum": "mom", "autumnal": "autumnal", "programme": "program"}


def banned_wording(text: str, *, sales: bool = True, brands: bool = True) -> list[str]:
    hits = medical_claims(text)
    hits += [m.group(0) for p in EXTRA_HEALTH for m in re.finditer(p, text, re.I)]
    if sales:
        hits += [m.group(0) for p in SALES for m in re.finditer(p, text, re.I)]
    if brands:
        hits += [m.group(0) for p in BRANDS for m in re.finditer(p, text, re.I)]
    seen, out = set(), []
    for h in hits:
        if h.lower() not in seen:
            seen.add(h.lower())
            out.append(h)
    return out


def uk_spellings(text: str) -> list[str]:
    ws = set(words(text))
    return sorted(w for w, us in UK_SPELLINGS.items() if w in ws and w != us)


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:40]


def run_cli(meta: dict, fn, argv=None) -> int:
    """Run an agent; turn a Refusal into a recorded, readable failure."""
    try:
        return fn(argv)
    except Refusal as e:
        print(f"REFUSED ({meta['name']}): {e}", file=sys.stderr)
        write_state(meta, result="FAILED", reason=f"REFUSED: {str(e)[:180]}",
                    inputs=[], outputs=[], metrics={}, honesty="not yet checked")
        return 2
