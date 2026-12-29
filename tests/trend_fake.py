"""A fake YouTube Data API for the Trend Scout tests, built from saved rows (no network)."""
import datetime as dt
import hashlib
import json
import urllib.parse
from pathlib import Path

EVIDENCE = Path(__file__).resolve().parent.parent / "docs" / "research" / "evidence" / "youtube_top_coloring_2026-11-15.json"


def evidence_rows():
    return json.loads(EVIDENCE.read_text(encoding="utf-8"))["rows"]


class FakeYouTube:
    """rows: {id, title, channel, views, secs, days, phrases, desc?}. Counts calls like the real quota."""

    def __init__(self, rows, now, fail_on=None, error=None):
        self.rows, self.now, self.fail_on, self.error = rows, now, fail_on, error
        self.calls = []

    def __call__(self, url):
        kind = url.split("/v3/")[1].split("?")[0]
        q = dict(urllib.parse.parse_qsl(url.split("?", 1)[1]))
        self.calls.append(kind)
        if self.fail_on == kind or self.fail_on == "*":
            raise self.error
        if kind == "search":
            after = dt.datetime.fromisoformat(q["publishedAfter"].replace("Z", "+00:00"))
            days = (self.now - after).days
            hits = [r for r in self.rows if q["q"] in (r.get("phrases") or []) and (r.get("days") or 0) <= days]
            hits.sort(key=lambda r: -(r.get("views") or 0))
            return {"items": [{"id": {"videoId": r["id"]}} for r in hits[:int(q["maxResults"])]]}
        if kind == "videos":
            want = q["id"].split(",")
            out = []
            for r in self.rows:
                if r["id"] in want:
                    out.append({"id": r["id"],
                                "snippet": {"title": r.get("title"), "channelTitle": r.get("channel"),
                                            "channelId": "UC" + hashlib.md5(str(r.get("channel")).encode()).hexdigest()[:20],
                                            "publishedAt": (self.now - dt.timedelta(days=r["days"])).strftime("%Y-%m-%dT%H:%M:%SZ")
                                            if r.get("days") is not None else None,
                                            "description": r.get("desc", "")},
                                "statistics": {"viewCount": str(r["views"])} if r.get("views") is not None else {},
                                "contentDetails": {"duration": f"PT{r['secs']}S"} if r.get("secs") else {}})
            return {"items": out}
        if kind == "channels":
            return {"items": [{"id": c, "statistics": {"viewCount": "1000000", "videoCount": "100"}}
                              for c in q["id"].split(",")]}
        raise AssertionError(kind)
