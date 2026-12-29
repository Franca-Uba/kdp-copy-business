"""AK-259 Cleaner: frees space on the owner's computer, safely, with plain code (no AI).

  python tools/agents/g0_cleaner.py run [--dry-run] [--force]   (--force: do the weekly sweep now)
  python tools/agents/g0_cleaner.py list                        what is waiting in the holding folder
  python tools/agents/g0_cleaner.py restore <item id>           put something back

What it does (the owner's yes, 25 Dec 2026):
  1. Weekly sweep (Sundays, or when 7 days have passed): finished videos whose post is confirmed sent, and build
     folders whose work is in main, both idle for 14 days, MOVE to ~/Cleaner holding.
  2. Holding: an item is removed for good 14 days after it was moved. Until then `restore` puts it back.
  3. Tool leftovers (uv, npm): cleared with the tools' OWN commands, never by deleting inside them, and only when
     neither those tools nor the private app are running. Tried on every run until it works once a week.
  4. Anything else it could clear is a card. Only the exact paths listed on a card she said yes to are moved.

When it can't tell, it keeps the file. Never touched: private, books, data, secrets, personal files without a yes.
Git branches are never deleted. Stdlib only.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path

AGENT_ID = "g0_cleaner"
TICKET = "AK-259"
HOLD_DAYS = 14
IDLE_DAYS = 14
SWEEP_DAYS = 7
INSTALLER_DAYS = 365
ASK_MIN_BYTES = 500 * 1024 ** 2          # don't bother the owner for less
SCHEDULE = "Sundays; checks every 2 hours for leftovers it couldn't clear (Windows task 'KDP Cleaner')"
LOG = Path("out") / "cleaner.log"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
INSTALLER_EXT = {".exe", ".msi", ".iso", ".ova"}
TOOL_FILES = (".claude/", "AGENTS.md")   # files tools drop into every build folder
# Any path with one of these in it is refused, whatever a rule or a card says. The private system lives in Downloads\files.
NEVER = re.compile(r"(^prv([_\-. ]|$)|private ?app|private|^xx[45])", re.I)


class Refused(Exception):
    pass


def main_root(p: Path) -> Path:
    s, marker = str(p), os.sep + os.path.join(".claude", "worktrees") + os.sep
    return Path(s.split(marker)[0]) if marker in s else p


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _iso(t: dt.datetime) -> str:
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse(s) -> dt.datetime | None:
    try:
        t = dt.datetime.fromisoformat(str(s).replace("Z", "+00:00"))
        return t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)
    except ValueError:
        return None


def _atomic(p: Path, data) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, p)


def _read(p: Path, default):
    """Missing file -> default. A file that is there but broken raises: the caller must not guess."""
    if not p.exists():
        return default
    return json.loads(p.read_text(encoding="utf-8"))


def _run(args: list[str], timeout: int = 60, cwd=None, env=None) -> tuple[int, str]:
    try:
        r = subprocess.run(args, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout,
                           cwd=cwd, env=env, stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)
        return r.returncode, (r.stdout or "") + (r.stderr or "" if r.returncode else "")
    except (OSError, subprocess.TimeoutExpired) as e:
        return -1, f"{type(e).__name__}: {e}"


def human(n: float) -> str:
    return f"{n / 1024 ** 3:.1f} GB" if n >= 0.1 * 1024 ** 3 else f"{n / 1024 ** 2:.0f} MB"


def size_of(p: Path) -> int:
    if p.is_file():
        return p.stat().st_size
    total, todo = 0, [str(p)]
    while todo:
        try:
            with os.scandir(todo.pop()) as it:
                for e in it:
                    if e.is_dir(follow_symlinks=False) and not e.is_junction():
                        todo.append(e.path)
                    elif e.is_file(follow_symlinks=False):
                        total += e.stat(follow_symlinks=False).st_size
        except OSError:
            continue
    return total


class Cleaner:
    def __init__(self, root: Path, home: Path | None = None, now: dt.datetime | None = None, dry: bool = False):
        self.root, self.home = Path(root), Path(home or Path.home())
        self.now, self.dry = now or _now(), dry
        self.hold = self.home / "Cleaner holding"
        self.manifest = self.hold / "manifest.json"
        self.asked_file = self.root / "data" / "cleaner" / "asked.json"
        self.notes: list[str] = []       # why something was kept or skipped, in plain words
        self.moved: list[dict] = []

    # -------------------------------------------------------------- safety
    def guard(self, path: Path, inside: Path) -> Path:
        """The one gate every move goes through. Returns the real path, or raises Refused."""
        path, inside = Path(os.path.abspath(path)), Path(os.path.abspath(inside))
        if not path.exists():
            raise Refused("not there")
        real, base = Path(os.path.realpath(path)), Path(os.path.realpath(inside))
        if real == base or base not in real.parents:
            raise Refused("outside the folder this rule covers")
        if path.is_symlink() or path.is_junction():
            raise Refused("a link, not a real folder")
        parts = [x for x in real.parts]
        low = [x.lower() for x in parts]
        if any(NEVER.search(x) for x in parts) or any(low[i:i + 2] == ["downloads", "files"] for i in range(len(low))):
            raise Refused("private: never touched")
        if any(real == x or x in real.parents or real in x.parents for x in (Path(os.path.realpath(self.root / "data")),)):
            raise Refused("business data: never touched")
        return path

    def old(self, ts: float, days: int) -> bool:
        return self.now.timestamp() - ts > days * 86400

    # -------------------------------------------------------------- holding
    def held(self) -> list[dict]:
        d = _read(self.manifest, {"items": []})
        if not isinstance(d, dict) or not isinstance(d.get("items"), list):
            raise ValueError("holding list is damaged")
        return d["items"]

    def hold_item(self, path: Path, inside: Path, kind: str, why: str, repo: Path | None = None) -> dict | None:
        try:
            path = self.guard(path, inside)
        except Refused as e:
            self.notes.append(f"kept {path.name}: {e}")
            return None
        n = size_of(path)
        rec = {"id": "", "kind": kind, "name": path.name, "from": str(path), "bytes": n, "why": why,
               "held_at": _iso(self.now), "repo": str(repo) if repo else None}
        if not self.dry:
            items = self.held()
            i = 1 + max([int(str(x.get("id", "0")).split("-")[0] or 0) for x in items] or [0])
            rec["id"] = f"{i}-{re.sub(r'[^a-z0-9]+', '-', path.name.lower()).strip('-')[:40]}"
            dest = self.hold / rec["id"] / path.name
            rec["at"] = str(dest)
            dest.parent.mkdir(parents=True, exist_ok=True)
            # listed first: if we stop half way, the list still says where it came from
            _atomic(self.manifest, {"items": items + [rec]})
            try:
                if repo:
                    code, out = _run(["git", "-C", str(repo), "worktree", "move", str(path), str(dest)], 120)
                    if code:
                        raise OSError(out.strip()[:160])
                else:
                    os.rename(path, dest)          # same disk only; fails if any program is using it
            except OSError as e:
                _atomic(self.manifest, {"items": items})
                try:
                    dest.parent.rmdir()
                except OSError:
                    pass
                self.notes.append(f"kept {path.name}: in use or could not be moved ({str(e)[:100]})")
                return None
        self.moved.append(rec)
        return rec

    def purge(self) -> int:
        """Remove for good what has waited 14 days. Only things on the list, only inside the holding folder."""
        items, keep, freed = self.held(), [], 0
        for it in items:
            t, at = _parse(it.get("held_at")), Path(str(it.get("at") or ""))
            if not t or (self.now - t).total_seconds() <= HOLD_DAYS * 86400:
                keep.append(it)
                continue
            if not at.exists():
                self.notes.append(f"{it.get('name')} was already gone from holding")
                continue
            hold = Path(os.path.realpath(self.hold))
            if hold not in Path(os.path.realpath(at)).parents:
                self.notes.append(f"kept {it.get('name')}: its listed place is outside the holding folder")
                keep.append(it)
                continue
            if self.dry:
                freed += it.get("bytes") or 0
                keep.append(it)
                continue
            try:
                if it.get("repo"):
                    _run(["git", "-C", it["repo"], "worktree", "unlock", str(at)])
                if at.is_dir():
                    shutil.rmtree(at, onexc=_unlock)
                else:
                    at.unlink()
                if it.get("repo"):
                    _run(["git", "-C", it["repo"], "worktree", "prune"])
                try:
                    at.parent.rmdir()
                except OSError:
                    pass
                freed += it.get("bytes") or 0
            except OSError as e:
                self.notes.append(f"could not remove {it.get('name')} yet: {str(e)[:100]}")
                keep.append(it)
        if not self.dry and len(keep) != len(items):
            _atomic(self.manifest, {"items": keep})
        return freed

    def restore(self, item_id: str) -> str:
        items = self.held()
        it = next((x for x in items if x.get("id") == item_id), None)
        if not it:
            return f"nothing called {item_id} in holding"
        src, dst = Path(it["at"]), Path(it["from"])
        if dst.exists():
            return f"not restored: {dst} already exists"
        dst.parent.mkdir(parents=True, exist_ok=True)
        if it.get("repo"):
            code, out = _run(["git", "-C", it["repo"], "worktree", "move", str(src), str(dst)], 120)
            if code:
                return f"not restored: {out.strip()[:200]}"
        else:
            os.rename(src, dst)
        _atomic(self.manifest, {"items": [x for x in items if x is not it]})
        try:
            src.parent.rmdir()
        except OSError:
            pass
        return f"restored {it['name']} to {dst}"

    # -------------------------------------------------------------- videos
    def ledger(self) -> dict[str, set]:
        """video file name -> {(status, sent time)} of every post that ever used it. A damaged ledger raises."""
        last, uses = {}, {}
        p = self.root / "data" / "g6" / "post_ledger.jsonl"
        for line in p.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            r = json.loads(line)
            pid = r["post_id"]
            last[pid] = (r["event"], r.get("sent_at") or r.get("at"))
            for k in ("asset_path", "media_path", "base_asset_path", "base_media_path"):
                if isinstance(r.get(k), str):
                    uses.setdefault(re.split(r"[\\/]", r[k])[-1], set()).add(pid)
        return {f: {last[x] for x in ids} for f, ids in uses.items()}

    def upcoming(self) -> set[str]:
        """Video names any plan still has for today or later (an undated or odd post counts as upcoming)."""
        names, today = set(), self.now.astimezone().date().isoformat()
        for p in (self.root / "out").glob("*/marketing/**/posts*.json"):
            doc = json.loads(p.read_text(encoding="utf-8"))
            for q in (doc.get("posts") if isinstance(doc, dict) else doc) or []:
                if not isinstance(q, dict) or str(q.get("date") or "9999") >= today:
                    names |= {re.split(r"[\\/]", m)[-1] for m in re.findall(r"[^\"]+\.mp4", json.dumps(q, ensure_ascii=False))}
        return names

    def videos(self) -> tuple[list[Path], list[Path]]:
        """(posted and finished with, drafts no post ever used). Only per-post cuts; the source clips always stay."""
        try:
            uses, soon = self.ledger(), self.upcoming()
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
            self.notes.append(f"videos left alone: the posting record could not be read ({type(e).__name__})")
            return [], []
        posted, drafts = [], []
        for d in (self.root / "out").glob("*/marketing/video/cuts"):
            for f in d.glob("*.mp4"):
                if f.name in soon or not self.old(f.stat().st_mtime, IDLE_DAYS):
                    continue
                st = uses.get(f.name)
                if st is None:
                    drafts.append(f)
                elif all(s == "sent" and (t := _parse(at)) and self.old(t.timestamp(), IDLE_DAYS) for s, at in st):
                    posted.append(f)
        return posted, drafts

    # -------------------------------------------------------------- build folders
    def repos(self) -> list[Path]:
        return [r for r in (self.root, self.home / "business-engine") if (r / ".git").is_dir()]

    def task_text(self) -> str | None:
        code, out = _run(["schtasks", "/query", "/xml"], 60)
        return out.lower() if code == 0 else None

    def worktree_ok(self, repo: Path, w: Path, branch: str | None, main: str) -> str | None:
        """None when the folder is finished with, else the plain reason to keep it."""
        if not branch:
            return "no branch name"
        if _run(["git", "-C", str(repo), "merge-base", "--is-ancestor", branch, main])[0] != 0:
            return "work not in the main project yet"
        code, out = _run(["git", "-C", str(w), "status", "--porcelain"])
        if code != 0 or any(line[:2] != "??" or line[3:].strip('"') not in TOOL_FILES for line in out.splitlines() if line):
            return "has unsaved changes"
        code, out = _run(["git", "-C", str(w), "ls-files", "-o", "-i", "--exclude-standard"])
        if code != 0:
            return "could not be checked"
        only_here = [f for f in out.splitlines() if f and not re.search(r"(^|/)(__pycache__|\.pytest_cache)/|\.(pyc|pid|lock|log)$", f)
                     and not (repo / f).exists()]
        if only_here:
            return f"has {len(only_here)} file(s) found nowhere else"
        times = [w.stat().st_mtime]
        gitdir = _run(["git", "-C", str(w), "rev-parse", "--absolute-git-dir"])[1].strip()
        # not logs/HEAD: git's own housekeeping rewrites every one of those at once (seen 21 Dec 2026)
        times += [p.stat().st_mtime for p in (Path(gitdir) / "HEAD",) if p.is_file()]
        slug = re.sub(r"[^A-Za-z0-9]", "-", str(w))
        chats = self.home / ".claude" / "projects" / slug
        times += [p.stat().st_mtime for p in chats.glob("*.jsonl")] if chats.is_dir() else []
        return None if self.old(max(times), IDLE_DAYS) else "used in the last 14 days"

    def worktrees(self) -> list[tuple[Path, Path]]:
        tasks, out = self.task_text(), []
        if tasks is None:
            self.notes.append("build folders left alone: Windows' task list could not be read")
            return []
        for repo in self.repos():
            code, txt = _run(["git", "-C", str(repo), "worktree", "list", "--porcelain"])
            home = repo / ".claude" / "worktrees"
            kept: dict[str, int] = {}
            for block in txt.split("\n\n") if code == 0 else []:
                f = dict((ln.split(" ", 1) + [""])[:2] for ln in block.splitlines() if ln)
                w = Path(f.get("worktree", ""))
                if Path(os.path.abspath(w)).parent != Path(os.path.abspath(home)) or not w.is_dir():
                    continue
                br = f.get("branch", "").replace("refs/heads/", "") or None
                why = ("locked" if "locked" in f else "a scheduled task uses it" if f"worktrees\\{w.name.lower()}" in tasks
                       else self.worktree_ok(repo, w, br, "main"))
                if why:
                    kept[why] = kept.get(why, 0) + 1
                else:
                    out.append((repo, w))
            self.notes += [f"kept {n} build folder(s): {why}" for why, n in kept.items()]
        return out

    # -------------------------------------------------------------- tool leftovers
    def processes(self) -> str | None:
        code, out = _run(["powershell", "-NoProfile", "-Command",
                          "Get-CimInstance Win32_Process | ForEach-Object { \"$($_.Name)|$($_.ExecutablePath)|$($_.CommandLine)\" }"], 60)
        return out.lower() if code == 0 and "|" in out else None

    def caches(self) -> list[str]:
        """Returns the tools cleared. Uses each tool's own command, never with a 'force while in use' option."""
        ps = self.processes()
        if ps is None:
            self.notes.append("tool leftovers left alone: could not see what is running")
            return []
        if "downloads\\files" in ps or "privateapp" in ps:
            self.notes.append("tool leftovers left alone: the private app is running")
            return []
        done = []
        uv, npm = self.home / ".local" / "bin" / "uv.exe", shutil.which("npm.cmd") or r"C:\Program Files\nodejs\npm.cmd"
        jobs = [("uv", uv.is_file(), r"(?m)^uvx?\.exe\|", [str(uv), "cache", "prune"]),
                # npm calls its cache clear 'clean --force'; that flag is npm's confirmation, not an in-use override
                ("npm", os.path.isfile(npm), r"npm-cli\.js|npx-cli\.js", [npm, "cache", "clean", "--force"])]
        for name, there, busy, cmd in jobs:
            if not there:
                continue
            if re.search(busy, ps):
                self.notes.append(f"{name} leftovers wait: {name} is being used right now")
                continue
            if self.dry:
                done.append(name)
                continue
            code, out = _run(cmd, 1500, env={**os.environ, "UV_LOCK_TIMEOUT": "20"})
            if code == 0:
                done.append(name)
            else:
                self.notes.append(f"{name} leftovers not cleared: {out.strip()[-120:]}")
        return done

    # -------------------------------------------------------------- things only the owner can decide
    def ask_groups(self, drafts: list[Path]) -> dict[str, dict]:
        dl = self.home / "Downloads"
        inst = [f for f in (dl.iterdir() if dl.is_dir() else []) if f.is_file() and f.suffix.lower() in INSTALLER_EXT
                and not NEVER.search(f.name) and self.old(f.stat().st_mtime, INSTALLER_DAYS)]
        g = {
            "old-pc-copy": ([self.home / "Old PC copy"], self.home, "the \"Old PC copy\" folder",
                            "It looks like the files from your previous computer. Open it first and take out anything you want."),
            "virtual-machine": ([self.home / "VirtualBox VMs"], self.home, "the Ubuntu virtual machine from 2024",
                                "It is a second computer inside this one, last changed in September 2024."),
            "installers": (inst, dl, f"{len(inst)} old installers in Downloads",
                           "Setup files over a year old. The programs themselves stay installed."),
            "draft-videos": (drafts, self.root / "out", f"{len(drafts)} draft videos that were never posted",
                             "Older versions made for posts that went out with a different video, or not at all."),
        }
        return {k: {"paths": [str(p) for p in ps if p.exists()], "inside": str(b), "what": w, "why": y}
                for k, (ps, b, w, y) in g.items()}

    def settle(self, items: list[dict]) -> tuple[list[dict], list[dict]]:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import owner_answers as fa
        keep, acted = fa.settle(self.root, AGENT_ID, items)
        if not self.dry:
            fa.record(self.root, acted)
        return keep, acted

    def ask(self, drafts: list[Path] | None) -> list[dict]:
        """Act on her answers, then list what still needs one. `drafts` is None outside the weekly sweep."""
        asked = _read(self.asked_file, {})
        needs = self.root / "data" / "needs" / f"{AGENT_ID}.json"
        cards = _read(needs, [])
        keep, acted = self.settle(cards)
        import owner_answers as fa
        said = {a.get("need_id"): a for a in acted}
        for k, g in asked.items():
            nid = str(g.get("need_id"))
            if not g.get("answer"):
                # another agent (the Desk Lead) may have collected her answer first, so the shared record counts too
                a = said.get(nid) or fa.latest_acted(self.root, nid) or {}
                if a.get("verdict") not in ("done", "no") or str(a.get("answer_at") or "") < str(g.get("asked_at")):
                    continue
                g["answer"] = a["verdict"]
                g["left"] = list(g["paths"]) if a["verdict"] == "done" else []
                keep = [c for c in keep if c.get("id") != nid]
            # exactly the paths that were on the card, nothing newer; what was in use is tried again next run
            g["left"] = [p for p in g.get("left") or [] if os.path.exists(p)
                         and not self.hold_item(Path(p), Path(g["inside"]), k, "the owner said yes")]
        if drafts is not None:
            open_ids = {str(c.get("id")) for c in keep}
            for k, g in self.ask_groups(drafts).items():
                was = asked.get(k) or {}
                if was.get("need_id") in open_ids or was.get("left"):
                    continue
                refused = set(was.get("no_to", [])) | (set(was.get("paths", [])) if was.get("answer") == "no" else set())
                new = [p for p in g["paths"] if p not in refused]        # a "no" is never asked again
                n = sum(size_of(Path(p)) for p in new)
                if n < ASK_MIN_BYTES:
                    continue
                stamp = self.now.strftime("%Y%m%d")
                nid = f"{AGENT_ID}-{k}-{stamp}"
                kept_before = was.get("paths", []) if was.get("answer") == "no" else []
                asked[k] = {**g, "paths": new, "bytes": n, "asked_at": _iso(self.now), "need_id": nid,
                            "no_to": sorted(set(was.get("no_to", [])) | set(kept_before))}
                keep.append({"id": nid, "what": f"Clear {g['what']}? Frees {human(n)}",
                             "where": "Press Done for yes, or answer No to keep it",
                             "why": g["why"] + " If yes, it waits 14 days in the \"Cleaner holding\" folder, then it is removed for good.",
                             "when": "whenever you like", "effort": "1 min", "blocks": [], "ticket": TICKET,
                             "kind": "decision", "task": f"free-space-{k}", "raised_at": _iso(self.now), "check": {"manual": True}})
        if not self.dry:
            _atomic(self.asked_file, asked)
            _atomic(needs, keep)
        return keep

    # -------------------------------------------------------------- one run
    def run(self, force: bool = False) -> dict:
        sp = self.root / "data" / "state" / f"{AGENT_ID}.json"
        try:
            prev = _read(sp, {})
        except ValueError:
            prev = {}
        pm = prev.get("metrics") or {}
        free0 = shutil.disk_usage(self.home).free
        due = lambda k: (t := _parse(pm.get(k))) is None or (self.now - t).total_seconds() > (SWEEP_DAYS - 0.5) * 86400  # noqa: E731
        sunday = self.now.astimezone().weekday() == 6 and str(pm.get("last_sweep") or "")[:10] != _iso(self.now)[:10]
        sweep = force or due("last_sweep") or sunday
        purged = self.purge()
        drafts = None
        if sweep:
            posted, drafts = self.videos()
            for f in posted:
                self.hold_item(f, self.root / "out", "posted video", "its post is confirmed sent")
            for repo, w in self.worktrees():
                self.hold_item(w, repo / ".claude" / "worktrees", "build folder", "its work is in the main project", repo)
        cards = self.ask(drafts)
        left = dict(pm.get("tools_cleared") or {})
        want = [t for t in ("uv", "npm") if force or not (x := _parse(left.get(t))) or (self.now - x).days >= SWEEP_DAYS - 1]
        cleared = self.caches() if want else []
        left.update({t: _iso(self.now) for t in cleared})
        held = self.held()
        free1 = shutil.disk_usage(self.home).free
        hb = sum(x.get("bytes") or 0 for x in held)
        total = (pm.get("freed_bytes_total") or 0) + max(0, free1 - free0)
        reason = (f"{human(free1)} free. Cleared {human(total)} so far; {len(held)} item(s), {human(hb)}, in the 14-day holding folder"
                  + (f"; {len(cards)} question(s) for you" if cards else "")
                  + ("; " + next((n for n in self.notes if n.startswith(("tool left", "uv left", "npm left"))), "")
                     if want and len(cleared) < len(want) else "")).rstrip("; ")
        state = {
            "agent_id": AGENT_ID, "name": "Cleaner", "group": "G0", "kind": "code", "status": "LIVE", "reason": reason,
            "ticket": TICKET, "last_run": _iso(self.now), "last_result": "OK", "trigger": SCHEDULE,
            "inputs": ["data/g6/post_ledger.jsonl", str(self.root / "out")],
            "outputs": [{"label": "Cleaner log", "path": str(LOG).replace("\\", "/"), "kind": "log"}],
            "metrics": {"free_bytes": free1, "freed_bytes_total": total, "held_items": len(held), "held_bytes": hb,
                        "moved_this_run": len(self.moved), "questions": len(cards), "tools_cleared": left,
                        "last_sweep": _iso(self.now) if sweep else pm.get("last_sweep")},
            "notes": self.notes if sweep or not prev.get("notes") else prev["notes"],
            "quality": {"checked_by": "tests/test_g0_cleaner.py", "score": None, "note": "free space measured before and after"},
            "honesty": "live",
        }
        if not self.dry:
            _atomic(sp, state)
            lp = self.root / LOG
            lp.parent.mkdir(parents=True, exist_ok=True)
            with open(lp, "a", encoding="utf-8") as f:
                f.write(f"{_iso(self.now)} {'sweep' if sweep else 'check'}: moved {len(self.moved)}, removed {human(purged)}, "
                        f"tools {','.join(cleared) or '-'}, {reason}. {' | '.join(self.notes)}\n")
        return state


def _unlock(fn, path, _exc):
    os.chmod(path, stat.S_IWRITE)
    fn(path)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["run", "list", "restore"])
    ap.add_argument("item", nargs="?")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--force", action="store_true")
    a = ap.parse_args(argv)
    if sys.stdout is not None:
        sys.stdout.reconfigure(encoding="utf-8")
    c = Cleaner(main_root(Path(__file__).resolve().parents[2]), dry=a.dry_run)
    if a.cmd == "list":
        print("\n".join(f"{x['id']}  {human(x['bytes'])}  since {x['held_at'][:10]}  from {x['from']}" for x in c.held()) or "nothing held")
        return 0
    if a.cmd == "restore":
        print(c.restore(a.item or ""))
        return 0
    t0 = time.time()
    try:
        s = c.run(a.force)
    except Exception as e:  # noqa: BLE001 - a crash must show on the dashboard, never as a quiet success
        sp = c.root / "data" / "state" / f"{AGENT_ID}.json"
        try:
            prev = _read(sp, {})
        except ValueError:
            prev = {}
        if not a.dry_run:
            _atomic(sp, {**prev, "agent_id": AGENT_ID, "name": "Cleaner", "group": "G0", "kind": "code", "ticket": TICKET,
                         "status": "PARTLY BUILT", "reason": f"The last clean-up stopped early: {type(e).__name__}. Nothing more was moved.",
                         "last_run": _iso(c.now), "last_result": "FAILED", "honesty": "live"})
        print(f"FAILED {type(e).__name__}: {e}")
        return 1
    if sys.stdout is not None:
        for m in c.moved:
            print(f"{'would move' if a.dry_run else 'moved'} [{m['kind']}] {human(m['bytes'])} {m['from']}")
        print(s["reason"], *s["notes"], f"({time.time() - t0:.0f}s)", sep="\n")
        if a.dry_run:
            print("tools it could clear now:", [k for k, v in s["metrics"]["tools_cleared"].items() if v == _iso(c.now)],
                  "| questions:", s["metrics"]["questions"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
