"""Book factory (AK-46, agent g0_book_factory): one resumable command from an approved concept to a
finished KDP handoff package.

    python tools/book_factory.py from-backlog mushroom-coloring-book --book-id toadstool-hollow --plan data/plans/toadstool-hollow.json
    python tools/book_factory.py run --book-id cottagecore-kitchen     # advance one book as far as it can go
    python tools/book_factory.py daily                                 # refill the buffer, then advance every unfinished book (Task Scheduler)
    python tools/book_factory.py buffer [--start]                      # AK-97: the 2-book buffer; --start begins the next book if short
    python tools/book_factory.py status [--book-id X]
    python tools/book_factory.py approve-pages --book-id X             # the owner looked at the pages
    python tools/book_factory.py reject-pages --book-id X --pages 14 37   # redo these pages
    python tools/book_factory.py choose-cover --book-id X --option C

Stages (state in out/<book>/factory.json):
  concept -> art -> review -> compose -> gate3 -> cover -> handoff -> disclosure -> marketing -> ledger -> publish

Rules, learnt from Book #1 (AK-43):
- A stage is done only when its output exists AND was built from the current inputs (a fingerprint, as in
  Make/Luigi). Change the inputs (a rejected page, a new page count) and the stages after it rebuild.
- Art is quota-aware. Cloudflare's free 10k neurons buy ~61 images a day, and the cap is enforced late, so an
  overdraft eats the next day. The factory stops itself at a daily call cap (default 55), treats HTTP 429
  "daily free allocation" as a quota stop (g4 only matched "quota"), and resumes the next day.
- Cloudflare's NSFW filter has false positives ("cat inside a hot pot"); the factory rewords and retries once.
- A page that fails preflight on two separate runs is swapped for a spare scene; with no spares left it is
  reworded once (no petal/leaf detail), then replaced by a fresh bold scene built from the concept after every
  further failing night (AK-132). One page never stops a book.
- Interiors are single-sided when the concept says so; Gate 3 ignores repeated blank backs (fixed in AK-43).
- The real page count is written back into the concept (build_handoff reads it), and the cover wrap is rebuilt
  whenever the page count changes, because the spine width depends on it.
- KDP's AI-text answer comes from concept provenance (build_handoff, AK-43); G5 checks the package.
- The factory never logs a slot-ledger line itself (a draft counts against the weekly limit). It writes the
  exact command for the owner to run once she has published.
- Anything only the owner can do (pick a cover, approve the pages, publish) becomes a needs item, never chat.
- No bot touches KDP. Nothing here spends money.
- AK-97, never waste a publishing slot: the factory keeps BUFFER_TARGET (2) finished, checked books (Gate 3 +
  handoff + G5 passed, not yet published) waiting. When finished + in-production books fall below that, the daily
  run starts the top `ready` backlog concept whose plan the Concept AI (AK-99) wrote. One book draws at a time (the
  free Cloudflare allowance is ~29 pages a night), one start a day, and only when the usage governor allows the
  AI work a new book brings (marketing drafts). A 'no' on the Backlog's card for that concept skips it.
"""
from __future__ import annotations

import argparse
import datetime as dt
import glob
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys

# numpy / PIL / pypdf live in the Store Python's user site-packages; the scheduled task runs the regular
# pythonw (the Store alias hangs under Task Scheduler), so add that folder when it exists (as resume_art.py does).
SITE = os.path.expandvars(r"%LOCALAPPDATA%\Packages\PythonSoftwareFoundation.Python.3.13_qbz5n2kfra8p0"
                          r"\LocalCache\local-packages\Python313\site-packages")
if os.path.isdir(SITE) and SITE not in sys.path:
    sys.path.insert(0, SITE)

TOOLS = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(TOOLS)
AGENTS = os.path.join(TOOLS, "agents")
sys.path.insert(0, AGENTS)
sys.path.insert(0, TOOLS)

AGENT_ID = "g0_book_factory"
TICKET = "AK-46"
STAGES = ["concept", "art", "review", "compose", "gate3", "cover", "handoff", "disclosure", "marketing",
          "ledger", "publish"]
LABELS = {"concept": "Concept", "art": "Page art", "review": "Page review", "compose": "Interior",
          "gate3": "Print check", "cover": "Cover", "handoff": "Handoff package", "disclosure": "AI disclosure",
          "marketing": "Marketing drafts", "ledger": "Slot ledger", "publish": "Publish on KDP"}
DEFAULTS = {"daily_calls": 55, "max_attempts": 4, "route": "cloudflare", "cover_route": "hf_space",
            "cover_options": 3, "page_review": "required", "give_up_after_runs": 2, "paper": "white",
            # AK-53: covers in Book #1's cover-C look (series), made right after the concept so the owner can
            # pick while the pages are drawn; publish_due puts a date on the book's needs items.
            "cover_look": "series", "cover_cf_model": "klein", "publish_due": None}
# Words Cloudflare's filter flagged on harmless kitchen scenes, and calmer replacements (AK-43 run logs).
REWORD = [(r"\bhot pots?\b", "pot"), (r"\binside\b", "beside"), (r"\bin the (oven|fire|pot)\b", r"near the \1"),
          (r"\bknives\b", "spoons"), (r"\bknife\b", "spoon"), (r"\bfire\b", "glow"), (r"\bflames?\b", "glow"),
          (r"\bbare\b", "plain"), (r"\bnaked\b", "plain"), (r"\bbloody\b", "red"), (r"\bblood\b", "jam"),
          (r"\bwine\b", "juice"), (r"\bbeer\b", "cider")]


# ---------------------------------------------------------------------------------------------- helpers
def now() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def utc_day() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")


def write_json(path: str, obj) -> None:
    """Atomic: temp file, then rename (AGENT-CONTRACT)."""
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = f"{path}.tmp{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, indent=2, ensure_ascii=False)
        fh.write("\n")
    os.replace(tmp, path)


def read_json(path: str):
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def fingerprint(*parts) -> str:
    """Hash of inputs. Files count by size+mtime (cheap, and changes when they are rewritten)."""
    h = hashlib.sha256()
    for p in parts:
        if isinstance(p, str) and os.path.isfile(p):
            st = os.stat(p)
            h.update(f"F{p}|{st.st_size}|{st.st_mtime_ns}".encode())
        elif isinstance(p, str) and os.path.isdir(p):
            for f in sorted(os.listdir(p)):
                fp = os.path.join(p, f)
                if os.path.isfile(fp):
                    st = os.stat(fp)
                    h.update(f"D{f}|{st.st_size}|{st.st_mtime_ns}".encode())
        else:
            h.update(json.dumps(p, sort_keys=True, default=str).encode())
    return h.hexdigest()[:16]


def run_tool(args: list[str], log) -> tuple[int, str]:
    """Run one existing tool as a child process. Returns (exit code, output). Tests replace this."""
    exe = sys.executable
    if exe.lower().endswith("pythonw.exe") and os.path.exists(exe[:-5] + ".exe"):
        exe = exe[:-5] + ".exe"
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    if os.path.isdir(SITE):
        env["PYTHONPATH"] = SITE + os.pathsep + env.get("PYTHONPATH", "")
    log(f"    $ {os.path.basename(args[0])} {' '.join(args[1:])}")
    try:
        p = subprocess.run([exe] + args, cwd=REPO, env=env, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=3600,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except subprocess.TimeoutExpired:
        return 124, "timed out after an hour"
    out = (p.stdout or "") + (p.stderr or "")
    for ln in out.strip().splitlines()[-12:]:
        log("      " + ln)
    return p.returncode, out


def last_line(out: str) -> str:
    lines = [ln.strip() for ln in (out or "").splitlines() if ln.strip()]
    return lines[-1][:200] if lines else "no output"


class Restart(Exception):
    """the owner sent pages back during review: start again from the art stage in the same run."""


class Stop(Exception):
    """A stage cannot finish now. kind: waiting (quota or the owner) | failed (something is wrong)."""

    def __init__(self, kind: str, reason: str):
        super().__init__(reason)
        self.kind, self.reason = kind, reason


# ---------------------------------------------------------------------------------------------- the book
class Book:
    def __init__(self, root: str, book_id: str, log=None):
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{1,80}", book_id or ""):
            raise Stop("failed", f"book id {book_id!r} must be lower-case letters, digits and dashes")
        self.root, self.id = root, book_id
        self.dir = os.path.join(root, "out", book_id)
        self.path = os.path.join(self.dir, "factory.json")
        self._log = log or print
        self.notes: list[str] = []
        self.f = self.load()

    def p(self, *parts) -> str:
        return os.path.join(self.dir, *parts)

    def rel(self, path: str) -> str:
        return os.path.relpath(path, self.root).replace("\\", "/")

    def log(self, msg: str) -> None:
        self._log(msg)
        try:
            os.makedirs(self.dir, exist_ok=True)
            with open(self.p("factory.log"), "a", encoding="utf-8") as fh:
                fh.write(f"{now()} {msg}\n")
        except OSError:
            pass

    def load(self) -> dict:
        blank = {"book_id": self.id, "created": now(), "settings": dict(DEFAULTS), "stages": {},
                 "checkpoints": {}, "art": {"days": [], "fail_runs": {}, "swaps": []}}
        if not os.path.exists(self.path):
            return blank
        try:
            f = read_json(self.path)
            if not isinstance(f, dict) or not isinstance(f.get("stages", {}), dict):
                raise ValueError("not a factory object")
        except (OSError, ValueError) as e:
            bad = f"{self.path}.corrupt-{dt.datetime.now().strftime('%Y%m%d-%H%M%S')}"
            os.replace(self.path, bad)
            self.notes.append(f"factory.json was unreadable ({type(e).__name__}); kept as {os.path.basename(bad)} "
                              "and rebuilt from the files on disk (stages are re-checked, art is kept)")
            return blank
        for k, v in blank.items():
            f.setdefault(k, v)
        f["settings"] = {**DEFAULTS, **(f.get("settings") or {})}
        for k, v in blank["art"].items():
            f["art"].setdefault(k, v)
        return f

    def save(self) -> None:
        self.f["updated"] = now()
        write_json(self.path, self.f)

    @property
    def s(self) -> dict:
        return self.f["settings"]

    def concept(self) -> dict:
        return read_json(self.p("concept.json"))

    def set_stage(self, name: str, status: str, reason: str, fp: str | None = None, **extra) -> None:
        self.f["stages"][name] = {"status": status, "reason": reason, "at": now(), "fp": fp, **extra}

    def fresh(self, name: str, fp: str, outputs: list[str]) -> bool:
        st = self.f["stages"].get(name) or {}
        return st.get("status") == "done" and st.get("fp") == fp and all(os.path.exists(o) for o in outputs)


# ---------------------------------------------------------------------------------------------- scenes
def planned_count(c: dict) -> int:
    n = c.get("design_count") or len(c.get("page_plan") or [])
    if not isinstance(n, int) or n < 1:
        raise Stop("failed", "the concept has no design_count or page_plan, so the factory can't tell how many pages to make")
    return n


def load_scenes(b: Book, c: dict) -> list[str]:
    """The factory's working scene list: planned positions first, spares after. Created once."""
    work = b.p("factory-scenes.txt")
    if not os.path.exists(work):
        src = b.p("scenes.txt")
        if os.path.exists(src):
            with open(src, encoding="utf-8") as fh:
                lines = [ln.strip() for ln in fh if ln.strip() and not ln.lstrip().startswith("#")]
        elif c.get("scenes"):
            lines = [str(x).strip() for x in c["scenes"] if str(x).strip()]
        else:
            lines = [str(x.get("subject") if isinstance(x, dict) else x).strip() for x in c.get("page_plan") or []]
            lines = [x for x in lines if x and x != "None"]
        with open(work, "w", encoding="utf-8") as fh:
            fh.write("# Book factory scene list (AK-46). Lines after the planned count are spares.\n")
            fh.write("\n".join(lines) + "\n")
    with open(work, encoding="utf-8") as fh:
        return [ln.strip() for ln in fh if ln.strip() and not ln.lstrip().startswith("#")]


def save_scenes(b: Book, scenes: list[str]) -> None:
    with open(b.p("factory-scenes.txt"), "w", encoding="utf-8") as fh:
        fh.write("# Book factory scene list (AK-46). Lines after the planned count are spares.\n")
        fh.write("\n".join(scenes) + "\n")


def page_file(b: Book, i: int, scene: str) -> str:
    import g4_art_generator as g4
    return b.p("art", f"{i:03d}-{g4.slug(scene)}.png")


# AK-56: the G2 metadata chain after the Concept Writer, in dependency order (title and keywords both
# refuse a concept without a differentiation PASS). Each step is skipped when the concept already holds
# what it writes, so a chain a Claude session ran by hand (Book #1) is never redone.
G2_CHAIN = [
    ("g2_differentiator.py", "differentiation PASS",
     lambda c: (c.get("differentiation") or {}).get("verdict") == "PASS"),
    ("g2_title_subtitle.py", "title checks", lambda c: bool(c.get("title_checks"))),
    ("g2_keyword_category.py", "keyword report", lambda c: bool(c.get("keyword_report"))),
    # AK-134: the 7 boxes and categories re-chosen from real Canopy autocomplete (<= 10 requests, purpose
    # "keywords"). Never blocks a book: with no key, no budget or too little data it leaves the AK-32 picks.
    ("g2_keyword_research.py", "keyword research", lambda c: bool(c.get("keyword_research"))),
]
OPTIONAL_G2 = {"g2_keyword_research"}
G2_EXIT = {3: "SHARPEN: too few open angles; sharpen the angle in brief.json",
           4: "BLOCK: too close to a competitor or one of our own books"}


def g2_metadata(b: Book, cp: str, gate1: str, brief: str) -> list[str]:
    """Run the G2 steps the concept is still missing. Returns the agents run; raises Stop on a refusal."""
    ran = []
    for script, what, done in G2_CHAIN:
        aid = script[:-3]
        with open(cp, encoding="utf-8") as fh:
            c = json.load(fh)
        if done(c):
            continue
        if aid in OPTIONAL_G2 and os.path.exists(os.path.join(os.path.dirname(cp), "keyword-research.json")):
            continue                                   # tried already (spent or not): never pay twice for a refusal
        args = {"g2_differentiator": ["--concept", cp, "--gate1", gate1, "--out", cp],
                "g2_title_subtitle": ["--concept", cp, "--brief", brief, "--out", cp, "--register"],
                "g2_keyword_category": ["--concept", cp, "--gate1", gate1, "--brief", brief, "--out", cp],
                "g2_keyword_research": ["run", os.path.dirname(cp), "--live", "--apply", "--kit"]}[aid]
        rc, out = run_tool([os.path.join(AGENTS, script)] + args, b.log)
        if rc and aid in OPTIONAL_G2:
            b.log(f"    {aid} left the AK-32 keywords in place: {last_line(out)}")
            continue
        if rc:
            why = G2_EXIT.get(rc, last_line(out)) if aid == "g2_differentiator" else last_line(out)
            raise Stop("failed", f"G2 {aid} refused the concept: {why}")
        with open(cp, encoding="utf-8") as fh:
            if not done(json.load(fh)):
                raise Stop("failed", f"G2 {aid} exited OK but wrote no {what} into {b.rel(cp)}")
        ran.append(aid)
    return ran


# ---------------------------------------------------------------------------------------------- stages
def stage_concept(b: Book) -> None:
    cp = b.p("concept.json")
    gate1, brief = b.p("gate1.json"), b.p("brief.json")
    g2_ran, g2_note = [], ""
    if not os.path.exists(cp):
        if os.path.exists(gate1) and os.path.exists(brief):
            rc, out = run_tool([os.path.join(AGENTS, "g2_concept_writer.py"), "--gate1", gate1, "--brief", brief,
                                "--out", cp], b.log)
            if rc or not os.path.exists(cp):
                raise Stop("failed", f"G2 concept writer refused the brief: {last_line(out)}")
        else:
            raise Stop("failed", f"no concept: {b.rel(cp)} is missing (and no gate1.json + brief.json to build one). "
                                 "A concept must pass Gate 1 and G2 before the factory can start")
    try:
        c = b.concept()
    except (OSError, ValueError) as e:
        raise Stop("failed", f"{b.rel(cp)} is not valid JSON ({type(e).__name__}); fix or re-run G2")
    if (b.f["stages"].get("concept") or {}).get("status") != "done":
        if os.path.exists(gate1) and os.path.exists(brief):
            g2_ran = g2_metadata(b, cp, gate1, brief)
            c = brand_and_provenance(b, b.concept(), brief)
            g2_note = f"; G2 metadata: {', '.join(a.removeprefix('g2_') for a in g2_ran) or 'already done'}"
        elif not all(done(c) for _, _, done in G2_CHAIN):
            g2_note = "; G2 metadata: hand-written concept (no gate1.json + brief.json to re-check it)"
    missing = [k for k in ("concept_id", "title", "subtitle", "description", "keywords", "categories", "provenance")
               if not c.get(k)]
    if missing:
        raise Stop("failed", f"the concept is missing {', '.join(missing)}; re-run the G2 chain")
    planned_count(c)
    fp = fingerprint({k: v for k, v in c.items() if k not in ("page_count", "cover_file")})
    prev = b.f["stages"].get("concept") or {}
    if prev.get("status") == "done" and prev.get("fp") == fp:
        return
    scenes = load_scenes(b, c)
    if len(scenes) < planned_count(c):
        raise Stop("failed", f"only {len(scenes)} scenes for {planned_count(c)} planned pages; add scenes to factory-scenes.txt")
    # Devil's Advocate: find this concept in the record, or run the code review once.
    rec_path = os.path.join(b.root, "data", "devils_advocate", "record.jsonl")
    verdict = None
    if os.path.exists(rec_path):
        with open(rec_path, encoding="utf-8") as fh:
            for ln in fh:
                try:
                    r = json.loads(ln)
                except ValueError:
                    continue
                if r.get("concept_id") == c["concept_id"]:
                    verdict = r.get("verdict")
    if verdict is None and prev.get("fp") == fp and prev.get("devils_advocate"):
        verdict = prev["devils_advocate"]
    if verdict is None:
        rc, out = run_tool([os.path.join(AGENTS, "g0_devils_advocate.py"), "--root", b.root, "review", cp, "--json"], b.log)
        m = re.search(r'"verdict":\s*"([A-Z ]+)"', out)
        if not m:
            raise Stop("failed", f"Devil's Advocate did not give a verdict: {last_line(out)}")
        verdict = m.group(1)
    if verdict == "OBJECT" and not b.f["checkpoints"].get("concept_go"):
        raise Stop("waiting", "the Devil's Advocate objects to this concept; waiting for the owner's go-ahead")
    b.set_stage("concept", "done", f"{c['title']}: {planned_count(c)} designs, Devil's Advocate {verdict}{g2_note}",
                fp, devils_advocate=verdict, g2_ran=g2_ran)


BRAND_AUTHOR = "Kettle & Crayon"
TEXT_WHO = ("Title, subtitle and description drafted by a Claude session (G2 brief) and checked by the G2 agents. "
            "The interior only adds a title page, a copyright line and a Test-your-colors heading.")


def brand_and_provenance(b: Book, c: dict, brief: str) -> dict:
    """After G2 (AK-53): the brand author (not KDP's account-name placeholder), the brief's cover scenes for G3's
    series look, and the AI provenance that KDP's disclosure answers and G5 read. Never overwrites what is set."""
    changed = False
    if not c.get("author") or str(c["author"]).startswith("LEAVE AS"):
        c["author"], changed = BRAND_AUTHOR, True
    try:
        bj = read_json(brief)
        if isinstance(bj.get("cover_scenes"), list) and not c.get("cover_scenes"):
            c["cover_scenes"], changed = bj["cover_scenes"], True
    except (OSError, ValueError, AttributeError):
        pass
    if not c.get("provenance"):
        c["provenance"], changed = {"text": "ai", "images": "ai", "translations": "none", "text_who": TEXT_WHO}, True
    if changed:
        write_json(b.p("concept.json"), c)
    return c


def from_backlog(root: str, cid: str, book_id: str, plan: str, route: str | None = None) -> int:
    """`from-backlog`: write gate1.json + brief.json for an approved backlog candidate (tools/backlog_bridge.py),
    then start the book's factory.json so the daily run picks it up."""
    import backlog_bridge as BB
    try:
        BB.from_backlog(root, cid, book_id, plan)
    except BB.Refusal as e:
        print(f"refused: {e}")
        return 2
    b = Book(root, book_id)
    if route:
        b.s["route"] = route
    b.f.setdefault("source", {"backlog_id": cid, "at": now()})
    b.save()
    print(f"out/{book_id}/ is ready for: python tools/book_factory.py run --book-id {book_id}")
    return 0


SIMPLE = "simple scene with large open shapes and few small details"
BUSY = [(r"\b(overgrown with|covered in|smothered in|full of|crowded with|surrounded by)\b", "with"),
        (r"\b(lots of|many|dozens of|hundreds of)\b", "a few"),
        # AK-132: subjects that draw as hundreds of tiny strokes (petals, leaves, lattice) fail as specks however
        # the sentence is phrased: Love Letters page 48 ("gate arch with roses") failed 8 attempts on 2 nights.
        (r"\broses\b", "one big rose"), (r"\b(flowers|blossoms|petals)\b", "two big flowers"),
        (r"\b(leaves|ivy|vines|foliage)\b", "a few big leaves"), (r"\b(lattice|trellis|lace|brickwork)\b", "plain"),
        (r"\b(string lights|fairy lights)\b", "a lantern"), (r"\bsnowflakes\b", "a few big snowflakes")]


def simplify_scene(scene: str) -> str:
    """One calmer wording for a scene that keeps failing preflight on specks/hatching/grey: fewer busy words,
    no petal/leaf/lattice subjects, and an explicit ask for large open shapes. Used once per page."""
    s = scene
    for rx, rep in BUSY:
        s = re.sub(rx, rep, s, flags=re.I)
    return f"{s.rstrip(' ,.')}, {SIMPLE}"


# AK-132: the last rung of the ladder, so one page can never stop a book. A fresh scene is built from the
# book's own concept: its recurring character (the "thread") or an animal from its page plan, in a bold
# composition with few objects and no petal/leaf detail. Deterministic (no AI call, no quota), and the pool is
# characters x templates, so a page that keeps failing gets a different fresh scene every night.
ANIMALS = ("mouse", "rabbit", "bunny", "fox", "bear", "hedgehog", "owl", "frog", "squirrel", "cat", "kitten",
           "dog", "puppy", "badger", "otter", "duck", "goose", "sparrow", "robin", "deer", "raccoon", "mole",
           "snail", "bee", "ladybug", "turtle", "lamb", "pig", "goat", "cow", "hen", "chick", "swan", "bird")
FRESH = ("{a} holding one big {m} with both paws, close-up, plain background",
         "{a} waving from a round window in a plain wooden door",
         "{a} sitting in a big round armchair with a large mug",
         "{a} carrying a large parcel tied with a wide ribbon",
         "{a} asleep in a big teacup with a round pillow",
         "{a} reading a big {m} on a plain wooden bench",
         "{a} peeking out from behind a big round teapot",
         "{a} standing on a tree stump holding a big {m}",
         "two {p} sharing one big cake on a plain table",
         "{a} riding a big bicycle with one {m} in the basket")


def concept_animals(c: dict, scenes: list[str]) -> list[str]:
    """The book's own characters: the thread's animal first, then animals in the page plan, in order."""
    text = " ".join([str(c.get("thread") or "")]
                    + [str(x.get("subject") if isinstance(x, dict) else x) for x in (c.get("page_plan") or [])]
                    + list(scenes))
    found = []
    for m in re.finditer(r"\b(" + "|".join(ANIMALS) + r")(?:s|es)?\b", text, re.I):
        w = m.group(1).lower()
        if w not in found:
            found.append(w)
    return found or ["mouse", "rabbit", "fox"]


def fresh_scene(c: dict, scenes: list[str], used: list[str], page: int) -> str | None:
    """A new bold scene for `page` that is not in the book and was not tried before; None only when the whole
    characters x templates pool is used up."""
    theme = f"{c.get('theme') or ''} {c.get('niche_keyword') or ''} {c.get('title') or ''}".lower()
    motif = "heart-shaped card" if re.search(r"valentin|love|heart", theme) else \
        "pumpkin" if "autumn" in theme or "halloween" in theme else "teapot" if "tea" in theme else "envelope"
    have = {s.strip().lower() for s in scenes} | {u.strip().lower() for u in used}
    animals = concept_animals(c, scenes)
    pool = [(t, a) for a in animals for t in FRESH]
    # The thread character first (it "appears in every scene"); different pages start at different templates.
    start = (page * 7) % len(FRESH)
    for k in range(len(pool)):
        t, a = pool[(start + k) % len(pool)]
        plural = a + ("es" if a.endswith(("x", "s")) else "s") if a not in ("mouse", "goose", "deer", "sheep") \
            else {"mouse": "mice", "goose": "geese"}.get(a, a)
        art = "An" if a[0] in "aeiou" else "A"
        s = t.format(a=f"{art} {a}", m=motif, p=plural)
        s = f"{s[0].upper()}{s[1:]}, {SIMPLE}"
        if s.lower() not in have:
            return s
    return None


def quota_file(b: Book) -> str:
    return os.path.join(b.root, "out", "factory-quota.json")


def art_style(c: dict) -> str:
    """AK-144: a kids concept is drawn in the kids style; everything else in bold-easy (the adult books).
    Kids = its main keyword is a kids phrasing, or its audience/subtitle names children."""
    import g1_backlog as BL
    kw = str((c.get("keywords") or [""])[0] or "")
    said = " ".join([str(c.get("subtitle") or "")] + [str(a) for a in (c.get("audience") or [])])
    return "kids-bold" if BL.audience(kw) == "kids" or BL.audience(said) == "kids" else "bold-easy"


def stage_art(b: Book) -> None:
    import g4_art_generator as g4
    c = b.concept()
    n = planned_count(c)
    scenes = load_scenes(b, c)
    fp = fingerprint(b.p("concept.json"), scenes[:n])
    targets = [page_file(b, i, s) for i, s in enumerate(scenes[:n], 1)]
    if b.fresh("art", fp, targets):
        return
    have = sum(os.path.exists(t) for t in targets)
    if have == n:
        b.set_stage("art", "done", f"all {n} pages passed preflight", fp)
        return

    route = b.s["route"]
    q = {}
    try:
        q = read_json(quota_file(b))
    except (OSError, ValueError):
        q = {}
    day = q.get(utc_day()) or {"calls": 0, "exhausted": False}
    if route != "placeholder" and (day["exhausted"] or day["calls"] >= b.s["daily_calls"]):
        raise Stop("waiting", f"{have} of {n} pages done; today's image allowance is used "
                              f"({day['calls']} calls); resumes after 00:00 UTC (7 pm Toronto)")

    real_generate = g4.ib.generate
    calls = {"n": 0}

    def capped(rt, prompt, seed, w, h, **kw):
        if rt != "placeholder" and day["calls"] + calls["n"] >= b.s["daily_calls"]:
            raise g4.ib.BackendError("quota: the factory's daily call cap is reached")
        tries = [prompt]
        reworded = prompt
        for pat, rep in REWORD:
            reworded = re.sub(pat, rep, reworded, flags=re.I)
        if reworded != prompt:
            tries.append(reworded)
        for k, pr in enumerate(tries):
            calls["n"] += 1
            try:
                im, prov = real_generate(rt, pr, seed, w, h, **kw)
                if k:
                    prov = {**prov, "reworded_from": prompt}
                return im, prov
            except g4.ib.BackendError as e:
                msg = str(e).lower()
                if "429" in msg or "allocation" in msg or "quota" in msg or "rate limit" in msg:
                    day["exhausted"] = True
                    raise g4.ib.BackendError(f"quota: {e}") from e
                if "nsfw" in msg and k + 1 < len(tries) and day["calls"] + calls["n"] < b.s["daily_calls"]:
                    b.log(f"    safety filter flagged a harmless prompt; retrying reworded")
                    continue
                raise

    g4.ib.generate = capped
    try:
        rc = g4.main(["run", "--concept", b.p("concept.json"), "--scenes", b.p("factory-scenes.txt"),
                      "--book-id", b.id, "--out", b.p("art"), "--route", route, "--style", art_style(c),
                      "--limit", str(n), "--max-attempts", str(b.s["max_attempts"]),
                      "--state-dir", os.path.join(b.root, "data", "state")])
    except (ValueError, OSError) as e:
        raise Stop("failed", f"G4 could not start: {e}")
    finally:
        g4.ib.generate = real_generate
    day["calls"] += calls["n"]
    q[utc_day()] = day
    write_json(quota_file(b), q)

    try:
        rep = read_json(b.p("art", "report.json"))
    except (OSError, ValueError):
        rep = {"pages": [], "stopped_by_quota": False}
    have = sum(os.path.exists(t) for t in targets)
    b.f["art"]["days"].append({"utc_day": utc_day(), "calls": calls["n"], "pages_done": have})

    # Pages that used every attempt and still failed preflight (not cut short by quota).
    swapped = []
    for pg in rep.get("pages", []):
        i = pg.get("page")
        if not isinstance(i, int) or i > n or pg.get("status") == "OK":
            continue
        tried = [a for a in pg.get("attempts", []) if "problems" in a]
        if len(tried) < b.s["max_attempts"]:
            continue
        runs = b.f["art"]["fail_runs"].get(str(i), 0) + 1
        b.f["art"]["fail_runs"][str(i)] = runs
        # AK-132: a page already swapped once is clearly a hard subject; the next rung comes after one failing
        # night, not two, so the book loses at most a night per rung.
        limit = 1 if any(s.get("page") == i for s in b.f["art"]["swaps"]) else b.s["give_up_after_runs"]
        if runs >= limit:
            if len(scenes) > n:
                spare = scenes.pop(n)
                old = scenes[i - 1]
                scenes[i - 1] = spare
                b.f["art"]["swaps"].append({"page": i, "dropped": old, "spare": spare, "at": now()})
                b.f["art"]["fail_runs"][str(i)] = 0
                swapped.append(i)
            elif SIMPLE not in scenes[i - 1]:
                # AK-53 (14 Nov): no spares left. Busy subjects ("overgrown with honeysuckle") fail as specks and
                # grey shading every time; one simpler rewording fixed Toadstool Hollow's page 31 first try.
                old = scenes[i - 1]
                scenes[i - 1] = simplify_scene(old)
                b.f["art"]["swaps"].append({"page": i, "dropped": old, "simplified": scenes[i - 1], "at": now()})
                b.f["art"]["fail_runs"][str(i)] = 0
                swapped.append(i)
            else:
                # AK-132: the AK-53 ladder ended here with a stop ("reword that line"), which is how Love Letters
                # stood still on 22 Nov. Now a fresh scene from the concept replaces it, every failing night.
                used = b.f["art"].setdefault("fresh_used", [])
                old = scenes[i - 1]
                new = fresh_scene(c, scenes, used, i)
                if not new:
                    save_scenes(b, scenes)
                    raise Stop("failed", f"page {i} failed preflight with every fresh scene the factory can make "
                                         f"({len(used)} tried); add spare scenes to factory-scenes.txt")
                scenes[i - 1] = new
                used.append(new)
                b.f["art"]["swaps"].append({"page": i, "dropped": old, "fresh": new, "at": now()})
                b.f["art"]["fail_runs"][str(i)] = 0
                swapped.append(i)
    if swapped:
        save_scenes(b, scenes)
        b.log(f"    swapped a spare, simpler or fresh scene into pages {swapped}")
    if have == n and not swapped:
        b.set_stage("art", "done", f"all {n} pages passed preflight", fp)
        return
    left = n - have
    if day["exhausted"] or rep.get("stopped_by_quota") or day["calls"] >= b.s["daily_calls"]:
        raise Stop("waiting", f"{have} of {n} pages done; today's image allowance is used; "
                              f"about {max(1, -(-left // 29))} more day(s) at ~29 pages a day")
    errs = [a["error"] for p in rep.get("pages", []) for a in p.get("attempts", []) if a.get("error")]
    if len(errs) >= 3 and not swapped:
        raise Stop("failed", f"{have} of {n} pages done; the image route keeps failing: {errs[-1][:160]}")
    raise Stop("waiting", f"{have} of {n} pages done; {left} still to make (retried on the next run)")


def finish_pages(b: Book, srcs: list[str], final: str, style: str) -> dict:
    """AK-201: copy the accepted pages into final-art at one line weight. A page drawn before the print check
    existed (a book already half made) is thickened to the style's weight as far as its spaces allow, so one
    book never mixes thin and bold pages. Every page is measured at print size into final-art-quality.json;
    pages still outside the bold-easy limits are listed in the log (they were accepted under the old rules)."""
    import line_art_quality as laq
    from PIL import Image
    rows = []
    for i, s in enumerate(srcs, 1):
        dst = os.path.join(final, f"{i:03d}-{os.path.basename(s)}")
        add = 0.0
        try:
            with Image.open(s) as im:
                im.load()
                page, add = laq.thicken(im, style)
            if add:
                page.save(dst, dpi=(300, 300))
            else:
                shutil.copy2(s, dst)
            with Image.open(dst) as im:
                m = laq.measure(im)
            rows.append({"page": i, "file": os.path.basename(dst), "added_mm": add, **m,
                         "problems": laq.problems(m, style)})
        except (OSError, ValueError) as e:
            shutil.copy2(s, dst)
            rows.append({"page": i, "file": os.path.basename(dst), "problems": [f"not measured ({type(e).__name__})"]})
    flagged = [r["page"] for r in rows if r["problems"]]
    rep = {"style": style, "at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
           "pages": len(rows), "flagged": flagged,
           "median_line_mm": round(sorted(r.get("line_mm", 0) for r in rows)[len(rows) // 2], 2) if rows else None,
           "rows": rows}
    write_json(b.p("final-art-quality.json"), rep)
    b.log(f"    print check ({style}): median line {rep['median_line_mm']} mm; "
          f"{len(flagged)} of {len(rows)} pages outside the limits" + (f" ({flagged[:12]})" if flagged else ""))
    return rep


def stage_review(b: Book) -> None:
    import g4_art_generator as g4
    c = b.concept()
    n = planned_count(c)
    scenes = load_scenes(b, c)[:n]
    srcs = [page_file(b, i, s) for i, s in enumerate(scenes, 1)]
    missing = [i for i, s in enumerate(srcs, 1) if not os.path.exists(s)]
    if missing:
        raise Stop("failed", f"pages {missing} are missing; the art stage must finish first")
    fp = fingerprint(srcs)
    final = b.p("final-art")
    if (b.f["stages"].get("review") or {}).get("fp") != fp or not os.path.isdir(final):
        shutil.rmtree(final, ignore_errors=True)
        os.makedirs(final)
        finish_pages(b, srcs, final, art_style(c))
        os.makedirs(b.p("review"), exist_ok=True)
        g4.contact_sheet([(s, f"{i:03d} {scenes[i - 1]}") for i, s in enumerate(srcs, 1)],
                         b.p("review", "pages-sheet.png"))
        b.set_stage("review", "waiting", "pages ready for the owner's look", fp)
    ok = b.f["checkpoints"].get("pages_ok_fp") == fp or b.s["page_review"] == "skip"
    if not ok:
        ok = apply_page_replies(b, fp)
    if not ok and default_outcome(b, "pages") == "fired":              # AK-132: she had her window; go ahead
        b.f["checkpoints"]["pages_ok_fp"] = fp
        b.log("  Page review: approved by default (the machine checks passed; no reply in the window)")
        ok = True
    if not ok:
        raise Stop("waiting", f"all {n} pages made; waiting for the owner to look over the page sheet")
    b.set_stage("review", "done", "pages approved" if b.s["page_review"] != "skip" else "page review switched off", fp)


def need_id(b: Book, what: str) -> str:
    return f"{AGENT_ID}-{b.id}-{what}"


def replies_for(b: Book, nid: str) -> list[dict]:
    path = os.path.join(b.root, "data", "inbox", "replies.jsonl")
    out = []
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            for ln in fh:
                try:
                    r = json.loads(ln)
                except ValueError:
                    continue
                if isinstance(r, dict) and r.get("need_id") == nid:
                    out.append(r)
    return out


def apply_page_replies(b: Book, fp: str) -> bool:
    seen = set(b.f["checkpoints"].get("replies_seen", []))
    approved = False
    for r in replies_for(b, need_id(b, "pages")):
        key = f'{r.get("at")}|{r.get("text")}'
        if key in seen:
            continue
        seen.add(key)
        text = str(r.get("text") or "")
        nums = [int(x) for x in re.findall(r"\b(\d{1,3})\b", text)] if re.search(r"redo|reject|again|replace", text, re.I) else []
        if nums and reject_pages(b, nums):
            b.f["checkpoints"]["replies_seen"] = sorted(seen)
            raise Restart()
        elif r.get("done") or re.search(r"\b(ok|okay|approved?|yes|good|fine|looks? good)\b", text, re.I):
            approved = True
    b.f["checkpoints"]["replies_seen"] = sorted(seen)
    if approved:
        b.f["checkpoints"]["pages_ok_fp"] = fp
    return approved


def reject_pages(b: Book, pages: list[int]) -> list[int]:
    c = b.concept()
    n = planned_count(c)
    scenes = load_scenes(b, c)
    os.makedirs(b.p("art", "rejected"), exist_ok=True)
    done = []
    for i in pages:
        if 1 <= i <= n:
            f = page_file(b, i, scenes[i - 1])
            if os.path.exists(f):
                os.replace(f, b.p("art", "rejected", f"{dt.datetime.now().strftime('%Y%m%d%H%M%S')}-{os.path.basename(f)}"))
                done.append(i)
    b.f["stages"].pop("art", None)
    b.f["stages"].pop("review", None)
    b.log(f"    rejected pages {done}; they are regenerated on the next run")
    return done


FRONT_LAYOUT_VERSION = 2     # AK-113: bump when the title-page layout changes, so cached pages are redrawn
FRONT_W, FRONT_H = 2550, 3300
FRAME = (300, 300, FRONT_W - 300, FRONT_H - 300)
FRAME_W = 10
TEXT_PAD = 120               # AK-113: text keeps 120px (0.4in) clear of the frame's inner edge on every side


class FrontLayoutError(ValueError):
    pass


def fit_lines(d, text: str, font_fn, max_w: int, sizes: range, max_lines: int) -> tuple[int, list[str]]:
    """AK-113: the largest size at which `text`, word-wrapped, fits max_w in at most max_lines lines.

    Before 16 Nov the subtitle was drawn on one line at a fixed 100px, whatever its length, so
    "Tiny Mushroom Houses and Woodland Neighbors" ran through the frame on both sides of a published book.
    Raises FrontLayoutError rather than drawing text that does not fit.
    """
    words = text.split()
    for size in sizes:
        f = font_fn(size)
        lines, cur = [], ""
        for w in words:
            cand = f"{cur} {w}".strip()
            if not cur or d.textlength(cand, font=f) <= max_w:
                cur = cand
            else:
                lines.append(cur)
                cur = w
        if cur:
            lines.append(cur)
        if len(lines) <= max_lines and all(d.textlength(ln, font=f) <= max_w for ln in lines):
            return size, lines
    raise FrontLayoutError(f"{text!r} does not fit {max_w}px in {max_lines} line(s) even at {sizes[-1]}px")


def draw_title_page(c: dict):
    """AK-113: the title page plus the box of every text line drawn, so tests and Gate 3 can measure them."""
    from PIL import Image, ImageDraw
    import g3_cover_generator as g
    W, H = FRONT_W, FRONT_H
    left, top, right, bottom = FRAME[0] + FRAME_W + TEXT_PAD, FRAME[1] + FRAME_W + TEXT_PAD, \
        FRAME[2] - FRAME_W - TEXT_PAD, FRAME[3] - FRAME_W - TEXT_PAD
    max_w = right - left
    p = Image.new("L", (W, H), 255)
    d = ImageDraw.Draw(p)
    d.rounded_rectangle(list(FRAME), radius=60, outline=0, width=FRAME_W)
    boxes = []

    def put(lines, font, y, gap):
        for ln in lines:
            d.text((W // 2, y), ln, font=font, fill=0, anchor="mt")
            boxes.append({"text": ln, "box": [int(v) for v in d.textbbox((W // 2, y), ln, font=font, anchor="mt")]})
            y += gap
        return y

    size, lines = fit_lines(d, str(c["title"]).upper(), lambda n: g.display_font("rounded", n),
                            max_w, range(240, 99, -10), 3)
    y = put(lines, g.display_font("rounded", size), 900, int(size * 1.1))
    tag = str(c.get("subtitle", "")).split(" - ")[0].strip()
    if tag:
        size, lines = fit_lines(d, tag, lambda n: g.font("serif", n), max_w, range(100, 59, -5), 3)
        y = put(lines, g.font("serif", size), y + 60, int(size * 1.2))
    author = str(c.get("author") or "Kettle & Crayon")
    size, lines = fit_lines(d, author, lambda n: g.font("serif-bold", n), max_w, range(90, 49, -5), 2)
    put(lines, g.font("serif-bold", size), y + 200, int(size * 1.2))
    copy_y = H - 520
    size, lines = fit_lines(d, f"© {dt.date.today().year} {author}. All rights reserved.",
                            lambda n: g.font("serif", n), max_w, range(56, 35, -2), 2)
    put(lines, g.font("serif", size), copy_y, int(size * 1.2))
    for bx in boxes:          # the layout's own check; Gate 3 measures the pixels independently
        x0, y0, x1, y1 = bx["box"]
        if x0 < left or x1 > right or y0 < top or y1 > bottom:
            raise FrontLayoutError(f"{bx['text']!r} at {bx['box']} is outside the text area {[left, top, right, bottom]}")
    body = [bx for bx in boxes if not bx["text"].startswith("©")]
    if body and max(bx["box"][3] for bx in body) > copy_y - 80:
        raise FrontLayoutError("title, subtitle and author run into the copyright line")
    return p, boxes


def make_front(b: Book, c: dict) -> list[str]:
    """Title page and colour-test page, as for Book #1 (make_front.py), text set locally, not by AI."""
    have = sorted(glob.glob(b.p("front", "*.png")))
    stamp = b.p("front", "layout.json")
    try:
        current = read_json(stamp).get("version") == FRONT_LAYOUT_VERSION
    except (OSError, ValueError, AttributeError):
        current = False
    ours = {"front-1-title.png", "front-2-colour-test.png"}
    if have and (current or {os.path.basename(f) for f in have} != ours):
        # AK-113: the factory's own pages from an older layout are redrawn, not reused forever; hand-made
        # front matter (other names) is kept as it is, and Gate 3's frame check measures it like any page
        return have
    from PIL import Image, ImageDraw
    import g3_cover_generator as g
    W, H = FRONT_W, FRONT_H
    os.makedirs(b.p("front"), exist_ok=True)
    rf = lambda n: g.display_font("rounded", n)
    try:
        p, boxes = draw_title_page(c)
    except FrontLayoutError as e:
        raise Stop("failed", f"the title page does not fit its frame: {e}")
    p.save(b.p("front", "front-1-title.png"), dpi=(300, 300))
    write_json(stamp, {"version": FRONT_LAYOUT_VERSION, "frame": list(FRAME), "text": boxes, "at": now()})
    p = Image.new("L", (W, H), 255)
    d = ImageDraw.Draw(p)
    d.text((W // 2, 380), "TEST YOUR COLORS", font=rf(130), fill=0, anchor="mt")
    for r in range(6):
        for col in range(4):
            x, yy = 330 + col * 470, 820 + r * 380
            d.rounded_rectangle([x, yy, x + 420, yy + 330], radius=40, outline=0, width=8)
    p.save(b.p("front", "front-2-colour-test.png"), dpi=(300, 300))
    return sorted(glob.glob(b.p("front", "*.png")))


def make_back(b: Book, c: dict) -> list[str]:
    """AK-134: the neutral review-request page, last page of every new interior. A concept opts out with
    `"review_page": false`. A page that can't be made never stops the book: it is logged and left out."""
    if c.get("review_page") is False:
        return []
    try:
        import review_request as RR
        out = b.p("interior", "back-review-request.png")
        os.makedirs(os.path.dirname(out), exist_ok=True)
        title = c.get("title") or ""
        marker = out + ".title"
        try:
            same = os.path.exists(out) and open(marker, encoding="utf-8").read() == title
        except OSError:
            same = False
        if not same:                       # rewriting an identical page would change its mtime and rebuild the interior
            RR.render(RR.text(title)).save(out, dpi=(300, 300))
            with open(marker, "w", encoding="utf-8") as fh:
                fh.write(title)
        return [out]
    except Exception as e:                      # noqa: BLE001  (a missing nicety must not block the book)
        b.log(f"    review-request page skipped: {type(e).__name__}: {str(e)[:120]}")
        return []


def single_sided(c: dict) -> bool:
    return "single_sided" in (c.get("angle") or []) or "single-sided" in json.dumps(c.get("style") or {}).lower()


def stage_compose(b: Book) -> None:
    c = b.concept()
    front = make_front(b, c) if int(c.get("front_matter_pages") or 0) else []
    ss = single_sided(c)
    back = make_back(b, c)
    pdf, pages = b.p("interior", "interior.pdf"), b.p("interior", "pages")
    fp = fingerprint(b.p("final-art"), *front, *back, ss)     # AK-113: the files themselves, not just their names
    if b.fresh("compose", fp, [pdf]):
        return
    shutil.rmtree(pages, ignore_errors=True)        # stale pages from a longer earlier build would be counted
    args = [os.path.join(TOOLS, "compose_interior.py"), b.p("final-art"), pages, "--pdf", pdf]
    if ss:
        args.append("--single-sided")
    if front:
        args += ["--front"] + front
    if back:
        args += ["--back"] + back
    rc, out = run_tool(args, b.log)
    count = len(glob.glob(os.path.join(pages, "page_*.png")))
    if rc or not os.path.exists(pdf) or not count:
        raise Stop("failed", f"the composer refused: {last_line(out)}")
    if c.get("page_count") != count:
        b.log(f"    page count {c.get('page_count')} -> {count}; concept updated (the wrap and handoff use it)")
        c["page_count"] = count
        write_json(b.p("concept.json"), c)
    b.f["page_count"] = count
    b.set_stage("compose", "done", f"{count} pages{' (single-sided)' if ss else ''}", fp, page_count=count)


def stage_gate3(b: Book) -> None:
    pages, js = b.p("interior", "pages"), b.p("compliance.json")
    # AK-8 fix: Gate 3 also checks the cover's colour when one is already picked. Gate 3 normally runs
    # before the pick, so the cover stays out of the fingerprint (picking must not rerun everything);
    # the hard stop for an uncoloured cover is cover_wrap.load_front, and best_cover ranks NO-COLOUR last.
    cover = b.p(str(b.concept().get("cover_file") or "cover/none"))
    cover = cover if os.path.isfile(cover) else None
    fp = fingerprint(b.p("interior", "interior.pdf"))
    if b.fresh("gate3", fp, [js]):
        return
    trim = str(b.concept().get("trim", "8.5 x 11")).replace(" ", "").replace("in", "")
    rc, out = run_tool([os.path.join(TOOLS, "kdp_compliance.py"), pages, "--trim", trim, "--json", js]
                       + (["--cover", cover] if cover else []), b.log)
    try:
        rep = read_json(js)
    except (OSError, ValueError):
        raise Stop("failed", f"Gate 3 wrote no readable report: {last_line(out)}")
    if not rep.get("passed"):
        defects = rep.get("defects") or []
        raise Stop("failed", f"Gate 3 FAILED with {len(defects)} defect(s), first: {str(defects[:1])[:160]}")
    b.set_stage("gate3", "done", "PASS", fp)


def cover_options(b: Book) -> list[str]:
    try:
        cj = read_json(b.p("cover", "covers.json"))
        opts = [o.get("file") if isinstance(o, dict) else o for o in cj.get("options", [])]
        return [o for o in opts if o and os.path.exists(b.p("cover", o))]
    except (OSError, ValueError, AttributeError):
        return []


def option_letter(o: str, k: int) -> str:
    m = re.search(r"option[-_ ]?([a-z])(?![a-z])", o, re.I)
    return m.group(1).upper() if m else chr(65 + k)


def match_option(text, opts: list[str]) -> str | None:
    t = str(text or "").strip()
    for k, o in enumerate(opts):
        L = option_letter(o, k)
        if t == o or o.lower() in t.lower() or re.fullmatch(rf"{L}[.!]?", t, re.I) or \
                re.search(rf"\boption\s*{L}\b", t, re.I) or re.search(rf"\b{L}\b", t):
            return o
    return None


VERDICT_RANK = {"PASS": 0, "REVIEW": 1, "WEAK": 2, "FAIL": 3, "NO-COLOUR": 4}   # AK-8 fix: never pick an uncoloured cover


def best_cover(b: Book, opts: list[str]) -> tuple[str | None, str]:
    """AK-132: the best-scoring option by the cover gate's own numbers: verdict first (WEAK reads as mush in a
    thumbnail grid), then fewer flags, then lower busyness, then higher contrast. (option, plain reason)."""
    try:
        meta = {o.get("file"): o for o in read_json(b.p("cover", "covers.json")).get("options", []) if isinstance(o, dict)}
    except (OSError, ValueError, AttributeError):
        meta = {}
    if not opts:
        return None, "no cover options"

    def key(o):
        m = meta.get(o) or {}
        num = lambda k, d: m.get(k) if isinstance(m.get(k), (int, float)) else d   # noqa: E731
        return (VERDICT_RANK.get(str(m.get("auto_verdict")).upper(), 2), len(m.get("auto_flags") or []),
                num("busyness", 1.0), -num("contrast", 0.0), o)
    pick = sorted(opts, key=key)[0]
    m = meta.get(pick) or {}
    if not m:
        return pick, "no cover scores were found, so the first option"
    return pick, (f"the cover check's best: {str(m.get('auto_verdict') or '?').upper()}, "
                  f"{len(m.get('auto_flags') or [])} flags, busyness {m.get('busyness')}, contrast {m.get('contrast')}")


def needs_items(b: Book) -> list:
    try:
        cur = read_json(os.path.join(b.root, "data", "needs", f"{AGENT_ID}.json"))
        return cur if isinstance(cur, list) else []
    except (OSError, ValueError):
        return []


def default_outcome(b: Book, what: str) -> str:
    """AK-132: where this book's default card for `what` (cover, pages) stands: 'fired' (go ahead), 'vetoed'
    (the owner said no: ask her instead), 'waiting', or 'none' (no card yet). Logs the fire/veto once."""
    import defaults as D
    nid = need_id(b, what)
    done = D.closed(b.root, nid)
    if done:
        return "fired" if done.get("outcome") == "fired" else "vetoed"
    item = next((x for x in needs_items(b) if isinstance(x, dict) and x.get("id") == nid and D.is_default(x)), None)
    if not item:
        return "none"
    st, why = D.status(item, root=b.root)
    if st == "due":
        D.log(b.root, AGENT_ID, nid, "fired", why, action=item["default"].get("action"))
        return "fired"
    if st == "vetoed":
        D.log(b.root, AGENT_ID, nid, "vetoed", why, action=item["default"].get("action"))
        return "vetoed"
    return "waiting"


def chosen_cover(b: Book, opts: list[str]) -> str | None:
    ch = b.f["checkpoints"].get("cover")
    if ch in opts:
        return ch
    cf = os.path.basename(str(b.concept().get("cover_file") or ""))
    if cf in opts:
        return cf
    for r in replies_for(b, need_id(b, "cover")):
        pick = match_option(r.get("text"), opts)
        if pick:
            return pick
    if opts and default_outcome(b, "cover") == "fired":                  # AK-132: no reply, no veto: best one
        pick, why = best_cover(b, opts)
        b.f["checkpoints"]["cover"] = pick
        b.log(f"  Cover: {pick} chosen by default ({why})")
        return pick
    return None


def make_cover_options(b: Book) -> list[str]:
    """G3's cover options for this book (made once; the owner picks)."""
    opts = cover_options(b)
    if opts:
        return opts
    args = [os.path.join(AGENTS, "g3_cover_generator.py"), "run", "--concept", b.p("concept.json"),
            "--book-id", b.id, "--out", b.p("cover"), "--options", str(b.s["cover_options"]),
            "--route", b.s["cover_route"], "--state-dir", os.path.join(b.root, "data", "state")]
    if b.s.get("cover_look") and b.s["cover_look"] != "classic":
        args += ["--look", b.s["cover_look"]]
    if b.s["cover_route"] == "cloudflare" and b.s.get("cover_cf_model"):
        args += ["--cf-model", b.s["cover_cf_model"]]
    rc, out = run_tool(args, b.log)
    opts = cover_options(b)
    if not opts:
        low = out.lower()
        if any(w in low for w in ("quota", "429", "allocation", "gpu", "exceeded")):
            raise Stop("waiting", "the cover-art route is out of quota today; tries again tomorrow")
        raise Stop("failed", f"G3 made no cover options: {last_line(out)}")
    return opts


def early_covers(b: Book) -> None:
    """After the concept: make the cover options now, so the pick doesn't wait for the pages. Never blocks."""
    if cover_options(b) or (b.f["stages"].get("concept") or {}).get("status") != "done":
        return
    try:
        opts = make_cover_options(b)
        b.log(f"  Cover options ready early: {', '.join(opts)}")
    except Stop as e:
        b.log(f"  Cover options not made yet ({e.reason}); the cover stage tries again")


def stage_cover(b: Book) -> None:
    import cover_wrap
    opts = make_cover_options(b)
    pick = chosen_cover(b, opts)
    if not pick:
        raise Stop("waiting", f"{len(opts)} cover options ready; the best-scoring one goes ahead on the card's date "
                              "unless the owner says no or picks another")
    b.f["checkpoints"]["cover"] = pick
    c = b.concept()
    if c.get("cover_file") != f"cover/{pick}":
        c["cover_file"] = f"cover/{pick}"
        write_json(b.p("concept.json"), c)
    n = int(b.f.get("page_count") or c["page_count"])
    wrap = b.p("cover", f"cover-wrap-{n}p.pdf")
    fp = fingerprint(b.p("cover", pick), n, b.s["paper"], c.get("title"), c.get("description"))
    if b.fresh("cover", fp, [wrap]):
        return
    for old in glob.glob(b.p("cover", "cover-wrap-*")):        # a wrap for another page count has the wrong spine
        if f"-{n}p" not in os.path.basename(old):
            os.makedirs(b.p("cover", "old"), exist_ok=True)
            os.replace(old, b.p("cover", "old", os.path.basename(old)))
    rc, out = run_tool([os.path.join(TOOLS, "cover_wrap.py"), "build", b.p("cover", pick), "--pages", str(n),
                        "--paper", b.s["paper"], "--concept", b.p("concept.json"), "--out", wrap,
                        "--preview", b.p("cover", f"cover-wrap-{n}p-guides.png")], b.log)
    if rc or not os.path.exists(wrap):
        raise Stop("failed", f"the cover wrap failed: {last_line(out)}")
    rc, out = run_tool([os.path.join(TOOLS, "cover_wrap.py"), "check", wrap, "--pages", str(n), "--paper", b.s["paper"]], b.log)
    if rc:
        raise Stop("failed", f"the cover wrap failed its own check: {last_line(out)}")
    b.set_stage("cover", "done", f"{pick}, wrap for {n} pages (spine {cover_wrap.spine_in(n, b.s['paper']):.3f} in)",
                fp, wrap=b.rel(wrap))


def stage_handoff(b: Book) -> None:
    n = int(b.f.get("page_count") or b.concept()["page_count"])
    wrap, pdf, comp = b.p("cover", f"cover-wrap-{n}p.pdf"), b.p("interior", "interior.pdf"), b.p("compliance.json")
    fp = fingerprint(b.p("concept.json"), wrap, pdf, comp)
    kit = b.p("publish-kit", "kit.json")
    if b.fresh("handoff", fp, [b.p("handoff", "00-CHECKLIST.md"), kit]):
        return
    rc, out = run_tool([os.path.join(TOOLS, "build_handoff.py"), b.p("concept.json"), "--out", b.p("handoff"),
                        "--interior", pdf, "--cover", wrap, "--compliance", b.rel(comp)], b.log)
    if rc or not os.path.exists(b.p("handoff", "00-CHECKLIST.md")):
        raise Stop("failed", f"the handoff package is incomplete: {last_line(out)}")
    import publish_kit       # AK-113: the numbered upload folder the publish card points at
    try:
        publish_kit.build(b.dir)
    except publish_kit.KitError as e:
        raise Stop("failed", f"the publish kit could not be built: {e}")
    b.set_stage("handoff", "done", "package and publish kit built", fp)


def stage_disclosure(b: Book) -> None:
    ck = b.p("handoff", "00-CHECKLIST.md")
    fp = fingerprint(ck, b.p("concept.json"))
    if b.fresh("disclosure", fp, [ck]):
        return
    rc, out = run_tool([os.path.join(AGENTS, "g5_disclosure_checker.py"), b.p("handoff"), "--concept", b.p("concept.json"),
                        "--state", os.path.join(b.root, "data", "state", "g5_disclosure_checker.json"),
                        "--needs", os.path.join(b.root, "data", "needs", "g5_disclosure_checker.json")], b.log)
    if rc == 2:
        raise Stop("waiting", "G5 needs the owner's answer on a disclosure question (see Needs you)")
    if rc:
        raise Stop("failed", f"G5 disclosure check FAILED: {last_line(out)}")
    b.set_stage("disclosure", "done", "G5 PASS", fp)


def stage_marketing(b: Book) -> None:
    c = b.concept()
    man = b.p("marketing", "manifest.json")
    fp = fingerprint(b.p("final-art"), c.get("title"))
    if b.fresh("marketing", fp, [man]):
        return
    tagline = str(c.get("subtitle", "")).split(" - ")[0][:80] or c["title"]
    rc, out = run_tool([os.path.join(TOOLS, "marketing_assets.py"), b.p("final-art"), b.p("marketing"),
                        "--title", c["title"], "--tagline", tagline], b.log)
    if rc or not os.path.exists(man):
        raise Stop("failed", f"G6 marketing drafts failed: {last_line(out)}")
    note = "pins and videos drafted"
    note += marketing_intel(b, man)
    b.set_stage("marketing", "done", note, fp)


def marketing_intel(b: Book, man: str) -> str:
    """AK-55: every book's content is planned from fresh intel and scored before review.

    hands video -> trend/what-works refresh -> Creative Director brief -> Content
    Writer -> pre-post scores. A hands-video or intel failure is reported, not
    fatal (the pins and time-lapses still stand); a writer failure is fatal as before.
    """
    notes = []
    # AK-102: the drawn-marker close-up replaces the illustrated-hand video (unpolished; retired)
    rc, out = run_tool([os.path.join(AGENTS, "g6_marker_video.py"), "--manifest", man, "--n", "2"], b.log)
    notes.append("marker close-up videos made" if rc == 0 else f"marker video FAILED ({last_line(out)})")
    # AK-102: the pencil close-up is retired (pale, opens still); the marker close-up above replaces it
    # AK-91: three clearly animated colour-bloom videos (+ a matching pin each): the polished
    # animated format that replaces AI-made hand clips, so no week leans on one format
    rc, out = run_tool([os.path.join(AGENTS, "g6_bloom_video.py"), "--manifest", man, "--n", "3"], b.log)
    notes.append("colour-bloom videos made" if rc == 0 else f"bloom video FAILED ({last_line(out)})")
    # AK-72 S4 / AK-140: textured coloured-page pins (titled with a search phrase) until the book has
    # eight in the current look, bloom pins included (g6_golive.PIN_MIN)
    rc, out = run_tool([os.path.join(AGENTS, "g6_search_pins.py"), "--manifest", man,
                        "--concept", b.p("concept.json"), "--n", "8"], b.log)
    notes.append("Pinterest search pins made" if rc == 0 else f"search pins FAILED ({last_line(out)})")
    concept = b.p("concept.json")
    intel = b.p("marketing", "intel.json")
    rc, out = run_tool([os.path.join(AGENTS, "g6_creative_intel.py"), "--root", b.root, "refresh",
                        "--concept", concept, "--out", intel], b.log)
    if rc:
        notes.append(f"trend refresh FAILED ({last_line(out)})")
        intel = None
    brief = b.p("g6-brief.json")
    if os.path.exists(b.p("g6-brief.locked")):
        notes.append("hand-written G6 brief kept")
    else:
        args = [os.path.join(AGENTS, "g6_creative_director.py"), "--manifest", man, "--concept", concept,
                "--out", brief, "--root", b.root,
                "--metrics", os.path.join(b.root, "data", "performance", "post_metrics.jsonl"),
                "--state-dir", os.path.join(b.root, "data", "state"),
                "--needs-dir", os.path.join(b.root, "data", "needs")]
        rc, out = run_tool(args + (["--intel", intel] if intel else []), b.log)
        if rc:
            raise Stop("failed", f"G6 Creative Director failed: {last_line(out)}")
    posts_dir = b.p("marketing", "posts")
    rc, out = run_tool([os.path.join(AGENTS, "g6_content_writer.py"), "--brief", brief, "--manifest", man,
                        "--concept", concept, "--out-dir", posts_dir], b.log)
    # AK-88 (16 Nov): exit 3 means "drafts written, some BLOCKED by a check". A blocked draft is simply never
    # posted (the Coordinator skips it), so a few of them must not stop the book: on 16 Nov one duplicate pin
    # title out of 52 drafts failed Toadstool Hollow here and kept it from its publish step. Only a writer
    # that produced nothing usable, or blocked more than a fifth of its drafts, is a failure.
    if rc == 3:
        n, blocked = blocked_share(os.path.join(posts_dir, "posts.json"))
        if n == 0 or blocked * 5 > n:
            raise Stop("failed", f"G6 content writer blocked {blocked} of {n} drafts: {last_line(out)}")
        notes.append(f"{blocked} of {n} draft posts blocked by a check and left out")
    elif rc:
        raise Stop("failed", f"G6 content writer failed: {last_line(out)}")
    # AK-102: one cut per video post: moving opening, on-screen hook, ending on the real cover
    rc, out = run_tool([os.path.join(AGENTS, "g6_video_finish.py"), "--posts", os.path.join(posts_dir, "posts.json"),
                        "--manifest", man], b.log)
    notes.append(("video cuts: " if rc in (0, 3) else "video cuts FAILED: ") + last_line(out)[:120])
    rc, out = run_tool([os.path.join(AGENTS, "g6_creative_intel.py"), "--root", b.root, "score",
                        "--posts", os.path.join(posts_dir, "posts.json"), "--manifest", man,
                        "--concept", concept] + (["--intel", intel] if intel else []), b.log)
    if rc in (0, 3):          # 3 = scored, some posts BLOCKED (shown in scores.md for review)
        notes.append("posts drafted and scored: " + last_line(out)[:120])
    else:
        notes.append(f"posts drafted; scoring FAILED ({last_line(out)})")
    return "; " + "; ".join(notes)


def blocked_share(posts_json: str) -> tuple[int, int]:
    """(drafts, blocked) from the Content Writer's posts.json; (0, 0) when it is missing or unreadable."""
    try:
        with open(posts_json, encoding="utf-8") as f:
            d = json.load(f)
        posts = d.get("posts") if isinstance(d, dict) else d
        posts = [p for p in posts if isinstance(p, dict)] if isinstance(posts, list) else []
        return len(posts), sum(1 for p in posts if p.get("status") == "blocked")
    except (OSError, ValueError, TypeError, AttributeError):
        return 0, 0


def ledger_entries(b: Book) -> list[dict]:
    import slot_ledger
    path = os.path.join(b.root, "data", "slot_ledger.jsonl")
    try:
        entries, _ = slot_ledger.load(slot_ledger.Path(path))
        return slot_ledger.live(entries)
    except Exception:
        return []


def stage_ledger(b: Book) -> None:
    import slot_ledger
    title = b.concept()["title"]
    try:
        s = slot_ledger.summary(slot_ledger.Path(os.path.join(b.root, "data", "slot_ledger.jsonl")))
        free = (s.get("formats", {}).get("paperback") or {}).get("left") if s.get("ok") else None
        reset = slot_ledger.local(s["reset"]) if s.get("reset") else None
    except Exception as e:
        free, reset = None, f"ledger unreadable ({type(e).__name__})"
    draft = {"title": title, "format": "paperback", "logged": False,
             "command_after_publishing": f'python tools/slot_ledger.py publish "{title}"',
             "why_not_logged": "the factory never logs a line: a KDP draft counts against the weekly limit, "
                               "so only the owner logs it, once she has actually published",
             "paperback_slots_free_this_week": free, "week_resets": reset, "at": now()}
    write_json(b.p("ledger-draft.json"), draft)
    b.set_stage("ledger", "done", f"ledger line drafted; paperback slots free this week: {free if free is not None else 'unknown'}",
                fingerprint(title))


def stage_publish(b: Book) -> None:
    title = b.concept()["title"]
    key = re.sub(r"[^a-z0-9]", "", title.lower())
    for en in ledger_entries(b):
        if en.get("kind") in ("publish", "submit") and re.sub(r"[^a-z0-9]", "", str(en.get("title", "")).lower()) == key:
            b.set_stage("publish", "done", f"published ({en.get('kind')} logged)", None)
            return
    # 12 Dec: the owner presses Done on the "Publish ... on KDP" card once she has published. That click used to be
    # ignored (only a slot-ledger line counted), so Love Letters sat "waiting" for days after she published it.
    # A Done (not "no") on this card now records the publish line itself, at the time she pressed Done.
    done = [r for r in replies_for(b, need_id(b, "publish")) if r.get("done") is True
            and not re.match(r"(?i)\s*(no|not yet|n't)\b", str(r.get("text") or ""))]
    if done:
        import slot_ledger
        at_s = str(done[-1].get("at") or "")
        try:
            at = slot_ledger.parse_when(at_s)
        except Exception:
            at = slot_ledger.utcnow()
        try:
            slot_ledger.append(slot_ledger.Path(os.path.join(b.root, "data", "slot_ledger.jsonl")),
                               {"kind": "publish", "format": "paperback", "title": title, "_at": at,
                                "note": f"the owner pressed Done on the dashboard card ({at_s or 'time unknown'})"})
            b.set_stage("publish", "done", "published (the owner pressed Done on the card)", None)
            return
        except Exception as e:  # noqa: BLE001  e.g. the 2-a-week rule: never lose her answer silently
            raise Stop("waiting", f"you pressed Done, but the publish couldn't be recorded: {str(e)[:160]}")
    raise Stop("waiting", "the handoff package is ready; waiting for the owner to publish it on KDP")


RUNNERS = {"concept": stage_concept, "art": stage_art, "review": stage_review, "compose": stage_compose,
           "gate3": stage_gate3, "cover": stage_cover, "handoff": stage_handoff, "disclosure": stage_disclosure,
           "marketing": stage_marketing, "ledger": stage_ledger, "publish": stage_publish}


# ---------------------------------------------------------------------------------------------- needs + state
def book_needs(b: Book) -> list[dict]:
    """The needs items this book has right now (resolved ones simply aren't listed)."""
    st = b.f["stages"]
    cur = b.f.get("current")
    try:
        title = b.concept().get("title", b.id)
    except Exception:
        title = b.id
    items = []
    if cur == "concept" and (st.get("concept") or {}).get("status") == "waiting":
        items.append({"id": need_id(b, "concept-go"), "what": f"Decide: go ahead with {title} despite the Devil's Advocate?",
                      "where": f"out/{b.id}/concept.json and data/devils_advocate/record.jsonl", "why": "it objected to this concept",
                      "when": "before any art is made", "effort": "5 min", "kind": "decision"})
    import defaults as D
    prev = needs_items(b)
    if cur == "review" and (st.get("review") or {}).get("status") == "waiting" and             default_outcome(b, "pages") != "vetoed":
        # AK-132 (only money depends on the owner): every page passed the machine checks; the book goes on unless
        # she says no or names pages to redo.
        items.append(D.card(AGENT_ID, need_id(b, "pages"), f"approve the pages of {title} and build the interior",
                            action="approve_pages", now=None, prev=prev, ticket=b.s.get("ticket") or TICKET,
                            why="every page passed the factory's checks (line weight, greys, duplicates); a look "
                                "catches what only a person sees",
                            where=f"out/{b.id}/review/pages-sheet.png",
                            how="Nothing to do. Reply no to hold it, or 'redo 14, 37' to have those pages made again"))
    elif cur == "review" and (st.get("review") or {}).get("status") == "waiting":
        items.append({"id": need_id(b, "pages"), "what": f"Look over the pages of {title}",
                      "where": f"out/{b.id}/review/pages-sheet.png",
                      "why": "the factory checks line weight, greys and duplicates, but only a person sees a cat in a hot pot",
                      "when": "before the interior is built", "effort": "5 min", "kind": "approval",
                      "how": "Reply OK to approve, or 'redo 14, 37' to have those pages made again"})
    opts = cover_options(b)
    if opts and not chosen_cover(b, opts) and default_outcome(b, "cover") != "vetoed":
        # AK-132: a default, not a question: the best-scoring option goes ahead unless she says no or picks one.
        pick, why = best_cover(b, opts)
        L = option_letter(pick, opts.index(pick))
        items.append(D.card(AGENT_ID, need_id(b, "cover"), f"use cover option {L} for {title}", action="pick_cover",
                            prev=prev, ticket=b.s.get("ticket") or TICKET,
                            why=f"option {L} is {why}; the wrap and handoff wait for a cover",
                            where=f"out/{b.id}/cover/cover-sheet.png ({', '.join(opts)})",
                            how=f"Nothing to do. Reply with another letter to use that one instead, or no to hold it"))
    elif opts and not chosen_cover(b, opts):                          # she said no to the default: ask instead
        items.append({"id": need_id(b, "cover"), "what": f"Pick the cover for {title}",
                      "where": f"out/{b.id}/cover/ ({', '.join(cover_options(b))})",
                      "why": "the cover sells the book; the wrap and handoff wait for your pick",
                      "when": "before the handoff package", "effort": "2 min", "kind": "decision",
                      "how": "Reply with the option letter, e.g. C"})
    # AK-113: the card appears as soon as the book is ready to upload (handoff + publish kit built and the AI
    # disclosure checked), not when every later stage is done. On 16 Nov a blocked marketing draft kept the
    # factory from ever reaching the publish stage, so Toadstool Hollow's card never showed.
    import publish_kit
    ready = all((st.get(s) or {}).get("status") == "done" for s in ("handoff", "disclosure"))
    if ready and (st.get("publish") or {}).get("status") != "done" and not publish_kit.check(b.dir):
        items.append({"id": need_id(b, "publish"), "what": f"Publish {title} on KDP",
                      "where": f"out/{b.id}/publish-kit/0-STEPS.md (files 1-6 in the same folder; kdp.amazon.com, by hand)",
                      "why": "no bot touches KDP; the book is checked and every file is ready",
                      "when": "when a paperback slot is free this week", "effort": "30 min", "kind": "approval",
                      "how": f'Follow 0-STEPS.md top to bottom. Afterwards run: python tools/slot_ledger.py publish "{title}"',
                      # AK-181: the card itself shows the steps, so she never has to hunt for the kit
                      "steps": [f"Open out/{b.id}/publish-kit/0-STEPS.md (files 1-6 are in the same folder)",
                                "kdp.amazon.com -> Bookshelf -> + Create -> Paperback",
                                "Screen 1 (Details): title, subtitle, author, then paste files 1-4 where 0-STEPS.md says",
                                "Screen 2 (Content): free KDP ISBN, then upload 5-interior.pdf and 6-cover.pdf",
                                "Screen 3 (Rights & Pricing): prices from 0-full-checklist.md, then Publish Your Paperback Book",
                                f'Tell Claude "published {title}" so the slot is recorded'],
                      "due": dt.date.today().isoformat()})       # AK-82: the package is ready, so it is on Today now
    for it in items:
        it.update({"blocks": [AGENT_ID], "ticket": b.s.get("ticket") or TICKET, "task": f"book-{b.id}"})
        if b.s.get("publish_due"):
            it["due"] = min(it.get("due") or b.s["publish_due"], b.s["publish_due"])
    return items


def write_needs(root: str, book_id: str, items: list[dict]) -> None:
    path = os.path.join(root, "data", "needs", f"{AGENT_ID}.json")
    try:
        cur = read_json(path)
        if not isinstance(cur, list):
            cur = []
    except (OSError, ValueError):
        cur = []
    prefix = f"{AGENT_ID}-{book_id}-"
    keep = [x for x in cur if not str(x.get("id", "")).startswith(prefix)]
    # Same real-world action already asked by another agent -> merge into that card instead of duplicating.
    others = {}
    for f in glob.glob(os.path.join(root, "data", "needs", "*.json")):
        if os.path.basename(f) == f"{AGENT_ID}.json":
            continue
        try:
            for x in read_json(f) or []:
                if isinstance(x, dict) and x.get("what") and not x.get("same_as"):
                    others[str(x["what"]).strip().lower()] = x.get("id")
        except (OSError, ValueError, TypeError):
            continue
    for it in items:
        if it["what"].strip().lower() in others:
            it["same_as"] = others[it["what"].strip().lower()]
    write_json(path, keep + items)


# ---------------------------------------------------------------------------------------------- estimates (AK-82)
RUN_AT = (19, 15)            # the daily task, Toronto time (install_book_factory.ps1); the image allowance resets 19:00
PAGES_PER_NIGHT = 29         # Cloudflare's free 10k neurons a day; replaced by the book's own measured pace once it has one
KDP_REVIEW_H = 72            # KDP: "up to 72 hours" from submit to live
YOU = {"review": "you look over the page sheet", "cover": "you pick a cover", "publish": "you publish it on KDP",
       "concept": "you decide on the Devil's Advocate's objection"}


def _tz():
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo("America/Toronto")
    except Exception:
        return dt.datetime.now().astimezone().tzinfo


def next_run(after: dt.datetime) -> dt.datetime:
    """The first daily factory run strictly after `after` (UTC in, UTC out)."""
    loc = after.astimezone(_tz())
    run = loc.replace(hour=RUN_AT[0], minute=RUN_AT[1], second=0, microsecond=0)
    if run <= loc:
        run = (loc + dt.timedelta(days=1)).replace(hour=RUN_AT[0], minute=RUN_AT[1], second=0, microsecond=0)
    return run.astimezone(dt.timezone.utc)


def art_pace(f: dict, cap: int) -> tuple[int, str]:
    """Pages a night: the best recent night this book actually managed, else the free allowance's ~29."""
    days = [d for d in (f.get("art") or {}).get("days") or [] if isinstance(d, dict)]
    gains = [b.get("pages_done", 0) - a.get("pages_done", 0) for a, b in zip(days, days[1:])]
    gains = [g for g in gains if isinstance(g, int) and g > 0]
    if gains:
        return max(1, min(max(gains[-3:]), cap)), "this book's own pace"
    return min(PAGES_PER_NIGHT, cap), "the free image allowance (about 29 pages a night)"


def publish_week_end(root: str, ready: dt.datetime) -> tuple[dt.datetime | None, str]:
    """End of the first KDP week, from `ready` on, that still has a paperback slot (slot ledger). (None, why) if unknown."""
    try:
        import slot_ledger
        entries, errors = slot_ledger.load(slot_ledger.Path(os.path.join(root, "data", "slot_ledger.jsonl")))
        if errors:
            return None, "the slot ledger is damaged"
        for k in range(8):
            ws = slot_ledger.week_start(ready) + dt.timedelta(days=7 * k)
            c = slot_ledger.week_counts(entries, ws, "paperback")
            if max(c["created"], c["decided"]) < slot_ledger.SLOTS_PER_WEEK:
                return ws + dt.timedelta(days=7), "first week with a free paperback slot"
        return None, "no free paperback slot in the next 8 weeks"
    except Exception as e:
        return None, f"the slot ledger could not be read ({type(e).__name__})"


def targets(b: "Book", at: dt.datetime | None = None) -> dict:
    """Estimated dates for the steps left, recomputed on every run. Every date is an estimate and says so.

    {"computed_at", "snapshot", "steps": [{"stage", "label", "status", "eta", "you"}], "ready", "publish_by",
     "live_by", "assumes": [...], "stopped": reason | None}"""
    at = at or dt.datetime.now(dt.timezone.utc)
    st = b.f.get("stages") or {}
    iso = lambda x: x.strftime("%Y-%m-%dT%H:%M:%SZ") if x else None
    out = {"computed_at": iso(at), "snapshot": "", "steps": [], "ready": None, "publish_by": None, "live_by": None,
           "assumes": [], "stopped": None, "planned": b.s.get("publish_due")}
    if b.f.get("finished"):
        out["snapshot"] = "Published"
        return out
    run = next_run(at)
    when = run
    for name in STAGES:
        s = st.get(name) or {}
        status = s.get("status", "todo")
        if status == "done":
            continue
        if status == "failed":
            out["stopped"] = f"{LABELS[name]} failed: {s.get('reason', '')}"[:200]
            out["steps"].append({"stage": name, "label": LABELS[name], "status": "failed", "eta": None, "you": None})
            break
        you = None
        if name == "art":
            try:
                n = planned_count(b.concept())
            except Exception:
                n = None
            days = (b.f.get("art") or {}).get("days") or []
            have = days[-1].get("pages_done") if days and isinstance(days[-1], dict) else 0
            pace, why = art_pace(b.f, int(b.s.get("daily_calls") or PAGES_PER_NIGHT))
            left = max(0, (n or 0) - (have or 0))
            nights = max(1, -(-left // pace)) if n else 1
            when = run + dt.timedelta(days=nights - 1)
            loc = run.astimezone(_tz())
            day = "tonight" if loc.date() == at.astimezone(_tz()).date() else loc.strftime("%a")
            out["snapshot"] = (f"Page art {have}/{n}" + (f" · {left} left, next try {day} {loc:%H:%M}" if left else "")) if n \
                else f"Page art · {s.get('reason', '')}"[:120]
            out["assumes"].append(f"pages at {why}: {pace} a night")
        elif name == "concept" and status == "waiting":
            you = YOU[name]
        elif name == "review" and b.s.get("page_review") != "skip":
            you = YOU[name]
            if not (b.f.get("checkpoints") or {}).get("pages_ok_fp"):
                when = next_run(when)                    # the sheet appears at one run; the next run uses her answer
                out["assumes"].append("you look over the page sheet before the next evening run")
        elif name == "cover" and not (b.f.get("checkpoints") or {}).get("cover"):
            try:
                picked = chosen_cover(b, cover_options(b))
            except Exception:
                picked = None
            if not picked:
                you = YOU["cover"]
                out["assumes"].append("you pick the cover before the pages are finished")
        elif name == "publish":
            out["ready"] = iso(when)
            end, why = publish_week_end(b.root, when)
            out["publish_by"] = iso(end)
            if not end:
                out["assumes"].append(f"publish date unknown: {why}")
            out["live_by"] = iso(when + dt.timedelta(hours=KDP_REVIEW_H))
            out["assumes"].append("live up to 72 h after you publish (KDP review), if you publish the day it is ready")
            out["steps"].append({"stage": name, "label": LABELS[name], "status": status, "eta": iso(when), "you": YOU[name]})
            break
        out["steps"].append({"stage": name, "label": LABELS[name], "status": status, "eta": iso(when), "you": you})
        if not out["snapshot"]:
            out["snapshot"] = f"{LABELS[name]}: {s.get('reason') or status}"[:140]
    if not out["snapshot"]:
        out["snapshot"] = "Ready for you to publish" if out["ready"] else ""
    return out


def write_state(root: str, last_book: str | None = None, result: str | None = None) -> dict:
    books = []
    for fp in sorted(glob.glob(os.path.join(root, "out", "*", "factory.json"))):
        try:
            f = read_json(fp)
            cur = f.get("current")
            stt = (f.get("stages") or {}).get(cur) or {}
            books.append({"book_id": f.get("book_id"), "stage": cur, "stage_label": LABELS.get(cur, cur),
                          "status": "finished" if f.get("finished") else stt.get("status", "todo"),
                          "reason": stt.get("reason", ""), "stages_done": sum(
                              1 for s in STAGES if (f.get("stages") or {}).get(s, {}).get("status") == "done"),
                          "updated": f.get("updated")})
            try:                                         # AK-82: estimated dates; never stops the state being written
                books[-1]["targets"] = targets(Book(root, str(f.get("book_id")), log=lambda m: None))
            except Exception as e:
                books[-1]["targets"] = {"stopped": f"no estimate ({type(e).__name__})", "steps": []}
        except (OSError, ValueError, AttributeError):
            books.append({"book_id": os.path.basename(os.path.dirname(fp)), "stage": None,
                          "status": "unreadable", "reason": "factory.json unreadable; the next run rebuilds it"})
    failed = [x for x in books if x["status"] in ("failed", "unreadable")]
    try:
        buffer = read_json(os.path.join(root, "out", "factory-buffer.json"))
        buffer = buffer if isinstance(buffer, dict) else None
    except (OSError, ValueError):
        buffer = None
    state = {
        "agent_id": AGENT_ID, "name": "Book Factory", "group": "G0", "kind": "code",
        "status": "LIVE" if books else "WAITING",
        "reason": (f"{len(books)} book(s): " + "; ".join(f"{x['book_id']} at {x.get('stage_label') or '?'} ({x['status']})"
                                                     for x in books))[:300] if books else "no book started yet",
        "ticket": TICKET, "last_run": now(), "last_result": result,
        "inputs": ["out/<book>/concept.json", "out/<book>/factory-scenes.txt", "data/slot_ledger.jsonl",
                   "data/inbox/replies.jsonl", "data/backlog.json", "data/plans/<candidate>.json"],
        "outputs": [{"label": f"{x['book_id']}: {x.get('stage_label')} - {x['reason']}"[:160],
                     "path": f"out/{x['book_id']}/factory.json", "kind": "json"} for x in books],
        "metrics": {"books": len(books), "books_finished": sum(x["status"] == "finished" for x in books),
                    "books_waiting": sum(x["status"] == "waiting" for x in books), "books_failed": len(failed),
                    "buffer_target": BUFFER_TARGET,
                    "buffer_ready": len((buffer or {}).get("waiting") or []),
                    "buffer_in_production": len((buffer or {}).get("in_production") or [])},
        "books": books,
        "buffer": buffer,
        "quality": {"checked_by": "g0_verifier", "score": None,
                    "note": "each stage re-checks its own output; Gate 3 and G5 are the hard checks"},
        "honesty": "live" if books else "not yet checked",
    }
    write_json(os.path.join(root, "data", "state", f"{AGENT_ID}.json"), state)
    return state


# ---------------------------------------------------------------------------------------------- buffer (AK-97)
BUFFER_TARGET = 2                       # finished, checked books always waiting ahead of the 2-a-week KDP slots
CHECKED = ("gate3", "handoff", "disclosure")   # Gate 3 print check, handoff package, G5 AI disclosure
DRAWING = (None, "concept", "art", "review")   # a book here is using the nightly image allowance


def book_buffer(root: str) -> dict:
    """{'waiting', 'in_production', 'drawing', 'published', 'backlog_ids'} from out/*/factory.json."""
    out = {"waiting": [], "in_production": [], "drawing": [], "published": [], "backlog_ids": set()}
    for fp in sorted(glob.glob(os.path.join(root, "out", "*", "factory.json"))):
        bid = os.path.basename(os.path.dirname(fp))
        try:
            f = read_json(fp)
            st = f.get("stages") or {}
            cur = f.get("current")
            src = (f.get("source") or {}).get("backlog_id")
            done = {n for n, v in st.items() if isinstance(v, dict) and v.get("status") == "done"}
        except (OSError, ValueError, AttributeError):   # unreadable: assume it is still being made (never over-start)
            out["in_production"].append({"book_id": bid, "stage": None, "note": "factory.json unreadable"})
            out["drawing"].append(bid)
            continue
        if src:
            out["backlog_ids"].add(src)
        if "publish" in done or os.path.exists(os.path.join(root, "out", bid, "live.json")):
            out["published"].append(bid)
        elif all(n in done for n in CHECKED):
            out["waiting"].append({"book_id": bid, "stage": cur})
        else:
            out["in_production"].append({"book_id": bid, "stage": cur})
            if cur in DRAWING:
                out["drawing"].append(bid)
    return out


def _book_slug(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", str(title or "").lower()).strip("-")[:48].strip("-") or "book"


def next_concept(root: str, skip_ids: set) -> tuple[dict | None, str | None, str]:
    """The top `ready` backlog candidate with a factory-ready plan -> (candidate, plan path, why none)."""
    try:
        b = read_json(os.path.join(root, "data", "backlog.json"))
        cands = [c for c in (b.get("candidates") or []) if isinstance(c, dict)]
    except (OSError, ValueError, AttributeError, TypeError):
        return None, None, "data/backlog.json is missing or unreadable"
    try:
        import owner_answers as FA
        answers = FA.load(root)["latest"]
    except Exception:                                   # noqa: BLE001  no answers file = no 'no'
        FA, answers = None, {}
    ready = [c for c in cands if c.get("status") == "ready" and c.get("id")]
    if not ready:
        n = sum(1 for c in cands if c.get("status") == "needs-gate1")
        nc = [c.get("title") or c.get("keyword") for c in cands if c.get("status") == "needs-concept"]
        if nc:
            return None, None, (f"{len(nc)} passed Gate 1 but still need a concept from the Seed Writer "
                                f"({', '.join(map(str, nc[:2]))}); {n} waiting for Gate 1")
        return None, None, f"no concept has passed Gate 1 yet ({n} waiting for Gate 1)"
    why = []
    for c in ready:
        if c["id"] in skip_ids:
            why.append(f"{c['id']}: already a book")
            continue
        if FA and FA.verdict(answers.get(f"g1_backlog-approve-{c['id']}")) in ("no", "change"):
            why.append(f"{c['id']}: the owner said no")
            continue
        plan = os.path.join(root, "data", "plans", f"{c['id']}.json")
        try:
            pl = read_json(plan)
        except (OSError, ValueError):
            why.append(f"{c['id']}: no plan yet (the Concept AI drafts one at 08:40)")
            continue
        if not isinstance(pl, dict) or pl.get("status") not in (None, "ready-for-factory"):
            why.append(f"{c['id']}: plan is {pl.get('status') if isinstance(pl, dict) else 'unreadable'}")
            continue
        return c, plan, ""
    return None, None, "; ".join(why)[:300]


def refill(root: str, start: bool = True, log=print, governor=None, starter=None) -> dict:
    """Keep BUFFER_TARGET books finished or being made. Starts at most one book per call (daily calls it once)."""
    buf = book_buffer(root)
    have = len(buf["waiting"]) + len(buf["in_production"])
    res = {"target": BUFFER_TARGET, "waiting": [x["book_id"] for x in buf["waiting"]],
           "in_production": [x["book_id"] for x in buf["in_production"]], "drawing": buf["drawing"],
           "published": buf["published"], "short_by": max(0, BUFFER_TARGET - have), "started": None, "at": now()}
    if have >= BUFFER_TARGET:
        res["action"] = "full"
        res["reason"] = (f"{len(buf['waiting'])} finished book(s) waiting and {len(buf['in_production'])} being made: "
                         f"enough for the next {BUFFER_TARGET} slots")
    elif buf["drawing"]:
        res["action"] = "wait"
        res["reason"] = (f"short by {res['short_by']}, but {', '.join(buf['drawing'])} is still being drawn; one book "
                         "at a time on the free image allowance (~29 pages a night)")
    else:
        cand, plan, why = next_concept(root, buf["backlog_ids"])
        if not cand:
            res["action"] = "no-concept"
            res["reason"] = f"short by {res['short_by']}; nothing to start: {why}"
        else:
            if governor is None:
                try:
                    import usage_governor as UG
                    governor = lambda: UG.decide(root, AGENT_ID)
                except Exception as e:                  # noqa: BLE001  governor broken -> don't start AI-bearing work
                    err = type(e).__name__
                    governor = lambda: {"allow": False, "why": f"usage governor unavailable ({err})"}
            try:
                g = governor()
            except Exception as e:                      # noqa: BLE001
                g = {"allow": False, "why": f"usage governor failed ({type(e).__name__})"}
            if not g.get("allow"):
                res["action"] = "deferred"
                res["reason"] = f"short by {res['short_by']}; '{cand.get('title')}' waits: {g.get('why')}"
            elif not start:
                res["action"] = "would-start"
                res["reason"] = f"short by {res['short_by']}; would start '{cand.get('title')}' ({cand['id']})"
            else:
                try:
                    title = read_json(plan).get("title")
                except (OSError, ValueError, AttributeError):
                    title = None
                bid = base = _book_slug(title or cand.get("title") or cand["id"])
                k = 2
                while os.path.exists(os.path.join(root, "out", bid)):
                    bid, k = f"{base}-{k}", k + 1
                rc = (starter or from_backlog)(root, cand["id"], bid, plan)
                if rc == 0:
                    res["action"] = "started"
                    res["started"] = {"book_id": bid, "backlog_id": cand["id"], "title": cand.get("title"),
                                      "plan": os.path.relpath(plan, root).replace(os.sep, "/")}
                    res["reason"] = f"short by {res['short_by']}; started '{cand.get('title')}' as out/{bid}/"
                    res["in_production"].append(bid)       # the state shows the buffer after the start
                    res["drawing"].append(bid)
                else:
                    res["action"] = "refused"
                    res["reason"] = (f"short by {res['short_by']}; the backlog bridge refused '{cand.get('title')}' "
                                     f"(exit {rc})")
    log(f"buffer: {res['action']} - {res['reason']}")
    try:                                                # remembered for the state file and the dashboard
        write_json(os.path.join(root, "out", "factory-buffer.json"), res)
    except OSError:
        pass
    return res


# ---------------------------------------------------------------------------------------------- driver
def lock(b: Book):
    os.makedirs(b.dir, exist_ok=True)
    lp = b.p("factory.lock")
    try:
        fd = os.open(lp, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        age = dt.datetime.now().timestamp() - os.path.getmtime(lp)
        if age < 3 * 3600:
            raise Stop("waiting", "another factory run is working on this book right now")
        os.remove(lp)
        fd = os.open(lp, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    os.write(fd, str(os.getpid()).encode())
    os.close(fd)
    return lp


def run_book(root: str, book_id: str, log=print) -> tuple[str, str]:
    """Advance one book as far as it can go. Returns (status, reason); status is finished|waiting|failed."""
    try:
        b = Book(root, book_id, log)
    except Stop as e:
        return e.kind, e.reason
    if not os.path.isdir(b.dir):
        return "failed", f"no book folder out/{book_id}/ (put the approved concept.json there first)"
    try:
        lp = lock(b)
    except Stop as e:
        return e.kind, e.reason
    status, reason = "finished", "published"
    try:
        for n in b.notes:
            b.log("  NOTE " + n)
        b.log(f"== {book_id}")
        restarts = 0
        i = 0
        while i < len(STAGES):
            name = STAGES[i]
            i += 1
            b.f["current"] = name
            try:
                RUNNERS[name](b)
                if name == "concept":
                    early_covers(b)
                b.log(f"  {LABELS[name]}: done - {b.f['stages'][name]['reason']}")
            except Restart:
                restarts += 1
                if restarts > 2:
                    status, reason = "waiting", "pages were sent back several times in one run; continuing next run"
                    break
                b.log("  pages sent back; remaking them now")
                i = STAGES.index("art")
                continue
            except Stop as e:
                prev = b.f["stages"].get(name) or {}
                b.set_stage(name, e.kind, e.reason, prev.get("fp"))
                b.log(f"  {LABELS[name]}: {e.kind.upper()} - {e.reason}")
                status, reason = e.kind, f"{LABELS[name]}: {e.reason}"
                break
            except Exception as e:                       # never a fake success, never a crash without a reason
                b.set_stage(name, "failed", f"unexpected {type(e).__name__}: {e}"[:300])
                b.log(f"  {LABELS[name]}: FAILED - unexpected {type(e).__name__}: {e}")
                status, reason = "failed", f"{LABELS[name]}: unexpected {type(e).__name__}: {e}"[:300]
                break
        b.f["finished"] = status == "finished"
        b.f["last_result"] = {"status": status, "reason": reason, "at": now()}
        b.save()
        write_needs(root, book_id, book_needs(b))
    finally:
        try:
            os.remove(lp)
        except OSError:
            pass
    write_state(root, book_id, {"finished": "OK", "waiting": "SKIPPED", "failed": "FAILED"}[status])
    return status, reason


def books_in(root: str) -> list[str]:
    out = []
    for fp in sorted(glob.glob(os.path.join(root, "out", "*", "factory.json"))):
        bid = os.path.basename(os.path.dirname(fp))
        try:
            if read_json(fp).get("finished"):
                continue
        except (OSError, ValueError, AttributeError):
            pass                                          # corrupt: run it, the run rebuilds it
        out.append(bid)
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--root", default=REPO, help=argparse.SUPPRESS)
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--book-id", required=True)
    r.add_argument("--page-review", choices=["required", "skip"])
    r.add_argument("--daily-calls", type=int)
    r.add_argument("--route", choices=["cloudflare", "hf_space", "placeholder"])
    fb = sub.add_parser("from-backlog", help="start a book from an approved backlog candidate (AK-53)")
    fb.add_argument("candidate_id")
    fb.add_argument("--book-id", required=True)
    fb.add_argument("--plan", required=True, help="the AI page plan (world, thread, style, sections, description)")
    fb.add_argument("--route", choices=["cloudflare", "hf_space", "placeholder"])
    sub.add_parser("daily")
    bf = sub.add_parser("buffer", help="AK-97: show the 2-book buffer; --start begins the next book if it is short")
    bf.add_argument("--start", action="store_true")
    s = sub.add_parser("status")
    s.add_argument("--book-id")
    a = sub.add_parser("approve-pages")
    a.add_argument("--book-id", required=True)
    j = sub.add_parser("reject-pages")
    j.add_argument("--book-id", required=True)
    j.add_argument("--pages", type=int, nargs="+", required=True)
    c = sub.add_parser("choose-cover")
    c.add_argument("--book-id", required=True)
    c.add_argument("--option", required=True, help="letter (C) or file name")
    args = ap.parse_args(argv)

    if sys.stdout is None:                              # pythonw: no console
        os.makedirs(os.path.join(args.root, "out"), exist_ok=True)
        sys.stdout = sys.stderr = open(os.path.join(args.root, "out", "book_factory_daily.log"), "a",
                                       encoding="utf-8", buffering=1)

    if args.cmd == "from-backlog":
        return from_backlog(args.root, args.candidate_id, args.book_id, args.plan, args.route)
    if args.cmd == "run":
        b0 = Book(args.root, args.book_id)
        if os.path.isdir(b0.dir):
            for k in ("page_review", "daily_calls", "route"):
                if getattr(args, k) is not None:
                    b0.f["settings"][k] = getattr(args, k)
            if any(getattr(args, k) is not None for k in ("page_review", "daily_calls", "route")):
                b0.save()
        st, why = run_book(args.root, args.book_id)
        print(f"\n{args.book_id}: {st.upper()} - {why}")
        return 1 if st == "failed" else 0
    if args.cmd == "buffer":
        print(json.dumps(refill(args.root, start=args.start), indent=2))
        write_state(args.root, None, "OK")
        return 0
    if args.cmd == "daily":
        print(f"=== daily {now()}")
        worst = 0
        try:
            refill(args.root)
        except Exception as e:                          # noqa: BLE001  the buffer never stops the books advancing
            print(f"buffer: FAILED - unexpected {type(e).__name__}: {e}")
            worst = 1
        for bid in books_in(args.root):
            st, why = run_book(args.root, bid)
            print(f"{bid}: {st.upper()} - {why}")
            worst = max(worst, st == "failed")
        write_state(args.root, None, "FAILED" if worst else "OK")
        return worst
    if args.cmd == "status":
        ids = [args.book_id] if args.book_id else [os.path.basename(os.path.dirname(p)) for p in
                                                    sorted(glob.glob(os.path.join(args.root, "out", "*", "factory.json")))]
        for bid in ids:
            b = Book(args.root, bid, log=lambda m: None)
            print(f"{bid}" + (f"  ({'; '.join(b.notes)})" if b.notes else ""))
            for name in STAGES:
                stt = b.f["stages"].get(name) or {}
                print(f"  {LABELS[name]:<17} {stt.get('status', 'todo'):<8} {stt.get('reason', '')}")
            tg = targets(b)
            fmt = lambda x: dt.datetime.fromisoformat(x.replace("Z", "+00:00")).astimezone(_tz()).strftime("%a %d %b %H:%M") if x else "unknown"
            print(f"  -- estimates (about; recomputed every run): {tg['snapshot']}")
            for x in tg["steps"]:
                print(f"     {x['label']:<17} ~{fmt(x['eta'])}" + (f"  (waits until {x['you']})" if x["you"] else ""))
            if tg["ready"]:
                print(f"     ready for you ~{fmt(tg['ready'])} · publish by {fmt(tg['publish_by'])} · live ~{fmt(tg['live_by'])}")
            if tg["stopped"]:
                print(f"     stopped: {tg['stopped']}")
        return 0
    b = Book(args.root, args.book_id)
    if not os.path.isdir(b.dir):
        print(f"no book folder out/{args.book_id}/")
        return 1
    if args.cmd == "approve-pages":
        fp = (b.f["stages"].get("review") or {}).get("fp")
        if not fp:
            print("the pages aren't ready for review yet")
            return 1
        b.f["checkpoints"]["pages_ok_fp"] = fp
    elif args.cmd == "reject-pages":
        print(f"rejected {reject_pages(b, args.pages)}")
    elif args.cmd == "choose-cover":
        opts = cover_options(b)
        pick = match_option(args.option, opts)
        if not pick:
            print(f"no cover option {args.option!r}; options: {opts}")
            return 1
        b.f["checkpoints"]["cover"] = pick
    b.save()
    print("saved; it takes effect on the next run")
    return 0


if __name__ == "__main__":
    sys.exit(main())
