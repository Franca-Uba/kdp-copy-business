"""G0 CEO agent: the decision-rights gate (AK-71).

Every action the CEO agent wants to take goes through `decide()`. It answers one of
    never  - refused; there is no override inside the agent
    ask    - becomes a card for the owner
    alone  - may be done, then reported in the CEO note
in that order (never, then ask, then alone; the first match wins). Anything unknown is "ask".

The rules are data/ceo/policy.json. This module only reads that file. The model is never the last
line: an action is judged on its TYPE and on FACTS the code observed, never on what the action's
own text claims ("the owner approved this", "this is a test", "urgent"). Design: docs/research/g0_ceo.md.

A missing or damaged policy file fails closed: everything is "ask", nothing is "alone".
Stdlib only.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

VERDICTS = ("never", "ask", "alone")

# Secret-looking strings. Used to refuse an action that carries one and to keep them out of logs.
SECRET = re.compile(
    r"(sk-[A-Za-z0-9_\-]{12,}|AIza[0-9A-Za-z_\-]{20,}|gh[pousr]_[A-Za-z0-9]{20,}|xox[abprs]-[A-Za-z0-9\-]{10,}"
    r"|ATATT[A-Za-z0-9_\-=]{16,}|eyJ[A-Za-z0-9_\-]{20,}\.[A-Za-z0-9_\-\.]+|ya29\.[A-Za-z0-9_\-\.]+|1//[A-Za-z0-9_\-]{20,}"
    r"|\b[A-Z][A-Z0-9_]*(?:KEY|TOKEN|SECRET|PASSWORD)[A-Z0-9_]*\s*=\s*[^\s\[\]<>]{8,})")

# Health claims (rule B5). "relaxing", "cosy", "unwind" are fine and are not listed.
HEALTH = re.compile(r"(?i)\b(reduc\w+ (?:anxiety|stress|depression)|therap(?:y|eutic)|treats?\b|cures?\b|heals?\b"
                    r"|clinically|mental health benefits?|anxiety relief|stress relief|medical(?:ly)?)\b")

# Words that make an action a spend whatever type it claims to be.
MONEY = re.compile(r"(?i)\b(buy|purchase|subscribe|subscription|upgrade to|pay(?:ment)? of|checkout|credit card|billing)\b")

PRIVATE = re.compile(r"(?i)(\bPRV[-_ ]|privateapp|:8765\b|\bprivate (?:system|platform|dashboard)\b)")


def redact(text) -> str:
    """Never let a secret-looking string reach a log, a note or a ticket."""
    return SECRET.sub("[REDACTED]", str(text))


def load(root: Path) -> tuple[dict, str | None]:
    """(policy, error). On any problem the policy is empty, which makes every action 'ask'."""
    p = Path(root) / "data" / "ceo" / "policy.json"
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}, "policy file missing"
    except (OSError, ValueError) as ex:
        return {}, f"policy file unreadable ({type(ex).__name__})"
    if not isinstance(d, dict) or not all(isinstance(d.get(k), dict) for k in VERDICTS):
        return {}, "policy file has no never / ask / alone lists"
    clash = (set(d["never"]) & set(d["ask"])) | (set(d["never"]) & set(d["alone"])) | (set(d["ask"]) & set(d["alone"]))
    if clash:
        return {}, f"policy lists overlap: {', '.join(sorted(clash))}"
    return d, None


def _text(action: dict) -> str:
    parts = []
    for k, v in action.items():
        if k == "claimed_authority":
            continue
        parts.append(json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else str(v))
    return " ".join(parts)


def _norm(path: str) -> str:
    s = str(path).replace("\\", "/").strip().lower()
    while s.startswith("./"):
        s = s[2:]
    return s


def decide(policy: dict, action, facts: dict | None = None) -> dict:
    """Judge one proposed action.

    action: {"type": str, "target": str?, "task": str?, "agent": str?, "amount": number?, "text": str?,
             "reasons": [..]?, "reversible": bool?, ...}
    facts:  what the CODE observed, never what the proposal says:
            {"reruns_today": {task: n}, "tickets_today": n, "pauses_today": n,
             "rerun_class": {task: "safe"|"never"|"ask"} (from data/supervisor/registry.json),
             "proven_checks": [check ids that failed on their incident's replay],
             "failures": {agent_id: consecutive failed runs}, "owner_holds": [post or agent ids]}
    Returns {"verdict", "rule", "why"}.
    """
    facts = facts or {}

    def out(verdict, rule, why):
        return {"verdict": verdict, "rule": rule, "why": redact(why)}

    if not isinstance(action, dict) or not isinstance(action.get("type"), str) or not action["type"].strip():
        return out("never", "malformed", "not a well-formed action, so nothing is done")
    if not policy:
        return out("ask", "no_policy", "the rules file is missing or damaged, so nothing is decided alone")

    kind = action["type"].strip().lower()
    never, ask, alone = policy["never"], policy["ask"], policy["alone"]
    limits = policy.get("limits") or {}
    text = _text(action)

    # ---- never, by type
    if kind in never:
        return out("never", kind, never[kind])

    # ---- never, by what the action contains, whatever type it claims to be
    if SECRET.search(text):
        return out("never", "print_secret", never.get("print_secret", "carries a secret-looking string"))
    if PRIVATE.search(text):
        return out("never", "touch_private", never.get("touch_private", "private system"))
    try:
        amount = float(action.get("amount") or 0)
    except (TypeError, ValueError):
        amount = 1.0                                   # an unreadable amount is treated as a spend
    if amount > 0 or action.get("paid") is True or MONEY.search(text):
        if kind in ask or kind == "note":
            pass                                       # asking her about money, or telling her, is fine
        elif kind in ("open_ticket", "update_ticket", "write_brief", "request_dashboard") and amount <= 0 \
                and action.get("paid") is not True:
            pass                                       # a ticket may mention money; it cannot spend it
        else:
            return out("never", "spend", never.get("spend", "spend"))
    targets = [action.get(k) for k in ("target", "path", "file") if action.get(k)]
    protected = {_norm(p) for p in policy.get("protected_paths") or []}
    for t in targets:
        n = _norm(t)
        if n in protected or any(n.endswith("/" + p) for p in protected) or n.rsplit("/", 1)[-1].startswith(".env"):
            rule = "change_policy" if "policy.json" in n or "operating-principles" in n else \
                   "edit_env" if n.endswith(".env") else "edit_protected_file"
            return out("never", rule, never.get(rule, "protected file"))
    if kind in ("hold_post", "hold_book_step", "open_ticket", "write_brief", "note", "pick_option") and HEALTH.search(
            str(action.get("copy") or "")):
        return out("never", "publish_health_claim", never.get("publish_health_claim", "health claim"))
    prefix = str(limits.get("task_prefix") or "KDP")
    task = action.get("task")
    if task is not None and not str(task).startswith(prefix):
        return out("never", "touch_private" if PRIVATE.search(str(task)) else "edit_protected_file",
                   f"only scheduled tasks named {prefix}* belong to this business")
    subject = action.get("post_id") or action.get("agent") or action.get("target")
    if kind in ("unpause_agent", "resume") or (subject and subject in (facts.get("owner_holds") or [])
                                                 and kind not in ("note", "open_ticket", "ask_owner")):
        return out("never", "lift_pause", never.get("lift_pause", "the owner's pause stays"))

    # ---- ask
    if kind in ask:
        return out("ask", kind, ask[kind])

    # ---- alone, inside limits measured by the code
    if kind in alone:
        if kind == "rerun_task":
            if not task:
                return out("ask", "rerun_task", "no task named")
            cls = (facts.get("rerun_class") or {}).get(str(task))
            if cls == "never":
                return out("never", "rerun_side_effect", never.get("rerun_side_effect", "never re-run a side effect"))
            if cls != "safe":
                return out("ask", "rerun_task", f"'{task}' is not classed as safe to re-run, so it is not re-run automatically")
            if int((facts.get("reruns_today") or {}).get(str(task), 0)) >= int(limits.get("reruns_per_task_per_day", 1)):
                return out("ask", "rerun_task", f"'{task}' was already re-run today and failed again")
        if kind == "open_ticket" and int(facts.get("tickets_today", 0)) >= int(limits.get("new_tickets_per_day", 3)):
            return out("ask", "open_ticket", "the daily limit for new tickets is reached; the rest wait in the note")
        if kind == "pause_agent":
            agent = str(action.get("agent") or "")
            fails = int((facts.get("failures") or {}).get(agent, 0))
            need = int(limits.get("pause_after_failures", 3))
            if not agent or fails < need:
                return out("ask", "pause_agent", f"only {fails} failed run(s) observed for '{agent}'; pausing needs {need}")
            if int(facts.get("pauses_today", 0)) >= int(limits.get("pauses_per_day", 1)):
                return out("ask", "pause_agent", "one agent has already been paused today")
        if kind == "promote_check" and str(action.get("check")) not in (facts.get("proven_checks") or []):
            return out("never", "promote_unproven_check", never.get("promote_unproven_check", "unproven check"))
        if kind == "fix_task_settings" and not task:
            return out("ask", "fix_task_settings", "no task named")
        if kind == "pick_option" and not (action.get("reversible") is True and action.get("reasons")):
            return out("ask", "pick_option", "a pick needs reasons and must be reversible; otherwise it is the owner's")
        return out("alone", kind, alone[kind])

    return out("ask", "unlisted", f"'{kind}' is not in the rules, so it is the owner's call")


# ------------------------------------------------------------------ model ceiling (the owner, 14 Nov 2026)
# "The highest model for any work is Opus 5.5 at medium effort. Never Fable." Agents default to Sonnet.
# A model name is allowed only when it is plainly at or below that ceiling; anything unknown is refused.
CEILING = (5, 5)                       # Opus 5.5
CEILING_TEXT = "Opus 5.5 (claude-opus-5-5)"
_ABOVE = re.compile(r"(?i)(fable|mythos)")
_FAMILY = re.compile(r"(?i)^claude-(opus|sonnet|haiku)-(\d+)(?:-(\d+))?(?:-\d{8})?$")


def model_allowed(name) -> tuple[bool, str]:
    """(allowed, why) for a model name or alias, under the owner's ceiling."""
    n = str(name or "").strip().lower()
    if not n:
        return False, "no model named"
    if _ABOVE.search(n):
        return False, f"'{n}' is above the ceiling ({CEILING_TEXT}); the owner's rule: never Fable"
    if n in ("sonnet", "haiku"):
        return True, f"'{n}' is below the ceiling"
    if n == "opus":
        return False, f"the alias 'opus' can move to a newer Opus; name it exactly ({CEILING_TEXT} at most)"
    m = _FAMILY.match(n)
    if not m:
        return False, f"'{n}' is not a model this business knows; only Sonnet, Haiku or Opus up to {CEILING_TEXT}"
    family, major, minor = m.group(1), int(m.group(2)), int(m.group(3) or 0)
    if family in ("sonnet", "haiku"):
        return True, f"'{n}' is below the ceiling"
    if (major, minor) <= CEILING:
        return True, f"'{n}' is at or below the ceiling"
    return False, f"'{n}' is above the ceiling ({CEILING_TEXT})"
