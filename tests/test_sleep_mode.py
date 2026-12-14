import random
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, PropertyMock, patch

from alfred.bus.local import LocalBus
from alfred.core.alfred import Alfred
from alfred.core.companion import Companion
from alfred.core.state import State


class Clock:
    def __init__(self):
        self.now = datetime(2025, 1, 1, 12, 0).timestamp()

    def __call__(self):
        return self.now


class CompanionSleepTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.state = State(str(Path(self.temp_dir.name) / "state.db"))
        self.clock = Clock()

    def tearDown(self):
        self.state.db.close()
        self.temp_dir.cleanup()

    def make_companion(self, *, test_mode=False):
        return Companion(
            {"companion": {
                "mode": "normal",
                "quiet_hours": "",
                "test_mode": test_mode,
            }},
            self.state,
            llm_complete=AsyncMock(return_value="A worthwhile thought."),
            persona="A calm friend.",
            clock=self.clock,
            rng=random.Random(1),
        )

    async def test_sleep_phrases_persist_and_suppress_remarks(self):
        for phrase, expected in (
            ("I'm going to bed", "Sleep well."),
            ("Alfred, taking a nap.", "Enjoy the nap."),
            ("good night", "Sleep well."),
            ("alfred: good night", "Sleep well."),
            ("I’m going to bed", "Sleep well."),
        ):
            with self.subTest(phrase=phrase):
                self.state.set_setting("companion_asleep_since", "0")
                companion = self.make_companion()
                companion.set(mode="company")
                companion.pending = {
                    "id": "test", "created_at": self.clock() + 10,
                }

                reply = companion.command(phrase)

                self.assertTrue(reply.startswith(expected))
                self.assertEqual(companion.asleep_since, self.clock())
                self.assertEqual(
                    self.state.setting("companion_asleep_since"),
                    str(self.clock()),
                )
                self.assertEqual(companion.blocked(self.clock()), "asleep")
                self.assertEqual(
                    companion.status()["asleep_since"], self.clock())
                self.assertIsNone(companion.pending)
                companion.event("task_finished", detail="a finished task")
                self.assertIsNone(await companion.maybe_remark())
                self.assertTrue(companion.status()["asleep"])

                reloaded = self.make_companion()
                self.assertTrue(reloaded.asleep)
                self.assertEqual(reloaded.asleep_since, self.clock())

    async def test_wake_phrases_clear_sleep_and_allow_remarks(self):
        for phrase in (
            "I'm up", "I’m up", "Alfred I'm up", "good morning",
            "back from my nap", "I'm back",
        ):
            with self.subTest(phrase=phrase):
                companion = self.make_companion()
                companion.set(mode="company")
                companion.command("I'm going to bed")
                companion.set(snooze_minutes=5)

                reply = companion.command(phrase)

                self.assertEqual(
                    reply,
                    "Morning. I'll speak up again when there's something "
                    "worth saying.",
                )
                self.assertFalse(companion.asleep)
                self.assertIsNone(companion.snoozed_until)
                self.assertEqual(
                    self.state.setting("companion_asleep_since"), "0")
                companion.set(test_mode=True)
                companion.event("test")
                self.assertIsNotNone(await companion.maybe_remark())
                self.assertNotEqual(
                    companion.blocked(self.clock()), "asleep")

        awake = self.make_companion()
        awake.set(snooze_minutes=5)
        self.assertEqual(
            awake.command("I'm back"),
            "All right. I'll speak up again when there's something worth saying.",
        )
        self.assertIsNone(awake.snoozed_until)

    async def test_awake_new_wake_phrases_do_not_clear_snooze_or_state(self):
        companion = self.make_companion()
        companion.set(snooze_minutes=5)
        snoozed_until = companion.snoozed_until
        saved_asleep_since = self.state.setting("companion_asleep_since")
        saved_snooze = self.state.setting("companion_snooze_until")

        self.assertIsNone(companion.command("good morning"))

        self.assertEqual(companion.snoozed_until, snoozed_until)
        self.assertEqual(
            self.state.setting("companion_asleep_since"), saved_asleep_since)
        self.assertEqual(
            self.state.setting("companion_snooze_until"), saved_snooze)

    async def test_sleep_and_wake_phrases_require_full_matches(self):
        companion = self.make_companion()

        for phrase in (
            "I'm going to bed frame shopping tomorrow",
            "good night's sleep matters",
        ):
            with self.subTest(phrase=phrase):
                self.assertIsNone(companion.command(phrase))
                self.assertFalse(companion.asleep)

    async def test_quiet_hours_remain_configured_but_do_not_block(self):
        companion = self.make_companion()
        companion.set(quiet_hours="11:00-13:00")

        self.assertNotEqual(companion.blocked(self.clock()), "quiet hours")
        self.assertEqual(
            companion.status()["quiet_hours"], "11:00-13:00")

    async def test_sleep_in_test_mode_is_not_persisted(self):
        companion = self.make_companion(test_mode=True)

        companion.command("good night")

        self.assertTrue(companion.asleep)
        self.assertEqual(self.state.setting("companion_asleep_since"), "")


class AlfredSleepTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        base = Path(self.temp_dir.name)
        self.core = Alfred(LocalBus(), {
            "core": {
                "state_db": str(base / "state.db"),
                "artifact_dir": str(base / "artifacts"),
                "ollama_url": "http://127.0.0.1:9",
            },
            "worker": {"id": "sleep-test"},
            "sight": {"enabled": False},
            "companion": {
                "mode": "normal", "quiet_hours": "", "test_mode": False,
            },
        })

    def tearDown(self):
        self.core.state.db.close()
        self.temp_dir.cleanup()

    async def test_asleep_turn_uses_guest_context_and_keeps_notices_private(self):
        project_id = self.core.state.create_project(
            "SECRET_PROJECT_NAME", "SECRET_PROJECT_GOAL")
        self.core.state.learn("private_fact", "SECRET_FACT_VALUE")
        self.core.state.log_turn(
            "User", "SECRET_HISTORY_VALUE", project_id, at=time.time() - 60)
        self.core.state.notice(
            "test", "SECRET_NOTICE_VALUE", project_id)

        await self.core.converse("I'm going to bed", project_id)
        self.assertTrue(self.core.companion.asleep)
        self.core.state.log_turn(
            "Alfred", "SECRET_WATCH_RESULT", project_id)

        with (
            patch(
                "alfred.core.alfred.llm.complete",
                new_callable=AsyncMock,
                return_value="He's asleep at the moment.",
            ) as complete,
            patch(
                "alfred.core.alfred.planner.plan",
                new_callable=AsyncMock,
                side_effect=AssertionError("sleeping guests are not planned"),
            ) as plan,
            patch.object(
                self.core, "_pending_reroute_reply",
                new_callable=AsyncMock,
                side_effect=AssertionError("sleeping guests are not rerouted"),
            ) as reroute,
            patch.object(
                self.core.presence, "briefing", return_value="Presence context."
            ),
            patch.object(
                self.core.state, "undelivered",
                side_effect=AssertionError("guest context must omit notices"),
            ) as undelivered,
            patch.object(
                self.core.state, "mark_delivered",
                side_effect=AssertionError("guest turns preserve notices"),
            ) as mark_delivered,
            patch.object(
                self.core.memory, "note_asked",
                side_effect=AssertionError("guest turns do not teach memory"),
            ) as note_asked,
            patch.object(
                self.core, "_learn_style_in_background",
                side_effect=AssertionError("guest turns do not learn style"),
            ) as learn_style,
            patch.object(
                self.core, "_learn_in_background",
                side_effect=AssertionError("guest turns do not learn facts"),
            ) as learn_facts,
        ):
            reply = await self.core.converse(
                "hi, is Mukarram around?", project_id)

        self.assertEqual(reply, "He's asleep at the moment.")
        prompt = complete.await_args.args[0]
        self.assertIn("The owner is asleep (since ", prompt)
        self.assertIn("Presence context.", prompt)
        self.assertIn("Recognising someone grants no permissions.", prompt)
        for secret in (
            "SECRET_PROJECT_NAME", "SECRET_PROJECT_GOAL",
            "SECRET_FACT_VALUE", "SECRET_HISTORY_VALUE",
            "SECRET_NOTICE_VALUE", "SECRET_WATCH_RESULT",
        ):
            with self.subTest(secret=secret):
                self.assertNotIn(secret, prompt)
        plan.assert_not_awaited()
        reroute.assert_not_awaited()
        undelivered.assert_not_called()
        mark_delivered.assert_not_called()
        note_asked.assert_not_called()
        learn_style.assert_not_called()
        learn_facts.assert_not_called()
        self.assertEqual(
            [notice["body"] for notice in self.core.state.undelivered()],
            ["SECRET_NOTICE_VALUE"],
        )
        turns = self.core.state.recent_turns_at(project_id, limit=10)
        self.assertTrue(any(
            role == "User" and body == "hi, is Mukarram around?"
            and via == "guest"
            for role, body, _at, via in turns
        ))
        self.assertTrue(any(
            role == "Alfred" and body == "He's asleep at the moment."
            and via == "guest"
            for role, body, _at, via in turns
        ))

        await self.core.converse("I'm up", project_id)
        with patch(
            "alfred.core.alfred.llm.complete",
            new_callable=AsyncMock,
            return_value="Welcome back.",
        ) as complete:
            await self.core.converse("hello", project_id)
        self.assertIn(
            "SECRET_PROJECT_NAME", complete.await_args.args[0])
        self.assertNotIn(
            "hi, is Mukarram around?", complete.await_args.args[0])
        self.assertNotIn(
            "He's asleep at the moment.", complete.await_args.args[0])

    async def test_face_greeting_is_suppressed_while_asleep(self):
        self.core.companion.command("nap time")
        face_result = {"greet": {"absent_s": None}}

        with (
            patch.object(
                type(self.core.presence), "can_observe",
                new_callable=PropertyMock, return_value=True,
            ),
            patch.object(self.core.presence, "analyze", return_value=[]),
            patch.object(self.core.presence, "analysis_succeeded"),
            patch.object(
                self.core.presence, "observe_faces", return_value=face_result,
            ),
            patch.object(
                self.core, "greet", new_callable=AsyncMock,
                return_value="Hello.",
            ) as greet,
        ):
            result = await self.core.presence_frame(b"frame")
            self.assertNotIn("greeting", result)
            greet.assert_not_awaited()

            self.core.companion.command("I'm up")
            result = await self.core.presence_frame(b"frame")

        self.assertEqual(result["greeting"], "Hello.")
        greet.assert_awaited_once()

    async def test_awake_good_morning_uses_normal_conversation(self):
        project_id = self.core.state.create_project(
            "NORMAL_PROJECT_NAME", "A normal project briefing.")
        self.assertIsNone(self.core.companion.command("good morning"))
        self.core.companion.set(snooze_minutes=5)
        snoozed_until = self.core.companion.snoozed_until
        saved_asleep_since = self.core.state.setting("companion_asleep_since")
        saved_snooze = self.core.state.setting("companion_snooze_until")

        with patch(
            "alfred.core.alfred.llm.complete",
            new_callable=AsyncMock,
            return_value="Good morning.",
        ) as complete:
            reply = await self.core.converse("good morning", project_id)

        self.assertEqual(reply, "Good morning.")
        prompt = complete.await_args.args[0]
        self.assertIn("NORMAL_PROJECT_NAME", prompt)
        self.assertNotIn("The owner is asleep", prompt)
        self.assertEqual(self.core.companion.snoozed_until, snoozed_until)
        self.assertEqual(
            self.core.state.setting("companion_asleep_since"),
            saved_asleep_since,
        )
        self.assertEqual(
            self.core.state.setting("companion_snooze_until"), saved_snooze)
        complete.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
