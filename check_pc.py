#!/usr/bin/env python3
""""Works on my PC": the check every change must pass before it is merged.

    python check_pc.py            # everything (about 5 minutes with a cold model)
    python check_pc.py --quick    # no model reply and no speech: about 1-2 minutes
    check.bat                     # the same, from a double-click on Windows

What it checks, in order:

  1. Tests. The whole suite runs on this branch and on `main` (in a separate
     git worktree, so your checkout is never touched). A test that fails
     here but passes on main is a FAIL. One that fails on both is reported as
     "already broken on main", not blamed on the branch.
  2. Packages. av >= 17 breaks faster-whisper 1.2 (it can't decode audio).
  3. Doctor. The startup doctor against your real config.
  4. A throwaway Alfred. A second Alfred starts on a spare port with an empty
     temporary home folder: his own empty memory, no worker, no camera, no
     screen. Your real memory and approvals are never read
     or changed. Through his page's own endpoints it checks that the page and
     /api/health are served, the MicronOS shell routes are gone, a typed
     message gets a real reply, a restart keeps the conversation and
     "where were we?" picks it up, and a recorded sentence is transcribed.
     On Windows it also watches every connection he opens during the typed
     reply (anything off this PC is a FAIL: it would break with Wi-Fi off),
     and says a sentence out loud on your speakers while recording your real
     microphone, then sends what the mic heard as a spoken request
     (--no-sound skips that).
  5. Ollama down. Another throwaway Alfred pointed at an Ollama that isn't
     there must say so in plain words within seconds instead of hanging.

The script only reads and reports. It installs nothing, pulls no model and
downloads no speech model (HF_HUB_OFFLINE=1). It ends with what it can't
check: the Talk button with your own voice, Stop while he speaks (Claude can
run that from its own browser), and Wi-Fi actually off.

Every result is PASS, FAIL, WARN or SKIP (not checked, and why). The report is
also written to ~/.alfred/checks/. Exit code 0 means no FAIL.
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import tomllib
import unittest
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from alfred.config import machine_config

ROOT = Path(__file__).resolve().parent
PASS, FAIL, WARN, SKIP = "PASS", "FAIL", "WARN", "SKIP"

# Copied from your config into the throwaway's, so he talks to the same model.
CORE_KEYS = ("provider", "model", "ollama_url", "api_base", "api_key_env",
             "keep_alive", "num_ctx", "num_predict", "vision_model")

SHELL_ROUTES = ("/api/apps", "/apps/", "/api/appdata/", "/wallpaper", "/api/wallpaper")
SPOKEN = "Alfred, where were we on the workshop shelf?"
HEARD_ALOUD = "Alfred, what is on the workshop shelf today?"
STILL_MANUAL = [
    "The Talk button itself with your own voice. The script checks the real microphone,"
    " /api/stt and a spoken-request reply, not the button.",
    "Stop while he speaks: click stop or press Esc. Claude can run this from its own browser."
    ' Saying "stop talking" mid-reply cannot work yet: the mic is closed while he speaks.',
    "Wi-Fi actually off. The script only shows a typed reply opens no connection off this PC.",
]


@dataclass
class Result:
    status: str
    name: str
    detail: str = ""
    extra: list[str] = field(default_factory=list)

    def lines(self) -> list[str]:
        out = [f"[{self.status}] {self.name}" + (f": {self.detail}" if self.detail else "")]
        out += [f"         {line}" for line in self.extra]
        return out


# ---------------------------------------------------------------------------
# Pure helpers (unit-tested in tests/test_check_pc.py)
# ---------------------------------------------------------------------------

def words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9']+", text.lower())


def heard_fraction(expected: str, heard: str) -> float:
    """Share of the expected words that were heard."""
    want, got = words(expected), set(words(heard))
    return sum(w in got for w in want) / len(want) if want else 1.0


def compare_failures(branch: set[str], base: set[str] | None) -> tuple[list[str], list[str], list[str]]:
    """(new on this branch, already broken on main, fixed by this branch)."""
    if base is None:
        return sorted(branch), [], []
    return sorted(branch - base), sorted(branch & base), sorted(base - branch)


def off_this_pc(endpoints: list[str]) -> list[str]:
    """Remote endpoints ("addr:port") that are not this PC (loopback or unset)."""
    outside = []
    for endpoint in endpoints:
        addr = endpoint.rsplit(":", 1)[0].strip("[]").split("%")[0]
        try:
            ip = ipaddress.ip_address(addr)
        except ValueError:
            outside.append(endpoint)
            continue
        if not (ip.is_loopback or ip.is_unspecified):
            outside.append(endpoint)
    return sorted(set(outside))


def toml_value(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, str):
        return json.dumps(value)  # a JSON string is a valid TOML basic string
    if isinstance(value, list):
        return "[" + ", ".join(toml_value(v) for v in value) + "]"
    raise TypeError(f"can't write {type(value).__name__} to TOML")


def throwaway_config(real: dict, home: Path, ollama_url: str | None = None) -> str:
    """A config for a throwaway Alfred: your model, nothing else of yours."""
    core = {k: real.get("core", {})[k] for k in CORE_KEYS if k in real.get("core", {})}
    if ollama_url:
        core["ollama_url"] = ollama_url
    core["state_db"] = str(home / ".alfred" / "state.db")
    core["artifact_dir"] = str(home / ".alfred" / "artifacts")
    tables = {
        "bus": {"kind": "local"},
        "core": core,
        "sight": {"enabled": False},
        "presence": {"enabled": False},
        "worker": {"id": "check", "capabilities": []},
    }
    out = []
    for table, values in tables.items():
        out.append(f"[{table}]")
        out += [f"{key} = {toml_value(value)}" for key, value in values.items()]
        out.append("")
    return "\n".join(out)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# ---------------------------------------------------------------------------
# 1. Tests, here and on main
# ---------------------------------------------------------------------------

def _run_tests_inside(target: Path, out: Path) -> None:
    """Child-process mode: run the suite of the checkout at `target`."""
    # Import that checkout's code, not the one this script came from.
    sys.path[:] = [str(target)] + [p for p in sys.path[1:] if Path(p or ".").resolve() != ROOT]
    os.chdir(target)
    # Same as `python -m unittest discover -s tests`: tests/ is not a package.
    suite = unittest.defaultTestLoader.discover(str(target / "tests"))
    result = unittest.TextTestRunner(stream=open(os.devnull, "w"), verbosity=0).run(suite)
    failed = [test.id() for test, _ in result.failures + result.errors]
    failed += [test.id() for test in result.unexpectedSuccesses]
    out.write_text(json.dumps({"ran": result.testsRun, "failed": failed,
                               "skipped": len(result.skipped)}), encoding="utf-8")


def run_suite(target: Path, timeout: int = 1200) -> dict:
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "result.json"
        proc = subprocess.run(
            [sys.executable, str(Path(__file__).resolve()), "--_run-tests", str(target), str(out)],
            cwd=target, capture_output=True, text=True, timeout=timeout)
        if not out.exists():
            raise RuntimeError("the test run crashed: " + (proc.stderr.strip()[-600:] or "no output"))
        return json.loads(out.read_text(encoding="utf-8"))


def git(*args: str) -> str:
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True,
                          check=True).stdout.strip()


def base_results(base_ref: str, cache_dir: Path) -> tuple[str, dict]:
    sha = git("rev-parse", base_ref)
    # Installed packages decide which tests can run, so they are part of the key.
    from importlib import metadata
    import hashlib
    installed = sorted(f"{d.metadata['Name']}=={d.version}" for d in metadata.distributions())
    env = hashlib.sha1("\n".join([sys.version, *installed]).encode()).hexdigest()[:10]
    cached = cache_dir / f"main-tests-{sha[:12]}-{env}.json"
    if cached.exists():
        return sha, json.loads(cached.read_text(encoding="utf-8"))
    tree = Path(tempfile.mkdtemp(prefix="alfred-main-"))
    tree.rmdir()
    git("worktree", "add", "--detach", str(tree), sha)
    try:
        data = run_suite(tree)
    finally:
        try:
            git("worktree", "remove", "--force", str(tree))
        except subprocess.CalledProcessError:
            shutil.rmtree(tree, ignore_errors=True)
            subprocess.run(["git", "worktree", "prune"], cwd=ROOT, capture_output=True)
    cache_dir.mkdir(parents=True, exist_ok=True)
    cached.write_text(json.dumps(data), encoding="utf-8")
    return sha, data


def check_tests(base_ref: str, cache_dir: Path) -> list[Result]:
    started = time.monotonic()
    try:
        here = run_suite(ROOT)
    except Exception as exc:
        return [Result(FAIL, "tests", str(exc))]
    took = time.monotonic() - started
    branch_failed = set(here["failed"])

    base, base_note = None, ""
    try:
        head, base_sha = git("rev-parse", "HEAD"), git("rev-parse", base_ref)
        if head == base_sha:
            base_note = f"this is {base_ref} itself"
            base = branch_failed
        else:
            base_sha, data = base_results(base_ref, cache_dir)
            base = set(data["failed"])
            base_note = f"compared with {base_ref} at {base_sha[:7]}"
    except (subprocess.CalledProcessError, RuntimeError, OSError) as exc:
        base_note = f"couldn't run {base_ref} to compare ({exc}); every failure counts"

    new, old, fixed = compare_failures(branch_failed, base)
    summary = (f"{here['ran']} ran in {took:.0f}s, {len(branch_failed)} failed, "
               f"{here['skipped']} skipped; {base_note}")
    results = []
    if new:
        results.append(Result(FAIL, "tests", summary, [f"new failure: {t}" for t in new]))
    else:
        results.append(Result(PASS, "tests", summary + "; no new failures"))
    if old:
        results.append(Result(WARN, "tests already broken on main",
                              f"{len(old)}, not caused by this branch", old))
    if fixed:
        results.append(Result(PASS, "tests this branch fixes", str(len(fixed)), fixed))
    return results


# ---------------------------------------------------------------------------
# 2. Packages and 3. doctor
# ---------------------------------------------------------------------------

def check_packages() -> list[Result]:
    from importlib import metadata
    try:
        whisper = metadata.version("faster-whisper")
    except metadata.PackageNotFoundError:
        return [Result(SKIP, "av version", "faster-whisper isn't installed")]
    try:
        av = metadata.version("av")
    except metadata.PackageNotFoundError:
        return [Result(FAIL, "av version", f"faster-whisper {whisper} is installed but av isn't")]
    major = int(av.split(".")[0])
    if major >= 17:
        return [Result(FAIL, "av version",
                       f"av {av} breaks faster-whisper {whisper}: hold-to-talk can't decode audio. "
                       'Fix: python -m pip install "av<17"')]
    return [Result(PASS, "av version", f"av {av} works with faster-whisper {whisper}")]


def check_doctor(cfg: dict) -> list[Result]:
    sys.path.insert(0, str(ROOT))
    from alfred import doctor
    results = []
    for c in doctor.run_checks(cfg, "127.0.0.1", 8720):
        status = {doctor.OK: PASS, doctor.WARN: WARN, doctor.FAIL: FAIL}[c.status]
        if c.name == "port" and status == FAIL:
            # Alfred himself may be running; the throwaway uses another port.
            status = WARN
        results.append(Result(status, f"doctor: {c.name}", c.detail))
    return results


# ---------------------------------------------------------------------------
# 4 and 5. Throwaway Alfreds
# ---------------------------------------------------------------------------

class Throwaway:
    """One run_server.py process in a temporary home folder, on a spare port."""

    def __init__(self, config_text: str, home: Path, log: Path):
        self.home, self.log = home, log
        self.port, self.url = 0, ""
        self.config = home / "check.toml"
        (home / ".alfred").mkdir(parents=True, exist_ok=True)
        self.config.write_text(config_text, encoding="utf-8")
        self.proc: subprocess.Popen | None = None

    def env(self) -> dict:
        env = dict(os.environ)
        real_home = Path.home()
        env.update(HOME=str(self.home), USERPROFILE=str(self.home),
                   HF_HOME=os.environ.get("HF_HOME", str(real_home / ".cache" / "huggingface")),
                   HF_HUB_OFFLINE="1", PYTHONUNBUFFERED="1")
        return env

    def start(self, wait_s: float = 90) -> None:
        # A fresh port each start: the last one can stay held for a while
        # after the old process exits, and the doctor would refuse it.
        self.port = free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        log = open(self.log, "a", encoding="utf-8")
        self.proc = subprocess.Popen(
            [sys.executable, "run_server.py", "--config", str(self.config),
             "--host", "127.0.0.1", "--port", str(self.port)],
            cwd=ROOT, env=self.env(), stdout=log, stderr=subprocess.STDOUT)
        deadline = time.monotonic() + wait_s
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError(f"it exited with code {self.proc.returncode}; see {self.log}")
            try:
                self.get("/api/health", timeout=2)
                return
            except (OSError, urllib.error.URLError):
                time.sleep(0.5)
        raise RuntimeError(f"no answer on {self.url} after {wait_s:.0f}s; see {self.log}")

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=15)
        self.proc = None

    def request(self, path: str, data: bytes | None = None, content_type: str = "application/json",
                timeout: float = 30) -> tuple[int, bytes]:
        req = urllib.request.Request(self.url + path, data=data,
                                     headers={"Content-Type": content_type} if data is not None else {})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read()

    def get(self, path: str, timeout: float = 30) -> tuple[int, bytes]:
        return self.request(path, timeout=timeout)

    def chat(self, message: str, timeout: float = 600) -> tuple[int, dict, float]:
        started = time.monotonic()
        code, body = self.request("/api/chat", json.dumps({"message": message}).encode(),
                                  timeout=timeout)
        try:
            payload = json.loads(body or b"{}")
        except ValueError:
            payload = {"error": body[:200].decode(errors="replace")}
        return code, payload, time.monotonic() - started


def _short(text: str, n: int = 160) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= n else text[:n - 1] + "..."


def record_sentence(path: Path, text: str) -> str | None:
    """Speak `text` into a WAV with the OS's own voice. None if there's no voice."""
    if sys.platform == "win32":
        script = ("Add-Type -AssemblyName System.Speech; "
                  "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
                  f"$s.SetOutputToWaveFile('{path}'); $s.Speak('{text}'); $s.Dispose()")
        cmd = ["powershell", "-NoProfile", "-NonInteractive", "-Command", script]
        voice = "Windows voice"
    elif shutil.which("espeak-ng") or shutil.which("espeak"):
        cmd = [shutil.which("espeak-ng") or shutil.which("espeak"), "-w", str(path), text]
        voice = "espeak"
    else:
        return None
    subprocess.run(cmd, capture_output=True, timeout=60, check=True)
    return voice if path.exists() and path.stat().st_size > 1000 else None


MIC_SCRIPT = r"""
param([string]$Out, [string]$Text)
Add-Type @"
using System; using System.Runtime.InteropServices; using System.Text;
public static class Mci { [DllImport("winmm.dll", CharSet=CharSet.Auto)]
  public static extern int mciSendString(string cmd, StringBuilder ret, int len, IntPtr cb); }
"@
function M($c) { $r = [Mci]::mciSendString($c, $null, 0, [IntPtr]::Zero); if ($r -ne 0) { throw "mci '$c' failed: $r" } }
M "open new type waveaudio alias alfredmic"
try {
  M "set alfredmic bitspersample 16 samplespersec 44100 channels 2"
  M "record alfredmic"
  Start-Sleep -Milliseconds 400
  Add-Type -AssemblyName System.Speech
  $s = New-Object System.Speech.Synthesis.SpeechSynthesizer
  $s.SetOutputToDefaultAudioDevice(); $s.Speak($Text); $s.Dispose()
  Start-Sleep -Milliseconds 500
  M "stop alfredmic"
  M "save alfredmic `"$Out`""
} finally { [Mci]::mciSendString("close alfredmic", $null, 0, [IntPtr]::Zero) | Out-Null }
"""

NET_SCRIPT = r"""
param([int]$ProcessId, [string]$Out)
$seen = @{}
$deadline = (Get-Date).AddMinutes(15)
while ((Get-Date) -lt $deadline -and -not (Test-Path "$Out.done")) {
  Get-NetTCPConnection -OwningProcess $ProcessId -ErrorAction SilentlyContinue |
    Where-Object { $_.State -ne 'Listen' -and $_.State -ne 'Bound' } |
    ForEach-Object { $seen["$($_.RemoteAddress):$($_.RemotePort)"] = $true }
  Start-Sleep -Milliseconds 100
}
$seen.Keys | Sort-Object | Set-Content -Encoding ascii $Out
"""


def _powershell(script: str, path: Path, *args: str) -> list[str]:
    path.write_text(script, encoding="utf-8")
    return ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
            "-File", str(path), *args]


def record_from_mic(path: Path, text: str, work: Path) -> None:
    """Record the real microphone while the OS voice says `text` on the real speakers."""
    proc = subprocess.run(_powershell(MIC_SCRIPT, work / "mic.ps1", "-Out", str(path), "-Text", text),
                          capture_output=True, text=True, timeout=90)
    if proc.returncode != 0 or not path.exists():
        raise RuntimeError(_short(proc.stderr or proc.stdout or "no recording"))


class NetWatch:
    """Every remote endpoint one process connects to while this is open (Windows)."""

    def __init__(self, pid: int, work: Path):
        self.out = work / f"net-{pid}.txt"
        self.proc = subprocess.Popen(_powershell(NET_SCRIPT, work / "net.ps1",
                                                 "-ProcessId", str(pid), "-Out", str(self.out)),
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(1.5)  # let PowerShell start before the traffic we want to see

    def close(self) -> list[str]:
        Path(str(self.out) + ".done").touch()
        try:
            self.proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            self.proc.kill()
        if not self.out.exists():
            raise RuntimeError("the connection watcher wrote nothing")
        return [line.strip() for line in self.out.read_text(encoding="ascii").splitlines() if line.strip()]


def check_live(cfg: dict, work: Path, quick: bool, sound: bool = True) -> list[Result]:
    results: list[Result] = []
    home = work / "home"
    alfred = Throwaway(throwaway_config(cfg, home), home, work / "throwaway.log")
    try:
        started = time.monotonic()
        try:
            alfred.start()
        except RuntimeError as exc:
            return [Result(FAIL, "throwaway Alfred starts", str(exc))]
        results.append(Result(PASS, "throwaway Alfred starts",
                              f"answering on port {alfred.port} after {time.monotonic() - started:.0f}s"))

        code, body = alfred.get("/api/health")
        health = json.loads(body or b"{}")
        results.append(Result(PASS if code == 200 and health.get("ok") else FAIL,
                              "/api/health", f"{code} {_short(body.decode(errors='replace'))}"))
        code, body = alfred.get("/")
        results.append(Result(PASS if code == 200 and b"<html" in body.lower() else FAIL,
                              "his page at /", f"{code}, {len(body)} bytes"))
        served = [r for r in SHELL_ROUTES if alfred.get(r)[0] != 404]
        results.append(Result(FAIL if served else PASS, "MicronOS shell routes gone",
                              f"still served: {', '.join(served)}" if served
                              else f"all {len(SHELL_ROUTES)} answer 404"))

        if quick:
            results.append(Result(SKIP, "typed reply, restart, where were we, speech", "--quick"))
            return results

        # Typed reply, watching every connection he opens while he answers.
        watch = None
        if sys.platform == "win32":
            try:
                watch = NetWatch(alfred.proc.pid, work)
            except OSError as exc:
                results.append(Result(SKIP, "offline: typed reply stays on this PC", str(exc)))
        code, reply, took = alfred.chat("Reply with exactly one word: ready")
        text = reply.get("reply", "")
        answered = code == 200 and text and not text.startswith("I can't answer")
        if watch is not None:
            try:
                seen = watch.close()
                outside = off_this_pc(seen)
                if not answered:
                    results.append(Result(SKIP, "offline: typed reply stays on this PC", "no reply to watch"))
                else:
                    results.append(Result(FAIL if outside else PASS, "offline: typed reply stays on this PC",
                                          f"connected off this PC: {', '.join(outside)}" if outside else
                                          f"{len(seen)} connection(s), all to this PC: {', '.join(seen) or 'none'}"))
            except RuntimeError as exc:
                results.append(Result(SKIP, "offline: typed reply stays on this PC", str(exc)))
        elif sys.platform != "win32":
            results.append(Result(SKIP, "offline: typed reply stays on this PC", "Windows only for now"))
        if answered:
            results.append(Result(PASS, "typed reply", f"{took:.0f}s: {_short(text)}"))
        else:
            results.append(Result(FAIL, "typed reply",
                                  f"{code} after {took:.0f}s: {_short(reply.get('error') or text)}"))
            results.append(Result(SKIP, "restart and where were we", "no typed reply to build on"))
            return results + check_speech(alfred, work) + check_mic(alfred, work, sound)

        # Restart keeps the conversation; "where were we?" picks it up.
        code, reply, took = alfred.chat(
            "We're building a workshop shelf out of oak. Answer in one short sentence.")
        alfred.stop()
        try:
            alfred.start()
        except RuntimeError as exc:
            results.append(Result(FAIL, "restart", str(exc)))
            return results
        code, body = alfred.get("/api/history")
        history = json.dumps(json.loads(body or b"{}")).lower()
        kept = "workshop shelf" in history
        results.append(Result(PASS if kept else FAIL, "restart keeps the conversation",
                              "the shelf message is in his history after restart" if kept
                              else "his history after restart doesn't have the shelf message"))
        code, reply, took = alfred.chat("Where were we?")
        text = reply.get("reply", "")
        picked_up = any(w in text.lower() for w in ("shelf", "oak", "workshop"))
        results.append(Result(PASS if picked_up else (FAIL if code != 200 else WARN),
                              '"where were we?" after restart',
                              f"{took:.0f}s: {_short(text or reply.get('error', ''))}"
                              + ("" if picked_up else " (didn't mention the shelf)")))
        results += check_speech(alfred, work)
        results += check_mic(alfred, work, sound)
    finally:
        alfred.stop()
    return results


def check_speech(alfred: Throwaway, work: Path) -> list[Result]:
    wav = work / "spoken.wav"
    try:
        voice = record_sentence(wav, SPOKEN)
    except (OSError, subprocess.SubprocessError) as exc:
        return [Result(SKIP, "speech to text", f"couldn't record a test sentence ({exc})")]
    if not voice:
        return [Result(SKIP, "speech to text", "no voice on this machine to record a test sentence")]
    started = time.monotonic()
    code, body = alfred.request("/api/stt", wav.read_bytes(), "audio/wav", timeout=300)
    took = time.monotonic() - started
    try:
        payload = json.loads(body or b"{}")
    except ValueError:
        payload = {"error": _short(body.decode(errors="replace"))}
    if code != 200:
        error = payload.get("error", "")
        hint = (" (the speech model isn't downloaded; this check never downloads it)"
                if "offline" in error.lower() or "local" in error.lower() else "")
        return [Result(FAIL, "speech to text", f"{code}: {_short(error)}{hint}")]
    heard = payload.get("text", "")
    score = heard_fraction(SPOKEN, heard)
    return [Result(PASS if score >= 0.8 else FAIL, "speech to text",
                   f'{voice} clip, {took:.0f}s, {score:.0%} of words: "{_short(heard)}"')]


def check_mic(alfred: Throwaway, work: Path, sound: bool) -> list[Result]:
    """The real microphone hears the real speakers; he answers what it heard."""
    name = "microphone and speakers"
    if not sound:
        return [Result(SKIP, name, "--no-sound")]
    if sys.platform != "win32":
        return [Result(SKIP, name, "Windows only for now")]
    wav = work / "heard-aloud.wav"
    try:
        record_from_mic(wav, HEARD_ALOUD, work)
    except (OSError, subprocess.SubprocessError, RuntimeError) as exc:
        return [Result(FAIL, name, f"couldn't record the microphone: {exc}")]
    code, body = alfred.request("/api/stt", wav.read_bytes(), "audio/wav", timeout=300)
    try:
        heard = json.loads(body or b"{}").get("text", "") if code == 200 else ""
    except ValueError:
        heard = ""
    score = heard_fraction(HEARD_ALOUD, heard)
    results = [Result(PASS if score >= 0.8 else FAIL, name,
                      f'said aloud, mic heard {score:.0%} of words: "{_short(heard)}"'
                      if code == 200 else f"/api/stt {code}: {_short(body.decode(errors='replace'))}")]
    if score < 0.8:
        results[0].extra.append("Speakers muted or too quiet, or the mic is off or muted in Windows?")
        return results
    started = time.monotonic()
    code, body = alfred.request("/api/chat", json.dumps({"message": heard, "via": "voice"}).encode(),
                                timeout=600)
    try:
        payload = json.loads(body or b"{}")
    except ValueError:
        payload = {}
    said = payload.get("reply", "")
    ok = code == 200 and said and not said.startswith("I can't answer")
    results.append(Result(PASS if ok else FAIL, "spoken request gets a reply",
                          f"{time.monotonic() - started:.0f}s: {_short(said or payload.get('error', code))}"))
    return results


def check_ollama_down(cfg: dict, work: Path) -> list[Result]:
    home = work / "home-down"
    dead = f"http://127.0.0.1:{free_port()}"  # nothing listens there
    alfred = Throwaway(throwaway_config(cfg, home, ollama_url=dead), home, work / "throwaway-down.log")
    try:
        try:
            alfred.start()
        except RuntimeError as exc:
            return [Result(FAIL, "Ollama down: Alfred still starts", str(exc))]
        code, reply, took = alfred.chat("Hello", timeout=60)
        said = reply.get("reply") or reply.get("error") or ""
        plain = "ollama" in said.lower()
        ok = plain and took <= 20
        return [Result(PASS if ok else FAIL, "Ollama down: plain message, no hang",
                       f"{took:.0f}s, {code}: {_short(said)}")]
    except (OSError, urllib.error.URLError) as exc:
        return [Result(FAIL, "Ollama down: plain message, no hang", f"no answer: {exc}")]
    finally:
        alfred.stop()


# ---------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--config", default=None, help="default: this computer's own")
    ap.add_argument("--quick", action="store_true", help="skip the model reply and speech")
    ap.add_argument("--no-sound", action="store_true",
                    help="don't say a test sentence out loud for the microphone check")
    ap.add_argument("--base", default=None, help="branch to compare tests with (default origin/main, else main)")
    ap.add_argument("--no-tests", action="store_true", help="skip the test suite")
    ap.add_argument("--_run-tests", nargs=2, help=argparse.SUPPRESS)
    args = ap.parse_args(argv)

    if args._run_tests:
        _run_tests_inside(Path(args._run_tests[0]), Path(args._run_tests[1]))
        return 0

    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except AttributeError:
        pass
    checks_dir = Path.home() / ".alfred" / "checks"
    work = Path(tempfile.mkdtemp(prefix="alfred-check-"))
    args.config = args.config or str(machine_config())
    with open(args.config, "rb") as fh:
        cfg = tomllib.load(fh)

    try:
        head = git("rev-parse", "--short", "HEAD")
        branch = git("rev-parse", "--abbrev-ref", "HEAD")
        dirty = bool(git("status", "--porcelain"))
    except (subprocess.CalledProcessError, OSError):
        head, branch, dirty = "unknown", "unknown", False
    base = args.base
    if base is None:
        try:
            git("rev-parse", "--verify", "origin/main")
            base = "origin/main"
        except subprocess.CalledProcessError:
            base = "main"

    title = (f"Alfred check: {branch} at {head}{' (uncommitted changes)' if dirty else ''}, "
             f"{sys.platform}, Python {sys.version.split()[0]}, {datetime.now():%Y-%m-%d %H:%M}")
    print(title, flush=True)

    results: list[Result] = []

    def stage(name: str, fn, *fn_args) -> None:
        print(f"... {name}", flush=True)
        try:
            got = fn(*fn_args)
        except Exception as exc:  # a broken check is a failure, never a silent pass
            got = [Result(FAIL, name, f"the check itself crashed: {type(exc).__name__}: {exc}")]
        for r in got:
            print("\n".join(r.lines()), flush=True)
        results.extend(got)

    if args.no_tests:
        results.append(Result(SKIP, "tests", "--no-tests"))
    else:
        stage("tests (this branch, then main for comparison)", check_tests, base, checks_dir)
    stage("packages", check_packages)
    stage("doctor", check_doctor, cfg)
    stage("throwaway Alfred", check_live, cfg, work, args.quick, not args.no_sound)
    stage("Ollama down", check_ollama_down, cfg, work)

    counts = {s: sum(r.status == s for r in results) for s in (PASS, FAIL, WARN, SKIP)}
    verdict = "FAILED" if counts[FAIL] else "PASSED"
    lines = [title, ""]
    for r in results:
        lines += r.lines()
    lines += ["", f"{verdict}: {counts[PASS]} passed, {counts[FAIL]} failed, "
                  f"{counts[WARN]} warnings, {counts[SKIP]} not checked",
              "", "Still needs you (a script can't do these):"]
    lines += [f"  - {item}" for item in STILL_MANUAL]

    checks_dir.mkdir(parents=True, exist_ok=True)
    report = checks_dir / f"{datetime.now():%Y%m%d-%H%M%S}-{head}.txt"
    report.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n" + "\n".join(lines[-(len(STILL_MANUAL) + 4):]))
    if counts[FAIL]:
        print(f"\nReport: {report}\nThrowaway logs: {work}")
    else:
        shutil.rmtree(work, ignore_errors=True)
        print(f"\nReport: {report}")
    return 1 if counts[FAIL] else 0


if __name__ == "__main__":
    raise SystemExit(main())
