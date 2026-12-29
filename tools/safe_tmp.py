"""Temp folders whose files stay readable after they move into out/, site/ or assets/ (AK-130).

Why: from Python 3.13, `tempfile.mkdtemp()` on Windows creates the folder with mode 0o700, which
Windows turns into a *protected* ACL (SYSTEM, Administrators, OWNER RIGHTS only; the CVE-2024-4030
change). A file written there keeps that ACL when `os.replace` moves it out, so the S4U jobs made
15 videos the rest of the system could not open. A folder made with plain `os.mkdir` (default mode)
inherits its parent's ACL instead, and so do the files made in it.

Use `make_tmp_dir` / `tmp_dir` for every temp folder whose files are moved, copied or swapped into
a place other jobs read. `unreadable` / `reset_acl` find and repair files that were already made.
"""
from __future__ import annotations

import contextlib
import os
import secrets
import shutil
import subprocess
import tempfile

SCAN_DIRS = ("out", "site", os.path.join("assets", "audio"))   # where made files are read by other jobs


def make_tmp_dir(prefix: str = "tmp", dir: str | None = None) -> str:
    """Like `tempfile.mkdtemp`, but the folder inherits its parent's permissions (no 0o700)."""
    base = os.path.abspath(dir or tempfile.gettempdir())
    os.makedirs(base, exist_ok=True)
    for _ in range(100):
        path = os.path.join(base, prefix + secrets.token_hex(5))
        try:
            os.mkdir(path)          # default mode: inherited ACL. Never pass 0o700 here.
        except FileExistsError:
            continue
        return path
    raise FileExistsError(f"no free temp folder name under {base}")


@contextlib.contextmanager
def tmp_dir(prefix: str = "tmp", dir: str | None = None):
    """`with tmp_dir(...) as path:` - removed afterwards, like `tempfile.TemporaryDirectory`."""
    path = make_tmp_dir(prefix, dir)
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


def acl(path: str, run=subprocess.run) -> list[str] | None:
    """The file's access entries as icacls prints them (sorted, path removed), or None if unreadable/not Windows."""
    if os.name != "nt":
        return None
    r = run(["icacls", path], capture_output=True, text=True, timeout=60)
    if r.returncode:
        return None
    lines = [ln.strip() for ln in (r.stdout or "").splitlines() if ln.strip() and not ln.startswith("Successfully")]
    if lines:
        lines[0] = lines[0][len(path):].strip() if lines[0].startswith(path) else lines[0]
    return sorted(lines)


def inherits_like_folder(path: str, run=subprocess.run) -> bool | None:
    """True if `path` carries the same access entries a new file made directly in its folder gets."""
    probe = os.path.join(os.path.dirname(os.path.abspath(path)), f".aclprobe_{secrets.token_hex(4)}")
    try:
        with open(probe, "wb"):
            pass
        want, got = acl(probe, run), acl(path, run)
    finally:
        with contextlib.suppress(OSError):
            os.remove(probe)
    return None if want is None or got is None else want == got


def readable(path: str) -> bool:
    try:
        with open(path, "rb") as fh:
            fh.read(1)
        return True
    except OSError:
        return False


def unreadable(root: str, dirs=SCAN_DIRS, limit: int = 5000) -> list[str]:
    """Files under root/<dirs> this process cannot open, as paths relative to root (at most `limit` checked)."""
    bad, seen = [], 0
    for d in dirs:
        top = os.path.join(root, d)
        for dp, _dn, fn in os.walk(top):
            for f in fn:
                seen += 1
                if seen > limit:
                    return bad
                p = os.path.join(dp, f)
                if not readable(p):
                    bad.append(os.path.relpath(p, root))
    return bad


def reset_acl(path: str, run=subprocess.run) -> tuple[bool, str]:
    """`icacls <file> /reset`: drop the protected ACL and inherit the folder's again. Needs no admin when
    run by the job that owns the file (OWNER RIGHTS grants it). -> (now readable, message)."""
    if os.name != "nt":
        return readable(path), "not Windows"
    try:
        r = run(["icacls", path, "/reset", "/Q"], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as ex:
        return False, f"icacls could not run ({type(ex).__name__})"
    ok = readable(path)
    msg = (r.stdout or r.stderr or "").strip().splitlines()
    return ok, ("reset" if ok else (msg[0] if msg else f"icacls exit {r.returncode}"))[:200]
