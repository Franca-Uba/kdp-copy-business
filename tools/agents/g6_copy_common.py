"""Shared helpers for the two AK-36 agents (g6_creative_director, g6_content_writer).

Owned by AK-36. Holds the shared schema names, the copy guardrails and the
contract file writers, so the two agents can't drift apart.

The health-claim list is NOT copied here: it is imported from
tools/marketing_assets.py (AK-15), so one edit there covers every post. If
that import fails, `medical_claims` raises instead of passing everything:
copy is never written unchecked.
"""
from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import time

AGENTS_DIR = os.path.dirname(os.path.abspath(__file__))
TOOLS_DIR = os.path.dirname(AGENTS_DIR)
REPO = os.path.dirname(TOOLS_DIR)

# Shared schema ids. Written into docs/research/g6_content_writer.md and AK-38.
POST_COPY_SCHEMA = "g6.post_copy/v1"        # one drafted post (writer output)
BRIEF_SCHEMA = "g6.creative_brief/v1"       # angle per slot (director output)
METRICS_SCHEMA = "g6.post_metrics/v1"       # one measurement row (AK-38 output)
DEFAULT_METRICS = os.path.join(REPO, "data", "performance", "post_metrics.jsonl")

PLATFORMS = ("pinterest", "tiktok", "instagram", "youtube_shorts")

# --------------------------------------------------------- guardrails ----
if TOOLS_DIR not in sys.path:
    sys.path.insert(0, TOOLS_DIR)
try:  # reuse AK-15's refusal list rather than copying it
    from marketing_assets import medical_claims as _ma_medical_claims
    GUARD_ERROR = None
except (ImportError, SystemExit) as e:  # marketing_assets sys.exit()s without numpy/PIL
    _ma_medical_claims = None
    GUARD_ERROR = f"could not import marketing_assets.medical_claims: {e}"


class GuardUnavailable(RuntimeError):
    pass


# Wording the AK-15 list does not catch but which still implies a health
# effect. Additions only; the base list stays in marketing_assets.py.
EXTRA_HEALTH = [r"\bde-?stress(ing|es)?\b", r"\bstress[- ]?free\b",
                r"\bcalms? (your|the) (mind|nerves)\b", r"\bself[- ]care\b"]
COMPETITORS = [r"\bcoco\s*wyo\b", r"\bbobbie\s*goods\b"]
# Things we can't prove, or that are untrue for AI-assisted art (AK-15 risk 1).
UNVERIFIABLE = [r"\bbest[- ]?sell", r"#\s?1\b", r"\bnumber one\b", r"\baward",
                r"\bguarantee", r"\bhand[- ]?drawn\b", r"\bhand[- ]?illustrated\b",
                r"\bdrawn by hand\b"]


try:  # AK-201: one brand rules file settles every list; the constants above are the fallback
    import brand_rules as _BR
    EXTRA_HEALTH = _BR.patterns("health_banned") or EXTRA_HEALTH
    COMPETITORS = _BR.patterns("competitors") or COMPETITORS
    UNVERIFIABLE = (_BR.patterns("unverifiable") + _BR.patterns("hand_made")) or UNVERIFIABLE
except Exception:  # noqa: BLE001
    pass


def medical_claims(text: str) -> list[str]:
    if _ma_medical_claims is None:
        raise GuardUnavailable(GUARD_ERROR or "guardrail unavailable")
    hits = list(_ma_medical_claims(text))
    hits += [m.group(0) for p in EXTRA_HEALTH for m in re.finditer(p, text, re.I)]
    return hits


def pattern_hits(patterns: list[str], text: str) -> list[str]:
    return [m.group(0) for p in patterns for m in re.finditer(p, text, re.I)]


# ------------------------------------------------------------- files -----
def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def atomic_write_json(path: str, obj) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(os.path.abspath(path)), suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(obj, f, indent=2, ensure_ascii=False)
            f.write("\n")
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.remove(tmp)
        raise


def load_json(path: str, what: str):
    """Return (data, error). Never raises on a missing or corrupt file."""
    if not path or not os.path.exists(path):
        return None, f"{what} not found: {path}"
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f), None
    except (OSError, ValueError) as e:
        return None, f"{what} unreadable ({path}): {e}"


def rel(path: str) -> str:
    try:
        return os.path.relpath(path, REPO).replace("\\", "/")
    except ValueError:
        return path


def write_state(state_dir: str, agent_id: str, state: dict) -> str:
    p = os.path.join(state_dir, f"{agent_id}.json")
    atomic_write_json(p, state)
    return p


def write_needs(needs_dir: str, agent_id: str, needs: list) -> str:
    p = os.path.join(needs_dir, f"{agent_id}.json")
    atomic_write_json(p, needs)
    return p


SEASONS = {12: "winter", 1: "winter", 2: "winter", 3: "spring", 4: "spring", 5: "spring",
           6: "summer", 7: "summer", 8: "summer", 9: "autumn", 10: "autumn", 11: "autumn"}


def season_for(date_iso: str) -> str:
    return SEASONS[int(date_iso[5:7])]
