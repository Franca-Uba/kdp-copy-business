"""Open a book folder in File Explorer on the owner's desktop (AK-88b).

Why: the dashboard runs signed-out (S4U, Windows session 0), which has no desktop, so os.startfile() there opens
nothing. Instead the dashboard writes data/open_request.json and starts the Interactive task
"Kettle and Crayon Open folder" (tools/install_open_folder_helper.ps1), which runs this file in the owner's own
session. Both sides check the folder: only out/<book>/ and examples/ folders inside the repo are ever opened.

    pythonw tools/open_folder_helper.py --root C:\\Users\\you\\kdp-business
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

TASK = "Kettle and Crayon Open folder"
REQUEST = Path("data") / "open_request.json"
HOMES = ("out", "examples")
MAX_AGE_S = 120          # a request older than this is stale (nobody is waiting for it any more)


def allowed(root: Path, rel: str) -> Path | None:
    """The real folder when `rel` is an existing directory under root/out or root/examples, else None. Never raises."""
    try:
        if not isinstance(rel, str) or not rel or "\x00" in rel:
            return None
        p = (root / rel).resolve()
        if p.is_dir() and any(p.is_relative_to((root / h).resolve()) for h in HOMES):
            return p
    except (OSError, ValueError):
        pass
    return None


def write_request(root: Path, rel: str) -> Path:
    f = root / REQUEST
    f.parent.mkdir(parents=True, exist_ok=True)
    tmp = f.with_suffix(".tmp")
    tmp.write_text(json.dumps({"rel": rel, "at": time.time()}), encoding="utf-8")
    os.replace(tmp, f)
    return f


def session_id() -> int:
    """Windows session of this process (0 = the service session with no desktop). -1 when unknown / not Windows."""
    try:
        import ctypes
        sid = ctypes.c_ulong()
        if ctypes.windll.kernel32.ProcessIdToSessionId(os.getpid(), ctypes.byref(sid)):
            return int(sid.value)
    except Exception:
        pass
    return -1


def desktop_session_signed_in() -> bool:
    """True when an explorer.exe runs in a session other than 0 (someone is signed in at a desktop)."""
    try:
        out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq explorer.exe", "/FO", "CSV", "/NH"],
                             capture_output=True, text=True, timeout=15).stdout
        for line in out.splitlines():
            cols = [c.strip('" ') for c in line.split('","')]
            if len(cols) >= 4 and cols[0].lower().startswith("explorer") and cols[3].strip('" ').isdigit() \
                    and cols[2].lower() == "console":
                return True
    except (OSError, subprocess.SubprocessError):
        pass
    return False


def run_task() -> tuple[bool, str]:
    """Ask Task Scheduler to start the Interactive helper. (ok, short reason)."""
    try:
        r = subprocess.run(["schtasks", "/run", "/tn", TASK], capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.SubprocessError) as ex:
        return False, f"could not start the helper ({type(ex).__name__})"
    if r.returncode != 0:
        return False, "the helper task is not installed (run tools\\install_open_folder_helper.ps1)"
    return True, ""


def open_for_owner(root: Path, rel: str) -> str | None:
    """Dashboard side. None when the folder was opened (or handed over); else a plain sentence for the owner."""
    p = allowed(root, rel)
    if p is None:
        return "That folder is not a book folder, so it was not opened."
    if os.name != "nt":
        subprocess.Popen(["xdg-open", str(p)])
        return None
    if session_id() > 0:                      # started from her own desktop: just open it
        os.startfile(str(p))  # noqa: S606 - checked above
        return None
    if not desktop_session_signed_in():
        return "Nobody is signed in to Windows on this computer, so there is no screen to open the folder on. Sign in and try again."
    write_request(root, rel)
    ok, why = run_task()
    if not ok:
        try:
            (root / REQUEST).unlink()
        except OSError:
            pass
        return f"Could not open the folder: {why}."
    return None


def serve(root: Path) -> int:
    """Helper side (the owner's session): read the request, re-check it, open Explorer. Returns an exit code."""
    f = root / REQUEST
    try:
        d = json.loads(f.read_text(encoding="utf-8"))
        f.unlink()
    except (OSError, ValueError):
        return 2
    if not isinstance(d, dict) or time.time() - float(d.get("at") or 0) > MAX_AGE_S:
        return 3
    p = allowed(root, d.get("rel"))
    if p is None:
        return 4
    subprocess.Popen(["explorer.exe", str(p)])
    return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", type=Path, default=Path(__file__).resolve().parent.parent)
    sys.exit(serve(ap.parse_args().root.resolve()))
