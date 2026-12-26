"""Startup doctor: plain answers to "why won't Flint start / answer?".

    python run_server.py --doctor              # report and exit
    python run_server.py                       # the same report, logged at startup

Each check says ok, warn or fail with one sentence a person can act on. Only
a failure that makes the page impossible to serve (the port is taken) stops
startup; everything else is reported and Flint still starts, so he stays
usable offline or with half his optional parts missing.

The doctor reads and reports. It never installs, pulls models or changes a
setting; it says what to do instead.

Operating-system specifics (finding audio devices) live in `_audio_devices`
behind one function per platform, so the checks themselves stay portable.
"""

from __future__ import annotations

import importlib.util
import json
import shutil
import socket
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from flint import llm, quantum

OK, WARN, FAIL = "ok", "warn", "fail"
MARK = {OK: "[ ok ]", WARN: "[warn]", FAIL: "[FAIL]"}

# (import name, what it gives, what happens without it)
OPTIONAL_PACKAGES = [
    ("faster_whisper", "faster-whisper",
     "hold-to-talk can't transcribe speech (pip install faster-whisper)"),
    ("piper", "piper-tts",
     "Flint speaks with the browser's built-in voice instead of Piper"),
    ("webview", "pywebview",
     "Flint opens in Edge/Chrome app mode or a browser tab instead of his own window"),
]


@dataclass
class Check:
    name: str
    status: str
    detail: str

    def line(self) -> str:
        return f"{MARK[self.status]} {self.name}: {self.detail}"


# ---------------------------------------------------------------------------
# Ollama and models
# ---------------------------------------------------------------------------

def _other_loopback(base: str) -> str | None:
    """127.0.0.1 <-> [::1]. Two different programs can hold the same port on
    the two loopback addresses (WSL's relay on 127.0.0.1, Windows Ollama on
    [::1]); asking both is how the doctor notices."""
    parts = urlsplit(base)
    host = parts.hostname or ""
    swap = {"127.0.0.1": "[::1]", "::1": "127.0.0.1", "localhost": None}.get(host)
    if not swap:
        return None
    netloc = swap + (f":{parts.port}" if parts.port else "")
    return urlunsplit((parts.scheme, netloc, parts.path, "", ""))


def check_ollama(cfg: dict, timeout: float = llm.OLLAMA_CHECK_TIMEOUT_S) -> list[Check]:
    core = cfg.get("core", {})
    if core.get("provider", "ollama") != "ollama":
        return [Check("model server", OK,
                      f"provider is {core.get('provider')!r}; Ollama not used for words")]
    base = llm.ollama_base(core)
    try:
        installed = llm.ollama_models(base, timeout)
    except llm.ModelUnavailable as exc:
        return [Check("ollama", FAIL, str(exc)),
                Check("models", WARN, "can't check models until Ollama answers")]

    checks = [Check("ollama", OK, f"answering at {base} ({len(installed)} models)")]
    other = _other_loopback(base)
    if other:
        try:
            theirs = llm.ollama_models(other, min(timeout, 2))
        except llm.ModelUnavailable:
            theirs = None
        if theirs is not None and sorted(theirs) != sorted(installed):
            checks.append(Check(
                "ollama", WARN,
                f"a different Ollama answers at {other} (models: "
                f"{', '.join(theirs) or 'none'}). Flint uses {base}; "
                "make sure that is the one you mean (often WSL vs Windows)."))

    wanted = [("model", core.get("model", ""), FAIL)]
    if cfg.get("sight", {}).get("enabled") or any(
            c.startswith(("vision.", "media.video", "media.watch"))
            for c in cfg.get("worker", {}).get("capabilities", [])):
        wanted.append(("vision_model", llm.vision_model(cfg), WARN))
    for key, model, severity in wanted:
        if not model:
            continue
        if llm.has_model(installed, model):
            checks.append(Check(key, OK, f"{model} is installed"))
        else:
            checks.append(Check(key, severity,
                                llm.missing_model_message(model, base, installed)))
    return checks


# ---------------------------------------------------------------------------
# Port
# ---------------------------------------------------------------------------

def _port_owner(port: int) -> str:
    try:
        import psutil
        for conn in psutil.net_connections(kind="tcp"):
            if conn.laddr and conn.laddr.port == port and conn.status == "LISTEN" and conn.pid:
                return f" (held by {psutil.Process(conn.pid).name()}, pid {conn.pid})"
    except Exception:
        pass
    return ""


def check_port(host: str, port: int) -> Check:
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_STREAM)
    try:
        if sys.platform == "win32":
            # Windows lets a second socket bind a busy port unless told not to.
            sock.setsockopt(socket.SOL_SOCKET, getattr(socket, "SO_EXCLUSIVEADDRUSE", -5), 1)
        else:
            # As his own server does. Without it, connections from the last run
            # that are still winding down made a quick restart fail for a minute.
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((host, port))
    except OSError:
        return Check("port", FAIL,
                     f"{host}:{port} is already in use{_port_owner(port)}. Stop that "
                     f"program, or start Flint on another port with --port.")
    finally:
        sock.close()
    return Check("port", OK, f"{host}:{port} is free")


# ---------------------------------------------------------------------------
# Microphone and speaker (platform adapters)
# ---------------------------------------------------------------------------

def _devices_sounddevice() -> tuple[list[str], list[str]] | None:
    if importlib.util.find_spec("sounddevice") is None:
        return None
    try:
        import sounddevice as sd
        devices = sd.query_devices()
    except Exception:
        return None
    mics = [d["name"] for d in devices if d.get("max_input_channels", 0) > 0]
    speakers = [d["name"] for d in devices if d.get("max_output_channels", 0) > 0]
    return mics, speakers


def _devices_windows() -> tuple[list[str], list[str]] | None:
    powershell = shutil.which("powershell.exe") or shutil.which("powershell")
    if not powershell:
        return None
    script = ("Get-CimInstance Win32_PnPEntity -Filter \"PNPClass='AudioEndpoint'\" "
              "| Where-Object Status -eq 'OK' | Select-Object -ExpandProperty Name "
              "| ConvertTo-Json -Compress")
    try:
        out = subprocess.run([powershell, "-NoProfile", "-NonInteractive", "-Command", script],
                             capture_output=True, text=True, timeout=15).stdout.strip()
        names = json.loads(out) if out else []
    except Exception:
        return None
    if isinstance(names, str):
        names = [names]
    mics = [n for n in names if "microphone" in n.lower() or "mic" in n.lower()
            or "input" in n.lower()]
    speakers = [n for n in names if n not in mics]
    return mics, speakers


def _devices_linux() -> tuple[list[str], list[str]] | None:
    found = []
    for tool in ("arecord", "aplay"):
        if not shutil.which(tool):
            return None
        try:
            out = subprocess.run([tool, "-l"], capture_output=True, text=True,
                                 timeout=10).stdout
        except Exception:
            return None
        found.append([line.split(":", 1)[1].strip() for line in out.splitlines()
                      if line.startswith("card ")])
    return found[0], found[1]


def _audio_devices() -> tuple[list[str], list[str]] | None:
    found = _devices_sounddevice()
    if found is None:
        if sys.platform == "win32":
            found = _devices_windows()
        elif sys.platform.startswith("linux"):
            found = _devices_linux()
    return found


def check_audio(devices=None) -> list[Check]:
    found = _audio_devices() if devices is None else devices
    if found is None:
        return [Check("audio", WARN, "couldn't list audio devices on this system")]
    mics, speakers = found
    return [
        Check("microphone", OK if mics else WARN,
              ", ".join(mics) if mics else "no microphone found; hold-to-talk won't hear you"),
        Check("speaker", OK if speakers else WARN,
              ", ".join(speakers) if speakers else "no speaker found; replies will be text only"),
    ]


# ---------------------------------------------------------------------------
# Optional packages
# ---------------------------------------------------------------------------

def _present(module: str) -> bool:
    if importlib.util.find_spec(module) is not None:
        return True
    return module == "piper" and shutil.which("piper") is not None


def check_packages() -> list[Check]:
    return [Check(label, OK, "installed") if _present(module)
            else Check(label, WARN, f"not installed; {without}")
            for module, label, without in OPTIONAL_PACKAGES]


# ---------------------------------------------------------------------------
# Quantum half (only when a config switches it on)
# ---------------------------------------------------------------------------

def check_quantum(cfg: dict) -> list[Check]:
    try:
        s = quantum.settings(cfg)
    except quantum.QuantumError as exc:
        return [Check("quantum", FAIL, str(exc))]
    if not s["enabled"]:
        return []
    if not _present("qiskit_ibm_runtime"):
        return [Check("quantum", FAIL, f"not installed ({quantum.INSTALL})")]
    left, _ = quantum.seeds_left(s)
    checks = [Check("quantum", OK if s["mode"] == "ibm" else WARN,
                    "set to a real IBM quantum computer" if s["mode"] == "ibm" else
                    'rehearsal on a simulator; set [quantum] mode = "ibm" for the real one')]
    if s["mode"] == "ibm":
        saved = Path("~/.qiskit/qiskit-ibm.json").expanduser().exists()
        if not saved:
            checks.append(Check("quantum sign-in", FAIL,
                                "no IBM key saved; run `python -m flint.quantum login` once"))
    checks.append(Check("quantum numbers", OK if left else WARN,
                        f"{left} left, one per reply" if left else
                        "none; replies use ordinary randomness until you refill them"))
    return checks


# ---------------------------------------------------------------------------

def run_checks(cfg: dict, host: str, port: int) -> list[Check]:
    return [*check_ollama(cfg), *check_quantum(cfg), check_port(host, port), *check_audio(), *check_packages()]


def report(checks: list[Check]) -> str:
    return "\n".join(["Flint doctor", *("  " + c.line() for c in checks)])


def blocking(checks: list[Check]) -> list[Check]:
    """Failures that make starting pointless: there is nowhere to serve the page."""
    return [c for c in checks if c.status == FAIL and c.name == "port"]
