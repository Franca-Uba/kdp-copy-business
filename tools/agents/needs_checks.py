"""Needs-you cards close themselves when the real-world step is detected (AK-67).

the owner (12 Nov 2026): "when I've done what a card asks, it must disappear on its own." Before AK-67
a card only closed when she (or the lead) pressed ✓ Done, so finished sign-ins stayed up for days.

How it works (a reconcile loop, the Kubernetes/Stripe-requirements pattern):
  for every open card in data/needs/*.json that has a `check` (its own, or one from KNOWN below),
  evaluate the check. Only a positive, observed fact closes a card: the checker appends a done row to
  data/inbox/replies.jsonl  {"need_id", "at", "text": "Done automatically: <evidence>", "done": true,
  "by": "needs_checks", "evidence", "check"}  so the dashboard moves it to Done, the Jira sync copies it
  to the ticket, and the audit trail stays. An error, a timeout, a missing key or an unknown answer
  NEVER closes a card: it stays open ("unknown" / "not_met").

Check types (a card's `check` dict; every key present must pass):
  env:    ["KEY", ...]          the key NAMES are in .env (values never read into output)
  file:   "path"                the file exists (inside the repo)
  glob:   "dir/*.xlsx"          at least one file matches (inside the repo)
  json:   {"file", "path", "equals"|"in"|"truthy"}   a value in a JSON file (an agent's state, a ledger).
          path is dotted; a segment "key=value" picks the list element whose key equals value.
  jsonl:  {"file", "match": {...}, "since"?}   a row in a JSONL log has all the match fields
  email:  {"kind", ...}         a fact the G8 Email Agent routed (data/g8/facts.jsonl), e.g. book_live
  api:    {"probe": name, ...}  a read-only official API answers (PROBES below)
  manual: true                  can't be detected: the card keeps its ✓ Done button
  agent:  "<agent_id>"          a recurring card its own agent removes (never closed from here,
                                because a done reply would hide next week's card)

Recurring cards: give the card `"raised_at": "<iso>"`; owner_answers.settle and this checker ignore
done replies older than that, so last week's "done" never hides this week's ask.

    python tools/agents/needs_checks.py            # dry run: what would close, and why
    python tools/agents/needs_checks.py --apply    # write the done rows (the Truth Auditor does this)
    python tools/agents/needs_checks.py --no-api   # skip network probes
"""
from __future__ import annotations

import argparse
import datetime as dt
import fnmatch
import json
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import owner_answers as fa  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
BY = "needs_checks"
TICKET = "AK-67"
CF = "https://api.cloudflare.com/client/v4"
GOOGLE_TOKEN = "https://oauth2.googleapis.com/token"
DOMAIN = "kettleandcrayon.com"
STATUS = Path("data/truth/needs_checks.json")   # last run: each open card's status + evidence

MET, NOT_MET, UNKNOWN, MANUAL, AGENT, NONE = "met", "not_met", "unknown", "manual", "agent", "none"

# Checks for cards whose agents don't (yet) write one. Matched by exact id or regex (named groups are
# filled into string values). A card's own `check` keys win; KNOWN only adds missing keys.
KNOWN: list[tuple[str, dict]] = [
    (r"g0_book_factory-(?P<book>[a-z0-9-]+)-cover",
     {"json": {"file": "out/{book}/factory.json", "path": "checkpoints.cover", "truthy": True}}),
    ("g0_domain-cloudflare-token-email-dns", {"env": ["CF_API_TOKEN", "CF_ACCOUNT_ID"],
                                             "api": {"probe": "cf_email_perms"}}),
    ("g0_domain-verify-forwarding", {"env": ["CF_API_TOKEN", "CF_ACCOUNT_ID"],
                                     "api": {"probe": "cf_destination_verified"}}),
    ("g0_drive_backup-failed", {"json": {"file": "data/state/g0_drive_backup.json", "path": "last_result",
                                         "equals": "OK"}}),
    ("g0_drive_backup-connect-drive", {"json": {"file": "data/state/g0_drive_backup.json",
                                                "path": "metrics.drive_total_bytes", "truthy": True}}),
    ("g0_drive_backup-enable-drive-api", {"json": {"file": "data/state/g0_drive_backup.json",
                                                   "path": "metrics.drive_total_bytes", "truthy": True}}),
    (r"g0_spend_tracker-(?P<item>.+)-autorenew",
     {"json": {"file": "data/spend/ledger.json", "path": "items.id={item}.auto_renew", "in": ["on", "off"]}}),
    ("g1_trend_watcher-google-trends-alpha", {"manual": True}),
    ("g2_keyword_category-category-picker-check", {"manual": True}),
    ("g6_brand_site-pinterest-rss", {"manual": True}),
    ("g6_content_writer-ai-pilot-blocked", {"jsonl": {"file": "data/ai_usage.jsonl",
                                                      "match": {"status": "ok", "called": True}}}),
    ("g6_creative_intel-youtube-api-key", {"env": ["YOUTUBE_API_KEY"], "api": {"probe": "youtube_key"}}),
    ("g6_publishers-tiktok-dev-signin", {"manual": True}),
    ("g6_publishers-tiktok-allow", {"env": ["TIKTOK_BIZ_REFRESH_TOKEN"]}),
    ("g6_publishers-tiktok-disclosure", {"manual": True}),
    ("g6_publishers-youtube-consent", {"env": ["YOUTUBE_REFRESH_TOKEN"], "api": {"probe": "youtube_channel"}}),
    (r"g8_email_agent-connect-gmail(-again)?", {"env": ["GMAIL_REFRESH_TOKEN"], "api": {"probe": "gmail_profile"}}),
    ("g7_outcome_sampler-kdp-report", {"agent": "g7_outcome_sampler"}),
]


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def known_check(need_id: str) -> dict | None:
    for pat, chk in KNOWN:
        m = re.fullmatch(pat, need_id)
        if m:
            return _fill(chk, m.groupdict())
    return None


def _fill(v, groups: dict):
    if isinstance(v, str):
        return v.format(**groups) if groups else v
    if isinstance(v, dict):
        return {k: _fill(x, groups) for k, x in v.items()}
    if isinstance(v, list):
        return [_fill(x, groups) for x in v]
    return v


def check_for(item: dict) -> dict | None:
    """The card's own check, topped up from KNOWN. None when there is nothing to check."""
    own = item.get("check") if isinstance(item.get("check"), dict) else {}
    extra = known_check(item["id"]) or {}
    merged = {**extra, **own}
    return merged or None


# ------------------------------------------------------------------ env / files

def env_values(root: Path) -> dict:
    """.env as a dict for probes only. Values are never returned in evidence, logged or printed."""
    out = {}
    try:
        for ln in (Path(root) / ".env").read_text(encoding="utf-8", errors="replace").splitlines():
            k, sep, v = ln.partition("=")
            k, v = k.strip(), v.strip().strip('"').strip("'")
            if sep and k and not k.startswith("#") and v:
                out[k] = v
    except OSError:
        pass
    return out


def _inside(root: Path, rel: str) -> Path | None:
    p = (Path(root) / rel).resolve()
    return p if p.is_relative_to(Path(root).resolve()) else None


def _dig(data, path: str):
    """Dotted path; 'key=value' picks a list element. Raises KeyError when absent."""
    cur = data
    for seg in [s for s in str(path).split(".") if s]:
        if isinstance(cur, list) and "=" in seg:
            k, _, v = seg.partition("=")
            hit = [x for x in cur if isinstance(x, dict) and str(x.get(k)) == v]
            if not hit:
                raise KeyError(seg)
            cur = hit[0]
        elif isinstance(cur, dict) and seg in cur:
            cur = cur[seg]
        elif isinstance(cur, list) and seg.isdigit() and int(seg) < len(cur):
            cur = cur[int(seg)]
        else:
            raise KeyError(seg)
    return cur


def _check_json(root: Path, c) -> tuple[str, str]:
    if not isinstance(c, dict) or not c.get("file") or not c.get("path"):
        return UNKNOWN, "json check is malformed"
    p = _inside(root, c["file"])
    if p is None:
        return UNKNOWN, "json check points outside the repo"
    data, err = fa._read_json(p)
    if err == "missing":
        return NOT_MET, f'{c["file"]} does not exist yet'
    if err:
        return UNKNOWN, f'{c["file"]} unreadable ({err})'
    try:
        v = _dig(data, c["path"])
    except KeyError:
        return NOT_MET, f'{c["path"]} not set in {c["file"]}'
    shown = v if isinstance(v, (int, float, bool)) or (isinstance(v, str) and len(v) <= 40) else type(v).__name__
    if "equals" in c:
        ok = v == c["equals"]
    elif "in" in c:
        ok = v in (c["in"] or [])
    else:
        ok = bool(v)
    return (MET if ok else NOT_MET), f'{c["path"]} = {shown} in {c["file"]}'


def _check_jsonl(root: Path, c, since: str | None = None) -> tuple[str, str]:
    if not isinstance(c, dict) or not c.get("file") or not isinstance(c.get("match"), dict) or not c["match"]:
        return UNKNOWN, "jsonl check is malformed"
    p = _inside(root, c["file"])
    if p is None:
        return UNKNOWN, "jsonl check points outside the repo"
    since = c.get("since") or since
    try:
        lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
    except FileNotFoundError:
        return NOT_MET, f'{c["file"]} does not exist yet'
    except OSError as e:
        return UNKNOWN, f'{c["file"]} unreadable ({type(e).__name__})'
    for ln in reversed(lines):
        try:
            r = json.loads(ln)
        except ValueError:
            continue
        if not isinstance(r, dict) or any(r.get(k) != v for k, v in c["match"].items()):
            continue
        if since and str(r.get("at") or "") < since:
            continue
        what = ", ".join(f"{k}={v}" for k, v in c["match"].items())
        return MET, f'{c["file"]} has a row with {what} at {r.get("at") or "?"}'
    return NOT_MET, f'no row in {c["file"]} matches yet'


# ------------------------------------------------------------------ API probes (read-only)

class Transport:
    """request(method, url, headers, body) -> (status, json-or-None). Network errors raise."""

    def __init__(self, timeout: float = 20):
        self.timeout = timeout

    def request(self, method: str, url: str, headers: dict | None = None, body: bytes | None = None):
        req = urllib.request.Request(url, data=body, method=method, headers=headers or {})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                raw, st = r.read(), r.status
        except urllib.error.HTTPError as e:
            raw, st = e.read() or b"", e.code
        try:
            return st, json.loads(raw.decode("utf-8", "replace") or "null")
        except ValueError:
            return st, None


def _google_token(t, env: dict, refresh_key: str, cid_keys=("YOUTUBE_CLIENT_ID",), sec_keys=("YOUTUBE_CLIENT_SECRET",)):
    rt = env.get(refresh_key)
    cid = next((env[k] for k in cid_keys if env.get(k)), None)
    sec = next((env[k] for k in sec_keys if env.get(k)), None)
    if not (rt and cid and sec):
        return None, NOT_MET, f"{refresh_key} (or the client id/secret) not in .env"
    body = urllib.parse.urlencode({"client_id": cid, "client_secret": sec, "refresh_token": rt,
                                   "grant_type": "refresh_token"}).encode()
    st, doc = t.request("POST", GOOGLE_TOKEN, {"Content-Type": "application/x-www-form-urlencoded"}, body)
    if st == 200 and isinstance(doc, dict) and doc.get("access_token"):
        return doc["access_token"], MET, ""
    if st in (400, 401):
        return None, NOT_MET, f"Google refused the saved sign-in (HTTP {st})"
    return None, UNKNOWN, f"Google sign-in check gave HTTP {st}"


def probe_gmail_profile(t, env, c):
    tok, s, why = _google_token(t, env, "GMAIL_REFRESH_TOKEN", ("GMAIL_CLIENT_ID", "YOUTUBE_CLIENT_ID"),
                                ("GMAIL_CLIENT_SECRET", "YOUTUBE_CLIENT_SECRET"))
    if not tok:
        return s, why
    st, doc = t.request("GET", "https://gmail.googleapis.com/gmail/v1/users/me/profile",
                        {"Authorization": f"Bearer {tok}"})
    if st == 200 and isinstance(doc, dict) and doc.get("emailAddress"):
        return MET, f"Gmail API answered: mailbox connected ({doc.get('messagesTotal', '?')} messages)"
    return (NOT_MET if st in (401, 403) else UNKNOWN), f"Gmail profile gave HTTP {st}"


def probe_youtube_channel(t, env, c):
    tok, s, why = _google_token(t, env, "YOUTUBE_REFRESH_TOKEN")
    if not tok:
        return s, why
    st, doc = t.request("GET", "https://www.googleapis.com/youtube/v3/channels?part=id&mine=true",
                        {"Authorization": f"Bearer {tok}"})
    items = (doc or {}).get("items") if isinstance(doc, dict) else None
    if st == 200 and items:
        return MET, "YouTube API answered: the channel is connected"
    if st == 200:
        return NOT_MET, "YouTube API answered but the account has no channel"
    return (NOT_MET if st in (401, 403) else UNKNOWN), f"YouTube channel check gave HTTP {st}"


def probe_youtube_key(t, env, c):
    key = env.get(c.get("env_key") or "YOUTUBE_API_KEY")
    if not key:
        return NOT_MET, "YOUTUBE_API_KEY not in .env"
    url = "https://www.googleapis.com/youtube/v3/i18nRegions?part=id&hl=en_US&key=" + urllib.parse.quote(key)
    st, doc = t.request("GET", url)              # 1 quota unit; the URL (with the key) is never logged
    if st == 200:
        return MET, "YouTube API accepted the key"
    if st in (400, 403):
        return NOT_MET, f"YouTube API rejected the key (HTTP {st})"
    return UNKNOWN, f"YouTube key check gave HTTP {st}"


def _cf(t, env, path):
    return t.request("GET", CF + path, {"Authorization": f"Bearer {env.get('CF_API_TOKEN', '')}"})


def _cf_zone(t, env):
    st, doc = _cf(t, env, "/zones?name=" + DOMAIN)
    res = (doc or {}).get("result") if isinstance(doc, dict) else None
    if st == 200 and res:
        return res[0].get("id"), ""
    return None, f"Cloudflare zone lookup gave HTTP {st}"


def probe_cf_email_perms(t, env, c):
    if not env.get("CF_API_TOKEN") or not env.get("CF_ACCOUNT_ID"):
        return NOT_MET, "CF_API_TOKEN / CF_ACCOUNT_ID not in .env"
    zone, why = _cf_zone(t, env)
    if not zone:
        return UNKNOWN, why
    asks = {"DNS": f"/zones/{zone}/dns_records?per_page=1",
            "Email Routing rules": f"/zones/{zone}/email/routing/rules?per_page=1",
            "Email Routing addresses": f"/accounts/{env['CF_ACCOUNT_ID']}/email/routing/addresses?per_page=1"}
    denied, odd = [], []
    for label, path in asks.items():
        st, _ = _cf(t, env, path)
        if st in (401, 403):
            denied.append(label)
        elif st != 200:
            odd.append(f"{label} HTTP {st}")
    if denied:
        return NOT_MET, f"the Cloudflare key still can't use: {', '.join(denied)}"
    if odd:
        return UNKNOWN, "; ".join(odd)
    return MET, "the Cloudflare key can now use DNS, Email Routing rules and Email Routing addresses"


def probe_cf_destination_verified(t, env, c):
    if not env.get("CF_API_TOKEN") or not env.get("CF_ACCOUNT_ID"):
        return NOT_MET, "CF_API_TOKEN / CF_ACCOUNT_ID not in .env"
    st, doc = _cf(t, env, f"/accounts/{env['CF_ACCOUNT_ID']}/email/routing/addresses")
    if st in (401, 403):
        return NOT_MET, "the Cloudflare key can't read Email Routing addresses yet"
    if st != 200 or not isinstance(doc, dict):
        return UNKNOWN, f"Cloudflare addresses check gave HTTP {st}"
    want = (c.get("email") or "").lower()
    rows = [a for a in doc.get("result") or [] if isinstance(a, dict) and (not want or str(a.get("email")).lower() == want)]
    ok = [a for a in rows if a.get("verified")]
    if ok:
        return MET, f"Cloudflare shows the forwarding address verified ({str(ok[0]['verified'])[:10]})"
    return NOT_MET, ("the forwarding address is not verified yet" if rows else "no forwarding address added yet")


PROBES = {"gmail_profile": probe_gmail_profile, "youtube_channel": probe_youtube_channel,
          "youtube_key": probe_youtube_key, "cf_email_perms": probe_cf_email_perms,
          "cf_destination_verified": probe_cf_destination_verified}


def _check_api(c, env: dict, transport) -> tuple[str, str]:
    if not isinstance(c, dict) or c.get("probe") not in PROBES:
        return UNKNOWN, f"unknown API probe {c.get('probe') if isinstance(c, dict) else c!r}"
    try:
        return PROBES[c["probe"]](transport, env, c)
    except Exception as e:  # network down, DNS, timeout, TLS: the card stays open
        return UNKNOWN, f"{c['probe']} could not be reached ({type(e).__name__})"


# ------------------------------------------------------------------ evaluate

def evaluate(root: Path, item: dict, env: dict | None = None, names: set | None = None,
             transport=None, probe: bool = True) -> tuple[str, str]:
    """(status, evidence). status: met | not_met | unknown | manual | agent | none.
    Only `met` may close a card. Order: cheap local facts first; API probes last and only if all else passed."""
    if not isinstance(item, dict) or not isinstance(item.get("id"), str) or not item["id"]:
        return UNKNOWN, "malformed card (no id)"
    c = check_for(item)
    if not c:
        return NONE, "no check"
    if c.get("agent"):
        return AGENT, f'its own agent ({c["agent"]}) removes it'
    if c.get("manual"):
        return MANUAL, "can't be detected; keeps the Done button"
    root = Path(root)
    names = fa.env_names(root) if names is None else names
    found: list[str] = []
    known = {"env", "file", "glob", "json", "jsonl", "email", "api"}
    if not any(k in c for k in known):
        return UNKNOWN, f"unknown check type(s): {', '.join(sorted(c))}"
    if "env" in c:
        if not isinstance(c["env"], list) or not c["env"]:
            return UNKNOWN, "env check is malformed"
        met, what = fa.check_fact(root, {"check": {"env": c["env"]}}, names)
        if not met:
            return NOT_MET, what
        found.append(what)
    if "file" in c:
        p = _inside(root, str(c["file"]))
        if p is None:
            return UNKNOWN, "file check points outside the repo"
        if not p.exists():
            return NOT_MET, f'{c["file"]} is missing'
        found.append(f'{c["file"]} exists')
    if "glob" in c:
        g = str(c["glob"])
        base = _inside(root, str(Path(g).parent))
        if base is None:
            return UNKNOWN, "glob check points outside the repo"
        hits = [p for p in base.glob(Path(g).name) if p.is_file()] if base.is_dir() else []
        if not hits:
            return NOT_MET, f"nothing matches {g} yet"
        found.append(f"{len(hits)} file(s) match {g}")
    if "json" in c:
        s, w = _check_json(root, c["json"])
        if s != MET:
            return s, w
        found.append(w)
    since = item.get("raised_at") if isinstance(item.get("raised_at"), str) else None
    if "jsonl" in c:
        s, w = _check_jsonl(root, c["jsonl"], since)
        if s != MET:
            return s, w
        found.append(w)
    if "email" in c:
        e = c["email"]
        if not isinstance(e, dict) or not e.get("kind"):
            return UNKNOWN, "email check is malformed"
        s, w = _check_jsonl(root, {"file": "data/g8/facts.jsonl", "match": dict(e)}, since)
        if s != MET:
            return s, (w if s == UNKNOWN else f"no email fact '{e['kind']}' yet")
        found.append(f"the Email Agent saw it ({w.split(' at ')[-1]})")
    if "api" in c:
        if not probe:
            return UNKNOWN, "API probe skipped (--no-api)"
        s, w = _check_api(c["api"], env_values(root) if env is None else env, transport or Transport())
        if s != MET:
            return s, w
        found.append(w)
    return MET, "; ".join(found)


def _closed(reply: dict | None, item: dict) -> bool:
    """True when the latest answer already resolves this card (done or no), and isn't older than raised_at."""
    if not reply or fa.verdict(reply) not in ("done", "no"):
        return False
    ra = item.get("raised_at")
    return not (isinstance(ra, str) and str(reply.get("at") or "") < ra)


def reconcile(root: Path = ROOT, apply: bool = False, probe: bool = True, transport=None,
              now: str | None = None) -> dict:
    """Check every open card; on apply, write a done reply for each card whose check is met."""
    root = Path(root)
    now = now or _now()
    answers = fa.load(root)
    names, env = fa.env_names(root), (env_values(root) if probe else {})
    rows, report, bad = [], [], []
    nd = root / "data" / "needs"
    for p in sorted(nd.glob("*.json")) if nd.is_dir() else []:
        items, err = fa._read_json(p)
        if err or not isinstance(items, list):
            bad.append(f"{p.name}: {err or 'not a list'}")
            continue
        for it in items:
            if not isinstance(it, dict) or not isinstance(it.get("id"), str) or not it["id"]:
                bad.append(f"{p.name}: malformed card")
                continue
            if _closed(answers["latest"].get(it["id"]), it):
                continue
            s, ev = evaluate(root, it, env, names, transport, probe)
            report.append({"need_id": it["id"], "agent": p.stem, "status": s, "evidence": ev})
            if s == MET:
                c = check_for(it) or {}
                rows.append({"need_id": it["id"], "at": now, "text": f"Done automatically: {ev}", "done": True,
                             "by": BY, "evidence": ev, "check": sorted(k for k in c if k != "manual"),
                             "ticket": it.get("ticket"), "agent": p.stem, "what": it.get("what")})
    if apply and rows:
        rp = root / fa.REPLIES
        rp.parent.mkdir(parents=True, exist_ok=True)
        with open(rp, "a", encoding="utf-8") as fh:
            for r in rows:
                fh.write(json.dumps(r, ensure_ascii=False) + "\n")
    if apply:   # per-card status for the dashboard: "checked automatically: still waiting for X"
        fa._write_atomic(root / STATUS, {"generated_at": now, "ticket": TICKET, "closed": [r["need_id"] for r in rows],
                                         "cards": report, "bad": bad})
    return {"closed": [r["need_id"] for r in rows], "rows": rows, "cards": report, "bad": bad,
            "applied": bool(apply and rows)}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Close Needs-you cards whose real-world step is detected (AK-67)")
    ap.add_argument("--root", type=Path, default=ROOT)
    ap.add_argument("--apply", action="store_true", help="write done rows to data/inbox/replies.jsonl")
    ap.add_argument("--no-api", action="store_true", help="skip network probes")
    a = ap.parse_args(argv)
    rep = reconcile(a.root.resolve(), apply=a.apply, probe=not a.no_api)
    for c in rep["cards"]:
        print(f'{c["status"]:8} {c["need_id"]:58} {c["evidence"]}')
    for b in rep["bad"]:
        print(f"BAD      {b}")
    verb = "closed" if a.apply else "would close"
    print(f'{verb} {len(rep["closed"])}: {", ".join(rep["closed"]) or "-"}')
    return 0


if __name__ == "__main__":
    sys.exit(main())
