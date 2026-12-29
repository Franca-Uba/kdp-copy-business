# Agent contract

Every agent (G0–G7) is a named, inspectable stage (AK-13). Agents never call each
other directly. Each one reads the files it needs and writes typed files, so the
pipeline can be resumed, inspected and shown on the dashboard.

Several sessions build agents at the same time. These rules stop them colliding.

## Files each agent owns

| Path | What |
|---|---|
| `tools/agents/<agent_id>.py` (or an existing `tools/*.py`) | the agent itself |
| `tests/test_<agent_id>.py` | its tests, including broken input |
| `data/state/<agent_id>.json` | its current state, rewritten on every run |
| `data/needs/<agent_id>.json` | what it needs from the owner (may be `[]`) |
| `docs/research/<agent_id>.md` | the "masterminds" research and the reuse decision |
| `out/<book_id>/...` | per-book outputs (git-ignored; examples go in `examples/`) |

**Don't edit** another agent's files, `tools/dashboard.py` (dashboard ticket only),
`HANDOVER.md` or `CLAUDE.md` (lead session only). If you need a change there, say so
in your Jira comment and the lead will make it.

## `data/state/<agent_id>.json`

```json
{
  "agent_id": "g2_concept_writer",
  "name": "Concept Writer",
  "group": "G2",
  "kind": "AI",                       // "code" | "AI" | "you"
  "status": "LIVE",                   // LIVE | PARTLY BUILT | WAITING | BEING BUILT | NOT BUILT YET
  "reason": "one short sentence",
  "ticket": "AK-23",
  "last_run": "2026-11-07T21:00:00Z", // or null
  "last_result": "OK",                // OK | FAILED | SKIPPED | null
  "inputs": ["data/state/g1_keyword_scout.json"],
  "outputs": [{"label": "Concept: Cottagecore Kitchen", "path": "examples/concept_cottagecore.json", "kind": "json"}],
  "metrics": {"concepts_written": 1}, // numbers the dashboard can chart
  "quality": {"checked_by": "g0_verifier", "score": null, "note": "not yet checked"},
  "honesty": "simulated"              // live | delayed | not yet checked | simulated
}
```

Write it atomically: write a temporary file, then rename it over the real one. A
missing or corrupt state file must show on the dashboard as "not yet checked", never
as a crash or as LIVE.

## `data/needs/<agent_id>.json`: things only the owner can do

```json
[{
  "id": "g6_publishers-pinterest-account",
  "what": "Create a Pinterest business account",
  "where": "pinterest.com/business/create (desktop)",
  "why": "Pins can't be posted without it",
  "when": "before marketing week 1",
  "effort": "10 min",
  "blocks": ["g6_publishers"],
  "ticket": "AK-30",
  "kind": "account"                    // account | decision | money | approval | info
}]
```

Optional fields (AK-41):
- `"due": "2026-11-15"`: makes the item urgent when it's within 2 days, or overdue.
- `"check": {...}`: **how the card closes itself (AK-67). Every new card needs one.** See "Cards that close themselves" below.
- `"raised_at": "<iso time>"`: for a card that can come back (a failed backup, a weekly report). Answers older than
  this are ignored, so last week's "done" never hides this week's card.
- `"task": "short-slug"`: groups related asks.
- `"same_as": "<other need id>"`: merges a duplicate into one card.
- `"after": {...}` (AK-77): **the card isn't possible yet.** The dashboard keeps it out of every "needs you" list and
  shows it greyed in a collapsed "⏳ coming later" row with the reason, until every part holds:
  `{"env": ["KEY"], "needs_done": ["<other need id>"], "date": "YYYY-MM-DD", "why": "plain reason"}`.
  `env`: the key name is in `.env`. `needs_done`: that card is answered done or no longer listed. `date`: on or after it.
  Example: TikTok Allow, `{"env": ["TIKTOK_BIZ_APP_ID", "TIKTOK_BIZ_AUTH_URL"], "why": "Only possible after TikTok approves the app"}`.
- A card whose check is `"manual": true` (or that has no check) says on the card that it can't be seen from here,
  so the owner knows her ✓ Done is what counts.
- A card she marked ✓ Done whose own `check` still fails is **reopened** on the dashboard with the plain reason
  ("the key YOUTUBE_API_KEY isn't in the .env file yet"). This uses the card's `env`/`file` check live, or the needs
  checker's `not_met` verdict from a run after her answer. An API error never reopens a card.

Never ask for something Claude can do itself. Money items also go on AK-8.

### Cards that close themselves (AK-67)

the owner must never have to wonder whether something is done. When she has done the real-world step, the card
disappears on its own. `tools/agents/needs_checks.py` runs at the start of every Truth Auditor run (every 15 min).
For each open card it evaluates the card's `check`. Only a **positive, observed fact** closes a card. It then appends
`{"need_id", "at", "text": "Done automatically: <evidence>", "done": true, "by": "needs_checks", "evidence", "check"}`
to `data/inbox/replies.jsonl`. The dashboard shows it as Done, the Jira sync copies it to the ticket, and agents drop it
through `owner_answers.settle`. A missing key, an API error or timeout, or an unreadable file **keeps the card open**.
Each card's latest status and evidence is in `data/truth/needs_checks.json`.

| `check` | Closes when | Example |
|---|---|---|
| `"env": ["KEY"]` | the key **name** is in `.env` (the value is never read into output) | `{"env": ["TIKTOK_BIZ_REFRESH_TOKEN"]}` |
| `"file": "path"` / `"glob": "dir/*.xlsx"` | the file exists / at least one file matches (inside the repo) | `{"glob": "data/kdp_reports/imported/*"}` |
| `"json": {"file", "path", "equals"\|"in"\|"truthy"}` | a value in an agent's state or a ledger. `path` is dotted; `key=value` picks a list element | `{"json": {"file": "data/state/g0_drive_backup.json", "path": "last_result", "equals": "OK"}}` |
| `"jsonl": {"file", "match": {...}}` | a log row has all the match fields (newer than `raised_at`) | `{"jsonl": {"file": "data/ai_usage.jsonl", "match": {"status": "ok"}}}` |
| `"email": {"kind", ...}` | the G8 Email Agent routed that fact to `data/g8/facts.jsonl` | `{"email": {"kind": "book_live", "slug": "toadstool-hollow"}}` |
| `"api": {"probe": name}` | a read-only official API answers. Probes: `gmail_profile`, `youtube_channel`, `youtube_key`, `cf_email_perms`, `cf_destination_verified` | `{"env": ["YOUTUBE_API_KEY"], "api": {"probe": "youtube_key"}}` |
| `"manual": true` | never: it can't be detected, so the card keeps its ✓ Done button | decisions, steps inside KDP or Pinterest |
| `"agent": "<agent_id>"` | never from here: a recurring card that its own agent removes | the weekly KDP report |

- Several keys in one `check` must **all** pass. Cheap local facts are checked first and API probes last.
- A new API probe goes in `PROBES` in `needs_checks.py`. It must be read-only and use an official API (no scraping,
  no UI automation), and it must never put a secret in its evidence. Add a test that shows the card stays open when
  the API is down.
- Cards whose agent doesn't write a `check` yet get one from `KNOWN` in `needs_checks.py`, matched by id.
  The card's own `check` keys win. Prefer writing the check on the card itself.
- Run by hand: `python tools/agents/needs_checks.py` (dry run) or `--apply`. Add `--no-api` to skip network probes.

### Only money depends on the owner: defaults with a veto window (AK-108)

the owner's rule (16 Nov 2026): **"the only thing that should depend on me is money."** Before adding a card, ask:
- **Can it be avoided?** A workaround that removes the ask beats any card (the KDP "live" email gives the Amazon
  link; the category check is a line in the handoff steps).
- **Is it money, a KDP upload or publish, a password, key, terms, or an account change?** Then it is a plain ask, and
  the card says why it has to be her.
- **Anything else becomes a default.** Build it with `tools/agents/defaults.py`:

```python
import defaults as D
item = D.card(AGENT_ID, f"{AGENT_ID}-default-x", "withdraw that post", action="withdraw_post",
              why="plain reason", ticket="AK-nn", prev=old_items)        # "We'll withdraw that post on Wed 19 Nov, 12:00 unless you say no"
items, rows, acted = D.run(root, AGENT_ID, items, act, now)              # BEFORE fa.settle; act(item) -> (ok, detail)
fa.record(root, acted)
```

- The window is 48 h by default (never under 4 h). A rebuilt card keeps its first due time (`prev`).
- **No** answer → vetoed, nothing happens. **✓ Done** → goes ahead now. **Change:/a note** → held until acted on.
- Every outcome goes once to `data/defaults/log.jsonl` (`fired | vetoed | failed`). That log proves a default fired, and
  a need id never fires twice. `D.in_force(root, id)` / `D.vetoed(root, id)` let another agent follow the decision.
- A failing or crashing `act` keeps the card and retries next run. A card with an unreadable due time never fires.
- `D.card` refuses action keys about spending, terms, accounts, keys, logins or KDP.
- List them all: `python tools/agents/defaults.py`.

## the owner's replies

The dashboard writes her answers to `data/inbox/replies.jsonl`
(`{"need_id", "at", "text", "done": true|false}`) and copies each one as a comment on
that item's Jira ticket. Agents and sessions read replies from Jira or from that file.
Never treat a reply as permission for anything paid unless it explicitly says yes to
that spend.

**Acting on replies (AK-52).** Don't parse `replies.jsonl` yourself. Pass your needs items
through `tools/agents/owner_answers.py` before writing them:

```python
import owner_answers as fa
items, acted = fa.settle(root, AGENT_ID, items)   # answered-done asks are dropped
fa.record(root, acted)                             # once each, in data/answers/acted.json
state["answers"] = fa.summary(root, AGENT_ID)
```

- **done**: the ask is dropped. When the item has a `check`, the fact is checked first;
  if it fails, the item stays open, marked `answer.verdict = "unconfirmed"`.
- **no**: the decision is closed as a no.
- **change** or **note**: the item stays open with `answer: {verdict, text, at}`, so act on her words.
- AK-51 post answers (`[post_id] Approved` / `[post_id] Change: ...`) come from `fa.post_reviews`.

Dropping the item is what moves it to "✓ acted on" on the dashboard. Rewrite your `reason`
to report the answer ("the owner picked option C"), not the old ask. The Desk Lead's daily run
calls `fa.deliver_all`, so hand-written needs files get their answers too. The Truth Auditor
flags any agent whose text still asks for something she has answered.

### Who asked, "received", and the trail on the card (AK-87)

- **Who asked** is a chip on every card: 🤖 an agent (the needs file's `agent_id`), ⏰ a dashboard check, or
  💬 a build/ticket session. A card is a session's when it is in `data/needs/g0_lead_session.json` or carries
  `"session": "local_<id>"` (put `"ticket"` on it too).
- **Received** = a row in `data/answers/acted.json` for that answer (`need_id@answer_at`). `fa.record` writes it;
  `acted_at`/`received_at` is when, `by` is who read it (the agent itself, `g0_desk_lead` when the daily Desk Lead
  delivered it, or the session). Rows written before AK-87 have no `by`, so the card names nobody.
- The card shows `✉ sent → 📥 received → ✓ done / acted on`. No receipt 24 h after she answered → "⚠ Not picked up yet".
  A card that vanished with no receipt says so; it never shows as done.
- **Sessions.** The Desk Lead never closes a session's card for it. The lead session, at each step, runs
  `python tools/agents/owner_answers.py sessions`, sends each message to its session with
  `mcp__ccd_session_mgmt__send_message` (or acts on it itself when the card is its own), then records it:
  `python tools/agents/owner_answers.py ack <need_id> <answer_at> --by <local_id>`. A closing answer (Done / no)
  also removes the card from the needs file, so Done closes it everywhere. Scheduled scripts can't message sessions;
  if the lead doesn't relay, the 24 h flag shows it. The Jira copy (every answer with a ticket, via the dashboard's
  sync) is only a record.
- **Guard:** every relayed message says the answer is not permission to spend, post publicly, accept terms or change
  accounts; text shaped like a password or key is never relayed (same rule as the dashboard's Send).

## Spending (AK-65)

Nothing is paid without the owner's explicit yes. Once she has said yes and the money is spent (or a
free signup is made), record it **in the same session**, in one command:

```
python tools/agents/g0_spend_tracker.py add --name "Domain kettleandcrayon.com" --vendor "Cloudflare Registrar" \
    --account owner@example.com --amount 18.44 --currency CAD --period yearly --purchased 2026-11-12 \
    --auto-renew check --manage-url "https://dash.cloudflare.com/" --reason "why we bought it" --ticket AK-8
```

- `--period`: `monthly`, `yearly`, `one-time` or `free`. `--currency` is the currency actually charged; add
  `--amount-cad` when you know the CAD amount on the statement. `--auto-renew check` when you don't know.
- `--unverified` when you couldn't confirm the plan or price yourself.
- Change a field later: `python tools/agents/g0_spend_tracker.py set <id> auto_renew on`. See all: `... list`.
- Then comment on Jira **AK-8** as before. The ledger is `data/spend/ledger.json`; the daily Spend Tracker
  puts a card on the dashboard 30 and 7 days before each renewal, and at once when auto-renew is unknown.

## Work & fixes log (AK-82)
`data/worklog.jsonl` is append-only, one JSON line per note: `{id, at, what, why, status: doing|done|waiting, ticket, area, who, commit}`.
- Write it only through `python tools/worklog.py add`. A later line with the same `id` updates the note.
- The dashboard joins it with merges read from git and tickets In Progress in Jira.
- `python tools/worklog.py check` lists merges with no note.

## How often you run (AK-82)
The dashboard works out on time / late / stopped from `data/supervisor/registry.json` (`max_gap_h` per task) and each agent's own `last_run`.
- A new scheduled agent must be in that registry: either its id under the task's `evidence` as `{"state": "<agent_id>"}`, or in the task's `"agents": [...]` list when a runner script runs it.
- An agent in neither shows as "runs when needed" or "no schedule known".
- Always write `last_run` and `last_result` on every run, including failed ones.

## Dashboard code changes
The dashboard restarts itself within 5 minutes when `tools/dashboard.py`, `worklog.py`, `freshness.py` or `slot_ledger.py` change. A new module the dashboard imports must be added to `CODE_FILES` in `tools/dashboard.py`.
