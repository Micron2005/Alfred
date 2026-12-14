"""Alfred's eyes: a local view of the owner's screen, only when asked.

Alfred captures a fresh frame for each on-request look. It does not watch or
describe the screen in the background. Frames go to a local vision model and
nowhere else. Seeing grants no right to act: this module has no hands, and
nothing in it touches the approval gate in front of `os.apply`.

The owner's two words -- "look away" and "eyes on" -- flip `open`, which
persists across restarts; the panel shows the same switch.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
import tempfile
import time
import urllib.error
import urllib.request
from collections import deque
from collections.abc import Callable
from pathlib import Path

try:
    import mss
    import mss.tools
except ImportError:
    mss = None

from alfred import llm
from alfred.core.state import State
from alfred.worker.handlers.screen import capture

log = logging.getLogger("alfred.sight")

GLANCE_SYSTEM = (
    "You are the eyes of an assistant, looking at the owner's computer screen. "
    "Report only what is visible. No greetings, no advice, no speculation."
)
GLANCE_PROMPT = (
    "In one or two plain sentences: which application is in focus and what is "
    "the person doing? Quote any visible error message verbatim. Nothing else."
)
LOOK_PROMPT = (
    "Answer the question using only what this screen shows. Be specific and "
    "concrete; quote on-screen text where it helps. Under 150 words.\n\nQuestion: "
)

CAMERA_SYSTEM = (
    "You are the eyes of an assistant, looking through a webcam at the person "
    "in front of it. Report only what is clearly visible in this one image. "
    "If something is unclear, blurry, dark or out of frame, say so plainly. "
    "Never guess, and never describe anything the image does not show."
)
CAMERA_PROMPT = (
    "Answer the question using only what this webcam image shows. Be concrete: "
    "people, hands and how many fingers are raised, what is being held, "
    "expression, and anything unclear. Under 80 words.\n\nQuestion: "
)

_AWAY = re.compile(
    r"(alfred[,:]?\s*)?(please\s+)?(look away|eyes off|close your eyes|"
    r"stop (looking|watching)( (at )?my screen)?)(,? please)?[.!]*"
)
_ON = re.compile(
    r"(alfred[,:]?\s*)?(please\s+)?(eyes on|open your eyes|you can look( again| now)?|"
    r"look again|start (looking|watching)( (at )?my screen)?)(,? please)?[.!]*"
)
_ABOUT_SCREEN = re.compile(
    r"\b(on|at) (my|the|this) screen\b|"
    r"\b(see|read|check|describe|look at|glance at) "
    r"(my|the|this) screen\b|"
    r"\bwhat am i (doing|looking at)\b"
)

Frame = bytes | tuple[bytes, tuple[int, int]]


class Sight:
    def __init__(self, cfg: dict, state: State, busy: Callable[[], bool]) -> None:
        opts = cfg.get("sight", {})
        core = cfg.get("core", {})
        self.state = state
        self.busy = busy
        self.enabled: bool = bool(opts.get("enabled", True))
        self.glance_s: float = float(opts.get("glance_s", 20))
        self.frame_s: float = max(0.05, float(opts.get("frame_s", 1)))
        self.model: str = opts.get("model") or core.get("vision_model") or "llava:7b"
        # Frames go to Ollama on this machine and nowhere else, whatever the
        # core uses for words. Kept separate from cfg so a hosted provider in
        # [core] can never receive a screenshot by accident.
        self._cfg = {"core": {
            "provider": "ollama",
            "ollama_url": opts.get("ollama_url") or core.get("ollama_url", "http://127.0.0.1:11434"),
            "keep_alive": core.get("keep_alive", "30m"),
            "num_ctx": 2048, "num_predict": 200,
        }}
        self.open: bool = state.setting("eyes", "open") == "open"
        self.available: bool = False
        self.reason: str = "not checked yet"
        self._checked_at: float = 0.0
        self.glances: deque[dict] = deque(maxlen=12)
        self.last: dict | None = None
        self.looking: bool = False

    # ---- switches -------------------------------------------------------

    @property
    def can_look(self) -> bool:
        return self.enabled and self.open

    @property
    def watching(self) -> bool:
        return self.can_look

    def set_open(self, value: bool) -> None:
        self.open = value
        self.state.set_setting("eyes", "open" if value else "away")
        if not value:
            self.glances.clear()
            self.last = None
        log.info("eyes %s", "on" if value else "away")

    def command(self, message: str) -> str | None:
        """The owner's spoken switch, handled without a model call."""
        m = message.lower().strip()
        if _AWAY.fullmatch(m):
            self.set_open(False)
            return "Looking away. Say \"eyes on\" when you want me to look again."
        if _ON.fullmatch(m):
            self.set_open(True)
            if not self.enabled:
                return "My eyes are switched off in the config ([sight] enabled = false)."
            return "Eyes on."
        return None

    @staticmethod
    def asks_about_screen(message: str) -> bool:
        return bool(_ABOUT_SCREEN.search(message.lower()))

    # ---- readiness ------------------------------------------------------

    def _tags(self) -> list[str]:
        url = self._cfg["core"]["ollama_url"] + "/api/tags"
        with urllib.request.urlopen(url, timeout=5) as resp:
            data = json.loads(resp.read())
        return [m.get("name", "") for m in data.get("models", [])]

    async def check(self, force: bool = False) -> bool:
        """Is a local vision model actually there? Re-asked every minute so
        pulling the model later is picked up without a restart."""
        if not force and time.time() - self._checked_at < 60:
            return self.available
        self._checked_at = time.time()
        try:
            names = await asyncio.to_thread(self._tags)
        except (urllib.error.URLError, OSError, ValueError) as exc:
            self.available = False
            self.reason = (f"Ollama is not answering at {self._cfg['core']['ollama_url']}"
                           f" ({exc.__class__.__name__})")
            return False
        want = self.model if ":" in self.model else self.model + ":latest"
        if want not in names and self.model not in names:
            self.available = False
            self.reason = f"vision model not pulled — run: ollama pull {self.model}"
            return False
        if not self.available:
            log.info("eyes ready: %s", self.model)
        self.available = True
        self.reason = ""
        return True

    # ---- looking --------------------------------------------------------

    def _grab_mss(self) -> Frame:
        factory = getattr(mss, "MSS", None) or getattr(mss, "mss", None)
        if factory is None:
            raise RuntimeError("MSS has no supported capture factory")
        sct = factory()
        try:
            raw = sct.grab(sct.monitors[0])
            return bytes(raw.rgb), raw.size
        finally:
            close = getattr(sct, "close", None)
            if close:
                close()

    async def _grab(self) -> tuple[Frame, object | None]:
        """Capture a fresh screen frame."""
        if mss is not None:
            try:
                return await asyncio.to_thread(self._grab_mss), None
            except Exception as exc:
                log.warning("MSS screen capture failed; falling back to capture(): %s", exc)
        with tempfile.TemporaryDirectory() as td:
            shot = Path(td) / "screen.png"
            grabbed, note = await capture(shot)
            if not grabbed:
                self.available = False
                self.reason = note
                raise RuntimeError(note)
            return shot.read_bytes(), None

    async def _png(self, frame: Frame) -> bytes:
        if isinstance(frame, bytes):
            return frame
        rgb, size = frame
        return await asyncio.to_thread(mss.tools.to_png, rgb, size)

    async def glance(self, question: str | None = None) -> str:
        """Capture a fresh frame now and answer from that frame."""
        if not self.open:
            raise RuntimeError("Alfred is looking away from the screen")
        self.looking = True
        try:
            frame, _ = await self._grab()
            if not self.open:
                raise RuntimeError("Alfred is looking away from the screen")
            png = await self._png(frame)
            encoded = base64.b64encode(png).decode()
            prompt = LOOK_PROMPT + question if question else GLANCE_PROMPT
            text = await llm.complete(
                prompt, self._cfg, system=GLANCE_SYSTEM, images=[encoded],
                model=self.model, timeout=180,
            )
        finally:
            self.looking = False
        if self.open:
            entry = {"at": time.time(), "text": text, "question": question}
            self.glances.append(entry)
            self.last = entry
        return text

    async def describe_camera(self, jpeg: bytes, question: str) -> str:
        """Describe one webcam frame with the local vision model. Works even
        when screen sight is switched off: the camera is its own switch, and
        the frame goes to Ollama on this machine and nowhere else."""
        if not await self.check():
            raise RuntimeError(self.reason or "the local vision model is not ready")
        return await llm.complete(
            CAMERA_PROMPT + question, self._cfg, system=CAMERA_SYSTEM,
            images=[base64.b64encode(jpeg).decode()],
            model=self.model, timeout=180,
        )

    async def run(self) -> None:
        """Compatibility hook; Alfred looks at the screen only on request."""
        return

    # ---- what the rest of Alfred sees -----------------------------------

    def status(self) -> dict:
        last = None
        if self.last:
            last = {**self.last, "ago_s": int(time.time() - self.last["at"])}
        return {
            "enabled": self.enabled, "open": self.open, "available": self.available,
            "watching": self.can_look, "looking": self.looking, "reason": self.reason,
            "model": self.model, "glance_s": self.glance_s, "live": False,
            "frame_s": self.frame_s,
            "frame_ago_s": None,
            "last": last,
            "glances": [{**g, "ago_s": int(time.time() - g["at"])} for g in self.glances],
        }

    def briefing(self) -> str:
        if not self.enabled:
            return ""
        if not self.open:
            return ("Your eyes: you are looking away from the owner's screen at their "
                    "request. If asked, say so; they can say \"eyes on\".")
        if not self.available:
            return (f"Your eyes: closed — {self.reason}. If asked whether you can see "
                    "the screen, say plainly that you cannot right now, and why.")
        return (
            "Your eyes: you look at the owner's screen only when he asks, and a "
            "fresh look is taken for you then. You are not watching it otherwise; "
            "never claim to have seen it unasked."
        )
