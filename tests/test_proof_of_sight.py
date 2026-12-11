"""Proof of sight: Alfred describes the owner only from a real, fresh camera
frame, says so plainly when he has none, and hands the panel the frame he
used as evidence."""

import asyncio
import base64
import json
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import AsyncMock, patch
from urllib.request import Request, urlopen

import numpy as np

import run_server
from alfred.bus.local import LocalBus
from alfred.core.alfred import Alfred
from alfred.core.presence import Face, Presence


class FakeEngine:
    available = True
    models_ready = True
    hint = ""

    def __init__(self, faces=None):
        self.faces = faces or []

    def analyze(self, jpeg):
        return list(self.faces)


def owner_face():
    return Face(0.99, np.asarray((1.0, 0.0), dtype=np.float32), (0, 0, 10, 10))


def stranger_face():
    return Face(0.99, np.asarray((0.0, 1.0), dtype=np.float32), (0, 0, 10, 10))


class Monotonic:
    def __init__(self, now=500.0):
        self.now = now

    def __call__(self):
        return self.now


def make_cfg(tmp):
    return {
        "core": {
            "state_db": str(Path(tmp) / "state.db"),
            "ollama_url": "http://127.0.0.1:9",
        },
        "worker": {"id": "proof-of-sight"},
        "bus": {"kind": "local"},
        "sight": {"enabled": False},
        "presence": {"enabled": True, "model_dir": tmp, "fresh_frame_s": 3},
    }


class LatestFrameTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.core = Alfred(LocalBus(), make_cfg(self.tmp.name))
        self.presence = Presence(
            make_cfg(self.tmp.name), self.core.state, engine=FakeEngine())
        self.mono = Monotonic()
        patcher = patch("alfred.core.presence.time.monotonic", self.mono)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        self.core.state.db.close()
        self.tmp.cleanup()

    def test_frame_is_kept_only_while_fresh_and_camera_on(self):
        self.assertIsNone(self.presence.latest_frame())
        self.presence.remember_frame(b"ignored", {"faces": 1})
        self.assertIsNone(self.presence.latest_frame(), "camera is off")

        self.presence.set_camera(True)
        self.presence.remember_frame(
            b"jpeg", {"faces": 1, "owner": True, "owner_score": 0.8})
        self.mono.now += 2.5
        jpeg, age, info = self.presence.latest_frame()
        self.assertEqual(jpeg, b"jpeg")
        self.assertAlmostEqual(age, 2.5)
        self.assertEqual(info["faces"], 1)
        self.assertTrue(info["owner"])

        self.mono.now += 1
        self.assertIsNone(self.presence.latest_frame(), "older than 3 s")
        self.assertAlmostEqual(self.presence.frame_age_s(), 3.5)

        self.presence.set_camera(False)
        self.assertIsNone(self.presence.frame_age_s(), "camera off drops it")

    def test_briefing_forbids_describing_him_without_a_camera_look(self):
        self.presence.set_camera(True)
        self.assertIn("unless a [camera] OK look", self.presence.briefing())


class CameraLookTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        cfg = make_cfg(self.tmp.name)
        self.core = Alfred(LocalBus(), cfg)
        self.engine = FakeEngine([owner_face()])
        self.core.presence = Presence(cfg, self.core.state, engine=self.engine)
        self.core.state.add_face(
            "owner", np.asarray((1.0, 0.0), dtype=np.float32).tobytes())
        self.speak = AsyncMock(return_value="reply")
        self.core._speak_via = self.speak
        self.describe = AsyncMock(return_value="One person, holding up three fingers.")
        self.core.sight.describe_camera = self.describe

    def tearDown(self):
        self.core.state.db.close()
        self.tmp.cleanup()

    def finding(self):
        return self.speak.await_args.args[3][0]

    def test_camera_questions_are_recognised_but_screen_questions_are_not(self):
        asks = self.core._asks_about_camera
        for message in ("Can you see me?", "how many fingers am I holding up",
                        "what am I holding", "am I waving", "how do I look",
                        "what do you see through the camera"):
            self.assertTrue(asks(message), message)
        for message in ("what's on my screen?", "what am I doing",
                        "see you later", "look at the logs"):
            self.assertFalse(asks(message), message)

    async def test_camera_off_says_so_without_looking(self):
        reply = await self.core.converse("can you see me?")
        self.assertEqual(reply, "reply")
        self.assertIn("[camera] OFF", self.finding())
        self.describe.assert_not_awaited()
        evidence = self.core.take_camera_evidence()
        self.assertEqual(evidence, {"ok": False, "reason": "camera off"})
        self.assertIsNone(self.core.take_camera_evidence(), "handed over once")

    async def test_no_frame_means_no_claim(self):
        self.core.presence.set_camera(True)
        await self.core.converse("can you see me?")
        self.assertIn("[camera] NO FRESH FRAME", self.finding())
        self.assertIn("do not describe him", self.finding())
        self.describe.assert_not_awaited()
        self.assertFalse(self.core.take_camera_evidence()["ok"])

    async def test_stale_frame_means_no_claim(self):
        self.core.presence.set_camera(True)
        mono = Monotonic()
        with patch("alfred.core.presence.time.monotonic", mono):
            await self.core.presence_frame(b"jpeg-bytes")
            mono.now += 10
            await self.core.converse("how many fingers am I holding up?")
        self.assertIn("newest camera frame is 10s old", self.finding())
        self.describe.assert_not_awaited()

    async def test_fresh_frame_is_described_and_handed_over_as_evidence(self):
        self.core.presence.set_camera(True)
        await self.core.presence_frame(b"jpeg-bytes")
        await self.core.converse("How many fingers am I holding up?")

        self.describe.assert_awaited_once()
        self.assertEqual(self.describe.await_args.args[0], b"jpeg-bytes")
        finding = self.finding()
        self.assertTrue(finding.startswith("[camera] OK"))
        self.assertIn("one matches him", finding)
        self.assertIn("three fingers", finding)

        evidence = self.core.take_camera_evidence()
        self.assertTrue(evidence["ok"])
        self.assertTrue(evidence["owner"])
        self.assertEqual(evidence["faces"], 1)
        self.assertEqual(evidence["owner_score"], 1.0)
        self.assertEqual(
            evidence["image"],
            "data:image/jpeg;base64," + base64.b64encode(b"jpeg-bytes").decode())
        self.assertLess(evidence["frame_age_s"], 3)

    async def test_stranger_is_not_called_the_owner(self):
        self.engine.faces = [stranger_face()]
        self.core.presence.set_camera(True)
        await self.core.presence_frame(b"jpeg-bytes")
        await self.core.converse("can you see me?")
        self.assertIn("none match his learned face", self.finding())
        self.assertFalse(self.core.take_camera_evidence()["owner"])

    async def test_vision_model_missing_allows_face_check_only(self):
        self.describe.side_effect = RuntimeError(
            "vision model not pulled — run: ollama pull llava:7b")
        self.core.presence.set_camera(True)
        await self.core.presence_frame(b"jpeg-bytes")
        await self.core.converse("what am I holding?")
        finding = self.finding()
        self.assertIn("[camera] FACE CHECK ONLY", finding)
        self.assertIn("describe nothing else", finding)
        evidence = self.core.take_camera_evidence()
        self.assertFalse(evidence["ok"])
        self.assertIn("ollama pull", evidence["reason"])
        self.assertIn("image", evidence)

    async def test_look_at_me_is_still_the_camera_switch(self):
        with patch("alfred.core.alfred.llm.complete", new_callable=AsyncMock,
                   side_effect=AssertionError("no model")):
            reply = await self.core.converse("look at me")
        self.assertIn("Camera on", reply)
        self.speak.assert_not_awaited()


class SightDescribeCameraTests(unittest.IsolatedAsyncioTestCase):
    async def test_frame_goes_only_to_local_ollama_with_camera_prompt(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cfg = make_cfg(tmp.name)
        cfg["core"]["provider"] = "anthropic"
        core = Alfred(LocalBus(), cfg)
        self.addCleanup(core.state.db.close)
        sight = core.sight
        sight.check = AsyncMock(return_value=True)
        with patch("alfred.core.sight.llm.complete", new_callable=AsyncMock,
                   return_value="a person") as complete:
            seen = await sight.describe_camera(b"jpeg", "can you see me?")
        self.assertEqual(seen, "a person")
        _, call_cfg = complete.await_args.args
        self.assertEqual(call_cfg["core"]["provider"], "ollama")
        self.assertEqual(complete.await_args.kwargs["images"],
                         [base64.b64encode(b"jpeg").decode()])
        self.assertIn("webcam", complete.await_args.kwargs["system"])

    async def test_missing_model_raises_with_the_reason(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        core = Alfred(LocalBus(), make_cfg(tmp.name))
        self.addCleanup(core.state.db.close)

        async def not_ready(force=False):
            core.sight.reason = "vision model not pulled"
            return False

        core.sight.check = not_ready
        with self.assertRaisesRegex(RuntimeError, "not pulled"):
            await core.sight.describe_camera(b"jpeg", "can you see me?")


class ChatEvidenceHTTPTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        cfg = make_cfg(self.tmp.name)
        self.core = Alfred(LocalBus(), cfg)
        self.core.presence = Presence(
            cfg, self.core.state, engine=FakeEngine([owner_face()]))
        self.core.presence.set_camera(True)
        self.core._speak_via = AsyncMock(return_value="I can see you.")
        self.core.sight.describe_camera = AsyncMock(return_value="one person")
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()
        self.bridge = run_server.Bridge(self.core, self.loop)
        self.bridge.default_project = self.core.state.create_project("Sight")
        self.server = ThreadingHTTPServer(
            ("127.0.0.1", 0), run_server.make_handler(self.bridge))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(timeout=5)
        self.loop.close()
        self.core.state.db.close()
        self.tmp.cleanup()

    def post(self, path, payload):
        request = Request(self.url + path, data=json.dumps(payload).encode(),
                          headers={"Content-Type": "application/json"},
                          method="POST")
        no_lock = Path(self.tmp.name) / "no-lock.json"
        with patch.object(run_server.shell_lock, "LOCK_FILE", no_lock):
            with urlopen(request, timeout=10) as response:
                return json.loads(response.read())

    def test_chat_reply_carries_the_frame_he_looked_at(self):
        image = base64.b64encode(b"jpeg-bytes").decode()
        self.post("/api/presence/frame", {"image": image})
        body = self.post("/api/chat", {"message": "can you see me?"})
        self.assertEqual(body["reply"], "I can see you.")
        self.assertTrue(body["evidence"]["ok"])
        self.assertTrue(body["evidence"]["image"].endswith(image))

        plain = self.post("/api/chat", {"message": "can you see me?"})
        self.assertIn("evidence", plain)
        self.core._speak_via.return_value = "Hello."
        with patch.object(self.core, "_asks_about_camera", return_value=False):
            other = self.post("/api/chat", {"message": "hello"})
        self.assertNotIn("evidence", other)


if __name__ == "__main__":
    unittest.main()
