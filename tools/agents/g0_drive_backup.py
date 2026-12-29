"""G0 Drive backup (AK-63): nightly copy of the WHOLE business folder to the owner's Google Drive.

GitHub leaves out .env, out/ (the books) and much of data/. This copies everything, .git included,
with rclone (rclone.org, free) to  kdpdrive:KettleAndCrayon-backup/current.
Files that change or are deleted are moved to  KettleAndCrayon-backup/old/<date>  instead of lost.

  python tools/agents/g0_drive_backup.py run       # one backup (the scheduled task runs this at 03:00)
  python tools/agents/g0_drive_backup.py connect   # one-time Google sign-in, detached (the owner clicks Allow)
  python tools/agents/g0_drive_backup.py status    # just rewrite the state file

The Google token lives in rclone's own config (%APPDATA%\\rclone\\rclone.conf), never in this repo,
and is never printed. Scope is drive.file: rclone sees only the files it created.
Reports: data/state/g0_drive_backup.json, data/needs/g0_drive_backup.json, out/drive_backup.log.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import subprocess
import sys
from pathlib import Path

AGENT_ID = "g0_drive_backup"
TICKET = "AK-63"
REMOTE = "kcdrive"   # business account brand@example.com (the first remote, kdpdrive, was wrongly on the owner's wrong Google)
DEST = f"{REMOTE}:KettleAndCrayon-backup"
LOG = Path("out") / "drive_backup.log"
RUN_LOG = Path("out") / "drive_backup_rclone.log"    # rclone's own detail for the last run (no tokens)
EXCLUDES = ["__pycache__/**", "*.pyc", "*.lock", "*.pid", "*.tmp.pid",
            "out/drive_backup.log", "out/drive_backup_rclone.log", "out/drive_consent.log",
            # 2026-12-17 (the owner's yes): build-session worktrees are duplicates of GitHub, and videos are rebuilt
            # from the book pages in minutes; together they filled 9.7 GB of the 15 GB business Drive.
            ".claude/worktrees/**", "*.mp4", "*.mov", "*.webm", "*.mkv"]
KEEP_OLD_DAYS = 14                                  # old/<stamp> versions older than this go to Drive's trash
LOW_SPACE = 2 * 1024 ** 3                           # needs card below 2 GB free
SCHEDULE = "daily 03:00 (Windows task 'KDP Drive backup')"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def main_root(p: Path) -> Path:
    """The real business folder, even when this file runs from a worktree under .claude/worktrees."""
    s = str(p)
    marker = os.sep + os.path.join(".claude", "worktrees") + os.sep
    return Path(s.split(marker)[0]) if marker in s else p


def rclone_exe() -> str:
    return os.path.join(os.environ.get("LOCALAPPDATA", ""), "rclone", "rclone.exe")


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _iso(t: dt.datetime) -> str:
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def _atomic(p: Path, data) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, p)


def _log(root: Path, line: str) -> None:
    p = root / LOG
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "a", encoding="utf-8") as f:
        f.write(f"{_iso(_now())} {line}\n")


def _run(args: list[str], timeout: int = 600) -> tuple[int, str, str]:
    try:
        r = subprocess.run(args, capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=timeout, creationflags=NO_WINDOW)
        return r.returncode, r.stdout, r.stderr
    except FileNotFoundError:
        return 127, "", "rclone not installed"
    except subprocess.TimeoutExpired:
        return 124, "", f"stopped after the {timeout // 3600}h time limit (the next run resumes; only missing files are sent)"


def human(n) -> str:
    n = float(n or 0)
    for u in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or u == "TB":
            return f"{n:.0f} {u}" if u == "B" else f"{n:.2f} {u}"
        n /= 1024


def last_stats(log_text: str) -> dict:
    """The final stats block from rclone's --use-json-log output (last line carrying 'stats')."""
    best = {}
    for line in log_text.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and isinstance(row.get("stats"), dict):
            best = row["stats"]
    return best


def error_lines(log_text: str, cap: int = 5) -> list[str]:
    out = []
    for line in log_text.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and row.get("level") in ("error", "critical"):
            out.append(f'{row.get("object", "")}: {str(row.get("msg", "")).strip()}'[:200])
    return out[-cap:]


# ------------------------------------------------------------------ needs / state

def need_connect() -> dict:
    return {"id": f"{AGENT_ID}-connect-drive", "what": "Let the backup into Google Drive: one click",
            "where": f"Tell the lead 'go'. When a Google page opens, pick the business account {DEFAULT_EXPECT_EMAIL} "
                     "(not your personal one) and click Allow.",
            "why": "Only the account owner can click Allow. After that, the whole business folder "
                   "(books, .env, data) is copied to Drive every night",
            "when": "this week", "effort": "1 min", "blocks": [AGENT_ID], "ticket": TICKET, "kind": "account",
            "task": "drive-backup"}


def need_failed(reason: str) -> dict:
    return {"id": f"{AGENT_ID}-failed", "what": "Last night's Drive backup did not finish",
            "where": "Nothing to click: tell the lead, who will read out/drive_backup.log",
            "why": f"Your files are not safely copied until it works again ({reason[:140]})",
            "when": "next session", "effort": "1 min", "blocks": [AGENT_ID], "ticket": TICKET, "kind": "info",
            "task": "drive-backup"}


API_OFF = "Google Drive API has not been used in project"


def need_enable_api() -> dict:
    return {"id": f"{AGENT_ID}-enable-drive-api", "what": "Turn on Google Drive for the backup: one Enable click",
            "where": "console.cloud.google.com/apis/library/drive.googleapis.com?project=155954408662 "
                     "(project kdp-youtube), then click the blue Enable button",
            "why": "Google won't let the backup copy files until Drive is switched on in the business's "
                   "Google project. Free; nothing else changes",
            "when": "today", "effort": "1 min", "blocks": [AGENT_ID], "ticket": TICKET, "kind": "account",
            "task": "drive-backup"}


def need_wrong_account(expected: str, found: str | None) -> dict:
    seen = "could not be checked" if not found else "is a different Google account"
    return {"id": f"{AGENT_ID}-wrong-account", "what": "Drive backup stopped: wrong Google account",
            "where": f"Tell the lead 'reconnect the backup'. When the Google page opens, pick {expected} "
                     "(use 'Use another account' if your personal one shows) and click Allow",
            "why": f"The backup only writes to the business account {expected}; the connected account {seen}. "
                   "Nothing was copied, so your personal Drive and Gmail space are untouched",
            "when": "today", "effort": "1 min", "blocks": [AGENT_ID], "ticket": TICKET, "kind": "account",
            "task": "drive-backup"}


# The first remote. On 2026-11-13 it was believed to be on the owner's wrong Google, but Drive's about.user
# says it is the SAME business account as kcdrive (same folder ID). So the "old copy" card is raised only
# when the old remote is proven to be a DIFFERENT account; listing is read-only, never written to.
OLD_REMOTE = "kdpdrive"


def need_old_personal_copy() -> dict:
    return {"id": f"{AGENT_ID}-old-personal-copy", "what": "Delete the old backup from your wrong Google Drive",
            "where": "drive.google.com signed in as your PERSONAL account > find the folder 'KettleAndCrayon-backup' > "
                     "right-click > Remove (moves to Trash) > open Trash > right-click it > Delete forever",
            "why": "It was copied to the wrong account by mistake and uses your personal space (and Gmail). "
                   "The business backup is now on brand@example.com. This card closes by itself once the folder is gone",
            "when": "today", "effort": "2 min", "blocks": [AGENT_ID], "ticket": TICKET, "kind": "account",
            "task": "drive-backup"}


def old_personal_copy_left(rc_exe: str, conf: Path | None = None, business: str = "") -> bool:
    """True while the old remote is a DIFFERENT, verified Google account and still shows KettleAndCrayon-backup.
    Same account as the business one, or unverifiable: False (no card telling the owner to hunt for a folder
    that isn't on her personal Drive). Lists only (never writes)."""
    try:
        text = (conf or rclone_conf()).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    if f"[{OLD_REMOTE}]" not in text:
        return False
    other = drive_email(rc_exe, conf, OLD_REMOTE)
    if not other or other == (business or DEFAULT_EXPECT_EMAIL):
        return False
    code, out, _ = _run([rc_exe, "lsf", f"{OLD_REMOTE}:", "--dirs-only", "--max-depth", "1"], 120)
    return code == 0 and any(l.strip().rstrip("/") == "KettleAndCrayon-backup" for l in out.splitlines())


def need_space(free: int, total: int) -> dict:
    return {"id": f"{AGENT_ID}-low-space", "what": "Google Drive is almost full",
            "where": "drive.google.com/settings/storage: free space, or decide whether to delete old "
                     "backups in 'KettleAndCrayon-backup/old' (the lead can do that once you say yes)",
            "why": f"Only {human(free)} of {human(total)} left; the nightly backup will start failing. "
                   "Nothing has been deleted",
            "when": "this week", "effort": "5 min", "blocks": [AGENT_ID], "ticket": TICKET, "kind": "decision",
            "task": "drive-backup"}


def write_needs(root: Path, items: list) -> list:
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import owner_answers as fa
        items, acted = fa.settle(root, AGENT_ID, items)
        fa.record(root, acted)
    except Exception:                                   # never lose an ask because the helper broke
        pass
    _atomic(root / "data" / "needs" / f"{AGENT_ID}.json", items)
    return items


def write_state(root: Path, status: str, reason: str, last: dict | None, metrics: dict) -> dict:
    prev = {}
    try:
        prev = json.loads((root / "data" / "state" / f"{AGENT_ID}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    last = last or {"last_run": prev.get("last_run"), "last_result": prev.get("last_result")}
    state = {
        "agent_id": AGENT_ID, "name": "Drive backup", "group": "G0", "kind": "code",
        "status": status, "reason": reason, "ticket": TICKET,
        "last_run": last.get("last_run"), "last_result": last.get("last_result"),
        "trigger": SCHEDULE,
        "inputs": [str(root)],
        "outputs": [{"label": "Backup in Google Drive", "path": "drive: KettleAndCrayon-backup/current", "kind": "link"},
                    {"label": "Backup log", "path": str(LOG).replace("\\", "/"), "kind": "log"}],
        "metrics": {**(prev.get("metrics") or {}), **metrics},
        "quality": {"checked_by": "rclone check (first run) + restore test", "score": None,
                    "note": "copy compared by hash on 2026-11-11 setup"},
        "honesty": "live" if last.get("last_run") else "not yet checked",
    }
    _atomic(root / "data" / "state" / f"{AGENT_ID}.json", state)
    return state


# ------------------------------------------------------------------ actions

def rclone_conf() -> Path:
    return Path(os.environ.get("RCLONE_CONFIG") or os.path.join(os.environ.get("APPDATA", ""), "rclone", "rclone.conf"))


def is_connected(rc_exe: str, conf: Path | None = None) -> bool:
    """True when rclone's config has a [kdpdrive] section with a token line. Reads section names and key
    names only (never values), and doesn't start rclone: under memory pressure a stalled rclone process
    once made a working setup look 'not connected'."""
    try:
        lines = (conf or rclone_conf()).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return False
    section = None
    for line in lines:
        s = line.strip()
        if s.startswith("[") and s.endswith("]"):
            section = s[1:-1]
        elif section == REMOTE and s.split("=", 1)[0].strip() == "token":
            return True
    return False


DEFAULT_EXPECT_EMAIL = "brand@example.com"


def expected_email(root: Path) -> str:
    """The only Google account the backup may write to (.env DRIVE_BACKUP_EXPECT_EMAIL overrides)."""
    return (read_env(root / ".env").get("DRIVE_BACKUP_EXPECT_EMAIL") or DEFAULT_EXPECT_EMAIL).strip().lower()


def remote_access_token(conf: Path | None = None, remote: str | None = None) -> str | None:
    """The [remote] access token from rclone.conf, kept in memory only (never printed or logged)."""
    remote = remote or REMOTE
    try:
        lines = (conf or rclone_conf()).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    section = None
    for line in lines:
        s = line.strip()
        if s.startswith("[") and s.endswith("]"):
            section = s[1:-1]
        elif section == remote and s.split("=", 1)[0].strip() == "token":
            try:
                return json.loads(s.split("=", 1)[1].strip()).get("access_token")
            except (ValueError, AttributeError):
                return None
    return None


def drive_email(rc_exe: str, conf: Path | None = None, remote: str | None = None) -> str | None:
    """Which Google account the remote writes to, from Drive's own about.user (rclone has no UserInfo for
    Drive). `rclone about` runs first so rclone refreshes an expired token in its config."""
    import urllib.request
    remote = remote or REMOTE
    _run([rc_exe, "about", f"{remote}:", "--json"], 120)
    tok = remote_access_token(conf, remote)
    if not tok:
        return None
    req = urllib.request.Request("https://www.googleapis.com/drive/v3/about?fields=user(emailAddress)",
                                 headers={"Authorization": f"Bearer {tok}"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return (json.loads(r.read()).get("user") or {}).get("emailAddress", "").strip().lower() or None
    except Exception:
        return None


def quota(rc_exe: str) -> dict | None:
    code, out, _ = _run([rc_exe, "about", f"{REMOTE}:", "--json"], 120)
    if code != 0:
        return None
    try:
        return json.loads(out)
    except ValueError:
        return None


def sync_args(rc_exe: str, root: Path, stamp: str) -> list[str]:
    a = [rc_exe, "sync", str(root), f"{DEST}/current", "--backup-dir", f"{DEST}/old/{stamp}",
         "--transfers", "2", "--checkers", "4", "--buffer-size", "8M", "--skip-links", "--retries", "3", "--low-level-retries", "10",
         "--use-json-log", "--log-level", "INFO", "--stats", "10m", "--stats-log-level", "NOTICE",
         "--log-file", str(root / RUN_LOG)]
    for e in EXCLUDES:
        a += ["--exclude", e]
    return a


def old_to_prune(names: list[str], today: dt.date, keep_days: int = KEEP_OLD_DAYS) -> list[str]:
    """The old/<YYYY-MM-DD_HHMM> folders dated more than keep_days before today. Anything not named like a
    stamp is never returned (never delete what we can't date)."""
    out = []
    for n in names:
        n = n.strip().rstrip("/")
        try:
            d = dt.datetime.strptime(n[:10], "%Y-%m-%d").date()
        except ValueError:
            continue
        if len(n) == 15 and n[10] == "_" and n[11:].isdigit() and (today - d).days > keep_days:
            out.append(n)
    return out


def prune_old(rc_exe: str, today: dt.date, keep_days: int = KEEP_OLD_DAYS) -> list[str]:
    """Move old versions past keep_days to Drive's trash (rclone's Drive default; Google empties it after
    30 days). Returns the folders removed. Never raises."""
    code, out, _ = _run([rc_exe, "lsf", "--dirs-only", f"{DEST}/old"], 300)
    if code != 0:
        return []
    done = []
    for n in old_to_prune(out.splitlines(), today, keep_days):
        # delete file by file, then the empty folders: "purge" is refused (403 appNotAuthorizedToChild) when any
        # child was made by another app, and then nothing at all goes (seen 2026-12-17)
        c, _, _ = _run([rc_exe, "delete", f"{DEST}/old/{n}", "--retries", "1"], 1800)
        _run([rc_exe, "rmdirs", f"{DEST}/old/{n}", "--retries", "1"], 600)
        if c == 0:
            done.append(n)
    return done


def run(root: Path, rc_exe: str | None = None, max_hours: float = 12) -> int:
    rc_exe = rc_exe or rclone_exe()
    start = _now()
    if not os.path.exists(rc_exe):
        write_needs(root, [need_failed("rclone is not installed")])
        write_state(root, "WAITING", "rclone is not installed (tools/install_rclone.ps1)", None, {})
        _log(root, "SKIPPED rclone not installed")
        return 2
    if not is_connected(rc_exe):
        write_needs(root, [need_connect()])
        write_state(root, "WAITING", "Waiting for the owner's one Allow click on Google Drive", None, {})
        _log(root, "SKIPPED Drive not connected yet")
        return 0
    # Hard guard: never write unless Drive itself says the remote is the business account. On 2026-11-12 the
    # first remote was authorised on the owner's wrong Google by mistake and its 2.4 GB stopped her Gmail.
    want = expected_email(root)
    got = drive_email(rc_exe)
    if got != want:
        write_needs(root, [need_wrong_account(want, got)])
        write_state(root, "LIVE", f"Backup REFUSED: Drive is not connected to {want}" +
                    ("" if got else " (account could not be checked)"),
                    {"last_run": _iso(start), "last_result": "FAILED"}, {})
        _log(root, f"REFUSED account {'mismatch' if got else 'unverified'} (expected {want}); nothing written")
        return 3
    needs = [need_old_personal_copy()] if old_personal_copy_left(rc_exe, business=want) else []
    q = quota(rc_exe)
    if q and q.get("free") is not None and q["free"] < LOW_SPACE:
        needs.append(need_space(q["free"], q.get("total") or 0))
    stamp = start.astimezone().strftime("%Y-%m-%d_%H%M")
    (root / RUN_LOG).parent.mkdir(parents=True, exist_ok=True)
    try:
        (root / RUN_LOG).unlink()
    except OSError:
        pass
    code, _, err = _run(sync_args(rc_exe, root, stamp), timeout=int(max_hours * 3600) if max_hours else None)
    try:
        text = (root / RUN_LOG).read_text(encoding="utf-8", errors="replace")
    except OSError:
        text = ""
    st = last_stats(text)
    errs = error_lines(text)
    secs = int((_now() - start).total_seconds())
    m = {"files_uploaded": int(st.get("transfers") or 0), "bytes_uploaded": int(st.get("bytes") or 0),
         "files_checked": int(st.get("checks") or 0), "errors": int(st.get("errors") or 0),
         "seconds": secs}
    code2, out2, _ = _run([rc_exe, "size", f"{DEST}/current", "--json"], 900)
    if code2 == 0:
        try:
            sz = json.loads(out2)
            m.update(backup_files=int(sz.get("count") or 0), backup_bytes=int(sz.get("bytes") or 0))
        except ValueError:
            pass
    if q:
        m.update(drive_free_bytes=q.get("free"), drive_total_bytes=q.get("total"))
    ok = code == 0
    if ok:
        m["old_pruned"] = len(prune_old(rc_exe, start.astimezone().date()))
    last = {"last_run": _iso(start), "last_result": "OK" if ok else "FAILED"}
    if ok:
        reason = (f"Backed up {m.get('backup_files', '?')} files ({human(m.get('backup_bytes'))}) to Google Drive; "
                  f"{m['files_uploaded']} new or changed tonight")
        write_state(root, "LIVE", reason, last, m)
    else:
        why = (errs[0] if errs else (err.strip().splitlines() or [f"rclone exit {code}"])[-1])
        api_off = API_OFF in text or API_OFF in err
        needs.append(need_enable_api() if api_off else need_failed(why))
        if api_off:
            why = "Google Drive API is switched off in the kdp-youtube project"
        write_state(root, "LIVE", f"Last backup FAILED: {why[:120]}", last, m)
    write_needs(root, needs)
    _log(root, f"{last['last_result']} exit={code} uploaded={m['files_uploaded']} files/{human(m['bytes_uploaded'])} "
               f"backup={m.get('backup_files', '?')} files/{human(m.get('backup_bytes'))} errors={m['errors']} "
               f"{secs}s old=old/{stamp}" + (f" first_error={errs[0]}" if errs else ""))
    return 0 if ok else 1


def read_env(p: Path) -> dict:
    out = {}
    try:
        for line in p.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip().strip('"').strip("'")
    except OSError:
        pass
    return out


def connect_detached(root: Path, rc_exe: str | None = None) -> int:
    """Start the Google sign-in in its own detached process (Claude's terminal sends Ctrl-C after ~2 s).
    stdout (which would show the new config, token included) goes to NUL; only stderr is logged."""
    rc_exe = rc_exe or rclone_exe()
    log = root / "out" / "drive_consent.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    with open(log, "a", encoding="utf-8") as errf, open(os.devnull, "w") as nul:
        errf.write(f"--- {_iso(_now())} sign-in started\n")
        errf.flush()
        # rclone's shared Google client_id is being retired in 2026 (rclone warns on every call), so use
        # the business's own Desktop OAuth client (Google Cloud project kdp-youtube) from .env when present.
        # drive.file files belong to the client that made them: switching clients later means re-uploading.
        env = read_env(root / ".env")
        cid = [f"client_id={env['YOUTUBE_CLIENT_ID']}", f"client_secret={env['YOUTUBE_CLIENT_SECRET']}"] \
            if env.get("YOUTUBE_CLIENT_ID") and env.get("YOUTUBE_CLIENT_SECRET") else []
        p = subprocess.Popen([rc_exe, "config", "create", REMOTE, "drive", "scope=drive.file", *cid],
                             stdin=subprocess.DEVNULL, stdout=nul, stderr=errf, creationflags=flags, close_fds=True)
    print(f"Sign-in started (pid {p.pid}). Google's page opens in the default browser; click Allow. Log: {log}")
    return 0


def status(root: Path) -> int:
    if is_connected(rclone_exe()):
        write_state(root, "LIVE", "Connected to Google Drive; backs up nightly", None, {})
    else:
        write_needs(root, [need_connect()])
        write_state(root, "WAITING", "Waiting for the owner's one Allow click on Google Drive", None, {})
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("cmd", choices=["run", "connect", "status", "account", "old-copy"])
    ap.add_argument("--root", default=None, help="folder to back up (default: the main business folder)")
    ap.add_argument("--max-hours", type=float, default=12,
                    help="stop rclone after this long (0 = no limit). A normal nightly run takes minutes; "
                         "the 1st upload took longer because the laptop slept mid-way")
    a = ap.parse_args(argv)
    root = Path(a.root) if a.root else main_root(Path(__file__).resolve().parents[2])
    if a.cmd == "connect":
        return connect_detached(root)
    if a.cmd == "status":
        return status(root)
    if a.cmd == "old-copy":                             # re-check the personal-Drive leftovers card right now
        left = old_personal_copy_left(rclone_exe(), business=expected_email(root))
        p = root / "data" / "needs" / f"{AGENT_ID}.json"
        try:
            cur = [n for n in json.loads(p.read_text(encoding="utf-8")) if n.get("id") != need_old_personal_copy()["id"]]
        except (OSError, ValueError):
            cur = []
        write_needs(root, cur + ([need_old_personal_copy()] if left else []))
        print("old personal copy: STILL THERE (card up)" if left else "old personal copy: gone (card closed)")
        return 0
    if a.cmd == "account":                              # prints only OK/MISMATCH, never another account's address
        want, got = expected_email(root), drive_email(rclone_exe())
        print(f"OK {REMOTE} is {want}" if got == want else
              f"MISMATCH {REMOTE} is {'unverified' if not got else 'a different account'} (expected {want})")
        return 0 if got == want else 3
    try:
        return run(root, max_hours=a.max_hours)
    except Exception as e:                              # never die silently under Task Scheduler
        _log(root, f"FAILED crashed: {type(e).__name__}: {str(e)[:200]}")
        write_needs(root, [need_failed(f"crashed: {type(e).__name__}")])
        write_state(root, "LIVE", f"Last backup crashed: {type(e).__name__}",
                    {"last_run": _iso(_now()), "last_result": "FAILED"}, {})
        return 1


if __name__ == "__main__":
    sys.exit(main())
