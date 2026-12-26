#!/usr/bin/env python3
"""Flint's server. This is the front door on Flint's brain machine.

    python3 run_server.py --config configs/desktop.toml --port 8720
    python3 run_server.py --doctor       # check Ollama, models, port, audio; exit

Wraps the same Flint core that run_core.py drives, behind a small HTTP API,
and serves Flint's own panel at http://localhost:8720 (8710 belongs to the
MicronOS shell preview, so Flint stays off it). Flint does not serve the
MicronOS shell, its apps or its wallpaper: that is MicronOS's own server. The REPL keeps
working; this is an additional interface, not a replacement.

The HTTP server and Flint core use the standard library. The optional
`--window` launcher uses pywebview when installed. The HTTP server runs in
threads; Flint lives on one asyncio loop; requests bridge across with
run_coroutine_threadsafe. Conversations are serialized with a lock because
there is one Flint — two simultaneous conversations would interleave his
memory writes.

Endpoints:
    GET  / and /panel         Flint's own panel: chat, machines, approvals, enrolment
    POST /api/chat            {"message": str, "project_id": str|null, "via": "text"|"voice"}
    GET  /api/history         recent turns as [role, body, unix_time, via]
    GET  /api/workshop        active projects with decisions, questions and recent work
    GET  /api/folders         owner-approved local folders
    POST /api/folders         add or remove an owner-approved local folder
    GET  /api/companion       conversation settings and pending remark
    POST /api/companion       update conversation settings
    POST /api/companion/activity report speech and panel visibility
    POST /api/companion/try   generate a test remark
    POST /api/companion/<id>/delivered|dismissed
    POST /api/cat/<id>/context approve project context for a pending handoff
    POST /api/cat/<id>/reply   import a pasted reply
    POST /api/cat/<id>/cancel  cancel a pending handoff
    POST /api/cat/<id>/decision save an answered handoff as a project decision
    GET  /api/memory          owner/style facts, follow-ups, experiences and procedures
    POST /api/memory/fact     correct, forget or confirm an owner/style fact
    POST /api/memory/experience edit or delete an experience
    POST /api/memory/procedure delete a tested procedure
    POST /api/memory/followup delete a follow-up
    GET  /api/status          machines, projects, notices (undelivered + recent)
    GET  /api/health          liveness for systemd

The panel is one dependency-free HTML file in panel/. It is not the house --
Micron OS remains the shell -- it is the butler's own door, so a desktop
without Micron OS still gets a page instead of a terminal.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import hmac
import importlib
import importlib.util
import json
import logging
import os
import secrets
import shutil
import signal
import subprocess
import sys
import queue
import threading
import time
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from dataclasses import asdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from flint.bus import connect_core, hosting
from flint.bus.auth import load_token
from flint.bus.discovery import beacon
from flint.bus.nats_bus import BusUnreachable, host_port
from flint.config import load
from flint.contracts import Assignment
from flint.core.flint import REPLY_SINK
from flint.voice import kokoro_ready, piper_command, set_hearing_words, set_speaking_voice
from flint.core.cat import CatError
from flint.core import hands as hands_core
from flint.core.flint import Flint
from flint.worker.runtime import WorkerRuntime
from flint.worker.handlers.files import is_protected_path
from flint import doctor, wsl
from flint.speech_text import speakable, split_spoken

log = logging.getLogger("flint.server")
_SPELL_WORDS_LOCK = threading.Lock()
_FOLDERS_LOCK = threading.Lock()
PANEL = Path(__file__).parent / "panel" / "index.html"
SPHERE_PAGE = Path(__file__).parent / "panel" / "sphere.html"
# A one-time code for stopping a background Flint cleanly (Windows has no
# SIGTERM for him). Only something that can read this file -- the owner's own
# programs, not a web page -- can stop him, and only from this PC.
CONTROL_TOKEN_FILE = Path("~/.flint/control.token").expanduser()
_CONTROL: dict = {}


LOOPBACK = {"127.0.0.1", "::1", "::ffff:127.0.0.1"}


def request_refusal(client_ip: str, host: str | None, origin: str | None, port: int) -> str | None:
    """Why a request is refused, or None if it may go through.

    Flint has no password: the owner's Windows sign-in is the lock. So his
    page and API answer only this PC, and only his own page or a program on
    this PC (which sends no Origin). Another website open in the browser is
    turned away, including one that renames itself to this PC (DNS rebinding,
    caught by the Host check).
    """
    if client_ip not in LOOPBACK:
        return "Flint only answers this PC"
    own = {f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}"}
    if host is not None and host.lower() not in own:
        return "wrong address for Flint"
    if origin is not None and origin.lower() not in {f"http://{h}" for h in own}:
        return "requests from other websites are refused"
    return None


def shutdown_allowed(client_ip: str, given: str | None, token: str | None) -> bool:
    """A stop request counts only from this PC and with the current code."""
    local = client_ip in {"127.0.0.1", "::1", "::ffff:127.0.0.1"}
    return bool(local and token and given and hmac.compare_digest(given, token))
INBOX_DIR = Path("~/.flint/inbox").expanduser()
MAX_UPLOAD_BYTES = 200 * 1024 * 1024
MAX_PRESENCE_FRAME_BYTES = 2 * 1024 * 1024
STT_HINT = "install faster-whisper on the core, or bring the Pi online with speech.transcribe"
TTS_HINT = "install piper on the core, or bring the Pi online with speech.synthesize"


def _approved_folders(state) -> list[str]:
    try:
        folders = json.loads(state.setting("approved_folders", "[]") or "[]")
    except (json.JSONDecodeError, TypeError):
        return []
    if not isinstance(folders, list):
        return []
    return [folder for folder in folders if isinstance(folder, str)]


def _folder_path(raw: str) -> Path:
    if not raw.strip():
        raise ValueError("folder path is required")
    path = Path(raw).expanduser()
    if not path.is_absolute():
        raise ValueError("folder path must be absolute")
    path = path.resolve()
    if path == Path(path.anchor):
        raise ValueError("the filesystem root cannot be approved")
    if not path.is_dir():
        raise ValueError("folder path must be an existing directory")
    if is_protected_path(path):
        raise ValueError("protected folders cannot be approved")
    return path


DEFAULT_PORT = 8720  # 8710 is the MicronOS shell preview's


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="configs/desktop.toml")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--host", default="127.0.0.1",
                    help="0.0.0.0 to reach the shell from other machines")
    ap.add_argument("--project", default=None, help="default project id for the shell")
    ap.add_argument("--open", action="store_true",
                    help="open the page in the default browser once the server is up")
    ap.add_argument("--window", action="store_true",
                    help="open Flint in an app window instead of a browser tab")
    ap.add_argument("--sphere", action="store_true",
                    help="with --window: start as the floating sphere instead of the big window")
    ap.add_argument("--doctor", action="store_true",
                    help="check Ollama, models, port, audio and optional parts, then exit")
    return ap.parse_args(argv)


def _import_webview():
    try:
        return importlib.import_module("webview")
    except Exception:
        return None


def pick_window_launcher() -> tuple[str, list[str] | None]:
    if _import_webview() is not None:
        return "pywebview", None

    for name in ("msedge", "msedge.exe"):
        binary = shutil.which(name)
        if binary:
            return binary, ["--app="]

    if sys.platform == "win32":
        candidates = (
            Path(os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"))
            / "Microsoft" / "Edge" / "Application" / "msedge.exe",
            Path(os.environ.get("PROGRAMFILES", r"C:\Program Files"))
            / "Google" / "Chrome" / "Application" / "chrome.exe",
        )
        for candidate in candidates:
            if candidate.is_file():
                return str(candidate), ["--app="]
    else:
        for name in ("chromium", "google-chrome"):
            binary = shutil.which(name)
            if binary:
                return binary, ["--app="]

    return "browser", None


def window_close_callback(
    loop: asyncio.AbstractEventLoop, stop: asyncio.Event
):
    def close(*_args) -> None:
        try:
            loop.call_soon_threadsafe(stop.set)
        except RuntimeError:
            pass

    return close


def _request_window_stop(state: dict) -> None:
    state["shutdown_requested"] = True
    loop = state.get("loop")
    stop = state.get("stop")
    if loop is not None and stop is not None and loop.is_running():
        try:
            loop.call_soon_threadsafe(stop.set)
        except RuntimeError:
            pass


def run_window(args: argparse.Namespace) -> None:
    state = {"ready": threading.Event(), "shutdown_requested": False}
    previous_sigterm = signal.getsignal(signal.SIGTERM)
    signal.signal(signal.SIGTERM, lambda *_args: _request_window_stop(state))

    def serve() -> None:
        try:
            asyncio.run(main(args, window_state=state))
        except BaseException as exc:
            state["error"] = exc
            state["ready"].set()

    server_thread = threading.Thread(
        target=serve, name="flint-asyncio-server", daemon=True)
    server_thread.start()
    try:
        state["ready"].wait()
        if state.get("error") is not None:
            raise state["error"]
        if state["shutdown_requested"]:
            return

        url = state["url"]
        launcher, launcher_args = pick_window_launcher()
        if launcher == "pywebview":
            from flint import sphere_window
            sphere_window.allow_sound_without_click()
            webview = _import_webview()
            window = webview.create_window(
                "Flint", url, width=1100, height=800)
            window.events.closed += window_close_callback(
                state["loop"], state["stop"])
            sphere, sphere_api = sphere_window.create(webview, url)
            webview.start(sphere_window.run, (webview, window, sphere, sphere_api,
                                              bool(getattr(args, "sphere", False))))
        elif launcher_args is not None:
            log.info("pywebview isn't installed; using %s in app mode", launcher)
            command = [
                launcher,
                *(arg + url if arg == "--app=" else arg
                  for arg in launcher_args),
            ]
            # Edge/Chrome hand the window to an already-running browser and
            # return at once, so Flint keeps running until Ctrl-C.
            subprocess.Popen(command)
            while server_thread.is_alive():
                server_thread.join(1)
        else:
            log.info(
                "pywebview isn't installed and no app-mode browser was found; "
                "opening Flint in the default browser")
            webbrowser.open(url)
            while server_thread.is_alive():
                server_thread.join(1)
    except KeyboardInterrupt:
        pass
    finally:
        _request_window_stop(state)
        server_thread.join()
        signal.signal(signal.SIGTERM, previous_sigterm)


# Chat can legitimately take minutes on CPU inference; systemd and browsers
# both need to know this is expected, not a hang. Longer than his longest
# ordinary job (writing and testing code: 30 minutes).
CHAT_TIMEOUT_S = 3600
STILL_WORKING = ("I'm still working on that. It's taking longer than this page waits; "
                 "the answer will be in our conversation when it's done.")

_WORKER_THREADS = "flint-work"


def _own_worker_threads() -> None:
    """Name the threads that wait on the model, so leaving can tell them apart."""
    asyncio.get_running_loop().set_default_executor(
        ThreadPoolExecutor(thread_name_prefix=_WORKER_THREADS))


async def _leave(patience_s: float = 5) -> None:
    """Called last. A thread waiting on a half-written reply can't be stopped,
    and Python waits for it: he used to stay open for minutes after being told
    to close. Everything is saved and closed by now, so don't wait."""
    deadline = time.monotonic() + patience_s
    while any(t.name.startswith(_WORKER_THREADS) and t.is_alive() and _is_busy(t)
              for t in threading.enumerate()):
        if time.monotonic() >= deadline:
            log.info("closing without waiting for a reply that was still being written")
            logging.shutdown()
            os._exit(0)
        await asyncio.sleep(0.1)


def _is_busy(thread: threading.Thread) -> bool:
    """False for a pool thread that is only waiting for its next job."""
    frame = sys._current_frames().get(thread.ident)
    return frame is not None and frame.f_code.co_name != "_worker"


class Bridge:
    """Holds the asyncio side and lets HTTP threads call into it safely."""

    def __init__(self, flint: Flint, loop: asyncio.AbstractEventLoop) -> None:
        self.flint = flint
        self.loop = loop
        self._talk_lock = asyncio.Lock()
        self.default_project: str | None = None
        self.join_url: str | None = None   # how other machines reach the bus
        self.join_token: str | None = None
        self.bus_open = False
        self._door: dict | None = None      # WSL: is Windows forwarding the bus port?
        self._door_at = 0.0
        self._voice_status_cache: dict | None = None
        self._voice_status_at = 0.0
        self._voice_status_lock = threading.Lock()
        self._presence_frame_lock = threading.Lock()

    @property
    def bus_port(self) -> int:
        return host_port(self.flint.cfg["bus"].get("url", "nats://127.0.0.1:4222"))[1]

    async def door(self, refresh: bool = False) -> dict | None:
        """Under WSL, whether the LAN can reach the bus we host. Asking
        Windows costs a PowerShell round trip, so the answer is kept a minute."""
        if not (wsl.is_wsl() and self.join_url):
            return None
        if refresh or self._door is None or time.time() - self._door_at > 60:
            self._door = await wsl.bridge_status(self.bus_port)
            self._door_at = time.time()
        return self._door

    def open_door(self) -> dict:
        async def _open() -> dict:
            ok, detail = await wsl.bridge(self.bus_port)
            await self.door(refresh=True)
            return {"ok": ok, "detail": detail, "wsl": self._door}
        future = asyncio.run_coroutine_threadsafe(_open(), self.loop)
        return future.result(timeout=150)

    def set_eyes(self, open_: bool) -> dict:
        async def _set() -> dict:
            self.flint.sight.set_open(open_)
            if not open_:
                self.flint.presence.set_camera(False)
            return self.flint.sight.status()

        future = asyncio.run_coroutine_threadsafe(_set(), self.loop)
        return future.result(timeout=15)

    def _presence_call(self, action):
        async def _call():
            return action()

        future = asyncio.run_coroutine_threadsafe(_call(), self.loop)
        return future.result(timeout=CHAT_TIMEOUT_S)

    def presence_frame(self, jpeg: bytes, project_id: str | None,
                       client: str | None = None) -> dict:
        if not self._presence_frame_lock.acquire(blocking=False):
            return {"busy": True}
        try:
            future = asyncio.run_coroutine_threadsafe(
                self.flint.presence_frame(
                    jpeg, project_id or self.default_project, client),
                self.loop,
            )
            return future.result(timeout=CHAT_TIMEOUT_S)
        finally:
            self._presence_frame_lock.release()

    def take_camera_evidence(self) -> dict | None:
        return self._presence_call(self.flint.take_camera_evidence)

    def take_hybrid_card(self) -> dict | None:
        return self._presence_call(self.flint.take_hybrid_card)

    def presence_status(self) -> dict:
        return self._presence_call(self.flint.presence.status)

    def set_presence_camera(self, camera: bool) -> dict:
        def _set() -> dict:
            self.flint.presence.set_camera(camera)
            return self.flint.presence.status()

        return self._presence_call(_set)

    def companion_try(self) -> dict:
        async def _try() -> dict:
            companion = self.flint.companion
            if not companion.test_mode:
                raise ValueError("test mode is off")
            companion.event("test")
            remark = await companion.maybe_remark()
            if remark:
                return {"remark": remark}
            return {
                "remark": None,
                "reason": companion.blocked(companion.clock())
                or "nothing worth saying",
            }

        future = asyncio.run_coroutine_threadsafe(_try(), self.loop)
        return future.result(timeout=CHAT_TIMEOUT_S)

    def enroll_presence(self, cancel: bool = False,
                        client: str | None = None) -> dict:
        def _enroll() -> dict:
            if cancel:
                self.flint.presence.cancel_enroll()
            else:
                self.flint.presence.start_enroll(client)
            return self.flint.presence.status()

        return self._presence_call(_enroll)

    def forget_presence(self) -> dict:
        def _forget() -> dict:
            forgotten = self.flint.presence.forget()
            return {"forgotten": forgotten, **self.flint.presence.status()}

        return self._presence_call(_forget)

    def chat(self, message: str, project_id: str | None,
             attachments: list[str] | None = None, *,
             via: str = "text", on_sentence=None) -> str:
        """`on_sentence`, when given, gets each sentence of a conversational
        reply as it is written (from a worker thread); returning False stops
        him there, as when the owner talks over him."""
        async def _serialized() -> str:
            async with self._talk_lock:  # one Flint, one conversation at a time
                token = None
                if on_sentence is not None:
                    token = REPLY_SINK.set(_SentenceSink(on_sentence, asyncio.current_task()))
                try:
                    return await self.flint.converse(
                        message, project_id or self.default_project,
                        attachments=attachments, via=via,
                    )
                finally:
                    if token is not None:
                        REPLY_SINK.reset(token)

        future = asyncio.run_coroutine_threadsafe(_serialized(), self.loop)
        try:
            reply = future.result(timeout=CHAT_TIMEOUT_S)
        except FutureTimeout:
            if future.done():
                raise
            return STILL_WORKING     # he carries on, and the turn is saved
        if (self.flint.active_project
                and self.flint.active_project != self.default_project):
            self.default_project = self.flint.active_project
        return reply

    def speech_available(self) -> set[str]:
        async def _caps() -> set[str]:
            return await self.flint._network_capabilities()
        future = asyncio.run_coroutine_threadsafe(_caps(), self.loop)
        try:
            return {c for c in future.result(timeout=10) if c.startswith("speech.")}
        except Exception:
            return set()

    def voice_status(self) -> dict:
        now = time.monotonic()
        with self._voice_status_lock:
            if (self._voice_status_cache is not None
                    and now - self._voice_status_at < 30):
                return self._with_voiceprint(dict(self._voice_status_cache))
            advertised = self.speech_available()
            self._voice_status_cache = {
                "stt": (
                    "speech.transcribe" in advertised
                    or importlib.util.find_spec("faster_whisper") is not None
                ),
                "tts": (
                    "speech.synthesize" in advertised
                    or piper_command() is not None
                    or kokoro_ready()
                ),
                "stt_hint": STT_HINT,
                "tts_hint": TTS_HINT,
            }
            self._voice_status_at = now
            return self._with_voiceprint(dict(self._voice_status_cache))

    def _with_voiceprint(self, status: dict) -> dict:
        """How far he has got learning the owner's voice (always fresh)."""
        try:
            status["voiceprint"] = self.flint.voiceprint.status()
        except Exception:
            pass
        return status

    def hear_voice(self, audio: bytes, fmt: str, purpose: str, text: str) -> dict | None:
        """Who spoke this clip, the owner or someone else, and (hands-free)
        whether he was plainly talking to someone else. None when voice
        recognition isn't installed. Never a permission."""
        import re as _re
        from flint.core import voiceprint as vp
        if not vp.available() or purpose not in ("message", "handsfree", "interrupt"):
            return None
        try:
            verdict = self.flint.voiceprint.hear(vp.decode(audio, fmt), purpose)
        except Exception as exc:
            log.warning("couldn't judge the voice: %s", exc)
            return None
        verdict["ready"] = self.flint.voiceprint.status()["ready"]
        if (purpose == "handsfree" and verdict["speaker"] == "owner"
                and not _re.search(r"\bflint\b", text or "", _re.I)
                and self.flint.voiceprint.someone_else_lately()):
            # He and someone else have been talking; this wasn't to Flint.
            verdict["to_someone_else"] = True
        return verdict

    def know_my_own_voice(self) -> None:
        """Hear his own voice once, so his echo from the speakers is known."""
        from flint.core import voiceprint as vp
        if not vp.available():
            return
        try:
            from flint.voice import synth_wav
            wav = synth_wav("Good evening, sir. I've had a look at the bracket, and I'd not print it just yet.")
            self.flint.voiceprint.know_my_own_voice(vp.decode(wav, "wav"))
        except Exception as exc:
            log.warning("couldn't learn my own voice: %s", exc)

    def transcribe(self, audio: bytes, fmt: str) -> str:
        """Household first: if any node offers speech.transcribe (the Pi,
        by design), the audio rides the bus there. Local libraries are the
        fallback, so phase 1 works and the Pi takes over the moment it
        joins — no config change, no restart."""
        import base64 as _b64
        if "speech.transcribe" in self.speech_available():
            from flint.contracts import Task
            task = Task(capability="speech.transcribe", prompt="transcribe",
                        timeout_s=90, max_retries=0,
                        inputs={"audio_b64": _b64.b64encode(audio).decode(),
                                "format": fmt})
            future = asyncio.run_coroutine_threadsafe(
                self.flint._dispatch(task), self.loop)
            result = future.result(timeout=120)
            if result.ok:
                return (result.data or {}).get("text", result.summary or "")
            raise RuntimeError(result.error or "household transcription failed")
        # local fallback
        from flint.voice import transcribe_file
        import tempfile as _tmp
        from pathlib import Path as _P
        with _tmp.NamedTemporaryFile(suffix="." + fmt, delete=False) as tf:
            tf.write(audio); tmp_path = tf.name
        try:
            return transcribe_file(tmp_path)
        finally:
            _P(tmp_path).unlink(missing_ok=True)

    def synthesize(self, text: str) -> bytes:
        import base64 as _b64
        if "speech.synthesize" in self.speech_available():
            from flint.contracts import Task
            task = Task(capability="speech.synthesize", prompt="speak",
                        timeout_s=60, max_retries=0, inputs={"text": text})
            future = asyncio.run_coroutine_threadsafe(
                self.flint._dispatch(task), self.loop)
            result = future.result(timeout=90)
            if result.ok:
                return _b64.b64decode((result.data or {}).get("wav_b64", ""))
            raise RuntimeError(result.error or "household synthesis failed")
        from flint.voice import synth_wav
        return synth_wav(text)

    def status(self) -> dict:
        voice = self.voice_status()

        async def _gather() -> dict:
            nodes = []
            live = await self.flint.live_workers_by_node()
            seen = {p.node_id: p for p in await self.flint.bus.seen_nodes()}
            for node_id in list(seen) + [
                r["node_id"] for r in self.flint.state.all_nodes() if r["node_id"] not in seen
            ]:
                known = self.flint.state.known_node(node_id)
                caps = json.loads((known or {}).get("capabilities") or "[]")
                worker = live.get(node_id)
                profile = seen.get(node_id)
                nodes.append({
                    "node_id": node_id,
                    "name": worker.worker_id if worker else (known or {}).get("name") or "",
                    "describe": profile.describe() if profile else (known or {}).get("hostname") or "",
                    "capabilities": worker.capabilities if worker else caps,
                    "assigned": bool(worker or caps),
                    "online": worker is not None,
                    "seen": profile is not None,
                    "local": node_id == self.flint.local_node_id,
                })
            workers = [
                {"id": w.worker_id, "host": w.host, "node_id": w.node_id,
                 "queue": w.queue_depth, "caps": w.capabilities}
                for w in await self.flint.bus.workers()
            ]
            return {
                "pending_actions": self.flint.state.pending_actions(),
                "bus": {
                    "kind": self.flint.cfg["bus"]["kind"],
                    "join_url": self.join_url,
                    "join_token": self.join_token,
                    "open": self.bus_open,
                    "wsl": await self.door(),
                },
                "eyes": self.flint.sight.status(),
                "presence": self.flint.presence.status(),
                "hands": self.flint.hands.status(),
                "cat": self.flint.cat.list(),
                "companion": self.flint.companion.status(),
                "nodes": nodes,
                "workers": workers,
                "projects": self.flint.state.active_projects(),
                "notices": self.flint.state.undelivered(),
                "recent_notices": self.flint.state.recent_notices(),
                "default_project": self.default_project,
                "voice": voice,
            }

        future = asyncio.run_coroutine_threadsafe(_gather(), self.loop)
        return future.result(timeout=15)


def make_handler(bridge: Bridge):
    class Handler(BaseHTTPRequestHandler):
        server_version = "Flint/0.1"

        def _send(self, code: int, body: bytes, ctype: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, code: int, payload: dict) -> None:
            self._send(code, json.dumps(payload).encode(), "application/json")

        def _refused(self) -> bool:
            reason = request_refusal(self.client_address[0], self.headers.get("Host"),
                                     self.headers.get("Origin"), self.server.server_port)
            if reason is None:
                return False
            log.warning("refused %s %s from %s (Origin %s): %s", self.command, self.path,
                        self.client_address[0], self.headers.get("Origin"), reason)
            self._json(403, {"error": reason})
            return True

        def _memory_payload(self) -> dict:
            state = bridge.flint.state
            return {
                "facts": state.facts_detail(),
                "style": state.facts_detail("style"),
                "followups": state.followups(limit=50),
                "experiences": state.experiences(limit=50),
                "procedures": state.procedures(limit=50),
            }

        def do_GET(self) -> None:  # noqa: N802 (stdlib naming)
            if self._refused():
                return
            if self.path == "/api/health":
                self._json(200, {"ok": True})
                return
            if self.path in {"/", "/index.html", "/panel"}:
                self._send(200, PANEL.read_bytes(), "text/html; charset=utf-8")
            elif self.path == "/sphere":
                self._send(200, SPHERE_PAGE.read_bytes(), "text/html; charset=utf-8")
            elif self.path == "/api/sphere":
                from flint.sphere import SPHERE
                self._json(200, SPHERE.status())
            elif self.path == "/api/history":
                self._json(200, {
                    "turns": bridge.flint.state.recent_turns_at(
                        bridge.default_project, limit=40),
                })
            elif self.path == "/api/folders":
                self._json(200, {
                    "folders": _approved_folders(bridge.flint.state),
                })
            elif self.path == "/api/workshop":
                state = bridge.flint.state
                projects = []
                for project in state.active_projects():
                    project_id = project["id"]
                    item = dict(project)
                    item["decisions"] = [
                        {
                            key: decision[key]
                            for key in ("id", "decision", "rationale", "made_at")
                        }
                        for decision in state.standing_decisions(project_id)[-8:]
                    ]
                    item["questions"] = [
                        {
                            key: question[key]
                            for key in ("id", "question", "blocking", "asked_at")
                        }
                        for question in state.open_questions(project_id)
                    ]
                    item["steps"] = state.project_steps(project_id, 10)
                    item["tasks"] = state.recent_tasks(project_id, 10)
                    projects.append(item)
                self._json(200, {
                    "current": bridge.default_project or None,
                    "projects": projects,
                    "tasks": state.recent_tasks(None, 20),
                })
            elif self.path == "/api/companion":
                try:
                    self._json(200, bridge._presence_call(
                        bridge.flint.companion.status))
                except Exception as exc:
                    self._json(500, {"error": str(exc)})
            elif self.path == "/api/memory":
                self._json(200, self._memory_payload())
            elif self.path == "/api/eyes":
                self._json(200, bridge.flint.sight.status())
            elif self.path == "/api/presence":
                try:
                    self._json(200, bridge.presence_status())
                except Exception as exc:
                    self._json(500, {"error": str(exc)})
            elif self.path == "/api/hands":
                self._json(200, bridge.flint.hands.status())
            elif self.path == "/api/status":
                try:
                    self._json(200, bridge.status())
                except Exception as exc:
                    self._json(500, {"error": str(exc)})
            elif self.path == "/api/health":
                self._json(200, {"ok": True})
            else:
                self._json(404, {"error": "no such path"})

        def do_POST(self) -> None:  # noqa: N802
            import re as _re
            if self._refused():
                return
            if self.path == "/api/shutdown":
                if not shutdown_allowed(self.client_address[0],
                                        self.headers.get("X-Flint-Control"),
                                        _CONTROL.get("token")):
                    self._json(403, {"error": "not allowed"})
                    return
                self._json(200, {"ok": True, "stopping": True})
                log.info("stop requested from this PC; shutting down")
                _CONTROL["loop"].call_soon_threadsafe(_CONTROL["stop"].set)
                return
            if self.path == "/api/sphere":
                # The Float button on Talk: out (window hides) or back, still or wandering.
                from flint.sphere import SPHERE
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    payload = json.loads(self.rfile.read(length) or b"{}")
                except (ValueError, json.JSONDecodeError):
                    self._json(400, {"error": "send JSON"})
                    return
                if not isinstance(payload, dict) or not set(payload) <= {"out", "still"}:
                    self._json(400, {"error": "send out and/or still"})
                    return
                if payload.get("out") and not SPHERE.available:
                    self._json(409, {"error": "the sphere only floats from the app window (--window)"})
                    return
                self._json(200, SPHERE.set(out=payload.get("out"), still=payload.get("still")))
                return
            if self.path == "/api/folders":
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    payload = json.loads(self.rfile.read(length) or b"{}")
                    if not isinstance(payload, dict) or set(payload) not in (
                        {"add"}, {"remove"},
                    ):
                        self._json(
                            400, {"error": "send exactly one of add or remove"})
                        return
                    action, raw = next(iter(payload.items()))
                    if not isinstance(raw, str):
                        self._json(400, {"error": "folder path must be a string"})
                        return

                    def _change_folders():
                        with _FOLDERS_LOCK:
                            folders = _approved_folders(bridge.flint.state)
                            if action == "add":
                                path = str(_folder_path(raw))
                                if path not in folders:
                                    folders.append(path)
                            else:
                                path = Path(raw).expanduser()
                                if not path.is_absolute():
                                    raise ValueError("folder path must be absolute")
                                path = str(path.resolve())
                                folders = [folder for folder in folders
                                           if folder != path]
                            bridge.flint.state.set_setting(
                                "approved_folders", json.dumps(folders))
                            return {"folders": folders}

                    self._json(200, bridge._presence_call(_change_folders))
                except (ValueError, OSError, RuntimeError) as exc:
                    self._json(400, {"error": str(exc)})
                except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                    self._json(400, {"error": str(exc)})
                except Exception as exc:
                    self._json(500, {"error": str(exc)})
                return
            if self.path == "/api/companion":
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    payload = json.loads(self.rfile.read(length) or b"{}")
                    if not isinstance(payload, dict):
                        self._json(400, {"error": "companion payload must be an object"})
                        return
                    allowed = {
                        "mode", "quiet_hours", "test_mode", "snooze_minutes",
                        "unsnooze", "topics",
                    }
                    if set(payload) - allowed:
                        self._json(400, {"error": "unsupported companion fields"})
                        return
                    types = {
                        "mode": str,
                        "quiet_hours": str,
                        "test_mode": bool,
                        "unsnooze": bool,
                        "topics": list,
                    }
                    for key, expected in types.items():
                        if key in payload and not isinstance(payload[key], expected):
                            self._json(400, {"error": f"{key} must be a {expected.__name__}"})
                            return
                    if "snooze_minutes" in payload and (
                        isinstance(payload["snooze_minutes"], bool)
                        or not isinstance(payload["snooze_minutes"], (int, float))
                    ):
                        self._json(400, {"error": "snooze_minutes must be a number"})
                        return

                    def _set_companion():
                        snooze = (
                            0 if payload.get("unsnooze")
                            else payload.get("snooze_minutes")
                        )
                        return bridge.flint.companion.set(
                            mode=payload.get("mode"),
                            quiet_hours=payload.get("quiet_hours"),
                            test_mode=payload.get("test_mode"),
                            snooze_minutes=snooze,
                            topics=payload.get("topics"),
                        )

                    self._json(200, bridge._presence_call(_set_companion))
                except ValueError as exc:
                    self._json(400, {"error": str(exc)})
                except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                    self._json(400, {"error": str(exc)})
                except Exception as exc:
                    self._json(500, {"error": str(exc)})
                return
            if self.path == "/api/companion/activity":
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    payload = json.loads(self.rfile.read(length) or b"{}")
                    if (not isinstance(payload, dict)
                            or not payload
                            or set(payload) - {"speaking", "visible"}):
                        self._json(400, {"error": "activity must contain speaking or visible"})
                        return
                    for key, value in payload.items():
                        if not isinstance(value, bool):
                            self._json(400, {"error": f"{key} must be a boolean"})
                            return

                    def _activity():
                        bridge.flint.companion.activity(**payload)
                        return bridge.flint.companion.status()

                    self._json(200, bridge._presence_call(_activity))
                except ValueError as exc:
                    self._json(400, {"error": str(exc)})
                except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                    self._json(400, {"error": str(exc)})
                except Exception as exc:
                    self._json(500, {"error": str(exc)})
                return
            if self.path == "/api/companion/try":
                try:
                    self._json(200, bridge.companion_try())
                except ValueError as exc:
                    self._json(400, {"error": str(exc)})
                except Exception as exc:
                    self._json(500, {"error": str(exc)})
                return
            if self.path.startswith("/api/companion/"):
                match = _re.fullmatch(
                    r"/api/companion/([0-9a-fA-F]{8})/(delivered|dismissed)",
                    self.path,
                )
                if not match:
                    self._json(400, {"error": "invalid companion remark path"})
                    return
                remark_id, action = match.groups()
                try:
                    accepted = bridge._presence_call(
                        lambda: bridge.flint.companion.take(
                            remark_id, delivered=action == "delivered"))
                    if not accepted:
                        self._json(404, {"error": "no pending remark"})
                        return
                    self._json(200, {"ok": True})
                except Exception as exc:
                    self._json(500, {"error": str(exc)})
                return
            if self.path.startswith("/api/cat/"):
                match = _re.fullmatch(
                    r"/api/cat/(CAT-[0-9A-Fa-f]{6})/"
                    r"(context|reply|cancel|decision)",
                    self.path,
                )
                if not match:
                    self._json(400, {"error": "invalid C.A.T. request path"})
                    return
                handoff_id, action = match.groups()
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    payload = json.loads(self.rfile.read(length) or b"{}")
                    if not isinstance(payload, dict):
                        self._json(400, {"error": "payload must be an object"})
                        return
                    desk = bridge.flint.cat
                    if action == "context":
                        if set(payload) - {"approved", "question"}:
                            self._json(400, {"error": "unsupported C.A.T. context fields"})
                            return
                        if "question" in payload and not isinstance(
                            payload["question"], str
                        ):
                            self._json(400, {"error": "question must be a string"})
                            return
                        desk.set_context(
                            handoff_id, payload.get("approved"),
                            payload.get("question"),
                        )
                    elif action == "reply":
                        if set(payload) != {"text"} or not isinstance(
                            payload.get("text"), str
                        ):
                            self._json(400, {"error": "text must be a string"})
                            return
                        desk.import_reply(handoff_id, payload["text"])
                    elif action == "cancel":
                        if payload:
                            self._json(400, {"error": "cancel payload must be empty"})
                            return
                        desk.cancel(handoff_id)
                    else:
                        if set(payload) != {"decision"} or not isinstance(
                            payload.get("decision"), str
                        ):
                            self._json(400, {"error": "decision must be a string"})
                            return
                        desk.save_decision(handoff_id, payload["decision"])
                    self._json(200, {"cat": desk.list()})
                except CatError as exc:
                    self._json(400, {"error": str(exc)})
                except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                    self._json(400, {"error": str(exc)})
                except Exception as exc:
                    self._json(500, {"error": str(exc)})
                return
            if self.path in ("/api/spell", "/api/spell/word"):
                from flint import spell
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    payload = json.loads(self.rfile.read(length) or b"{}")
                    if not isinstance(payload, dict):
                        self._json(400, {"error": "payload must be an object"}); return
                    st = bridge.flint.state
                    try:
                        own = json.loads(st.setting("spell_words", "[]"))
                    except ValueError:
                        own = []
                    if self.path == "/api/spell/word":
                        word = str(payload.get("word", "")).strip().lower().replace("\u2019", "'")
                        if not _re.fullmatch(r"[a-z]+(?:'[a-z]+)*", word) or len(word) > 40:
                            self._json(400, {"error": "not a word"}); return
                        with _SPELL_WORDS_LOCK:     # two panels adding at once must not drop a word
                            try:
                                own = json.loads(st.setting("spell_words", "[]"))
                            except ValueError:
                                own = []
                            if word not in own:
                                own = (own + [word])[-2000:]
                                st.set_setting("spell_words", json.dumps(own))
                        self._json(200, {"ok": True}); return
                    if not spell.available():
                        self._json(200, {"ok": False,
                                         "hint": "pip install pyspellchecker"}); return
                    text = payload.get("text", "")
                    if not isinstance(text, str):
                        self._json(400, {"error": "text must be a string"}); return
                    self._json(200, {"ok": True,
                                     "misspelled": spell.check(text, set(own))})
                except ValueError as exc:
                    self._json(400, {"error": str(exc)})
                except Exception as exc:
                    self._json(500, {"error": str(exc)})
                return
            if self.path == "/api/memory/fact":
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    payload = json.loads(self.rfile.read(length) or b"{}")
                    if not isinstance(payload, dict):
                        self._json(400, {"error": "memory fact payload must be an object"})
                        return
                    key = payload.get("key")
                    if not isinstance(key, str) or not key.strip():
                        self._json(400, {"error": "key is required"})
                        return
                    subject = payload.get("subject", "owner")
                    if subject not in ("owner", "style"):
                        self._json(400, {"error": "subject must be owner or style"})
                        return
                    state = bridge.flint.state
                    if "value" in payload:
                        value = payload["value"]
                        if not isinstance(value, str):
                            self._json(400, {"error": "value must be a string"})
                            return
                        state.learn(
                            key.strip(), value, source="corrected by owner",
                            subject=subject, confidence="stated",
                        )
                    elif payload.get("forget") is True:
                        state.forget(key.strip(), subject=subject)
                    elif payload.get("confirm") is True:
                        state.confirm_fact(key.strip(), subject=subject)
                    else:
                        self._json(400, {
                            "error": "provide value, forget, or confirm",
                        })
                        return
                    self._json(200, self._memory_payload())
                except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                    self._json(400, {"error": str(exc)})
                except Exception as exc:
                    self._json(500, {"error": str(exc)})
                return
            if self.path == "/api/memory/followup":
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    payload = json.loads(self.rfile.read(length) or b"{}")
                    if not isinstance(payload, dict):
                        self._json(400, {
                            "error": "memory follow-up payload must be an object",
                        })
                        return
                    followup_id = payload.get("id")
                    if (isinstance(followup_id, bool)
                            or not isinstance(followup_id, int)):
                        self._json(400, {"error": "id must be an integer"})
                        return
                    if payload.get("delete") is not True:
                        self._json(400, {"error": "delete must be true"})
                        return
                    if not bridge.flint.state.delete_followup(followup_id):
                        self._json(404, {"error": "no such follow-up"})
                        return
                    self._json(200, self._memory_payload())
                except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                    self._json(400, {"error": str(exc)})
                except Exception as exc:
                    self._json(500, {"error": str(exc)})
                return
            if self.path == "/api/memory/experience":
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    payload = json.loads(self.rfile.read(length) or b"{}")
                    if not isinstance(payload, dict):
                        self._json(400, {
                            "error": "memory experience payload must be an object",
                        })
                        return
                    experience_id = payload.get("id")
                    if (isinstance(experience_id, bool)
                            or not isinstance(experience_id, int)):
                        self._json(400, {"error": "id must be an integer"})
                        return
                    state = bridge.flint.state
                    if state.experience(experience_id) is None:
                        self._json(404, {"error": "no such experience"})
                        return
                    delete = payload.get("delete", False)
                    if not isinstance(delete, bool):
                        self._json(400, {"error": "delete must be a boolean"})
                        return
                    if delete:
                        state.delete_experience(experience_id)
                    else:
                        fields = {
                            key: payload[key] for key in (
                                "title", "summary", "take", "owner_reaction", "lessons"
                            ) if key in payload
                        }
                        for key in ("title", "summary", "take", "owner_reaction"):
                            if key in fields and not isinstance(fields[key], str):
                                self._json(400, {"error": f"{key} must be a string"})
                                return
                        if ("lessons" in fields
                                and (not isinstance(fields["lessons"], list)
                                     or any(not isinstance(item, str)
                                            for item in fields["lessons"]))):
                            self._json(400, {"error": "lessons must be a list of strings"})
                            return
                        unknown = set(payload) - {
                            "id", "delete", "title", "summary", "take",
                            "owner_reaction", "lessons",
                        }
                        if unknown:
                            self._json(400, {"error": "unsupported memory fields"})
                            return
                        if fields:
                            state.update_experience(experience_id, **fields)
                    self._json(200, self._memory_payload())
                except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                    self._json(400, {"error": str(exc)})
                except ValueError as exc:
                    self._json(400, {"error": str(exc)})
                except Exception as exc:
                    self._json(500, {"error": str(exc)})
                return
            if self.path == "/api/memory/procedure":
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    payload = json.loads(self.rfile.read(length) or b"{}")
                    if not isinstance(payload, dict):
                        self._json(400, {
                            "error": "memory procedure payload must be an object",
                        })
                        return
                    procedure_id = payload.get("id")
                    if (isinstance(procedure_id, bool)
                            or not isinstance(procedure_id, int)):
                        self._json(400, {"error": "id must be an integer"})
                        return
                    if payload.get("delete") is not True:
                        self._json(400, {"error": "delete must be true"})
                        return
                    bridge.flint.state.delete_procedure(procedure_id)
                    self._json(200, self._memory_payload())
                except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                    self._json(400, {"error": str(exc)})
                except Exception as exc:
                    self._json(500, {"error": str(exc)})
                return
            if self.path == "/api/presence/frame":
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    if length > MAX_PRESENCE_FRAME_BYTES:
                        self._json(413, {"error": "frame must be under 2MB"})
                        return
                    if length <= 0:
                        self._json(400, {"error": "no frame"})
                        return
                    payload = json.loads(self.rfile.read(length) or b"{}")
                    if not isinstance(payload, dict):
                        self._json(400, {"error": "frame payload must be an object"})
                        return
                    image = payload.get("image")
                    if not isinstance(image, str):
                        self._json(400, {"error": "image must be base64 JPEG"})
                        return
                    prefix = "data:image/jpeg;base64,"
                    if image.lower().startswith(prefix):
                        image = image[len(prefix):]
                    elif image.lower().startswith("data:"):
                        self._json(400, {"error": "image must be a JPEG data URL"})
                        return
                    try:
                        jpeg = base64.b64decode(image, validate=True)
                    except (ValueError, TypeError):
                        self._json(400, {"error": "image must be valid base64"})
                        return
                    if len(jpeg) > MAX_PRESENCE_FRAME_BYTES:
                        self._json(413, {"error": "frame must be under 2MB"})
                        return
                    client = payload.get("client")
                    if not isinstance(client, str):
                        client = None
                    else:
                        client = client[:64]
                    result = bridge.presence_frame(
                        jpeg, payload.get("project_id"), client)
                    if result.get("greeting"):
                        result["spoken"] = speakable(result["greeting"])
                    self._json(200, result)
                except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                    self._json(400, {"error": str(exc)})
                except Exception as exc:
                    self._json(500, {"error": str(exc)})
                return
            if self.path == "/api/presence":
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    payload = json.loads(self.rfile.read(length) or b"{}")
                    if not isinstance(payload, dict):
                        self._json(400, {"error": "presence payload must be an object"})
                        return
                    camera = payload.get("camera")
                    if not isinstance(camera, bool):
                        self._json(400, {"error": "camera must be a boolean"})
                        return
                    if camera:
                        presence = bridge.presence_status()
                        if not presence["enabled"]:
                            self._json(400, {
                                "error": "Face presence is disabled in config.",
                                "hint": "Set [presence] enabled = true to enable the camera.",
                            })
                            return
                        if not presence["available"]:
                            self._json(400, {
                                "error": "Face recognition is unavailable.",
                                "hint": (
                                    presence["hint"]
                                    or "pip install opencv-python-headless"
                                ),
                            })
                            return
                    self._json(200, bridge.set_presence_camera(camera))
                except Exception as exc:
                    self._json(500, {"error": str(exc)})
                return
            if self.path == "/api/presence/enroll":
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    payload = json.loads(self.rfile.read(length) or b"{}")
                    if not isinstance(payload, dict):
                        self._json(400, {"error": "enrollment payload must be an object"})
                        return
                    cancel = payload.get("cancel", False)
                    if not isinstance(cancel, bool):
                        self._json(400, {"error": "cancel must be a boolean"})
                        return
                    client = payload.get("client")
                    if not isinstance(client, str):
                        client = None
                    else:
                        client = client[:64]
                    self._json(200, bridge.enroll_presence(cancel, client))
                except Exception as exc:
                    self._json(500, {"error": str(exc)})
                return
            if self.path == "/api/presence/forget":
                try:
                    self._json(200, bridge.forget_presence())
                except Exception as exc:
                    self._json(500, {"error": str(exc)})
                return
            if self.path == "/api/upload":
                # Raw bytes + X-Filename header: no multipart parsing.
                # Files land in the inbox; chat only accepts attachment
                # paths from inside that inbox.
                try:
                    import re as _re2, time as _time
                    length = int(self.headers.get("Content-Length", "0"))
                    if length <= 0 or length > MAX_UPLOAD_BYTES:
                        self._json(400, {"error": "file must be under 200MB"})
                        return
                    name = _re2.sub(r"[^A-Za-z0-9._-]", "_",
                                    self.headers.get("X-Filename", "upload.bin"))[-80:]
                    INBOX_DIR.mkdir(parents=True, exist_ok=True)
                    dest = INBOX_DIR / f"{int(_time.time())}_{name}"
                    with open(dest, "wb") as fh:
                        remaining = length
                        while remaining > 0:
                            chunk = self.rfile.read(min(1 << 20, remaining))
                            if not chunk:
                                break
                            fh.write(chunk); remaining -= len(chunk)
                    self._json(200, {"path": str(dest), "name": name})
                except Exception as exc:
                    self._json(500, {"error": str(exc)})
                return
            if self.path == "/api/tts":
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    body = json.loads(self.rfile.read(length) or b"{}")
                    text = (body.get("text") or "").strip()[:2500]
                    if not text:
                        self._json(400, {"error": "no text"}); return
                    self._send(200, bridge.synthesize(speakable(text)), "audio/wav")
                except RuntimeError as exc:
                    self._json(503, {"error": str(exc),
                        "hint": TTS_HINT})
                except Exception as exc:
                    self._json(500, {"error": str(exc)})
                return
            if self.path == "/api/stt":
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    if length <= 0 or length > 30 * 1024 * 1024:
                        self._json(400, {"error": "audio must be under 30MB"}); return
                    content_type = self.headers.get("Content-Type", "").lower()
                    if "webm" in content_type:
                        fmt = "webm"
                    elif "ogg" in content_type:
                        fmt = "ogg"
                    elif "wav" in content_type:
                        fmt = "wav"
                    elif any(kind in content_type for kind in ("mp4", "m4a", "aac")):
                        fmt = "mp4"
                    else:
                        fmt = "webm"
                    audio = self.rfile.read(length)
                    text = bridge.transcribe(audio, fmt)
                    body = {"text": text}
                    purpose = (self.headers.get("X-Flint-Voice") or "message").lower()
                    # Knowing who spoke is extra: it never stops the words
                    # getting through.
                    hear = getattr(bridge, "hear_voice", None)
                    try:
                        heard = hear(audio, fmt, purpose, text) if hear else None
                    except Exception as exc:
                        log.warning("couldn't judge the voice: %s", exc)
                        heard = None
                    if heard:
                        body["speaker"] = heard
                    self._json(200, body)
                except ImportError:
                    self._json(503, {"error": "no ears anywhere in the household",
                        "hint": STT_HINT})
                except Exception as exc:
                    self._json(500, {"error": str(exc)})
                return
            m = _re.match(r"^/api/actions/(\d+)/(approve|decline)$", self.path)
            if m:
                action_id, verb = int(m.group(1)), m.group(2)
                try:
                    if verb == "approve":
                        future = asyncio.run_coroutine_threadsafe(
                            bridge.flint.approve_action(action_id), bridge.loop)
                        self._json(200, {"result": future.result(timeout=CHAT_TIMEOUT_S)})
                    else:
                        self._json(200, {"result": bridge.flint.decline_action(action_id)})
                except Exception as exc:
                    self._json(500, {"error": str(exc)})
                return
            if self.path == "/api/eyes":
                # The owner's switch, same as saying "look away" / "eyes on".
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    payload = json.loads(self.rfile.read(length) or b"{}")
                    self._json(200, bridge.set_eyes(bool(payload.get("open", True))))
                except Exception as exc:
                    self._json(500, {"error": str(exc)})
                return
            if self.path == "/api/hands/drive":
                # A missing duration keeps the panel's default; JSON null
                # creates an unlimited grant.
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    payload = json.loads(self.rfile.read(length) or b"{}")
                    if not isinstance(payload, dict):
                        raise ValueError("payload must be an object")
                    minutes = payload.get("minutes", hands_core.DEFAULT_MINUTES)
                    if minutes is not None:
                        minutes = float(minutes)
                    machine = payload.get("machine")
                    if machine is not None and not isinstance(machine, str):
                        raise ValueError("machine must be a string")
                    self._json(200, bridge.flint.hands.grant(minutes, machine))
                except (ValueError, TypeError) as exc:
                    self._json(400, {"error": f"minutes must be a number or null: {exc}"})
                except Exception as exc:
                    self._json(500, {"error": str(exc)})
                return
            if self.path == "/api/hands/stop":
                # The kill switch. Written from this thread on purpose: it must
                # land even while the event loop is busy driving.
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    payload = json.loads(self.rfile.read(length) or b"{}")
                    if not isinstance(payload, dict):
                        raise ValueError("payload must be an object")
                    machine = payload.get("machine")
                    if machine is not None:
                        if not isinstance(machine, str) or not machine.strip():
                            raise ValueError("machine must be a string")
                        self._json(200, bridge.flint.hands.revoke(machine.strip()))
                    else:
                        self._json(200, bridge.flint.hands.stop())
                except (ValueError, TypeError) as exc:
                    self._json(400, {"error": str(exc)})
                except Exception as exc:
                    self._json(500, {"error": str(exc)})
                return
            if self.path == "/api/bridge":
                # WSL only: ask Windows (one UAC prompt) to forward the bus
                # port into this VM and allow it through the firewall.
                if not wsl.is_wsl():
                    self._json(400, {"error": "not running inside WSL"})
                    return
                try:
                    self._json(200, bridge.open_door())
                except Exception as exc:
                    self._json(500, {"error": str(exc)})
                return
            m = _re.match(r"^/api/nodes/([\w.-]+)/(propose|assign)$", self.path)
            if m:
                # Giving a machine a job, from the shell rather than the REPL:
                # `propose` asks Flint what the machine is good for; `assign`
                # commits {name, capabilities}. The node adopts it within a
                # heartbeat and starts advertising.
                node_id, verb = m.group(1), m.group(2)
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    payload = json.loads(self.rfile.read(length) or b"{}")
                    if verb == "propose":
                        coro = bridge.flint.propose_for(node_id, payload.get("hint") or "")
                    else:
                        caps = [c.strip() for c in payload.get("capabilities") or [] if c.strip()]
                        name = (payload.get("name") or "").strip()
                        if not name or not caps:
                            self._json(400, {"error": "name and capabilities are required"})
                            return
                        coro = bridge.flint.enroll(
                            Assignment(node_id=node_id, name=name, capabilities=caps))
                    future = asyncio.run_coroutine_threadsafe(coro, bridge.loop)
                    result = future.result(timeout=CHAT_TIMEOUT_S)
                    if verb == "propose":
                        if result is None:
                            self._json(404, {"error": f"no machine announcing with id {node_id}"})
                        else:
                            self._json(200, {"proposal": asdict(result)})
                    else:
                        self._json(200, {"result": result})
                except Exception as exc:
                    self._json(500, {"error": str(exc)})
                return
            if self.path != "/api/chat":
                self._json(404, {"error": "no such path"})
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                payload = json.loads(self.rfile.read(length) or b"{}")
                message = (payload.get("message") or "").strip()
                if not message:
                    self._json(400, {"error": "message is empty"})
                    return
                attachments = []
                for raw in (payload.get("attachments") or [])[:4]:
                    resolved = Path(str(raw)).resolve()
                    try:
                        resolved.relative_to(INBOX_DIR.resolve())
                        if resolved.is_file():
                            attachments.append(str(resolved))
                    except ValueError:
                        pass  # only inbox files may be attached
                via = "voice" if payload.get("via") == "voice" else "text"
                if payload.get("stream"):
                    self._chat_streamed(message, payload.get("project_id"),
                                        attachments or None, via)
                    return
                reply = bridge.chat(message, payload.get("project_id"),
                                    attachments or None, via=via)
                self._json(200, self._chat_body(reply, via))
            except Exception as exc:
                log.exception("chat failed")
                self._json(500, {"error": str(exc) or type(exc).__name__})

        def _chat_body(self, reply: str, via: str) -> dict:
            evidence = bridge.take_camera_evidence()
            if via == "voice":
                reply, spoken = split_spoken(reply)
            else:
                spoken = speakable(reply)
            body = {"reply": reply, "spoken": spoken}
            if evidence:
                body["evidence"] = evidence
            hybrid = bridge.take_hybrid_card()
            if hybrid:
                body["hybrid"] = hybrid
            return body

        def _chat_streamed(self, message, project_id, attachments, via) -> None:
            """One JSON object per line: {"sentence": ...} as each is written,
            then {"done": true, "reply": ..., "spoken": ...}. If the page goes
            away (he was talked over), he stops writing there."""
            lines: queue.Queue = queue.Queue()
            gone = threading.Event()

            def on_sentence(text: str) -> bool:
                if gone.is_set():
                    return False
                lines.put({"sentence": text})
                return True

            def run() -> None:
                try:
                    reply = bridge.chat(message, project_id, attachments,
                                        via=via, on_sentence=on_sentence)
                    lines.put(dict(self._chat_body(reply, via), done=True))
                except Exception as exc:
                    log.exception("chat failed")
                    lines.put({"error": str(exc) or type(exc).__name__, "done": True})

            threading.Thread(target=run, daemon=True, name="chat-stream").start()
            self.send_response(200)
            self.send_header("Content-Type", "application/x-ndjson")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            while True:
                item = lines.get()
                try:
                    self.wfile.write((json.dumps(item) + "\n").encode())
                    self.wfile.flush()
                except OSError:
                    gone.set()      # talked over: stop him, let the turn finish
                    return
                if item.get("done"):
                    return

        def log_message(self, fmt: str, *args) -> None:
            log.debug("http: " + fmt, *args)

    return Handler


class _SentenceSink:
    """Where one streamed reply's sentences go; `owner` is the conversation
    task, so work it starts in the background never streams into it."""

    def __init__(self, emit, owner):
        self.emit = emit
        self.owner = owner

    def __call__(self, text: str):
        return self.emit(text)


async def main(
    args: argparse.Namespace | None = None,
    *,
    window_state: dict | None = None,
) -> None:
    args = args or parse_args()
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(name)-16s %(levelname)-7s %(message)s"
    )

    _own_worker_threads()
    cfg = load(args.config)
    set_speaking_voice(cfg.get("voice"))
    if kokoro_ready():
        # Load the voice now, so his first spoken sentence doesn't wait for it.
        from flint.voice import synth_wav
        threading.Thread(target=synth_wav, args=("Ready.",), daemon=True,
                         name="voice-warm").start()
    checks = await asyncio.to_thread(doctor.run_checks, cfg, args.host, args.port)
    log.info("%s", doctor.report(checks))
    for failure in doctor.blocking(checks):
        log.error("Flint cannot start: %s", failure.detail)
        raise SystemExit(1)
    try:
        bus, join_url = await connect_core(cfg)
    except (BusUnreachable, RuntimeError) as exc:
        log.error("Flint cannot start: %s", exc)
        raise SystemExit(1)

    flint = Flint(bus, cfg)
    # Words you approved from his nightly review, for his ears from now on.
    flint.self_review.on_words = set_hearing_words
    set_hearing_words(flint.self_review.words())
    bridge = Bridge(flint, asyncio.get_running_loop())
    # His own voice, heard once, so his echo from the speakers never counts
    # as the owner talking over him. Silent: nothing is played.
    threading.Thread(target=bridge.know_my_own_voice, daemon=True,
                     name="own-voice").start()
    bridge.join_url = join_url
    bridge.join_token = load_token(cfg)
    bridge.bus_open = hosting.bus_open
    if args.project:
        bridge.default_project = args.project
        flint.active_project = args.project
        flint.state.set_setting("current_project", args.project)
    else:
        current_project = flint.state.setting("current_project")
        current = flint.state.project(current_project) if current_project else None
        if current and current["status"] == "active":
            bridge.default_project = current_project
        else:
            # The shell needs somewhere to file conversation; latest active
            # project, or a home project created on first boot.
            active = flint.state.active_projects()
            bridge.default_project = (
                active[0]["id"] if active else flint.state.create_project(
                    "Household", "General running of the house"
                )
            )

    background = [
        asyncio.create_task(flint.supervise()),
        asyncio.create_task(flint.sight.run()),
        asyncio.create_task(flint.companion_loop()),
        asyncio.create_task(flint.initiative_loop()),
        asyncio.create_task(flint.keep_warm_loop()),
        asyncio.create_task(flint.self_review_loop()),
    ]
    if join_url:
        background.append(asyncio.create_task(beacon(join_url)))
        log.info(
            "bus at %s; the join command with the password is on Flint's page",
            join_url,
        )
        door = await bridge.door()
        if door and not door["ok"]:
            log.warning("WSL: %s — other machines cannot reach the bus until Windows "
                        "forwards it; use the panel's 'Open the door' button", door["detail"])
    if cfg["worker"]["capabilities"]:
        background.append(asyncio.create_task(WorkerRuntime(bus, cfg).run()))

    httpd = ThreadingHTTPServer((args.host, args.port), make_handler(bridge))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    page_host = (
        "127.0.0.1" if args.window or args.host == "0.0.0.0" else args.host
    )
    page_url = f"http://{page_host}:{httpd.server_port}"
    log.info("Flint's panel at %s", page_url)
    if args.open and window_state is None:
        webbrowser.open(page_url)

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    token = secrets.token_urlsafe(32)
    try:
        CONTROL_TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
        CONTROL_TOKEN_FILE.write_text(f"{httpd.server_port} {token}\n", encoding="utf-8")
        _CONTROL.update(token=token, loop=loop, stop=stop)
    except OSError as exc:
        log.warning("can't write %s (%s); stop me with Ctrl-C", CONTROL_TOKEN_FILE, exc)
    if window_state is not None:
        window_state.update(loop=loop, stop=stop, url=page_url)
        window_state["ready"].set()
        if window_state["shutdown_requested"]:
            stop.set()
    else:
        try:
            # systemd stops us with SIGTERM; without a handler that skips the
            # cleanup below and leaves nats-server running headless.
            loop.add_signal_handler(signal.SIGTERM, stop.set)
        except (NotImplementedError, RuntimeError, ValueError):
            log.info("SIGTERM handler unavailable; use Ctrl-C to stop Flint cleanly")
    try:
        await stop.wait()  # run until systemd or Ctrl-C says stop
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        httpd.shutdown()
        try:
            if CONTROL_TOKEN_FILE.read_text(encoding="utf-8").split()[-1] == token:
                CONTROL_TOKEN_FILE.unlink()
        except (OSError, IndexError):
            pass
        for task in background:
            task.cancel()
        await bus.close()
        hosting.stop_server()
        await _leave()


def run_doctor(args: argparse.Namespace) -> int:
    checks = doctor.run_checks(load(args.config), args.host, args.port)
    print(doctor.report(checks))
    return 1 if any(c.status == doctor.FAIL for c in checks) else 0


def run_cli(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    if args.doctor:
        raise SystemExit(run_doctor(args))
    if args.window:
        run_window(args)
    else:
        asyncio.run(main(args))


if __name__ == "__main__":
    import flint
    flint.carry_over()     # his saved data and settings from before the rename
    run_cli()
