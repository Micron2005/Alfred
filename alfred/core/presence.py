"""Local face recognition for greeting the owner, never for access control."""

from __future__ import annotations

import hashlib
import os
import re
import tempfile
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from alfred.core.state import State

MODEL_FILES = {
    "face_detection_yunet_2023mar.onnx": (
        "https://github.com/opencv/opencv_zoo/raw/main/models/"
        "face_detection_yunet/face_detection_yunet_2023mar.onnx",
        "8f2383e4dd3cfbb4553ea8718107fc0423210dc964f9f4280604804ed2552fa4",
    ),
    "face_recognition_sface_2021dec.onnx": (
        "https://github.com/opencv/opencv_zoo/raw/main/models/"
        "face_recognition_sface/face_recognition_sface_2021dec.onnx",
        "0ba9fbfa01b5270c96627c4ef784da859931e02f04419c829e83484087c34e79",
    ),
}

_LEARN = re.compile(
    r"^(?:alfred[,:]?\s*)?(?:please\s+)?"
    r"(?:learn my face|remember my face|learn what i look like)"
    r"(?:\s*(?:,\s*|\s+)please)?[.!?]*$",
    re.IGNORECASE,
)
_FORGET = re.compile(
    r"^(?:alfred[,:]?\s*)?(?:please\s+)?forget my face"
    r"(?:\s*(?:,\s*|\s+)please)?[.!?]*$",
    re.IGNORECASE,
)
_CAMERA_ON = re.compile(
    r"^(?:alfred[,:]?\s*)?(?:please\s+)?"
    r"(?:camera on|turn on the camera|look at me)"
    r"(?:\s*(?:,\s*|\s+)please)?[.!?]*$",
    re.IGNORECASE,
)
_CAMERA_OFF = re.compile(
    r"^(?:alfred[,:]?\s*)?(?:please\s+)?"
    r"(?:camera off|turn off the camera|stop looking at me|don't look at me)"
    r"(?:\s*(?:,\s*|\s+)please)?[.!?]*$",
    re.IGNORECASE,
)


@dataclass(slots=True)
class Face:
    score: float
    feature: Any
    box: tuple[float, float, float, float]


class OpenCVFaceEngine:
    def __init__(self, model_dir: str | Path = "~/.alfred/models") -> None:
        self.model_dir = Path(model_dir).expanduser()
        self._cv2 = None
        self._np = None
        self._error: str | None = None
        self._models_ready: bool | None = None
        self._detector = None
        self._recognizer = None
        try:
            import cv2
            import numpy as np
        except (ImportError, OSError):
            self._error = "pip install opencv-python-headless"
        else:
            self._cv2 = cv2
            self._np = np

    @property
    def available(self) -> bool:
        return self._cv2 is not None

    @property
    def models_ready(self) -> bool:
        if self._models_ready is None:
            self._models_ready = all(
                (self.model_dir / name).is_file()
                and self._sha256(self.model_dir / name) == expected
                for name, (_, expected) in MODEL_FILES.items()
            )
        return self._models_ready

    @property
    def hint(self) -> str:
        if not self.available:
            return "pip install opencv-python-headless"
        if self._error:
            return self._error
        if not self.models_ready:
            names = " and ".join(MODEL_FILES)
            return (
                f"Put {names} in {self.model_dir}; Alfred will download them "
                "when online."
            )
        return ""

    @staticmethod
    def _sha256(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as model:
            for chunk in iter(lambda: model.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()

    def _manual_hint(self) -> str:
        names = " and ".join(MODEL_FILES)
        return f"Put {names} in {self.model_dir}."

    def _download(self, name: str, url: str, expected: str, dest: Path) -> None:
        request = urllib.request.Request(
            url, headers={"User-Agent": "Alfred face-presence"}
        )
        temporary: Path | None = None
        try:
            digest = hashlib.sha256()
            with urllib.request.urlopen(request, timeout=60) as response:
                with tempfile.NamedTemporaryFile(
                    mode="wb", prefix=f".{name}.", suffix=".part",
                    dir=self.model_dir, delete=False,
                ) as output:
                    temporary = Path(output.name)
                    while chunk := response.read(1024 * 1024):
                        output.write(chunk)
                        digest.update(chunk)
                    output.flush()
                    os.fsync(output.fileno())
            if digest.hexdigest() != expected:
                raise RuntimeError(f"SHA-256 verification failed for {name}")
            os.replace(temporary, dest)
            temporary = None
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def _ensure_models(self) -> None:
        if self._detector is not None and self._recognizer is not None:
            return
        if not self.available:
            raise RuntimeError(self.hint)

        self.model_dir.mkdir(parents=True, exist_ok=True)
        paths: dict[str, Path] = {}
        for name, (url, expected) in MODEL_FILES.items():
            path = self.model_dir / name
            if path.is_file():
                actual = self._sha256(path)
                if actual != expected:
                    self._error = (
                        f"SHA-256 verification failed for {path}. "
                        f"{self._manual_hint()}"
                    )
                    raise RuntimeError(self._error)
            else:
                try:
                    self._download(name, url, expected, path)
                except Exception as exc:
                    self._error = f"Could not download {name}: {exc}. {self._manual_hint()}"
                    raise RuntimeError(self._error) from exc
            paths[name] = path

        try:
            self._detector = self._cv2.FaceDetectorYN.create(
                str(paths["face_detection_yunet_2023mar.onnx"]),
                "",
                (320, 320),
                0.5,
                0.3,
                5000,
            )
            self._recognizer = self._cv2.FaceRecognizerSF.create(
                str(paths["face_recognition_sface_2021dec.onnx"]), ""
            )
        except Exception as exc:
            self._error = f"Could not load face models: {exc}. {self._manual_hint()}"
            raise RuntimeError(self._error) from exc
        self._models_ready = True
        self._error = None

    @staticmethod
    def jpeg_dimensions(jpeg: bytes) -> tuple[int, int]:
        if not jpeg.startswith(b"\xff\xd8"):
            raise ValueError("Not a JPEG frame")

        offset = 2
        while offset < len(jpeg):
            if jpeg[offset] != 0xFF:
                raise ValueError("Malformed JPEG marker")
            while offset < len(jpeg) and jpeg[offset] == 0xFF:
                offset += 1
            if offset >= len(jpeg):
                break

            marker = jpeg[offset]
            offset += 1
            if marker in {0xD8, 0x01, *range(0xD0, 0xD8)}:
                continue
            if marker in {0xD9, 0xDA}:
                break
            if offset + 2 > len(jpeg):
                raise ValueError("Truncated JPEG segment")

            segment_length = int.from_bytes(jpeg[offset:offset + 2], "big")
            if segment_length < 2 or offset + segment_length > len(jpeg):
                raise ValueError("Malformed JPEG segment length")
            if marker in {0xC0, 0xC1, 0xC2}:
                if segment_length < 8:
                    raise ValueError("Truncated JPEG frame header")
                height = int.from_bytes(jpeg[offset + 3:offset + 5], "big")
                width = int.from_bytes(jpeg[offset + 5:offset + 7], "big")
                if width == 0 or height == 0:
                    raise ValueError("Invalid JPEG dimensions")
                return width, height
            offset += segment_length

        raise ValueError("JPEG frame has no supported SOF marker")

    def analyze(self, jpeg: bytes) -> list[Face]:
        try:
            width, height = self.jpeg_dimensions(jpeg)
        except ValueError:
            return []
        if (
            width > 8192
            or height > 8192
            or width * height > 4096 * 4096
        ):
            return []
        if not self.available:
            raise RuntimeError(self.hint)
        self._ensure_models()
        image = self._cv2.imdecode(
            self._np.frombuffer(jpeg, dtype=self._np.uint8),
            self._cv2.IMREAD_COLOR,
        )
        if image is None:
            return []

        original_width = image.shape[1]
        if original_width > 640:
            scale = 640.0 / original_width
            width = 640
            height = max(1, round(image.shape[0] * scale))
            image = self._cv2.resize(
                image, (width, height), interpolation=self._cv2.INTER_AREA
            )
        else:
            scale = 1.0

        self._detector.setInputSize((image.shape[1], image.shape[0]))
        _, detections = self._detector.detect(image)
        if detections is None:
            return []

        found = []
        for detection in detections:
            aligned = self._recognizer.alignCrop(image, detection)
            feature = self._recognizer.feature(aligned)
            box = tuple(float(value) / scale for value in detection[:4])
            found.append(Face(
                score=float(detection[-1]),
                feature=self._np.asarray(feature, dtype=self._np.float32).reshape(-1),
                box=box,
            ))
        return found


class Presence:
    def __init__(self, cfg: dict, state: State, engine=None,
                 clock=time.time) -> None:
        opts = cfg.get("presence", {})
        self.state = state
        self.enabled = bool(opts.get("enabled", True))
        self.match_threshold = float(opts.get("match_threshold", 0.363))
        self.away_s = max(0.0, float(opts.get("away_s", 300)))
        self.gone_s = max(0.0, float(opts.get("gone_s", 45)))
        self.enroll_samples = max(1, int(opts.get("enroll_samples", 8)))
        # How old the latest camera frame may be before Alfred must say he
        # can't see right now instead of describing the owner.
        self.fresh_frame_s = max(0.5, float(opts.get("fresh_frame_s", 3)))
        self.model_dir = Path(
            opts.get("model_dir", "~/.alfred/models")
        ).expanduser()
        self.engine = engine if engine is not None else OpenCVFaceEngine(self.model_dir)
        self.clock = clock
        self.camera = state.setting("camera", "off") == "on"
        self.owner_here = False
        self._owner_since: float | None = None
        self._last_seen: float | None = None
        self._consecutive_owner = 0
        self._arrival_previous_seen: float | None = None
        self._unknown_in_view = 0
        self._unknown_at: float | None = None
        self._enrollment: dict[str, Any] | None = None
        self._pending_enroll_result: dict | None = None
        self._pending_enroll_client: str | None = None
        self._pending_enroll_client_bound = False
        self._enroll_timed_out = False
        self._last_hint = ""
        self._np = None
        # The newest camera frame, kept in memory only (never written to
        # disk) so a question about the owner is answered from what the
        # camera really shows, with evidence.
        self._frame: bytes | None = None
        self._frame_at: float | None = None
        self._frame_info: dict | None = None

    @property
    def available(self) -> bool:
        return bool(getattr(self.engine, "available", True))

    @property
    def models_ready(self) -> bool:
        return bool(getattr(self.engine, "models_ready", False))

    @property
    def hint(self) -> str:
        return self._last_hint or str(getattr(self.engine, "hint", "") or "")

    @property
    def can_observe(self) -> bool:
        return self.enabled and self.camera and self.available

    def _numpy(self):
        if self._np is None:
            import numpy as np
            self._np = np
        return self._np

    def _normalise(self, feature):
        np = self._numpy()
        vector = np.asarray(feature, dtype=np.float32).reshape(-1)
        norm = float(np.linalg.norm(vector))
        if not norm or not np.isfinite(norm) or not np.all(np.isfinite(vector)):
            return None
        return (vector / norm).astype(np.float32)

    def _stored_features(self) -> list:
        np = self._numpy()
        result = []
        for blob in self.state.face_embeddings("owner"):
            try:
                feature = np.frombuffer(blob, dtype=np.float32)
                normalized = self._normalise(feature)
            except (TypeError, ValueError):
                continue
            if normalized is not None:
                result.append(normalized)
        return result

    def _reset_presence(self, *, keep_last_seen: bool = False) -> None:
        self.owner_here = False
        self._owner_since = None
        if not keep_last_seen:
            self._last_seen = None
        self._consecutive_owner = 0
        self._arrival_previous_seen = None
        self._unknown_in_view = 0
        self._unknown_at = None

    def set_camera(self, value: bool) -> None:
        self.camera = bool(value)
        self.state.set_setting("camera", "on" if self.camera else "off")
        if not self.camera:
            self._reset_presence(keep_last_seen=True)
            self.cancel_enroll()
            self.drop_frame()

    # ---- the latest frame, for proof of sight ---------------------------

    def remember_frame(self, jpeg: bytes, result: dict) -> None:
        """Keep the newest analysed frame (in memory only) with what the
        face models found in it."""
        if not self.can_observe:
            return
        self._frame = jpeg
        self._frame_at = time.monotonic()
        self._frame_info = {
            "faces": int(result.get("faces") or 0),
            "owner": bool(result.get("owner")),
            "owner_score": result.get("owner_score"),
            "enrolled": bool(self.state.face_embeddings("owner")),
        }

    def drop_frame(self) -> None:
        self._frame = None
        self._frame_at = None
        self._frame_info = None

    def latest_frame(self) -> tuple[bytes, float, dict] | None:
        """The newest frame, its age in seconds and what the face models
        found, or None when there is no frame fresher than fresh_frame_s."""
        if not self.can_observe or self._frame is None or self._frame_at is None:
            return None
        age = time.monotonic() - self._frame_at
        if age > self.fresh_frame_s:
            return None
        return self._frame, age, dict(self._frame_info or {})

    def frame_age_s(self) -> float | None:
        if self._frame_at is None:
            return None
        return time.monotonic() - self._frame_at

    def start_enroll(self, client: str | None = None) -> None:
        self._pending_enroll_result = None
        self._pending_enroll_client = None
        self._pending_enroll_client_bound = False
        self._enroll_timed_out = False
        self._enrollment = {
            "started": self.clock(), "features": [],
            "client": client, "client_bound": client is not None,
        }

    def cancel_enroll(self) -> None:
        self._enrollment = None

    def forget(self) -> int:
        deleted = self.state.forget_faces("owner")
        self.cancel_enroll()
        self._reset_presence()
        return deleted

    def analyze(self, jpeg: bytes) -> list[Face]:
        return self.engine.analyze(jpeg)

    def observe(self, jpeg: bytes, last_message_at: float | None = None) -> dict:
        if not self.can_observe:
            return {"camera": False}
        try:
            faces = self.analyze(jpeg)
        except Exception:
            self.analysis_failed()
            return {"camera": False}
        self.analysis_succeeded()
        return self.observe_faces(faces, last_message_at=last_message_at)

    def analysis_failed(self) -> None:
        self._last_hint = str(getattr(self.engine, "hint", "") or "")

    def analysis_succeeded(self) -> None:
        self._last_hint = ""

    def _expire(self, now: float) -> None:
        if (self.owner_here and self._last_seen is not None
                and now - self._last_seen >= self.gone_s):
            self.owner_here = False
            self._owner_since = None
            self._consecutive_owner = 0
            self._arrival_previous_seen = None
        if (self._unknown_in_view and self._unknown_at is not None
                and now - self._unknown_at >= self.gone_s):
            self._unknown_in_view = 0
            self._unknown_at = None

    def _expire_enrollment(self, now: float) -> dict | None:
        if (self._enrollment
                and now - self._enrollment["started"] >= 60):
            progress = {
                "active": False,
                "have": len(self._enrollment["features"]),
                "need": self.enroll_samples,
                "reason": "timed out",
            }
            self._pending_enroll_client = self._enrollment["client"]
            self._pending_enroll_client_bound = self._enrollment["client_bound"]
            self.cancel_enroll()
            self._pending_enroll_result = progress
            self._enroll_timed_out = True
            return progress
        return None

    def _enroll(self, faces: list[Face], result: dict,
                client: str | None) -> None:
        if not self._enrollment:
            return
        if not self._enrollment["client_bound"]:
            if len(faces) == 1:
                self._enrollment["client"] = client
                self._enrollment["client_bound"] = True
        elif self._enrollment["client"] != client:
            result["enroll"] = {
                "active": True,
                "have": len(self._enrollment["features"]),
                "need": self.enroll_samples,
                "reason": "another camera",
            }
            return

        reason = None
        feature = None
        if not faces:
            reason = "no face"
        elif len(faces) > 1:
            reason = "more than one face"
        elif not faces[0].score >= 0.9:
            reason = "face not clear enough"
        else:
            feature = self._normalise(faces[0].feature)
            if feature is None:
                reason = "face data unavailable"

        if feature is not None:
            self._enrollment["features"].append(feature)
        features = self._enrollment["features"]
        if len(features) >= self.enroll_samples:
            self.state.replace_faces(
                "owner",
                [embedding.tobytes()
                 for embedding in features[:self.enroll_samples]],
            )
            self.cancel_enroll()
            result["enrolled"] = True
            return

        progress = {
            "active": True,
            "have": len(features),
            "need": self.enroll_samples,
        }
        if reason:
            progress["reason"] = reason
        result["enroll"] = progress

    def _recent_message(self, last_message_at: float | None, now: float) -> bool:
        return (
            last_message_at is not None
            and now - last_message_at < self.away_s
        )

    def observe_faces(self, faces: list[Face], *,
                      last_message_at: float | None = None,
                      client: str | None = None) -> dict:
        if not self.can_observe:
            return {"camera": False}

        now = self.clock()
        self._expire(now)
        self._expire_enrollment(now)
        pending_enrollment = self._pending_enroll_result
        stored = self._stored_features()
        owner_flags = []
        similarities = []
        for face in faces:
            feature = self._normalise(face.feature)
            scores = []
            if feature is not None:
                for known in stored:
                    if feature.shape == known.shape:
                        scores.append(float(self._numpy().dot(feature, known)))
            score = max(scores) if scores else None
            similarities.append(score)
            owner_flags.append(score is not None and score >= self.match_threshold)

        owner = any(owner_flags)
        owner_score = max(
            (score for score in similarities if score is not None),
            default=None,
        )
        unknown = len(faces) - sum(owner_flags)
        if unknown:
            self._unknown_in_view = unknown
            self._unknown_at = now
        else:
            self._unknown_in_view = 0
            self._unknown_at = None

        result = {
            "faces": len(faces),
            "owner": owner,
            "owner_score": owner_score,
            "unknown": unknown,
        }
        if pending_enrollment is not None:
            if (not self._pending_enroll_client_bound
                    or client == self._pending_enroll_client):
                result["enroll"] = pending_enrollment
                self._pending_enroll_result = None
                self._pending_enroll_client = None
                self._pending_enroll_client_bound = False
        else:
            self._enroll(faces, result, client)

        if owner:
            if self.owner_here:
                self._last_seen = now
            else:
                if self._consecutive_owner == 0:
                    self._arrival_previous_seen = self._last_seen
                self._consecutive_owner += 1
                if self._consecutive_owner >= 2:
                    previous_seen = self._arrival_previous_seen
                    absent_s = (
                        None if previous_seen is None
                        else max(0, int(now - previous_seen))
                    )
                    should_greet = (
                        (previous_seen is None
                         or now - previous_seen >= self.away_s)
                        and not self._recent_message(last_message_at, now)
                    )
                    self.owner_here = True
                    self._owner_since = now
                    self._last_seen = now
                    self._consecutive_owner = 0
                    self._arrival_previous_seen = None
                    if should_greet:
                        result["greet"] = {"absent_s": absent_s}
        else:
            self._consecutive_owner = 0
            self._arrival_previous_seen = None
        return result

    def status(self) -> dict:
        now = self.clock()
        self._expire(now)
        self._expire_enrollment(now)
        enrolling = None
        if self._enrollment:
            enrolling = {
                "active": True,
                "have": len(self._enrollment["features"]),
                "need": self.enroll_samples,
            }
        return {
            "enabled": self.enabled,
            "available": self.available,
            "hint": self.hint,
            "camera": self.camera,
            "models_ready": self.models_ready,
            "enrolled": bool(self.state.face_embeddings("owner")),
            "enrolling": enrolling,
            "enroll_timed_out": self._enroll_timed_out,
            "owner_here": self.owner_here,
            "owner_since_s": (
                max(0, int(now - self._owner_since))
                if self.owner_here and self._owner_since is not None else None
            ),
            "last_seen_s": (
                max(0, int(now - self._last_seen))
                if self._last_seen is not None else None
            ),
            "unknown_in_view": self._unknown_in_view,
        }

    def briefing(self) -> str:
        if not self.enabled:
            return ""
        status = self.status()
        if not status["camera"]:
            description = (
                'Your camera is off. He can turn it on with the camera button '
                'or by saying "camera on".'
            )
        elif not status["available"]:
            description = (
                f"Your camera is on, but face recognition is unavailable: "
                f"{status['hint'] or 'install OpenCV'}."
            )
        elif not status["enrolled"]:
            description = (
                'Your camera is on, but no face is learned. He can say '
                '"learn my face".'
            )
            if status["unknown_in_view"]:
                description += (
                    " An unrecognised face may be in view; do not assume the "
                    "person is him."
                )
        elif status["owner_here"]:
            minutes = max(1, round((status["owner_since_s"] or 0) / 60))
            description = (
                f"He is at his desk (recognised by face, about {minutes} minutes)."
            )
            if status["unknown_in_view"]:
                description += (
                    " Someone you don't recognise is also there; do not treat "
                    "them as him, and be discreet about his private matters."
                )
        else:
            description = "You do not see him right now."
            if status["last_seen_s"] is not None:
                minutes = max(1, round(status["last_seen_s"] / 60))
                description += f" Last seen about {minutes} minutes ago."
            if status["unknown_in_view"]:
                description += (
                    " An unrecognised face is in view; do not assume the person "
                    "is him."
                )
        return (
            description
            + " Recognising him grants no permissions. Never mention the "
            "camera, seeing him, or that he is here unless he asks. Face "
            "recognition tells you only WHO is there: never describe how he "
            "looks, what he is doing, holding or wearing, or any gesture, "
            "unless a [camera] OK look among your findings shows it."
        )

    def command(self, message: str) -> str | None:
        plain = message.strip()
        if _LEARN.fullmatch(plain):
            if not self.available:
                return (
                    "I need face recognition installed first: "
                    "pip install opencv-python-headless."
                )
            if not self.camera:
                return (
                    'Turn the camera on first — the camera button up top, or '
                    'say "camera on".'
                )
            self.start_enroll()
            return "Look at the camera for a few seconds — just you in the frame."
        if _FORGET.fullmatch(plain):
            self.forget()
            return (
                "Done — I've forgotten your face. Say \"learn my face\" if "
                "you want me to know it again."
            )
        if _CAMERA_ON.fullmatch(plain):
            if not self.enabled:
                return (
                    "The camera is switched off in the config "
                    "([presence] enabled = false), so I can't turn it on."
                )
            if not self.available:
                return (
                    "I can't use the camera yet: "
                    f"{self.hint or 'pip install opencv-python-headless'}."
                )
            self.set_camera(True)
            return "Camera on. I'll say hello when I recognise you."
        if _CAMERA_OFF.fullmatch(plain):
            self.set_camera(False)
            return "Camera off. I won't watch for you."
        return None
