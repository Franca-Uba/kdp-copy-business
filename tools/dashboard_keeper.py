"""Keeps the KDP dashboard running (AK-50). Stdlib only, no window (run it with pythonw).

    pythonw tools/dashboard_keeper.py ensure            # start it if it is not answering (logon task, watchdog)
    pythonw tools/dashboard_keeper.py ensure --open     # same, then open the browser (Start-menu shortcut)
    python  tools/dashboard_keeper.py stop              # stop OUR dashboard (the PID in the pid file) - tests

How it decides, every time:
  1. GET http://127.0.0.1:<port>/health returns the dashboard marker  -> it is fine, do nothing.
     Unless it adds "code=stale" (AK-82): the code on disk is newer than the running copy (a merge
     landed), so OUR PID is stopped and it is started again from the new code.
  2. Otherwise, if the pid file names a live process whose command line runs dashboard.py on this port,
     that is our hung dashboard: kill THAT PID only (never by name).
  3. If the port is still taken by something that is not ours -> touch nothing, log it, exit 1.
  4. Start `pythonw tools/dashboard.py --root <root> --port <port>` detached, write its PID, wait for /health.

The pid file is data/dashboard.pid for port 8770 (the same file dashboard.py --open writes) and
data/dashboard-<port>.pid for any other port, so a test on 8771 never touches the real one.
Port 8765 is the owner's private dashboard: refused outright.
"""
from __future__ import annotations

import argparse
import datetime as dt
import os
import socket
import subprocess
import sys
import time
import urllib.request
import webbrowser
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
HOST = "127.0.0.1"
MARKER = "kdp-dashboard-ak14"
DEFAULT_PORT = 8770
PRIVATE_PORT = 8765
START_WAIT_S = 25


def pid_file(port: int) -> Path:
    return HERE / "data" / ("dashboard.pid" if port == DEFAULT_PORT else f"dashboard-{port}.pid")


def log(msg: str, logfile: Path | None) -> None:
    line = f"{dt.datetime.now().isoformat(timespec='seconds')} {msg}"
    if sys.stdout:
        try:
            print(line)
        except Exception:
            pass
    if logfile:
        try:
            logfile.parent.mkdir(parents=True, exist_ok=True)
            with open(logfile, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except OSError:
            pass


def healthy(port: int, tries: int = 2) -> bool:
    for i in range(tries):
        try:
            with urllib.request.urlopen(f"http://{HOST}:{port}/health", timeout=5) as r:
                if MARKER in r.read(200).decode(errors="replace"):
                    return True
        except Exception:
            pass
        if i + 1 < tries:
            time.sleep(2)
    return False


def code_stale(port: int) -> bool:
    """AK-82: the running dashboard says its code on disk is newer than what it loaded (a merge landed)."""
    try:
        with urllib.request.urlopen(f"http://{HOST}:{port}/health", timeout=5) as r:
            text = r.read(200).decode(errors="replace")
        return MARKER in text and "code=stale" in text
    except Exception:
        return False


def port_taken(port: int) -> bool:
    with socket.socket() as s:
        s.settimeout(1)
        return s.connect_ex((HOST, port)) == 0


def read_pid(port: int) -> int | None:
    try:
        return int(pid_file(port).read_text().strip().split()[0])
    except (OSError, ValueError, IndexError):
        return None


def cmdline(pid: int) -> str | None:
    """The process's command line, or None if it isn't running."""
    if os.name != "nt":
        try:
            return Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").decode()
        except OSError:
            return None
    env = {k: v for k, v in os.environ.items() if k.upper() != "PSMODULEPATH"}
    ps = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    try:
        r = subprocess.run([str(ps), "-NoProfile", "-NonInteractive", "-Command",
                            f"(Get-CimInstance Win32_Process -Filter 'ProcessId={int(pid)}').CommandLine"],
                           capture_output=True, text=True, timeout=30, env=env,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except Exception:
        return None
    out = (r.stdout or "").strip()
    return out or None


def is_ours(pid: int, port: int) -> bool:
    cl = cmdline(pid)
    if not cl or "dashboard.py" not in cl:
        return False
    return f"--port {port}" in cl or (port == DEFAULT_PORT and "--port" not in cl)


def kill_ours(port: int, logfile: Path | None) -> bool:
    pid = read_pid(port)
    if not pid:
        return False
    if not is_ours(pid, port):
        log(f"pid file names {pid}, which is not our dashboard on {port} (or not running); not touching it", logfile)
        return False
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(pid), "/F"], capture_output=True,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    else:
        os.kill(pid, 9)
    log(f"stopped our dashboard pid {pid} on port {port}", logfile)
    for _ in range(20):
        if cmdline(pid) is None:
            break
        time.sleep(0.5)
    return True


def pythonw(explicit: str | None) -> str:
    if explicit:
        return explicit
    exe = Path(sys.executable)
    w = exe.with_name("pythonw.exe")
    return str(w if w.exists() else exe)


def start(root: Path, port: int, py: str, allow_jira: bool, logfile: Path | None) -> bool:
    args = [py, str(HERE / "tools" / "dashboard.py"), "--root", str(root), "--port", str(port)]
    if not allow_jira:
        args.append("--no-jira")
    base = 0
    if os.name == "nt":
        base = (subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW)
    p = None
    # Break away from Task Scheduler's job object so the dashboard outlives the watchdog run.
    for flags in ((base | getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0)), base):
        try:
            p = subprocess.Popen(args, creationflags=flags, close_fds=True, cwd=str(HERE),
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL)
            break
        except OSError:
            continue
    if not p:
        log(f"could not start {py}", logfile)
        return False
    pf = pid_file(port)
    pf.parent.mkdir(parents=True, exist_ok=True)
    pf.write_text(str(p.pid))
    for _ in range(START_WAIT_S * 2):
        time.sleep(0.5)
        if healthy(port, tries=1):
            log(f"started dashboard pid {p.pid} on port {port} (root {root})", logfile)
            return True
        if p.poll() is not None:
            log(f"dashboard exited at once with code {p.returncode}", logfile)
            return False
    log(f"dashboard pid {p.pid} did not answer within {START_WAIT_S} s", logfile)
    return False


def ensure(root: Path, port: int, py: str, allow_jira: bool, logfile: Path | None) -> int:
    if healthy(port):
        if not code_stale(port):
            return 0
        log(f"dashboard on port {port} is running older code than is on disk; restarting it", logfile)
        if not kill_ours(port, logfile):     # not started by us (no pid file): never kill by name, just say so
            log("could not restart it: its PID is not in our pid file. Close it and open the KDP Dashboard shortcut.", logfile)
            return 0
        time.sleep(1)
    else:
        kill_ours(port, logfile)          # hung or half-dead: only ever our own PID
    if port_taken(port) and not healthy(port, tries=1):
        log(f"port {port} is held by something that is not our dashboard; leaving it alone", logfile)
        return 1
    if healthy(port, tries=1):        # someone else (the shortcut) started it meanwhile
        return 0
    return 0 if start(root, port, py, allow_jira, logfile) else 1


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Keep the KDP dashboard running")
    ap.add_argument("action", choices=["ensure", "stop", "status"])
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--root", type=Path, default=HERE, help="project folder the dashboard reads")
    ap.add_argument("--python", help="full path to pythonw.exe (default: next to this Python)")
    ap.add_argument("--open", action="store_true", help="open the browser afterwards")
    ap.add_argument("--no-jira", action="store_true")
    ap.add_argument("--log", type=Path, default=HERE / "out" / "dashboard_keeper.log")
    a = ap.parse_args(argv)
    if a.port == PRIVATE_PORT:
        log("8765 is the private dashboard's port; refusing", a.log)
        return 2
    if a.action == "status":
        ok = healthy(a.port)
        print(f"port {a.port}: {'up' if ok else 'down'}; pid file {read_pid(a.port)}")
        return 0 if ok else 1
    if a.action == "stop":
        return 0 if kill_ours(a.port, a.log) else 1
    rc = ensure(a.root.resolve(), a.port, pythonw(a.python), not a.no_jira, a.log)
    if a.open and rc == 0:
        webbrowser.open(f"http://{HOST}:{a.port}/today")
    if rc and a.open and os.name == "nt" and sys.stdout is None:
        try:
            import ctypes
            ctypes.windll.user32.MessageBoxW(0, f"The KDP dashboard could not start on port {a.port}. "
                                                f"See out\\dashboard_keeper.log, or tell Claude.", "KDP dashboard", 0x30)
        except Exception:
            pass
    return rc


if __name__ == "__main__":
    sys.exit(main())
