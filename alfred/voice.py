"""Alfred's ears and mouth. Desktop only, like everything user-facing.

Fully local by design:

    ears  — faster-whisper (OpenAI Whisper, CT2 runtime). CPU int8 is fast
            enough that the GPU stays free for Alfred's own model.
    mouth — Piper TTS via its CLI. CPU, near-instant, and the en_GB voices
            suit him. The CLI is used instead of the Python API because the
            API surface has changed between piper-tts releases and the CLI
            has not.

Push-to-talk, not a wake word. Wake words are the flakiest part of every
home assistant; a butler who occasionally answers the television is worse
than one you summon deliberately. Recording stops on trailing silence.
"""

from __future__ import annotations

import asyncio
import importlib.util
import logging
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import TYPE_CHECKING

from alfred.speech_text import speakable

if TYPE_CHECKING:
    import numpy as np

log = logging.getLogger("alfred.voice")

SAMPLE_RATE = 16000  # what whisper expects
FRAME_MS = 30
DEFAULT_VOICE = "en_GB-alan-medium"

# Whisper's first guess mishears words it rarely meets ("on shape", "pie",
# "Creoleity"). Weighing five guesses and priming it with the words the
# owner actually uses fixed every one of those in a test on the Zenbook, at
# no extra time. Add names here as they come up.
BEAM_SIZE = 5
VOCABULARY = (
    "Alfred, Zenbook, Onshape, FreeCAD, Creality, K1 Max, PETG, Pi, projector, "
    "workshop, CAD, STL, slicing, bracket, YouTube, Devin, Claude, Vultrix, MicronOS."
)


_EXTRA_WORDS: list[str] = []


def set_hearing_words(words) -> None:
    """Words the owner approved from Alfred's nightly review, on top of the
    built-in ones."""
    _EXTRA_WORDS[:] = [str(w) for w in (words or []) if str(w).strip()][-40:]


def whisper_options() -> dict:
    """How Alfred asks Whisper to listen: English, five guesses, his words."""
    vocabulary = VOCABULARY
    if _EXTRA_WORDS:
        vocabulary = VOCABULARY.rstrip(".") + ", " + ", ".join(_EXTRA_WORDS) + "."
    return {"language": "en", "beam_size": BEAM_SIZE, "vad_filter": True,
            "initial_prompt": vocabulary}


def piper_command() -> list[str] | None:
    """How to run Piper: its CLI when it is on PATH, otherwise through this
    Python (a `pip install --user` puts the CLI in a Scripts folder that is
    often not on PATH on Windows). None when piper-tts is not installed."""
    if shutil.which("piper"):
        return ["piper"]
    if importlib.util.find_spec("piper") is not None:
        return [sys.executable, "-m", "piper"]
    return None


# ---------------------------------------------------------------------------
# Listening
# ---------------------------------------------------------------------------

class Ears:
    def __init__(
        self,
        model_size: str = "base.en",
        silence_after_s: float = 1.2,
        max_utterance_s: float = 30.0,
        energy_floor: float = 0.006,
    ) -> None:
        self.silence_after_s = silence_after_s
        self.max_utterance_s = max_utterance_s
        self.energy_floor = energy_floor
        self._model = None
        self._model_size = model_size

    def _load(self):
        if self._model is None:
            from faster_whisper import WhisperModel  # deferred: slow import

            log.info("loading whisper %s (first run downloads it)", self._model_size)
            # int8 on CPU on purpose — the GPU belongs to Alfred's own model.
            self._model = WhisperModel(self._model_size, device="cpu", compute_type="int8")
        return self._model

    def record(self) -> np.ndarray | None:
        """Record one utterance: start immediately, stop on trailing silence.

        Returns float32 mono at 16kHz, or None if nothing was said.
        """
        import numpy as np
        import sounddevice as sd

        frame_len = int(SAMPLE_RATE * FRAME_MS / 1000)
        frames: list[np.ndarray] = []
        started_speaking = False
        silent_for = 0.0
        began = time.time()

        with sd.InputStream(
            samplerate=SAMPLE_RATE, channels=1, dtype="float32", blocksize=frame_len
        ) as stream:
            while True:
                frame, _ = stream.read(frame_len)
                frame = frame.reshape(-1)
                frames.append(frame)
                loud = float(np.sqrt(np.mean(frame**2))) > self.energy_floor

                if loud:
                    started_speaking = True
                    silent_for = 0.0
                elif started_speaking:
                    silent_for += FRAME_MS / 1000
                    if silent_for >= self.silence_after_s:
                        break

                elapsed = time.time() - began
                if elapsed > self.max_utterance_s:
                    break
                if not started_speaking and elapsed > 6.0:
                    return None  # opened the mic and said nothing

        audio = np.concatenate(frames)
        # Trim the trailing silence so whisper is not asked to transcribe it.
        keep = len(audio) - int(self.silence_after_s * SAMPLE_RATE * 0.8)
        return audio[: max(keep, frame_len)]

    def transcribe(self, audio: np.ndarray) -> str:
        model = self._load()
        segments, _info = model.transcribe(audio, **whisper_options())
        return " ".join(s.text.strip() for s in segments).strip()


# ---------------------------------------------------------------------------
# Speaking
# ---------------------------------------------------------------------------

def _find_player() -> list[str] | None:
    if shutil.which("aplay"):
        return ["aplay", "-q"]
    if shutil.which("paplay"):
        return ["paplay"]
    if shutil.which("ffplay"):
        return ["ffplay", "-nodisp", "-autoexit", "-loglevel", "quiet"]
    return None


class Mouth:
    def __init__(self, voice: str = DEFAULT_VOICE, data_dir: str | None = None) -> None:
        self.voice = voice
        self.data_dir = Path(data_dir or "~/.alfred/voices").expanduser()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self._player = _find_player()
        self._ready = False

    def _ensure_voice(self) -> None:
        """Download the voice model once. ~60MB, then permanent."""
        if self._ready:
            return
        if not any(self.data_dir.glob(f"{self.voice}*.onnx")):
            log.info("downloading piper voice %s (one time)", self.voice)
            subprocess.run(
                [sys.executable, "-m", "piper.download_voices",
                 "--data-dir", str(self.data_dir), self.voice],
                check=True, capture_output=True,
            )
        self._ready = True

    def say(self, text: str) -> None:
        text = speakable(text)
        if not text:
            return
        if self._player is None:
            log.warning("no audio player found (install alsa-utils); staying silent")
            return
        self._ensure_voice()
        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp:
            wav = tmp.name
        try:
            command = piper_command()
            if command is None:
                raise FileNotFoundError("piper")
            subprocess.run(
                command + ["--data-dir", str(self.data_dir),
                           "--model", self.voice, "--output_file", wav],
                input=text.encode(), check=True, capture_output=True,
            )
            subprocess.run(self._player + [wav], check=False)
        except FileNotFoundError:
            log.warning("piper not on PATH; pip install piper-tts")
        except subprocess.CalledProcessError as exc:
            log.warning("piper failed: %s", exc.stderr.decode(errors="replace")[:200])
        finally:
            Path(wav).unlink(missing_ok=True)


# ---------------------------------------------------------------------------

async def say_async(mouth: Mouth, text: str) -> None:
    """Playback off the event loop, so the supervisor keeps ticking while
    Alfred talks."""
    await asyncio.to_thread(mouth.say, text)


# ---------------------------------------------------------------------------
# Module-level helpers for the shell server: speak text to wav bytes, and
# transcribe an uploaded audio file. Lazy singletons; honest errors when the
# libraries are not installed.
# ---------------------------------------------------------------------------

_EARS_MODEL = None

def transcribe_file(path: str, model_size: str = "base.en") -> str:
    """Transcribe any audio file (webm/ogg/wav — decoded by faster-whisper).
    Raises ImportError when faster-whisper is absent."""
    global _EARS_MODEL
    from faster_whisper import WhisperModel

    if _EARS_MODEL is None:
        _EARS_MODEL = WhisperModel(model_size, device="cpu", compute_type="int8")
    segments, _info = _EARS_MODEL.transcribe(str(path), **whisper_options())
    return " ".join(seg.text.strip() for seg in segments).strip()


# Kokoro: a smoother, more natural voice than Piper, still local. On the
# Zenbook's processor it makes speech about 3.5x faster than it plays and a
# first sentence in about 0.7 s. Used when kokoro-onnx and its model files
# (~/.alfred/voices/kokoro) are present; Piper otherwise.
KOKORO_DIR = Path("~/.alfred/voices/kokoro").expanduser()
KOKORO_MODEL = "kokoro-v1.0.onnx"
KOKORO_VOICES = "voices-v1.0.bin"
KOKORO_VOICE = "bm_george"
_kokoro = None
_kokoro_lock = None


def set_speaking_voice(settings: dict | None) -> None:
    """[voice] kokoro_voice = "bm_george" | "bm_lewis" | "bm_daniel" | "bm_fable"."""
    global KOKORO_VOICE
    chosen = str((settings or {}).get("kokoro_voice") or "").strip()
    if chosen:
        KOKORO_VOICE = chosen


def kokoro_ready() -> bool:
    return ((KOKORO_DIR / KOKORO_MODEL).is_file() and (KOKORO_DIR / KOKORO_VOICES).is_file()
            and importlib.util.find_spec("kokoro_onnx") is not None)


def _kokoro_wav(text: str) -> bytes:
    import io
    import threading
    import wave

    import numpy as np
    global _kokoro, _kokoro_lock
    if _kokoro_lock is None:
        _kokoro_lock = threading.Lock()
    with _kokoro_lock:
        if _kokoro is None:
            from kokoro_onnx import Kokoro
            _kokoro = Kokoro(str(KOKORO_DIR / KOKORO_MODEL), str(KOKORO_DIR / KOKORO_VOICES))
        samples, rate = _kokoro.create(text, voice=KOKORO_VOICE, speed=1.0, lang="en-gb")
    pcm = (np.clip(samples, -1, 1) * 32767).astype("<i2")
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(rate)
        out.writeframes(pcm.tobytes())
    return buffer.getvalue()


def synth_wav(text: str, voice: str = DEFAULT_VOICE) -> bytes:
    """Text to wav bytes: Kokoro when it's installed, else Piper. Raises
    RuntimeError when neither is available."""
    spoken = speakable(text)
    if kokoro_ready():
        try:
            return _kokoro_wav(spoken)
        except Exception as exc:          # fall back to Piper rather than go silent
            log.warning("kokoro failed, using piper: %s", exc)
    command = piper_command()
    if command is None:
        raise RuntimeError("piper not installed (pip install piper-tts)")
    data_dir = Path("~/.alfred/voices").expanduser()
    data_dir.mkdir(parents=True, exist_ok=True)
    if not any(data_dir.glob(f"{voice}*.onnx")):
        subprocess.run(
            [sys.executable, "-m", "piper.download_voices", "--data-dir", str(data_dir), voice],
            check=True, capture_output=True,
        )
    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp:
        wav = tmp.name
    try:
        subprocess.run(
            command + ["--data-dir", str(data_dir), "--model", voice, "--output_file", wav],
            input=speakable(text).encode(), check=True, capture_output=True,
        )
        return Path(wav).read_bytes()
    finally:
        Path(wav).unlink(missing_ok=True)
