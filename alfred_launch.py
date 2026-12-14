#!/usr/bin/env python3
"""Start, open and stop Alfred without a console window (what the icons run).

    pythonw alfred_launch.py                # open his window, starting him first if needed
    pythonw alfred_launch.py --background   # start him with no window (used at login)
    pythonw alfred_launch.py --stop         # stop him cleanly
    python  alfred_launch.py --status       # say whether he is running
    python  alfred_launch.py --add-shortcuts [--at-login]   # desktop, Start menu, login
    python  alfred_launch.py --remove-shortcuts             # take them all away again

Alfred runs in the background, separate from his window: closing the window
leaves him running, and the icon never starts a second Alfred. He is found by
asking his page at http://127.0.0.1:<port>/api/health; a different program on
that port is reported, never stopped. Stopping uses the one-time code Alfred
writes to ~/.alfred/control.token, so only the owner's own programs on this PC
can stop him. Errors appear in a message box, since there is no console.

start.bat still runs him in a console the old way.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path

from alfred.config import machine_config

ROOT = Path(__file__).resolve().parent
DEFAULT_PORT = 8720
HOME = Path("~/.alfred").expanduser()
LOG = HOME / "logs" / "server.log"
TOKEN_FILE = HOME / "control.token"
SHORTCUT_NAME = "Alfred"
STOP_SHORTCUT_NAME = "Stop Alfred"


# ---------------------------------------------------------------------------
# Finding him
# ---------------------------------------------------------------------------

def probe(url: str, timeout: float = 2) -> str:
    """'alfred' if Alfred answers at url, 'other' if something else does, 'none' if nothing."""
    try:
        with urllib.request.urlopen(url + "/api/health", timeout=timeout) as resp:
            server = resp.headers.get("Server", "")
            body = json.loads(resp.read() or b"{}")
            return "alfred" if server.startswith("Alfred/") and body.get("ok") else "other"
    except urllib.error.HTTPError as exc:
        return "alfred" if exc.headers.get("Server", "").startswith("Alfred/") else "other"
    except (urllib.error.URLError, ConnectionError, TimeoutError, OSError, ValueError):
        return "none"


def wait_for(url: str, want: set[str], seconds: float, proc: subprocess.Popen | None = None) -> str:
    deadline = time.monotonic() + seconds
    state = probe(url)
    while state not in want and time.monotonic() < deadline:
        if proc is not None and proc.poll() is not None and state == "none":
            break  # it died before answering
        time.sleep(0.5)
        state = probe(url)
    return state


def log_tail(lines: int = 8) -> str:
    try:
        text = LOG.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return "(no log yet)"
    return "\n".join(text[-lines:])


def tell(message: str, error: bool = False) -> None:
    """Show a message: the console if there is one, else a Windows message box."""
    if sys.stdout is not None:  # python.exe: a console or a pipe
        print(message, file=sys.stderr if error else sys.stdout)
        return
    if sys.platform == "win32":  # pythonw.exe, from an icon: nowhere to print
        import ctypes
        flags = 0x10 if error else 0x40  # MB_ICONERROR / MB_ICONINFORMATION
        ctypes.windll.user32.MessageBoxW(None, message, "Alfred", flags)


# ---------------------------------------------------------------------------
# Start, open, stop
# ---------------------------------------------------------------------------

def windowless_python() -> str:
    exe = Path(sys.executable)
    candidate = exe.with_name("pythonw.exe")
    return str(candidate) if sys.platform == "win32" and candidate.exists() else str(exe)


def start(config: Path, port: int) -> str:
    """Make sure Alfred is running on port. Returns his URL; raises RuntimeError if he can't start."""
    url = f"http://127.0.0.1:{port}"
    state = probe(url)
    if state == "alfred":
        return url
    if state == "other":
        raise RuntimeError(
            f"Something other than Alfred is using port {port}. Stop that program, "
            f"or start Alfred on another port (alfred_launch.py --port N).")
    LOG.parent.mkdir(parents=True, exist_ok=True)
    flags = 0
    if sys.platform == "win32":
        flags = (subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
                 | subprocess.CREATE_NO_WINDOW)
    with open(LOG, "a", encoding="utf-8") as log:
        log.write(f"\n---- started by alfred_launch.py {time.strftime('%Y-%m-%d %H:%M:%S')} ----\n")
        log.flush()
        proc = subprocess.Popen(
            [windowless_python(), str(ROOT / "run_server.py"), "--config", str(config),
             "--port", str(port)],
            cwd=ROOT, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
            creationflags=flags, close_fds=True)
    state = wait_for(url, {"alfred", "other"}, 120, proc)
    if state == "alfred":
        return url
    raise RuntimeError(f"Alfred didn't start. The end of {LOG}:\n\n{log_tail()}")


def open_window(url: str) -> None:
    """His window. Closing it closes only the window; Alfred keeps running."""
    try:
        import webview  # pywebview
    except Exception:
        webview = None
    if webview is not None:
        webview.create_window("Alfred", url, width=1100, height=800)
        webview.start()
        return
    for browser in (Path(os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"))
                    / "Microsoft" / "Edge" / "Application" / "msedge.exe",
                    Path(os.environ.get("PROGRAMFILES", r"C:\Program Files"))
                    / "Google" / "Chrome" / "Application" / "chrome.exe"):
        if browser.is_file():
            subprocess.Popen([str(browser), f"--app={url}"])
            return
    webbrowser.open(url)


def read_token(port: int) -> str | None:
    try:
        saved_port, token = TOKEN_FILE.read_text(encoding="utf-8").split()
    except (OSError, ValueError):
        return None
    return token if saved_port == str(port) else None


def stop(port: int) -> str:
    url = f"http://127.0.0.1:{port}"
    state = probe(url)
    if state == "none":
        return "Alfred isn't running."
    if state == "other":
        return f"Port {port} isn't Alfred, so nothing was stopped."
    token = read_token(port)
    if token is None:
        raise RuntimeError(
            f"Alfred is running but left no stop code in {TOKEN_FILE}. "
            "He may be an older version; stop him with Ctrl-C in his console, "
            "or end python.exe in Task Manager.")
    req = urllib.request.Request(url + "/api/shutdown", data=b"{}", method="POST",
                                 headers={"X-Alfred-Control": token,
                                          "Content-Type": "application/json"})
    try:
        urllib.request.urlopen(req, timeout=10).read()
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"Alfred refused the stop request ({exc.code}).") from exc
    if wait_for(url, {"none"}, 30) != "none":
        raise RuntimeError("Alfred was asked to stop but is still answering after 30 seconds.")
    return "Alfred has stopped."


# ---------------------------------------------------------------------------
# Shortcuts (Windows)
# ---------------------------------------------------------------------------

def shortcut_folders() -> dict[str, Path]:
    def known(name: str) -> Path:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command",
             f"[Environment]::GetFolderPath('{name}')"],
            capture_output=True, text=True, check=True).stdout.strip()
        return Path(out)
    return {"desktop": known("Desktop"), "start_menu": known("Programs"),
            "startup": known("Startup")}


def shortcut_plan(folders: dict[str, Path], at_login: bool, pythonw: str,
                  script: Path) -> list[dict]:
    """Which .lnk files to make: (path, target, arguments, description)."""
    q = f'"{script}"'
    plan = [
        {"path": folders["desktop"] / f"{SHORTCUT_NAME}.lnk", "args": q,
         "description": "Open Alfred (starts him if he isn't running)"},
        {"path": folders["start_menu"] / f"{SHORTCUT_NAME}.lnk", "args": q,
         "description": "Open Alfred (starts him if he isn't running)"},
        {"path": folders["start_menu"] / f"{STOP_SHORTCUT_NAME}.lnk", "args": f"{q} --stop",
         "description": "Stop Alfred cleanly"},
    ]
    if at_login:
        plan.append({"path": folders["startup"] / f"{SHORTCUT_NAME}.lnk",
                     "args": f"{q} --background",
                     "description": "Start Alfred in the background at login"})
    for item in plan:
        item["target"] = pythonw
    return plan


def _ps_quote(value: str) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def add_shortcuts(at_login: bool) -> list[Path]:
    plan = shortcut_plan(shortcut_folders(), at_login, windowless_python(),
                         Path(__file__).resolve())
    lines = ["$sh = New-Object -ComObject WScript.Shell"]
    for item in plan:
        lines += [
            f"$l = $sh.CreateShortcut({_ps_quote(item['path'])})",
            f"$l.TargetPath = {_ps_quote(item['target'])}",
            f"$l.Arguments = {_ps_quote(item['args'])}",
            f"$l.WorkingDirectory = {_ps_quote(ROOT)}",
            f"$l.Description = {_ps_quote(item['description'])}",
            "$l.Save()",
        ]
    subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", "; ".join(lines)],
                   check=True, capture_output=True, text=True)
    return [item["path"] for item in plan]


def remove_shortcuts() -> list[Path]:
    folders = shortcut_folders()
    gone = []
    for item in shortcut_plan(folders, True, "", Path(__file__).resolve()):
        if item["path"].exists():
            item["path"].unlink()
            gone.append(item["path"])
    return gone


# ---------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Start, open and stop Alfred.")
    ap.add_argument("--config", default=None,
                    help="default: this computer's own (see ~/.alfred/machine_config)")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--background", action="store_true", help="start him with no window")
    mode.add_argument("--stop", action="store_true", help="stop him cleanly")
    mode.add_argument("--status", action="store_true", help="say whether he is running")
    mode.add_argument("--add-shortcuts", action="store_true",
                      help="desktop and Start menu icons, plus Stop Alfred")
    mode.add_argument("--remove-shortcuts", action="store_true")
    ap.add_argument("--at-login", action="store_true",
                    help="with --add-shortcuts: also start him in the background at login")
    args = ap.parse_args(argv)
    url = f"http://127.0.0.1:{args.port}"
    try:
        if args.status:
            state = probe(url)
            print({"alfred": f"Alfred is running at {url}",
                   "other": f"Something other than Alfred is on port {args.port}",
                   "none": "Alfred isn't running"}[state])
            return 0 if state == "alfred" else 1
        if args.stop:
            tell(stop(args.port))
            return 0
        if args.add_shortcuts:
            made = add_shortcuts(args.at_login)
            print("Made:\n  " + "\n  ".join(map(str, made)))
            return 0
        if args.remove_shortcuts:
            gone = remove_shortcuts()
            print("Removed:\n  " + "\n  ".join(map(str, gone)) if gone else "No Alfred shortcuts found.")
            return 0
        url = start(Path(args.config) if args.config else machine_config(), args.port)
        if not args.background:
            open_window(url)
        return 0
    except (RuntimeError, OSError, ValueError, subprocess.CalledProcessError) as exc:
        tell(str(exc), error=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
