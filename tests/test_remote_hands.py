import base64
import json
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from urllib.request import Request, urlopen
from unittest.mock import AsyncMock, patch

from alfred.bus.local import LocalBus
from alfred.contracts import Task, TaskResult, WorkerAdvert
from alfred.core.alfred import Alfred
from alfred.core.hands import Hands
from alfred.worker.handlers.screen import MAX_SCREEN_IMAGE_B64_CHARS
from alfred.worker import handlers
import run_server


def machine_resolver():
    names = {
        "zenbook": "zenbook",
        "this computer": "zenbook",
        "my computer": "zenbook",
        "brain": "zenbook",
        "work": "work",
    }
    attempts = []

    def resolve(name):
        attempts.append(name.casefold())
        return names.get(name.casefold())

    resolve.known_names = ["work", "zenbook"]
    resolve.attempts = attempts
    return resolve


class HandsGrantTests(unittest.TestCase):
    def test_unlimited_grants_do_not_expire_and_timed_grants_clamp(self):
        hands = Hands("zenbook")
        hands.grant(None, "work")
        with patch("alfred.core.hands.time.time", return_value=time.time() + 10**8):
            self.assertTrue(hands.driving_on("WORK"))

        now = time.time()
        hands.grant(1000, "laptop")
        self.assertLessEqual(hands.grants["laptop"]["until"], now + 60 * 60 + 1)
        self.assertGreater(hands.grants["laptop"]["until"], now + 60 * 60 - 1)

    def test_machine_grants_are_independent_and_revoke_preserves_others(self):
        hands = Hands("zenbook")
        hands.grant(None, "work")
        hands.grant(10, "laptop")
        hands.grant(5)

        hands.revoke("WORK")

        self.assertFalse(hands.driving_on("work"))
        self.assertTrue(hands.driving_on("laptop"))
        self.assertTrue(hands.driving_on("zenbook"))
        self.assertTrue(hands.status()["driving"])

    def test_stop_clears_all_grants_and_records_stop_time(self):
        hands = Hands("zenbook")
        hands.grant(None, "work")
        hands.grant(5)
        asked_at = time.time()

        status = hands.stop()

        self.assertEqual(status["grants"], [])
        self.assertFalse(hands.driving)
        self.assertTrue(hands.stopped_since(asked_at))
        self.assertFalse(hands.stopped_since(hands.stopped_at + 1))

    def test_stop_in_the_same_clock_tick_as_the_request_still_counts(self):
        hands = Hands("zenbook")
        hands.grant(5)
        with patch("alfred.core.hands.time.time", return_value=1000.0):
            asked_at = time.time()
            hands.stop()

        self.assertEqual(hands.stopped_at, asked_at)
        self.assertTrue(hands.stopped_since(asked_at))
        self.assertFalse(hands.driving)

    def test_stop_before_the_request_does_not_refuse_it(self):
        hands = Hands("zenbook")
        with patch("alfred.core.hands.time.time", return_value=1000.0):
            hands.stop()

        self.assertFalse(hands.stopped_since(1000.5))

    def test_never_stopped_refuses_nothing(self):
        hands = Hands("zenbook")

        self.assertFalse(hands.stopped_since(0.0))
        self.assertFalse(hands.stopped_since(time.time()))

    def test_status_preserves_local_keys_and_lists_per_machine_grants(self):
        hands = Hands("zenbook")
        hands.grant(None, "work")
        hands.grant(5)

        status = hands.status()

        self.assertTrue(status["driving"])
        self.assertEqual(status["remaining_s"], hands.remaining_s)
        self.assertEqual(status["local_machine"], "zenbook")
        self.assertEqual(
            {(g["machine"], g["unlimited"]) for g in status["grants"]},
            {("work", True), ("zenbook", False)},
        )
        self.assertIsNone(next(g for g in status["grants"] if g["machine"] == "work")["remaining_s"])

    def test_timed_and_unlimited_machine_commands_resolve_names(self):
        cases = [
            ("drive for 10 minutes", "zenbook", False),
            ("drive the work computer for 10 minutes", "work", False),
            ("drive on work for 10 minutes", "work", False),
            ("drive work for 10 min", "work", False),
            ("drive for 10 minutes on work", "work", False),
            ("drive for 10 min on the work computer", "work", False),
            ("take over for 5 minutes on work", "work", False),
            ("drive for 10 minutes\nthanks", "zenbook", False),
            ("drive for 10 minutes on work\nthanks", "work", False),
            ("you can drive the work computer", "work", True),
            ("you can drive work", "work", True),
            ("take over the work computer", "work", True),
            ("give the work computer hands", "work", True),
            ("you can drive", "zenbook", True),
            ("you can drive this computer", "zenbook", True),
        ]
        for phrase, target, unlimited in cases:
            with self.subTest(phrase=phrase):
                hands = Hands("zenbook")
                resolver = machine_resolver()
                reply = hands.command(phrase, resolver)
                grant = hands.grants[target.casefold()]
                self.assertIsNotNone(reply)
                self.assertEqual(grant["until"] is None, unlimited)
                self.assertIn(target, reply)

        resolver = machine_resolver()
        hands = Hands("zenbook")
        hands.command("you can drive the work computer", resolver)
        self.assertEqual(resolver.attempts[:2], ["work computer", "work"])

    def test_unknown_trailing_timed_machine_name_is_not_granted_locally(self):
        hands = Hands("zenbook")
        reply = hands.command(
            "drive for 10 minutes on mystery", machine_resolver())
        self.assertEqual(
            reply,
            "I don't know a machine called mystery. Known machines: work, zenbook.",
        )
        self.assertEqual(hands.grants, {})

    def test_unlimited_reply_uses_the_required_revocation_guidance(self):
        reply = Hands("zenbook").command("you can drive work", machine_resolver())
        self.assertEqual(
            reply,
            "You've given me hands on work with no time limit. Every click and "
            "keystroke is logged on my page; say \"take away hands\" or press STOP "
            "to end it. Restarting me also ends it.",
        )

    def test_bare_local_grant_is_case_insensitive(self):
        for phrase in ("You can drive.", "YOU CAN DRIVE"):
            with self.subTest(phrase=phrase):
                hands = Hands("zenbook")
                reply = hands.command(phrase, machine_resolver())
                self.assertIsNotNone(reply)
                self.assertTrue(hands.driving_on("zenbook"))

    def test_revocation_phrases_revoke_one_machine_or_every_machine(self):
        for phrase in (
            "take away hands from the work computer",
            "stop driving work",
            "hands off the work computer",
        ):
            with self.subTest(phrase=phrase):
                hands = Hands("zenbook")
                hands.grant(None, "work")
                hands.grant(None, "laptop")
                reply = hands.command(phrase, machine_resolver())
                self.assertEqual(
                    reply, "Hands off work. Every action there needs your approval again.")
                self.assertFalse(hands.driving_on("work"))
                self.assertTrue(hands.driving_on("laptop"))

        for phrase in ("take away hands", "take your hands off", "STOP"):
            with self.subTest(phrase=phrase):
                hands = Hands("zenbook")
                hands.grant(None, "work")
                hands.grant(5)
                hands.command(phrase, machine_resolver())
                self.assertFalse(hands.driving)

    def test_unknown_machine_never_grants_and_lists_known_names(self):
        hands = Hands("zenbook")
        reply = hands.command(
            "you can drive the mystery laptop", machine_resolver())
        self.assertEqual(
            reply,
            "I don't know a machine called mystery laptop. Known machines: work, zenbook.",
        )
        self.assertEqual(hands.grants, {})


class HandsDispatchTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.core = Alfred(LocalBus(), {
            "core": {
                "state_db": str(Path(self.temp_dir.name) / "state.db"),
                "ollama_url": "http://127.0.0.1:9",
                "fallback_after_s": 1,
            },
            "worker": {"id": "zenbook"},
            "sight": {"enabled": False},
        })
        self.addCleanup(self.temp_dir.cleanup)
        self.addCleanup(self.core.state.db.close)

    @staticmethod
    def task(target="work", capability="ui.act"):
        return Task(
            capability=capability, prompt="click the button", target=target,
            inputs=(
                {"action": "click", "args": {"x": 20, "y": 30}}
                if capability == "ui.act" else {}
            ),
        )

    async def test_untargeted_ui_act_with_local_grant_submits_to_brain(self):
        task = self.task(target=None)
        self.core.hands.grant(None)

        async def result_for(task_id, timeout):
            del timeout
            return TaskResult(task_id=task_id, worker_id="zenbook", summary="clicked")

        with (
            patch.object(self.core.bus, "submit", new_callable=AsyncMock) as submit,
            patch.object(
                self.core.bus, "await_result", new_callable=AsyncMock,
                side_effect=result_for,
            ),
        ):
            await self.core._dispatch(task)

        self.assertEqual(task.target, "zenbook")
        self.assertEqual(submit.await_args.args[0].target, "zenbook")

    async def test_untargeted_ui_act_after_approval_submits_stored_local_target(self):
        task = self.task(target=None)
        pending = await self.core._dispatch(task)
        self.assertEqual(pending.status, "pending")
        action = self.core.state.pending_actions()[0]
        stored = self.core.state.db.execute(
            "SELECT task_json FROM pending_actions WHERE id=?", (action["id"],)
        ).fetchone()["task_json"]
        self.assertEqual(Task.from_json(stored).target, "zenbook")

        async def result_for(task_id, timeout):
            del timeout
            return TaskResult(task_id=task_id, worker_id="zenbook", summary="clicked")

        with (
            patch.object(self.core.bus, "submit", new_callable=AsyncMock) as submit,
            patch.object(
                self.core.bus, "await_result", new_callable=AsyncMock,
                side_effect=result_for,
            ),
        ):
            await self.core.approve_action(action["id"])

        self.assertEqual(submit.await_args.args[0].target, "zenbook")

    async def test_untargeted_ui_windows_submits_to_brain(self):
        task = self.task(target=None, capability="ui.windows")

        async def result_for(task_id, timeout):
            del timeout
            return TaskResult(task_id=task_id, worker_id="zenbook", summary="windows")

        with (
            patch.object(self.core.bus, "submit", new_callable=AsyncMock) as submit,
            patch.object(
                self.core.bus, "await_result", new_callable=AsyncMock,
                side_effect=result_for,
            ),
        ):
            await self.core._dispatch(task)

        self.assertEqual(task.target, "zenbook")
        self.assertEqual(submit.await_args.args[0].target, "zenbook")

    async def test_remote_ui_act_with_machine_grant_runs_without_parking(self):
        task = self.task()
        self.core.hands.grant(None, "work")
        result = TaskResult(task_id=task.id, worker_id="work", summary="clicked")
        with patch.object(
            self.core, "_dispatch_now", new_callable=AsyncMock, return_value=result,
        ) as dispatch:
            received = await self.core._dispatch(task)

        self.assertIs(received, result)
        dispatch.assert_awaited_once()
        self.assertTrue(dispatch.await_args.args[0].inputs["_approved"])
        self.assertEqual(dispatch.await_args.args[0].target, "work")
        self.assertEqual(self.core.hands.status()["recent"][-1]["machine"], "work")

    async def test_remote_ui_act_without_grant_parks_with_target_prefix(self):
        task = self.task()
        with patch.object(
            self.core, "_dispatch_now", new_callable=AsyncMock,
        ) as dispatch:
            result = await self.core._dispatch(task)

        self.assertEqual(result.status, "pending")
        self.assertFalse(dispatch.await_count)
        self.assertTrue(
            self.core.state.pending_actions()[0]["description"].startswith("On work:"))

    async def test_local_grant_does_not_cover_remote_machine(self):
        self.core.hands.grant(None, "zenbook")
        task = self.task()
        with patch.object(
            self.core, "_dispatch_now", new_callable=AsyncMock,
        ) as dispatch:
            result = await self.core._dispatch(task)

        self.assertEqual(result.status, "pending")
        dispatch.assert_not_awaited()
        self.assertEqual(task.target, "work")

    async def test_remote_grant_reply_suggests_opt_in_when_worker_has_not_joined(self):
        self.core.state._write(
            "INSERT INTO nodes (node_id,name,capabilities,last_seen) VALUES (?,?,?,?)",
            ("work-node", "work", json.dumps(["ui.act"]), time.time()),
        )
        reply = await self.core._hands_command_reply("you can drive work")
        self.assertTrue(self.core.hands.driving_on("work"))
        self.assertIn(
            "work hasn't joined with hands yet: run join-hands.bat on it.", reply)

    async def test_remote_grant_reply_omits_opt_in_hint_when_hands_worker_is_live(self):
        self.core.state._write(
            "INSERT INTO nodes (node_id,name,capabilities,last_seen) VALUES (?,?,?,?)",
            ("work-node", "work", json.dumps(["ui.act"]), time.time()),
        )
        await self.core.bus.heartbeat(WorkerAdvert(
            worker_id="work", host="test", node_id="work-node",
            capabilities=["ui.act"],
        ))
        reply = await self.core._hands_command_reply("you can drive work")
        self.assertTrue(self.core.hands.driving_on("work"))
        self.assertNotIn("join-hands.bat", reply)


class ScreenGrabTests(unittest.IsolatedAsyncioTestCase):
    async def test_worker_screen_grab_returns_base64_png(self):
        png = b"\x89PNG\r\nmock"

        async def fake_capture(dest):
            dest.write_bytes(png)
            return True, ""

        screen_grab = handlers.get_handler("screen.grab")
        with patch("alfred.worker.handlers.screen.capture",
                   new_callable=AsyncMock, side_effect=fake_capture):
            result = await screen_grab(
                Task(capability="screen.grab", prompt="capture"), {})

        self.assertTrue(result.ok)
        self.assertEqual(result.summary, "screen captured")
        self.assertEqual(result.data["image_b64"], base64.b64encode(png).decode())
        self.assertEqual(result.data["mime"], "image/png")

    async def test_worker_screen_grab_rejects_oversized_base64(self):
        too_large = b"x" * (MAX_SCREEN_IMAGE_B64_CHARS * 3 // 4 + 1)

        async def fake_capture(dest):
            dest.write_bytes(too_large)
            return True, ""

        screen_grab = handlers.get_handler("screen.grab")
        with patch("alfred.worker.handlers.screen.capture",
                   new_callable=AsyncMock, side_effect=fake_capture):
            result = await screen_grab(
                Task(capability="screen.grab", prompt="capture"), {})

        self.assertEqual(result.status, "error")
        self.assertNotIn("image_b64", result.data)
        self.assertIn("too large to send over the machine network", result.error)
        self.assertIn("MB", result.error)

    async def test_brain_describes_capture_and_scrubs_image_before_state_finish(self):
        temp_dir = tempfile.TemporaryDirectory()
        core = Alfred(LocalBus(), {
            "core": {
                "state_db": str(Path(temp_dir.name) / "state.db"),
                "ollama_url": "http://127.0.0.1:9",
                "fallback_after_s": 1,
            },
            "worker": {"id": "zenbook"},
            "sight": {"enabled": False},
        })
        self.addCleanup(temp_dir.cleanup)
        self.addCleanup(core.state.db.close)
        task = Task(
            capability="screen.grab", prompt="look at the error", target="work",
            inputs={"question": "Read the error message"},
        )
        result = TaskResult(
            task_id=task.id, worker_id="work", summary="screen captured",
            data={"image_b64": "cG5n", "mime": "image/png"},
        )
        core.bus.submit = AsyncMock()
        core.bus.await_result = AsyncMock(return_value=result)
        finish = core.state.finish

        def finish_without_image(*args, **kwargs):
            self.assertNotIn("image_b64", result.data)
            return finish(*args, **kwargs)

        with (
            patch.object(core.state, "finish", side_effect=finish_without_image),
            patch("alfred.core.alfred.llm.vision_model", return_value="local-vision"),
            patch("alfred.core.alfred.llm.complete", new_callable=AsyncMock,
                  return_value="An error dialog is open.") as complete,
        ):
            received = await core._dispatch_now(task)

        self.assertEqual(received.status, "ok")
        self.assertEqual(received.summary, "work's screen: An error dialog is open.")
        self.assertNotIn("image_b64", received.data)
        complete.assert_awaited_once()
        self.assertEqual(
            complete.await_args.kwargs["images"], ["cG5n"])
        self.assertEqual(
            complete.await_args.kwargs["model"], "local-vision")
        self.assertTrue(complete.await_args.args[0].startswith("Read the error message"))

    async def test_brain_marks_vision_failure_as_error(self):
        temp_dir = tempfile.TemporaryDirectory()
        core = Alfred(LocalBus(), {
            "core": {
                "state_db": str(Path(temp_dir.name) / "state.db"),
                "ollama_url": "http://127.0.0.1:9",
                "fallback_after_s": 1,
            },
            "worker": {"id": "zenbook"},
            "sight": {"enabled": False},
        })
        self.addCleanup(temp_dir.cleanup)
        self.addCleanup(core.state.db.close)
        task = Task(
            capability="screen.grab", prompt="capture", target="work",
            max_retries=0,
        )
        result = TaskResult(
            task_id=task.id, worker_id="work", status="ok",
            data={"image_b64": "cG5n", "mime": "image/png"},
        )
        core.bus.submit = AsyncMock()
        core.bus.await_result = AsyncMock(return_value=result)
        with (
            patch("alfred.core.alfred.llm.vision_model", return_value="local-vision"),
            patch("alfred.core.alfred.llm.complete", new_callable=AsyncMock,
                  side_effect=RuntimeError("offline")),
        ):
            received = await core._dispatch_now(task)
        self.assertEqual(received.status, "error")
        self.assertIn("picture arrived, but the vision model failed", received.summary)
        self.assertIn("offline", received.error)
        self.assertNotIn("image_b64", received.data)

    async def test_brain_marks_missing_image_as_error(self):
        temp_dir = tempfile.TemporaryDirectory()
        core = Alfred(LocalBus(), {
            "core": {
                "state_db": str(Path(temp_dir.name) / "state.db"),
                "ollama_url": "http://127.0.0.1:9",
                "fallback_after_s": 1,
            },
            "worker": {"id": "zenbook"},
            "sight": {"enabled": False},
        })
        self.addCleanup(temp_dir.cleanup)
        self.addCleanup(core.state.db.close)
        task = Task(
            capability="screen.grab", prompt="capture", target="work",
            max_retries=0,
        )
        result = TaskResult(
            task_id=task.id, worker_id="work", status="ok",
            data={"mime": "image/png"},
        )
        core.bus.submit = AsyncMock()
        core.bus.await_result = AsyncMock(return_value=result)
        with patch("alfred.core.alfred.llm.complete", new_callable=AsyncMock) as complete:
            received = await core._dispatch_now(task)

        self.assertEqual(received.status, "error")
        self.assertIn("arrived without an image", received.summary)
        self.assertEqual(received.error, "screen capture result had no image")
        complete.assert_not_awaited()


class ScreenQuestionRoutingTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.core = Alfred(LocalBus(), {
            "core": {
                "state_db": str(Path(self.temp_dir.name) / "state.db"),
                "ollama_url": "http://127.0.0.1:9",
            },
            "worker": {"id": "zenbook"},
            "sight": {"enabled": True},
        })
        self.core.sight.open = True
        self.core.sight.available = True

    def tearDown(self):
        self.core.state.db.close()
        self.temp_dir.cleanup()

    def test_enrolled_machine_name_routes_screen_question_away(self):
        self.core.state._write(
            "INSERT INTO nodes (node_id,name,capabilities,last_seen) VALUES (?,?,?,?)",
            ("work-node", "work", json.dumps(["screen.grab"]), time.time()),
        )

        for message in (
            "what's on work's screen?",
            "what's on the work computer's screen",
            "what's on work",
            "Using work, read the error on the screen",
            "with the work computer, what's on screen",
        ):
            with self.subTest(message=message):
                self.assertFalse(self.core._asks_about_own_screen(message))
        self.assertTrue(
            self.core._asks_about_own_screen(
                "can you see the work I'm doing on my screen?"))
        self.assertTrue(self.core._asks_about_own_screen("what's on my screen?"))

    def test_synthetic_desktop_alias_is_not_a_remote_node_name(self):
        self.assertTrue(
            self.core._asks_about_own_screen("what's on my desktop screen?"))


class HandsApiTests(unittest.TestCase):
    def setUp(self):
        self.hands = Hands("zenbook")
        self.bridge = SimpleNamespace(
            alfred=SimpleNamespace(hands=self.hands))
        self.server = ThreadingHTTPServer(
            ("127.0.0.1", 0), run_server.make_handler(self.bridge))
        self.thread = threading.Thread(
            target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def post(self, path, payload):
        request = Request(
            self.url + path,
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with patch("run_server.shell_lock.is_set", return_value=False):
            with urlopen(request, timeout=5) as response:
                return json.loads(response.read())

    def test_explicit_null_minutes_creates_unlimited_machine_grant(self):
        status = self.post(
            "/api/hands/drive", {"minutes": None, "machine": "work"})
        grant = status["grants"][0]
        self.assertEqual(grant["machine"], "work")
        self.assertTrue(grant["unlimited"])
        self.assertIsNone(grant["remaining_s"])

    def test_missing_minutes_uses_default_local_timed_grant(self):
        status = self.post("/api/hands/drive", {})
        grant = status["grants"][0]
        self.assertEqual(grant["machine"], "zenbook")
        self.assertFalse(grant["unlimited"])
        self.assertGreater(grant["remaining_s"], 0)

    def test_stop_with_machine_revokes_only_that_machine(self):
        self.hands.grant(None, "work")
        self.hands.grant(5, "laptop")
        status = self.post("/api/hands/stop", {"machine": "work"})
        self.assertEqual([item["machine"] for item in status["grants"]], ["laptop"])

    def test_stop_without_machine_clears_every_grant(self):
        self.hands.grant(None, "work")
        self.hands.grant(5, "laptop")
        status = self.post("/api/hands/stop", {})
        self.assertEqual(status["grants"], [])


if __name__ == "__main__":
    unittest.main()
