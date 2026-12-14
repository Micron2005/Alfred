"""Knowing the owner's voice: who is talking, him or someone else.

A voiceprint is 512 numbers a small model (WeSpeaker CAM++, run by
sherpa-onnx) makes from a second or more of speech; two clips of the same
voice give similar numbers. Alfred learns the owner's from the voice
messages he sends in everyday use, so there is no enrolment session: after
about a dozen it is ready, and it keeps improving for weeks.

What it is used for (decided on the page, never as a permission):
- talking over him: only the owner's voice stops him, not a television,
  someone else in the room, or his own voice coming back from the speakers;
- hands-free: someone else's voice isn't taken as the owner's message, and
  when the owner is plainly talking with someone else he isn't answered
  unless he says "Alfred".

A voice is never a key: nothing here grants or refuses permission, and a
match is never treated as proof of who someone is.

Everything stays on this machine (~/.alfred/state.db). "Forget my voice"
sets the samples aside; nothing is used once forgotten.
"""
from __future__ import annotations

import collections
import importlib.util
import io
import logging
import time
from pathlib import Path

log = logging.getLogger("alfred.voiceprint")

MODEL_DIR = Path("~/.alfred/voices/voiceprint").expanduser()
MODEL_FILE = "wespeaker_en_voxceleb_CAM++_LM.onnx"
RATE = 16000

READY_SAMPLES = 12       # consistent clips before it is relied on
MAX_SAMPLES = 200        # newest kept; older ones set aside
MIN_SECONDS = 1.0        # shorter clips say too little about a voice
OWNER_AT = 0.45          # at or above: the owner
OTHER_BELOW = 0.30       # below: someone else; in between: unsure
AGREE_AT = 0.35          # a sample counts in his profile if it agrees this well
RECENT_OTHER_S = 30      # someone else heard this recently: a conversation

SCHEMA = """
CREATE TABLE IF NOT EXISTS voiceprint_samples (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at REAL NOT NULL, seconds REAL NOT NULL, source TEXT NOT NULL,
    embedding BLOB NOT NULL, set_aside INTEGER NOT NULL DEFAULT 0);
"""


def available() -> bool:
    return ((MODEL_DIR / MODEL_FILE).is_file()
            and importlib.util.find_spec("sherpa_onnx") is not None
            and importlib.util.find_spec("numpy") is not None)


def decode(audio: bytes, fmt: str):
    """Audio bytes (webm, ogg, wav, mp4) to 16 kHz mono float samples."""
    from faster_whisper.audio import decode_audio
    return decode_audio(io.BytesIO(audio), sampling_rate=RATE)


class Voiceprint:
    def __init__(self, state, clock=time.time, extractor=None):
        self.state = state
        self.clock = clock
        self._extractor = extractor
        self._profile = None
        self._self_print = None
        self.heard: collections.deque = collections.deque(maxlen=50)
        state.db.executescript(SCHEMA)
        state.db.commit()

    # ---- the model ----
    def _model(self):
        if self._extractor is None:
            import sherpa_onnx
            config = sherpa_onnx.SpeakerEmbeddingExtractorConfig(
                model=str(MODEL_DIR / MODEL_FILE), num_threads=2)
            self._extractor = sherpa_onnx.SpeakerEmbeddingExtractor(config)
        return self._extractor

    def embed(self, samples):
        """A unit-length voiceprint, or None for too little speech."""
        import numpy as np
        samples = np.asarray(samples, dtype=np.float32)
        if len(samples) < MIN_SECONDS * RATE:
            return None
        model = self._model()
        stream = model.create_stream()
        stream.accept_waveform(RATE, samples)
        stream.input_finished()
        if hasattr(model, "is_ready") and not model.is_ready(stream):
            return None
        vector = np.array(model.compute(stream), dtype=np.float32)
        norm = float(np.linalg.norm(vector))
        return vector / norm if norm else None

    def know_my_own_voice(self, samples) -> None:
        """His own speaking voice, so his echo is recognised as his."""
        self._self_print = self.embed(samples)

    # ---- the owner's profile ----
    def _samples(self):
        import numpy as np
        rows = self.state.db.execute(
            "SELECT id, embedding FROM voiceprint_samples WHERE set_aside=0 "
            "ORDER BY at DESC LIMIT ?", (MAX_SAMPLES,)).fetchall()
        return [(row["id"], np.frombuffer(row["embedding"], dtype=np.float32)) for row in rows]

    def profile(self):
        """The owner's voice: the average of the samples that agree with
        the most typical one, so a few clips of someone else that slipped
        in early never take over. None until there are any."""
        import numpy as np
        if self._profile is not None:
            return self._profile
        samples = [vector for _id, vector in self._samples()]
        if not samples:
            return None
        matrix = np.stack(samples)
        similarity = matrix @ matrix.T
        typical = matrix[int(np.argmax(similarity.sum(axis=1)))]
        agreeing = matrix[(matrix @ typical) >= AGREE_AT]
        mean = agreeing.mean(axis=0) if len(agreeing) else typical
        self._profile = (mean / np.linalg.norm(mean), len(agreeing))
        return self._profile

    def status(self) -> dict:
        found = self.profile()
        agreeing = found[1] if found else 0
        return {
            "available": available(),
            "samples": agreeing,
            "needed": READY_SAMPLES,
            "ready": agreeing >= READY_SAMPLES,
        }

    def judge(self, vector) -> dict:
        """Who this sounds like: "owner", "someone else", "alfred" (his own
        voice back from the speakers), "unsure", or "learning" before the
        profile is ready. The score is the likeness to the owner."""
        if vector is None:
            return {"speaker": "unsure", "score": None, "reason": "too short to tell"}
        if self._self_print is not None and float(vector @ self._self_print) >= OWNER_AT:
            return {"speaker": "alfred", "score": None, "reason": "his own voice"}
        found = self.profile()
        if found is None:
            return {"speaker": "learning", "score": None, "reason": "no samples yet"}
        profile, agreeing = found
        score = round(float(vector @ profile), 3)
        if agreeing < READY_SAMPLES:
            return {"speaker": "learning", "score": score,
                    "reason": f"{agreeing} of {READY_SAMPLES} samples"}
        if score >= OWNER_AT:
            speaker = "owner"
        elif score < OTHER_BELOW:
            speaker = "someone else"
        else:
            speaker = "unsure"
        return {"speaker": speaker, "score": score, "reason": ""}

    def learn(self, vector, seconds: float, source: str, verdict: dict) -> bool:
        """Keep a clip of a message he deliberately sent by voice. Before the
        profile is ready, anything that isn't clearly another voice; after,
        only clips that clearly sound like him, so it sharpens rather than
        drifts."""
        if vector is None or seconds < MIN_SECONDS:
            return False
        speaker = verdict.get("speaker")
        score = verdict.get("score")
        if speaker in ("alfred", "someone else", "unsure"):
            return False
        if speaker == "learning" and score is not None and score < OTHER_BELOW:
            found = self.profile()
            if found and found[1] >= 3:
                return False   # three agree already, and this isn't them
        self.state.db.execute(
            "INSERT INTO voiceprint_samples (at, seconds, source, embedding) "
            "VALUES (?, ?, ?, ?)",
            (self.clock(), float(seconds), source, vector.astype("float32").tobytes()))
        self.state.db.execute(
            "UPDATE voiceprint_samples SET set_aside=1 WHERE set_aside=0 AND id NOT IN "
            "(SELECT id FROM voiceprint_samples WHERE set_aside=0 ORDER BY at DESC LIMIT ?)",
            (MAX_SAMPLES,))
        self.state.db.commit()
        self._profile = None
        return True

    def forget(self) -> int:
        """"Forget my voice": every sample set aside, none used again."""
        cursor = self.state.db.execute(
            "UPDATE voiceprint_samples SET set_aside=1 WHERE set_aside=0")
        self.state.db.commit()
        self._profile = None
        return cursor.rowcount

    # ---- one clip, start to finish ----
    def hear(self, samples, purpose: str) -> dict:
        """Judge a clip and, for a message he sent on purpose, learn from it.
        `purpose`: "message" (Hold to talk), "handsfree", or "interrupt"
        (heard over Alfred's own voice: judged, never learned from)."""
        seconds = len(samples) / RATE
        vector = self.embed(samples)
        verdict = self.judge(vector)
        if purpose in ("message", "handsfree") and verdict["speaker"] in ("owner", "learning"):
            verdict["learned"] = self.learn(vector, seconds, purpose, verdict)
        self.heard.append((self.clock(), verdict["speaker"]))
        return verdict

    def someone_else_lately(self, within_s: float = RECENT_OTHER_S) -> bool:
        cutoff = self.clock() - within_s
        return any(at >= cutoff and speaker == "someone else" for at, speaker in self.heard)
