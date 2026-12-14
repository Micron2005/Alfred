import base64
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from alfred.bus.local import LocalBus
from alfred.core.alfred import Alfred


PANEL_EYES_KEYS = {
    "enabled", "open", "live", "available", "looking", "frame_ago_s",
    "frame_s", "reason", "glance_s", "model", "watching", "last", "glances",
}
PANEL_LAST_KEYS = {"question", "text"}


def make_cfg(tmp):
    return {
        "core": {
            "state_db": str(Path(tmp) / "state.db"),
            "ollama_url": "http://127.0.0.1:9",
        },
        "worker": {"id": "on-request-sight"},
        "bus": {"kind": "local"},
        "sight": {"enabled": True, "model": "test-vision"},
        "presence": {"enabled": False},
    }


class OnRequestSightTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.core = Alfred(LocalBus(), make_cfg(self.tmp.name))
        self.sight = self.core.sight
        self.sight.set_open(True)

    def tearDown(self):
        self.core.state.db.close()
        self.tmp.cleanup()

    async def test_run_returns_without_grabbing_or_describing(self):
        self.sight._grab = AsyncMock()
        with patch(
            "alfred.core.sight.llm.complete", new_callable=AsyncMock
        ) as complete:
            await self.sight.run()

        self.sight._grab.assert_not_awaited()
        complete.assert_not_awaited()

    async def test_each_glance_captures_a_fresh_frame(self):
        self.sight._grab = AsyncMock(side_effect=[
            (b"first-frame", None), (b"second-frame", None),
        ])
        with patch(
            "alfred.core.sight.llm.complete", new_callable=AsyncMock,
            side_effect=["first description", "second description"],
        ) as complete:
            first = await self.sight.glance("What is open?")
            second = await self.sight.glance("What changed?")

        self.assertEqual(first, "first description")
        self.assertEqual(second, "second description")
        self.assertEqual(self.sight._grab.await_count, 2)
        self.assertEqual(
            [
                base64.b64decode(call.kwargs["images"][0])
                for call in complete.await_args_list
            ],
            [b"first-frame", b"second-frame"],
        )

    async def test_screen_question_checks_model_and_uses_one_fresh_look(self):
        self.sight._grab = AsyncMock(return_value=(b"screen-frame", None))
        self.sight._tags = Mock(return_value=["test-vision:latest"])

        async def complete(prompt, _cfg, **kwargs):
            if kwargs.get("images"):
                return "A blue terminal with a visible error."
            return "I can see the blue terminal and its error."

        with patch(
            "alfred.core.alfred.llm.complete", new_callable=AsyncMock,
            side_effect=complete,
        ) as llm_complete:
            reply = await self.core.converse("Can you see my screen?")

        self.assertEqual(reply, "I can see the blue terminal and its error.")
        self.sight._tags.assert_called_once()
        self.sight._grab.assert_awaited_once()
        self.assertEqual(llm_complete.await_count, 2)
        speech_prompt = llm_complete.await_args_list[1].args[0]
        self.assertIn("[eyes] OK (one fresh look", speech_prompt)
        self.assertIn("A blue terminal with a visible error", speech_prompt)

    def test_screen_questions_require_look_intent(self):
        asks = (
            "can you see my screen?",
            "what's on my screen",
            "look at the screen",
            "is there an error on my screen",
            "read the screen",
            "what am I looking at",
        )
        not_asks = (
            "how much is a replacement laptop screen",
            "screen protector prices",
            "my screen is cracked, where can I get it fixed",
            "screen time tips",
        )

        for message in asks:
            with self.subTest(message=message):
                self.assertTrue(
                    self.sight.asks_about_screen(message), message)
        for message in not_asks:
            with self.subTest(message=message):
                self.assertFalse(
                    self.sight.asks_about_screen(message), message)

    async def test_replacement_screen_prices_do_not_trigger_a_look(self):
        message = "replacement laptop screen prices"
        self.sight.enabled = False
        self.sight._grab = AsyncMock()
        self.assertFalse(self.core._asks_about_own_screen(message))

        with (
            patch.object(self.core, "_might_need_work", return_value=True),
            patch.object(
                self.core, "_network_capabilities",
                new_callable=AsyncMock, return_value=[],
            ),
            patch.object(
                self.core, "_offline_hands",
                new_callable=AsyncMock, return_value={},
            ),
            patch.object(
                self.core, "_machine_context",
                new_callable=AsyncMock, return_value=("", []),
            ),
            patch(
                "alfred.core.alfred.planner.plan",
                new_callable=AsyncMock, return_value=[],
            ) as plan,
            patch(
                "alfred.core.alfred.llm.complete",
                new_callable=AsyncMock, return_value="A replacement costs $100.",
            ) as complete,
        ):
            await self.core.converse(message)

        plan.assert_awaited_once()
        self.sight._grab.assert_not_awaited()
        self.assertTrue(complete.await_args_list)
        for call in complete.await_args_list:
            self.assertNotIn("[eyes]", call.args[0])

    async def test_look_away_screen_question_does_not_capture(self):
        self.sight._grab = AsyncMock()
        self.sight._tags = Mock(return_value=["test-vision:latest"])

        await self.core.converse("look away")
        self.assertFalse(self.sight.open)

        with patch(
            "alfred.core.alfred.llm.complete", new_callable=AsyncMock,
            return_value="I am looking away from the screen.",
        ) as complete:
            reply = await self.core.converse("Can you see my screen?")

        self.assertEqual(reply, "I am looking away from the screen.")
        self.sight._grab.assert_not_awaited()
        self.sight._tags.assert_not_called()
        self.assertIn(
            "[eyes] LOOKING AWAY", complete.await_args.args[0])

    async def test_missing_model_is_reported_without_grabbing(self):
        self.sight._grab = AsyncMock()
        self.sight._tags = Mock(return_value=[])

        with patch(
            "alfred.core.alfred.llm.complete", new_callable=AsyncMock,
            return_value="I cannot see the screen right now.",
        ) as complete:
            reply = await self.core.converse("Can you see my screen?")

        self.assertEqual(reply, "I cannot see the screen right now.")
        self.sight._tags.assert_called_once()
        self.sight._grab.assert_not_awaited()
        self.assertIn("vision model not pulled", complete.await_args.args[0])

    async def test_briefing_only_says_looks_happen_on_request(self):
        self.sight.available = True
        self.sight.glances.append({
            "at": time.time(), "text": "A change note from an old frame.",
            "question": None,
        })

        briefing = self.sight.briefing()

        self.assertIn("only when he asks", briefing)
        self.assertIn("fresh look", briefing)
        self.assertNotIn("A change note", briefing)
        self.assertNotIn("change notes", briefing)

    async def test_describe_camera_still_works_when_screen_sight_is_disabled(self):
        self.sight.enabled = False
        self.sight.check = AsyncMock(return_value=True)

        with patch(
            "alfred.core.sight.llm.complete", new_callable=AsyncMock,
            return_value="one person",
        ) as complete:
            result = await self.sight.describe_camera(b"camera-frame", "Who is there?")

        self.assertEqual(result, "one person")
        self.sight.check.assert_awaited_once()
        self.assertEqual(
            complete.await_args.kwargs["images"],
            [base64.b64encode(b"camera-frame").decode()],
        )

    async def test_status_keeps_server_and_panel_keys(self):
        self.sight.available = True
        self.sight.last = {
            "at": time.time(), "text": "An on-request look.",
            "question": None,
        }

        status = self.sight.status()

        self.assertTrue(PANEL_EYES_KEYS <= status.keys())
        self.assertTrue(PANEL_LAST_KEYS <= status["last"].keys())
        self.assertFalse(status["live"])


if __name__ == "__main__":
    unittest.main()
