import asyncio
import base64
import json
import math
import sqlite3
import tempfile
import threading
import unittest
from contextlib import ExitStack
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from unittest.mock import AsyncMock, Mock, patch

import numpy as np

import run_server
from alfred.bus.local import LocalBus
from alfred.core.alfred import Alfred
from alfred.core.presence import Face, OpenCVFaceEngine, Presence
from alfred.core.state import State


class Clock:
    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class FakeEngine:
    available = True
    models_ready = True
    hint = ""

    def __init__(self, frames=None):
        self.frames = list(frames or [])
        self.calls = 0

    def analyze(self, jpeg):
        self.calls += 1
        return self.frames.pop(0) if self.frames else []


def feature(*values):
    return np.asarray(values, dtype=np.float32)


def face(values, score=0.99):
    return Face(score, feature(*values), (0.0, 0.0, 10.0, 10.0))


class JpegHeaderTests(unittest.TestCase):
    @staticmethod
    def jpeg_header(width, height):
        return (
            b"\xff\xd8\xff\xc0\x00\x08\x08"
            + height.to_bytes(2, "big")
            + width.to_bytes(2, "big")
            + b"\x01\xff\xd9"
        )

    def test_normal_jpeg_header_dimensions_are_accepted(self):
        self.assertEqual(
            OpenCVFaceEngine.jpeg_dimensions(self.jpeg_header(640, 480)),
            (640, 480),
        )

    def test_oversized_header_is_rejected_before_imdecode(self):
        engine = OpenCVFaceEngine.__new__(OpenCVFaceEngine)
        decoder = Mock()
        engine._cv2 = SimpleNamespace(imdecode=decoder)
        engine._np = None
        engine._detector = None
        engine._recognizer = None

        for width, height in ((8193, 1), (4096, 4097)):
            with self.subTest(width=width, height=height):
                self.assertEqual(
                    engine.analyze(self.jpeg_header(width, height)), [])

        decoder.assert_not_called()


class PresenceTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.temp_dir.name) / "state.db")
        self.state = State(self.db_path)
        self.clock = Clock()
        self.engine = FakeEngine()
        self.cfg = {
            "presence": {
                "enabled": True,
                "match_threshold": 0.363,
                "away_s": 300,
                "gone_s": 45,
                "enroll_samples": 2,
                "model_dir": self.temp_dir.name,
            }
        }
        self.presence = Presence(
            self.cfg, self.state, engine=self.engine, clock=self.clock)

    def tearDown(self):
        self.state.db.close()
        self.temp_dir.cleanup()

    def enroll_owner(self, vector=(1.0, 0.0)):
        self.state.add_face("owner", feature(*vector).tobytes())

    def matched_frame(self):
        return self.presence.observe_faces([face((1.0, 0.0))])

    def test_enrollment_filters_samples_replaces_and_survives_restart(self):
        self.enroll_owner((0.0, 1.0))
        self.presence.set_camera(True)
        self.presence.start_enroll()

        self.engine.frames = [
            [],
            [face((1.0, 0.0)), face((1.0, 0.0))],
            [face((1.0, 0.0), score=0.89)],
            [face((1.0, 0.0))],
            [face((0.8, 0.6))],
        ]
        no_face = self.presence.observe(b"frame")
        multiple = self.presence.observe(b"frame")
        low_score = self.presence.observe(b"frame")
        first = self.presence.observe(b"frame")
        completed = self.presence.observe(b"frame")

        self.assertEqual(no_face["enroll"]["reason"], "no face")
        self.assertEqual(multiple["enroll"]["reason"], "more than one face")
        self.assertEqual(low_score["enroll"]["reason"], "face not clear enough")
        self.assertEqual(first["enroll"]["have"], 1)
        self.assertTrue(completed["enrolled"])
        self.assertNotIn("enroll", completed)
        embeddings = self.state.face_embeddings("owner")
        self.assertEqual(len(embeddings), 2)
        self.assertTrue(all(
            np.frombuffer(blob, dtype=np.float32)[0] > 0.7
            for blob in embeddings
        ))

        restarted_state = State(self.db_path)
        try:
            restarted = Presence(
                self.cfg, restarted_state, engine=FakeEngine(), clock=self.clock)
            self.assertTrue(restarted.status()["enrolled"])
            self.assertEqual(len(restarted_state.face_embeddings("owner")), 2)
        finally:
            restarted_state.db.close()

    def test_enrollment_times_out_with_a_reason(self):
        self.presence.set_camera(True)
        self.presence.start_enroll()
        self.clock.advance(60)

        result = self.presence.observe_faces([])

        self.assertEqual(result["enroll"]["reason"], "timed out")
        self.assertFalse(result["enroll"]["active"])
        self.assertIsNone(self.presence.status()["enrolling"])

    def test_command_enrollment_waits_for_a_single_face_before_binding(self):
        self.presence.set_camera(True)
        self.presence.command("learn my face")

        empty = self.presence.observe_faces([], client="panel-b")
        self.assertEqual(empty["enroll"]["reason"], "no face")
        self.assertFalse(self.presence._enrollment["client_bound"])

        first = self.presence.observe_faces(
            [face((1.0, 0.0))], client="panel-a")
        other = self.presence.observe_faces(
            [face((0.0, 1.0))], client="panel-b")

        self.assertEqual(first["enroll"]["have"], 1)
        self.assertEqual(other["enroll"]["reason"], "another camera")
        self.assertEqual(other["enroll"]["have"], 1)

    def test_status_timeout_is_reported_on_the_next_observed_frame(self):
        self.presence.set_camera(True)
        self.presence.start_enroll()
        self.clock.advance(60)

        timed_out = self.presence.status()
        self.assertTrue(timed_out["enroll_timed_out"])
        self.assertIsNone(timed_out["enrolling"])

        result = self.presence.observe_faces([])
        self.assertEqual(result["enroll"]["reason"], "timed out")
        self.assertFalse(result["enroll"]["active"])
        self.assertTrue(self.presence.status()["enroll_timed_out"])

        self.presence.start_enroll()
        self.assertFalse(self.presence.status()["enroll_timed_out"])

    def test_status_timeout_is_delivered_only_to_the_bound_camera(self):
        self.presence.set_camera(True)
        self.presence.start_enroll(client="panel-a")
        self.clock.advance(60)
        self.assertTrue(self.presence.status()["enroll_timed_out"])

        other = self.presence.observe_faces([], client="panel-b")
        self.assertNotIn("enroll", other)

        bound = self.presence.observe_faces([], client="panel-a")
        self.assertEqual(bound["enroll"]["reason"], "timed out")
        self.assertFalse(bound["enroll"]["active"])

    def test_enrollment_uses_the_first_camera_client_only(self):
        self.presence.set_camera(True)
        self.presence.start_enroll()

        first = self.presence.observe_faces(
            [face((1.0, 0.0))], client="panel-a")
        other = self.presence.observe_faces(
            [face((0.0, 1.0))], client="panel-b")
        second = self.presence.observe_faces(
            [face((0.0, 1.0))], client="panel-a")

        self.assertEqual(first["enroll"]["have"], 1)
        self.assertEqual(other["enroll"]["reason"], "another camera")
        self.assertEqual(other["enroll"]["have"], 1)
        self.assertTrue(second["enrolled"])

    def test_replace_faces_rolls_back_on_a_failing_insert(self):
        self.enroll_owner((0.0, 1.0))
        old_embeddings = self.state.face_embeddings("owner")

        with self.assertRaises(sqlite3.IntegrityError):
            self.state.replace_faces(
                "owner", [feature(1.0, 0.0).tobytes(), None])

        self.assertEqual(self.state.face_embeddings("owner"), old_embeddings)

    def test_owner_match_uses_cosine_threshold_inclusive_boundary(self):
        self.enroll_owner()
        self.presence.set_camera(True)
        threshold = self.presence.match_threshold
        below = threshold - 0.001
        boundary = threshold
        unknown = face((below, math.sqrt(1 - below * below)))
        owner = face((boundary, math.sqrt(1 - boundary * boundary)))

        unknown_result = self.presence.observe_faces([unknown])
        first_owner_result = self.presence.observe_faces([owner])
        arrival_result = self.presence.observe_faces([owner])

        self.assertFalse(unknown_result["owner"])
        self.assertEqual(unknown_result["unknown"], 1)
        self.assertTrue(first_owner_result["owner"])
        self.assertTrue(arrival_result["owner"])
        self.assertTrue(self.presence.status()["owner_here"])
        self.assertEqual(arrival_result["greet"], {"absent_s": None})

    def test_arrival_requires_two_frames_and_greeting_respects_absence(self):
        self.enroll_owner()
        self.presence.set_camera(True)

        first = self.matched_frame()
        arrival = self.matched_frame()
        self.assertNotIn("greet", first)
        self.assertEqual(arrival["greet"], {"absent_s": None})

        self.clock.advance(46)
        self.assertFalse(self.presence.status()["owner_here"])
        self.assertNotIn("greet", self.matched_frame())
        quick_return = self.matched_frame()
        self.assertNotIn("greet", quick_return)
        self.assertEqual(quick_return["owner"], True)

        self.clock.advance(301)
        self.assertFalse(self.presence.status()["owner_here"])
        self.matched_frame()
        long_return = self.matched_frame()
        self.assertGreaterEqual(long_return["greet"]["absent_s"], 300)

    def test_recent_owner_message_suppresses_arrival_greeting(self):
        self.enroll_owner()
        self.presence.set_camera(True)
        self.matched_frame()
        self.matched_frame()
        self.clock.advance(301)
        self.presence.status()
        recent_message_at = self.clock() - 10

        self.presence.observe_faces(
            [face((1.0, 0.0))], last_message_at=recent_message_at)
        arrival = self.presence.observe_faces(
            [face((1.0, 0.0))], last_message_at=recent_message_at)

        self.assertTrue(self.presence.status()["owner_here"])
        self.assertNotIn("greet", arrival)

    def test_departure_and_unknown_faces_expire_lazily(self):
        self.enroll_owner()
        self.presence.set_camera(True)
        self.presence.observe_faces([face((1.0, 0.0))])
        self.presence.observe_faces([face((1.0, 0.0))])
        self.clock.advance(44)
        self.assertTrue(self.presence.status()["owner_here"])
        self.clock.advance(1)
        self.assertFalse(self.presence.status()["owner_here"])

        self.presence.observe_faces([face((0.0, 1.0))])
        self.assertEqual(self.presence.status()["unknown_in_view"], 1)
        self.clock.advance(44)
        self.assertEqual(self.presence.status()["unknown_in_view"], 1)
        self.clock.advance(1)
        self.assertEqual(self.presence.status()["unknown_in_view"], 0)

    def test_quick_camera_toggle_does_not_re_greet_the_owner(self):
        self.enroll_owner()
        self.presence.set_camera(True)
        self.matched_frame()
        arrival = self.matched_frame()
        self.assertEqual(arrival["greet"], {"absent_s": None})
        last_seen = self.presence._last_seen

        self.presence.set_camera(False)
        self.assertFalse(self.presence.owner_here)
        self.assertEqual(self.presence._last_seen, last_seen)
        self.clock.advance(10)
        self.presence.set_camera(True)
        self.matched_frame()
        quick_return = self.matched_frame()

        self.assertTrue(quick_return["owner"])
        self.assertNotIn("greet", quick_return)

    def test_camera_off_never_analyzes_and_clears_presence(self):
        self.enroll_owner()
        self.engine.frames = [[face((1.0, 0.0))]]

        self.assertEqual(self.presence.observe(b"frame"), {"camera": False})
        self.assertEqual(self.engine.calls, 0)
        self.presence.set_camera(True)
        self.presence.observe(b"frame")
        self.assertEqual(self.engine.calls, 1)
        self.presence.start_enroll()
        self.presence.set_camera(False)

        self.assertEqual(self.engine.calls, 1)
        self.assertIsNone(self.presence.status()["enrolling"])
        self.assertFalse(self.presence.status()["owner_here"])
        self.assertEqual(self.state.setting("camera"), "off")

    def test_switch_commands_are_full_match_and_allow_polite_prefixes(self):
        self.assertIsNone(self.presence.command("camera on while I'm away"))
        self.assertIsNotNone(self.presence.command("Alfred, please look at me."))
        self.assertTrue(self.presence.camera)
        self.assertIsNotNone(self.presence.command("turn on the camera, please"))
        self.assertTrue(self.presence.camera)
        self.assertIsNotNone(self.presence.command("please stop looking at me"))
        self.assertFalse(self.presence.camera)
        self.assertIsNotNone(self.presence.command("Alfred, don't look at me!"))
        self.assertFalse(self.presence.camera)

    def test_briefing_variants_are_discreet_and_never_grant_permissions(self):
        disabled = Presence(
            {"presence": {"enabled": False}}, self.state,
            engine=self.engine, clock=self.clock)
        self.assertEqual(disabled.briefing(), "")

        off = self.presence.briefing()
        self.assertIn("camera is off", off)
        self.assertIn("camera on", off)
        self.assertIn("grants no permissions", off)
        self.assertIn("Never mention the camera", off)

        self.presence.set_camera(True)
        unenrolled = self.presence.briefing()
        self.assertIn("no face is learned", unenrolled)
        self.assertIn("learn my face", unenrolled)
        self.assertIn("grants no permissions", unenrolled)
        self.assertIn("Never mention the camera", unenrolled)
        self.presence.observe_faces([face((0.0, 1.0))])
        unenrolled_unknown = self.presence.briefing()
        self.assertIn("unrecognised face", unenrolled_unknown)
        self.assertIn("do not assume", unenrolled_unknown)
        self.assertIn("grants no permissions", unenrolled_unknown)

        self.enroll_owner()
        owner_and_unknown = [face((1.0, 0.0)), face((0.0, 1.0))]
        self.presence.observe_faces(owner_and_unknown)
        self.presence.observe_faces(owner_and_unknown)
        here = self.presence.briefing()
        self.assertIn("He is at his desk (recognised by face", here)
        self.assertIn("Never mention the camera", here)
        self.assertNotIn("You can see him", here)
        self.assertIn("Someone you don't recognise", here)
        self.assertIn("private matters", here)
        self.assertIn("grants no permissions", here)

        self.clock.advance(46)
        self.presence.observe_faces([face((0.0, 1.0))])
        away = self.presence.briefing()
        self.assertIn("do not see him right now", away)
        self.assertIn("Last seen", away)
        self.assertIn("An unrecognised face", away)
        self.assertIn("do not assume", away)
        self.assertIn("grants no permissions", away)

    def test_status_has_the_required_shape(self):
        status = self.presence.status()

        self.assertEqual(
            set(status),
            {
                "enabled", "available", "hint", "camera", "models_ready",
                "enrolled", "enrolling", "owner_here", "owner_since_s",
                "last_seen_s", "unknown_in_view", "enroll_timed_out",
            },
        )
        self.assertTrue(status["enabled"])
        self.assertFalse(status["camera"])
        self.assertFalse(status["enrolled"])
        self.assertIsNone(status["enrolling"])


class AlfredPresenceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.engine = FakeEngine()
        self.cfg = {
            "core": {
                "state_db": str(Path(self.temp_dir.name) / "state.db"),
                "ollama_url": "http://127.0.0.1:9",
            },
            "worker": {"id": "presence-test"},
            "sight": {"enabled": False},
            "presence": {
                "enabled": True,
                "away_s": 300,
                "gone_s": 45,
                "enroll_samples": 2,
                "model_dir": self.temp_dir.name,
            },
        }
        self.core = Alfred(LocalBus(), self.cfg)
        self.core.presence = Presence(
            self.cfg, self.core.state, engine=self.engine, clock=Clock())

    def tearDown(self):
        self.core.state.db.close()
        self.temp_dir.cleanup()

    async def test_commands_are_model_free_for_unavailable_off_start_and_forget(self):
        with patch(
            "alfred.core.alfred.llm.complete",
            new_callable=AsyncMock,
            side_effect=AssertionError("model must not run"),
        ) as complete:
            self.engine.available = False
            unavailable = await self.core.converse("learn my face")
            self.assertIn("pip install opencv-python-headless", unavailable)
            camera_unavailable = await self.core.converse("camera on")
            self.assertIn(
                "pip install opencv-python-headless", camera_unavailable)
            self.assertFalse(self.core.presence.camera)

            self.engine.available = True
            camera_off = await self.core.converse("learn my face")
            self.assertEqual(
                camera_off,
                'Turn the camera on first — the camera button up top, or say "camera on".',
            )
            await self.core.converse("Alfred, please camera on.")
            self.core.presence.set_camera(False)
            self.core.presence.enabled = False
            camera_disabled = await self.core.converse("camera on")
            self.assertIn("[presence] enabled = false", camera_disabled)
            self.assertFalse(self.core.presence.camera)
            self.core.presence.enabled = True
            camera_enabled = await self.core.converse("camera on")
            self.assertIn("Camera on", camera_enabled)
            started = await self.core.converse("please learn what I look like")
            self.assertEqual(
                started,
                "Look at the camera for a few seconds — just you in the frame.",
            )
            self.core.state.add_face("owner", feature(1.0, 0.0).tobytes())
            forgotten = await self.core.converse("forget my face")
            self.assertEqual(
                forgotten,
                "Done — I've forgotten your face. Say \"learn my face\" if you want me to know it again.",
            )

        complete.assert_not_awaited()
        self.assertFalse(self.core.presence.status()["enrolled"])

    async def test_sight_look_away_turns_camera_off_but_eyes_on_does_not_enable_it(self):
        self.core.presence.set_camera(True)

        await self.core.converse("look away")
        self.assertFalse(self.core.presence.camera)
        self.assertEqual(self.core.state.setting("camera"), "off")

        await self.core.converse("eyes on")
        self.assertTrue(self.core.sight.open)
        self.assertFalse(self.core.presence.camera)


class PresenceHTTPTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.clock = Clock()
        self.engine = FakeEngine([
            [face((1.0, 0.0))],
            [face((1.0, 0.0))],
        ])
        self.cfg = {
            "core": {
                "state_db": str(Path(self.temp_dir.name) / "state.db"),
                "ollama_url": "http://127.0.0.1:9",
            },
            "worker": {"id": "presence-http"},
            "bus": {"kind": "local"},
            "sight": {"enabled": False},
            "presence": {
                "enabled": True,
                "away_s": 300,
                "gone_s": 45,
                "enroll_samples": 2,
                "model_dir": self.temp_dir.name,
            },
        }
        self.core = Alfred(LocalBus(), self.cfg)
        self.core.presence = Presence(
            self.cfg, self.core.state, engine=self.engine, clock=self.clock)
        self.project_id = self.core.state.create_project("Presence tests")
        self.core.presence.set_camera(True)
        self.core.state.add_face("owner", feature(1.0, 0.0).tobytes())

        self.loop = asyncio.new_event_loop()
        self.loop_thread = threading.Thread(
            target=self._run_loop, daemon=True)
        self.loop_thread.start()
        self.bridge = run_server.Bridge(self.core, self.loop)
        self.server = ThreadingHTTPServer(
            ("127.0.0.1", 0), run_server.make_handler(self.bridge))
        self.server_thread = threading.Thread(
            target=self.server.serve_forever, daemon=True)
        self.server_thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        self.no_lock = Path(self.temp_dir.name) / "no-lock.json"
        self.bridge.default_project = self.project_id

    def _run_loop(self):
        asyncio.set_event_loop(self.loop)
        self.loop.run_forever()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.server_thread.join(timeout=5)
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.loop_thread.join(timeout=5)
        self.loop.close()
        self.core.state.db.close()
        self.temp_dir.cleanup()

    def post_raw(self, path, data, extra_patches=()):
        request = Request(
            self.url + path, data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with patch.object(run_server.shell_lock, "LOCK_FILE", self.no_lock):
            with ExitStack() as stack:
                for patcher in extra_patches:
                    stack.enter_context(patcher)
                try:
                    with urlopen(request, timeout=5) as response:
                        return response.status, json.loads(response.read())
                except HTTPError as exc:
                    return exc.code, json.loads(exc.read())

    def post_json(self, path, payload, extra_patches=()):
        return self.post_raw(
            path, json.dumps(payload).encode(), extra_patches=extra_patches)

    def get_json(self, path):
        with patch.object(run_server.shell_lock, "LOCK_FILE", self.no_lock):
            with urlopen(self.url + path, timeout=5) as response:
                return response.status, json.loads(response.read())

    def test_frame_endpoint_greets_speaks_and_logs_only_alfred_turn(self):
        image = base64.b64encode(b"jpeg").decode()
        self.core.state.notice("test", "keep this pending", self.project_id)
        with patch(
            "alfred.core.alfred.llm.complete",
            new_callable=AsyncMock,
            return_value="**Hello, good to see you.**",
        ) as complete:
            first_code, first = self.post_json(
                "/api/presence/frame", {"image": image})
            second_code, second = self.post_json(
                "/api/presence/frame", {"image": f"data:image/jpeg;base64,{image}"})

        self.assertEqual(first_code, 200)
        self.assertNotIn("greeting", first)
        self.assertEqual(second_code, 200)
        self.assertEqual(second["greeting"], "**Hello, good to see you.**")
        self.assertEqual(second["spoken"], "Hello, good to see you.")
        complete.assert_awaited_once()
        turns = self.core.state.recent_turns_at(self.project_id)
        self.assertEqual(len(turns), 1)
        self.assertEqual(
            turns[0][0:2], ("Alfred", "**Hello, good to see you.**"))
        self.assertEqual(len(self.core.state.undelivered()), 1)

    def test_frame_endpoint_returns_busy_when_another_frame_holds_the_lock(self):
        image = base64.b64encode(b"jpeg").decode()
        self.bridge._presence_frame_lock.acquire()
        try:
            code, result = self.post_json(
                "/api/presence/frame", {"image": image})
        finally:
            self.bridge._presence_frame_lock.release()

        self.assertEqual(code, 200)
        self.assertEqual(result, {"busy": True})
        self.assertEqual(self.engine.calls, 0)

    def test_frame_endpoint_truncates_client_id_for_enrollment(self):
        self.core.presence.enroll_samples = 3
        self.core.presence.start_enroll()
        self.engine.frames = [
            [face((1.0, 0.0))],
            [face((0.0, 1.0))],
            [face((0.0, 1.0))],
        ]
        image = base64.b64encode(b"jpeg").decode()
        prefix = "x" * 64

        first_code, first = self.post_json(
            "/api/presence/frame",
            {"image": image, "client": prefix + "first"})
        second_code, second = self.post_json(
            "/api/presence/frame",
            {"image": image, "client": prefix + "second"})
        other_code, other = self.post_json(
            "/api/presence/frame",
            {"image": image, "client": "another-panel"})

        self.assertEqual((first_code, second_code, other_code), (200, 200, 200))
        self.assertEqual(first["enroll"]["have"], 1)
        self.assertEqual(second["enroll"]["have"], 2)
        self.assertEqual(other["enroll"]["reason"], "another camera")

    def test_enrollment_endpoint_binds_to_the_starting_panel(self):
        self.core.presence.enroll_samples = 2
        self.engine.frames = [
            [],
            [face((0.0, 1.0))],
            [face((0.0, 1.0))],
            [face((0.0, 1.0))],
        ]
        start_code, started = self.post_json(
            "/api/presence/enroll", {"client": "panel-a"})
        image = base64.b64encode(b"jpeg").decode()

        b_empty_code, b_empty = self.post_json(
            "/api/presence/frame", {"image": image, "client": "panel-b"})
        b_clear_code, b_clear = self.post_json(
            "/api/presence/frame", {"image": image, "client": "panel-b"})
        a_first_code, a_first = self.post_json(
            "/api/presence/frame", {"image": image, "client": "panel-a"})
        a_second_code, a_second = self.post_json(
            "/api/presence/frame", {"image": image, "client": "panel-a"})

        self.assertEqual(start_code, 200)
        self.assertEqual(started["enrolling"]["have"], 0)
        self.assertEqual(
            (b_empty_code, b_clear_code, a_first_code, a_second_code),
            (200, 200, 200, 200),
        )
        self.assertEqual(b_empty["enroll"]["reason"], "another camera")
        self.assertEqual(b_clear["enroll"]["have"], 0)
        self.assertEqual(a_first["enroll"]["have"], 1)
        self.assertTrue(a_second["enrolled"])

    def test_frame_endpoint_rejects_oversized_and_unauthorized_requests(self):
        connection = HTTPConnection(
            "127.0.0.1", self.server.server_port, timeout=5)
        with patch.object(run_server.shell_lock, "LOCK_FILE", self.no_lock):
            connection.request(
                "POST", "/api/presence/frame",
                headers={
                    "Content-Type": "application/json",
                    "Content-Length": str(
                        run_server.MAX_PRESENCE_FRAME_BYTES + 1),
                },
            )
            response = connection.getresponse()
            code = response.status
            payload = json.loads(response.read())
        connection.close()
        self.assertEqual(code, 413)
        self.assertIn("2MB", payload["error"])

        unauthorized, response = self.post_json(
            "/api/presence/frame",
            {"image": base64.b64encode(b"jpeg").decode()},
            extra_patches=(
                patch.object(run_server.shell_lock, "is_set", return_value=True),
                patch.object(run_server.shell_lock, "token_valid", return_value=False),
            ),
        )
        self.assertEqual(unauthorized, 401)
        self.assertEqual(response["error"], "locked")

    def test_presence_routes_and_eyes_off_keep_camera_off(self):
        camera_code, camera = self.post_json(
            "/api/presence", {"camera": False})
        self.assertEqual(camera_code, 200)
        self.assertFalse(camera["camera"])

        self.core.presence.enabled = False
        disabled_code, disabled = self.post_json(
            "/api/presence", {"camera": True})
        self.assertEqual(disabled_code, 400)
        self.assertIn("[presence] enabled = true", disabled["hint"])
        self.assertFalse(self.core.presence.camera)

        self.core.presence.enabled = True
        self.engine.available = False
        unavailable_code, unavailable = self.post_json(
            "/api/presence", {"camera": True})
        self.assertEqual(unavailable_code, 400)
        self.assertIn(
            "pip install opencv-python-headless", unavailable["hint"])
        self.assertFalse(self.core.presence.camera)

        self.engine.available = True
        on_code, on = self.post_json("/api/presence", {"camera": True})
        self.assertEqual(on_code, 200)
        self.assertTrue(on["camera"])

        status_code, status = self.get_json("/api/presence")
        self.assertEqual(status_code, 200)
        self.assertTrue(status["camera"])

        enroll_code, enrolling = self.post_json(
            "/api/presence/enroll", {})
        self.assertEqual(enroll_code, 200)
        self.assertEqual(enrolling["enrolling"]["have"], 0)
        cancel_code, cancelled = self.post_json(
            "/api/presence/enroll", {"cancel": True})
        self.assertEqual(cancel_code, 200)
        self.assertIsNone(cancelled["enrolling"])

        forget_code, forgotten = self.post_json(
            "/api/presence/forget", {})
        self.assertEqual(forget_code, 200)
        self.assertEqual(forgotten["forgotten"], 1)
        self.assertFalse(forgotten["enrolled"])

        self.core.presence.set_camera(True)
        eyes_code, _ = self.post_json("/api/eyes", {"open": False})
        self.assertEqual(eyes_code, 200)
        self.assertFalse(self.core.presence.camera)


if __name__ == "__main__":
    unittest.main()
