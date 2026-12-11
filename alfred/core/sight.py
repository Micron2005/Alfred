"""Alfred's eyes: a live, local view of the owner's screen.

When MSS is available, Alfred captures a frame every `frame_s` seconds,
keeps only the latest frame in memory, and asks a local vision model to
describe it when the screen changes. No recording or upload: the frame and
the short change notes stay on this machine. Without MSS, he falls back to
the slower `capture()` path and `glance_s` cadence.

The notes reach the conversation through `briefing()`, so "can you see my
screen?" is answered from what he is actually looking at, and a fresh look
is taken when the owner asks about the screen directly. Seeing grants no
right to act: this module has no hands, and nothing in it touches the
approval gate in front of `os.apply`.

The owner's two words -- "look away" and "eyes on" -- flip `open`, which
persists across restarts; the panel shows the same switch and an
always-visible indicator of which way it is set.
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

try:
    import numpy as np
except ImportError:
    np = None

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
_ABOUT_SCREEN = re.compile(r"\b(my |the |this )?screen\b|\bwhat am i (doing|looking at)\b")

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
        self.change_threshold: float = float(opts.get("change_threshold", 0.02))
        self.refresh_s: float = float(opts.get("refresh_s", 120))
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
        self.live: bool = mss is not None and np is not None
        self._frame: Frame | None = None
        self._frame_at: float | None = None
        self._thumb = None
        self._described_thumb = None
        self._described_at: float = 0.0
        self._description_task: asyncio.Task | None = None
        self._check_task: asyncio.Task | None = None
        self.glances: deque[dict] = deque(maxlen=12)
        self.last: dict | None = None
        self.looking: bool = False
        if not self.live:
            if mss is None:
                log.info("Live sight needs `pip install mss`; using capture() every %.1fs",
                         self.glance_s)
            else:
                log.info("Live sight needs numpy; using capture() every %.1fs",
                         self.glance_s)

    # ---- switches -------------------------------------------------------

    @property
    def watching(self) -> bool:
        return self.enabled and self.open and self.available

    def set_open(self, value: bool) -> None:
        self.open = value
        self.state.set_setting("eyes", "open" if value else "away")
        if not value:
            self.glances.clear()
            self.last = None
            task = self._description_task
            if task is not None and not task.done():
                task.cancel()
            self._frame = None
            self._frame_at = None
            self._thumb = None
            self._described_thumb = None
            self._described_at = 0.0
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

    def _grab_mss(self) -> tuple[Frame, object]:
        factory = getattr(mss, "MSS", None) or getattr(mss, "mss", None)
        if factory is None:
            raise RuntimeError("MSS has no supported capture factory")
        sct = factory()
        try:
            raw = sct.grab(sct.monitors[0])
            pixels = np.asarray(raw)[::16, ::16, :3].astype(np.float32)
            thumb = np.dot(pixels, np.array([0.114, 0.587, 0.299],
                                            dtype=np.float32)).astype(np.uint8)
            return (bytes(raw.rgb), raw.size), thumb
        finally:
            close = getattr(sct, "close", None)
            if close:
                close()

    async def _grab(self) -> tuple[Frame, object | None]:
        """Return a frame and, for MSS, its small grayscale thumbnail."""
        if self.live:
            try:
                return await asyncio.to_thread(self._grab_mss)
            except Exception as exc:
                self.live = False
                self._frame = None
                self._frame_at = None
                self._thumb = None
                self._described_thumb = None
                self._described_at = 0.0
                log.warning("live screen capture failed; falling back to capture(): %s", exc)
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

    def _store_frame(self, frame: Frame, thumb: object | None) -> float:
        captured_at = time.monotonic()
        if self.live and thumb is not None:
            self._frame = frame
            self._frame_at = captured_at
            self._thumb = thumb
        return captured_at

    def _thumb_changed(self, thumb: object) -> bool:
        if self._described_thumb is None:
            return True
        if thumb.shape != self._described_thumb.shape:
            return True
        difference = np.abs(
            thumb.astype(np.float32) - self._described_thumb.astype(np.float32)
        ).mean() / 255.0
        return float(difference) > self.change_threshold

    def _ensure_check(self) -> None:
        if time.time() - self._checked_at < 60:
            return
        if self._check_task is not None and not self._check_task.done():
            return
        self._check_task = asyncio.create_task(self.check())

    async def _describe_live_frame(
        self, frame: Frame, thumb: object, captured_at: float
    ) -> None:
        try:
            png = await self._png(frame)
            text = await llm.complete(
                GLANCE_PROMPT, self._cfg, system=GLANCE_SYSTEM,
                images=[base64.b64encode(png).decode()],
                model=self.model, timeout=180,
            )
            entry = {"at": time.time(), "text": text, "question": None}
            self.glances.append(entry)
            self.last = entry
            self._described_thumb = thumb.copy()
            self._described_at = captured_at
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("glance failed: %s", exc)
        finally:
            self.looking = False

    async def _live_tick(self) -> None:
        if not self.open:
            return
        frame, thumb = await self._grab()
        if not self.live or not self.open or thumb is None:
            return
        captured_at = self._store_frame(frame, thumb)
        self._ensure_check()
        task = self._description_task
        if (not self.available or self.busy() or self.looking
                or (task is not None and not task.done())):
            return
        changed = self._thumb_changed(thumb)
        refreshed = (
            self._described_at <= 0
            or captured_at - self._described_at >= self.refresh_s
        )
        if changed or refreshed:
            self.looking = True
            self._description_task = asyncio.create_task(
                self._describe_live_frame(frame, thumb.copy(), captured_at)
            )

    async def glance(self, question: str | None = None) -> str:
        """Answer from the latest fresh frame, or capture one now."""
        if not self.open:
            raise RuntimeError("Alfred is looking away from the screen")
        task = self._description_task
        if task is not None and not task.done():
            await asyncio.gather(task, return_exceptions=True)
        if not self.open:
            raise RuntimeError("Alfred is looking away from the screen")
        self.looking = True
        try:
            fresh = (
                self.live and self._frame is not None and self._frame_at is not None
                and time.monotonic() - self._frame_at < 2 * self.frame_s
            )
            if fresh:
                frame = self._frame
            else:
                frame, thumb = await self._grab()
                if not self.open:
                    raise RuntimeError("Alfred is looking away from the screen")
                self._store_frame(frame, thumb)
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
        """Capture continuously when available, but describe only in quiet."""
        if not self.enabled:
            log.info("eyes disabled in config")
            return
        while self.live:
            try:
                if self.open:
                    await self._live_tick()
                await asyncio.sleep(self.frame_s)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("live glance failed: %s", exc)
                await asyncio.sleep(self.frame_s)
        while True:
            try:
                if not self.open:
                    await asyncio.sleep(1)
                    continue
                if not await self.check():
                    await asyncio.sleep(15)
                    continue
                if self.busy():
                    await asyncio.sleep(2)
                    continue
                await self.glance()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("glance failed: %s", exc)
                await asyncio.sleep(self.glance_s)
                continue
            await asyncio.sleep(self.glance_s)

    # ---- what the rest of Alfred sees -----------------------------------

    def status(self) -> dict:
        last = None
        if self.last:
            last = {**self.last, "ago_s": int(time.time() - self.last["at"])}
        return {
            "enabled": self.enabled, "open": self.open, "available": self.available,
            "watching": self.watching, "looking": self.looking, "reason": self.reason,
            "model": self.model, "glance_s": self.glance_s, "live": self.live,
            "frame_s": self.frame_s,
            "frame_ago_s": (
                max(0, int(time.monotonic() - self._frame_at))
                if self._frame_at is not None else None
            ),
            "last": last,
            "glances": [{**g, "ago_s": int(time.time() - g["at"])} for g in self.glances],
        }

    def briefing(self) -> str:
        if not self.enabled:
            return ""
        if not self.open:
            return ("Your eyes: you are looking away from the owner's screen at their "
                    "request. If asked, say so; they can say \"eyes on\".")
        if self.live:
            now = time.monotonic()
            frame_age = (
                f"{max(0, int(now - self._frame_at))}s ago"
                if self._frame_at is not None else "not captured yet"
            )
            notes = [
                f"  - {int(time.time() - g['at'])}s ago: {g['text']}"
                for g in list(self.glances)[-4:] if not g.get("question")
            ]
            if not notes:
                notes = ["  - No change notes yet."]
            model_note = (
                f" The local vision model is unavailable: {self.reason}."
                if not self.available else ""
            )
            return (
                "Your eyes: watching the screen live. Frames are captured about "
                f"every {self.frame_s:g}s; the notes below are what changed. "
                f"The last frame is from {frame_age}.{model_note}\n"
                + "\n".join(notes)
                + "\nFrames never leave this machine. Seeing the screen gives you "
                "no permission to act."
            )
        if not self.available:
            return (f"Your eyes: closed — {self.reason}. If asked whether you can see "
                    "the screen, say plainly that you cannot right now, and why.")
        if not self.glances:
            return "Your eyes: open, first glance at the owner's screen still pending."
        now = time.time()
        lines = [
            f"  - {int(now - g['at'])}s ago: {g['text']}"
            for g in list(self.glances)[-4:] if not g.get("question")
        ]
        return (
            "Your eyes (a local vision model glances at the owner's screen every "
            f"{int(self.glance_s)}s; frames never leave this machine):\n"
            + "\n".join(lines)
            + "\nUse this only when relevant or when asked what you see; do not "
            "narrate the screen unprompted. A real problem is worth one brief "
            "mention, once. Seeing the screen gives you no permission to act on it."
        )
