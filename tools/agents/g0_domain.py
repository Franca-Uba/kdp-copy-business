"""Brand domain check (AK-66, wired in AK-133): is www.kettleandcrayon.com really serving, and does mail for it
route somewhere?

Until AK-133 data/state/g0_domain.json was written by hand on 12 Nov and never again, so its "LIVE" was a
memory, not a measurement (Truth Auditor: "nothing in the real flow runs it"). Now the KDP Supervisor runs
`check_if_due` every few hours and this file measures it:

  * the home page and the TikTok callback page answer HTTP 200 over HTTPS;
  * the domain has MX records (Windows' own nslookup; read-only, no account, no key).

It never changes DNS, Cloudflare or mail settings, and never touches data/needs/g0_domain.json (the cards
the owner answers stay owned by AK-66's work). LIVE only when both pages answer; otherwise PARTLY BUILT with the
exact reason.

    python tools/agents/g0_domain.py          # check now and write data/state/g0_domain.json
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request

AGENT_ID = "g0_domain"
TICKET = "AK-66"
DOMAIN = "kettleandcrayon.com"
PAGES = [("Website on the brand domain", f"https://www.{DOMAIN}/"),
         ("TikTok callback page", f"https://www.{DOMAIN}/tiktok/callback/")]
EVERY_H = 6
REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _iso(t: dt.datetime) -> str:
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def fetch_status(url: str, timeout: float = 8) -> tuple[int | None, str]:
    """(HTTP status, note). None when nothing answered."""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "kdp-domain-check"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, "ok"
    except urllib.error.HTTPError as ex:
        return ex.code, f"HTTP {ex.code}"
    except Exception as ex:  # noqa: BLE001  offline, DNS, TLS: all mean "not answering"
        return None, type(ex).__name__


def mx_hosts(domain: str = DOMAIN, run=subprocess.run) -> tuple[list[str] | None, str]:
    """MX hosts via nslookup. (None, why) when it could not be asked; ([], ...) when there are none."""
    try:
        r = run(["nslookup", "-type=mx", domain], capture_output=True, text=True, timeout=10,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.TimeoutExpired) as ex:
        return None, type(ex).__name__
    hosts = re.findall(r"mail exchanger\s*=\s*(?:\d+\s+)?(\S+)", r.stdout or "", re.I)
    return sorted({h.rstrip(".").lower() for h in hosts}), "ok"


def build_state(now: dt.datetime, pages: list[tuple[str, str, int | None, str]], mx: list[str] | None,
                mx_note: str) -> dict:
    ok_pages = [p for p in pages if p[2] == 200]
    bad = [f"{label} {note if code is None else f'answers {code}'}" for label, _u, code, note in pages if code != 200]
    if mx is None:
        mail = f"mail routing not checked ({mx_note})"
    elif mx:
        mail = f"mail for hello@ routes to {', '.join(mx[:3])}"
    else:
        mail = "no MX records, so mail to hello@ bounces"
    live = len(ok_pages) == len(pages)
    reason = (f"site on www.{DOMAIN} answers ({len(ok_pages)} of {len(pages)} pages); {mail}" if live
              else f"site problem: {'; '.join(bad)}; {mail}")
    return {
        "agent_id": AGENT_ID, "name": "Brand domain", "group": "G0", "kind": "code",
        "status": "LIVE" if live else "PARTLY BUILT", "reason": reason, "ticket": TICKET,
        "last_run": _iso(now), "last_result": "OK" if live else "FAILED",
        "inputs": [f"https://www.{DOMAIN}/", f"DNS MX for {DOMAIN}"],
        "outputs": [{"label": label, "path": url, "kind": "url"} for label, url, _c, _n in pages],
        "metrics": {"hostnames_live": len(ok_pages), "pages_checked": len(pages),
                    "mx_records": None if mx is None else len(mx)},
        "quality": {"checked_by": None, "score": None, "note": "measured each run: HTTP status and DNS MX"},
        "honesty": "live", "ai": False, "ai_what": "code (rules): HTTP and DNS checks, no AI model",
    }


def _write(path: str, obj) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=2, ensure_ascii=False)
    os.replace(tmp, path)


def run(root: str = REPO, now: dt.datetime | None = None, fetch=fetch_status, mx=mx_hosts) -> dict:
    now = now or _now()
    pages = [(label, url, *fetch(url)) for label, url in PAGES]
    hosts, note = mx()
    st = build_state(now, pages, hosts, note)
    _write(os.path.join(root, "data", "state", f"{AGENT_ID}.json"), st)
    return st


def check_if_due(root: str = REPO, now: dt.datetime | None = None, **kw) -> dict | None:
    """Run when the last measurement is older than EVERY_H hours (or missing/unreadable). None when not due."""
    now = now or _now()
    try:
        with open(os.path.join(root, "data", "state", f"{AGENT_ID}.json"), encoding="utf-8") as f:
            last = dt.datetime.strptime(json.load(f)["last_run"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)
        if (now - last).total_seconds() < EVERY_H * 3600:
            return None
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return run(root, now, **kw)


def main(argv=None) -> int:
    st = run(REPO)
    print(f"{st['status']}: {st['reason']}")
    return 0 if st["status"] == "LIVE" else 1


if __name__ == "__main__":
    sys.exit(main())
