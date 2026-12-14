import asyncio
import json
import random
import tempfile
import threading
import unittest
from contextlib import ExitStack
from datetime import datetime
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from unittest.mock import AsyncMock, Mock, patch

import run_server
from alfred.bus.local import LocalBus
from alfred.contracts import Task
from alfred.core.alfred import Alfred
from alfred.core.companion import (
    EVENT_LINE, REMARK_ASK, REMARK_RULES, TEST_PROJECT, TEST_RECENT, Companion,
)
from alfred.core.state import State


class Clock:
    def __init__(self, now=None):
        self.now = now if now is not None else datetime(
            2025, 1, 1, 12, 0).timestamp()

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class FakeLLM:
    def __init__(self, reply="A short observation."):
        self.reply = reply
        self.prompts = []
        self.callback = None

    async def __call__(self, prompt, cfg, **kwargs):
        self.prompts.append((prompt, cfg, kwargs))
        if self.callback:
            self.callback()
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


class FixedRng:
    def __init__(self, value=0.0, choice_index=0):
        self.value = value
        self.choice_index = choice_index

    def random(self):
        return self.value

    def choice(self, values):
        return values[self.choice_index]

    def uniform(self, start, end):
        return start + (end - start) * self.value


class CompanionUnitTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.state = State(str(Path(self.temp_dir.name) / "state.db"))
        self.clock = Clock()
        self.llm = FakeLLM()
        self.cfg = {
            "companion": {
                "mode": "normal",
                "quiet_hours": "",
                "test_mode": False,
            }
        }
        self.companion = self.make_companion()

    def tearDown(self):
        self.state.db.close()
        self.temp_dir.cleanup()

    def make_companion(self, *, llm=None, rng=None, busy=None, cfg=None):
        return Companion(
            cfg or self.cfg,
            self.state,
            llm_complete=llm or self.llm,
            persona="A calm friend.",
            clock=self.clock,
            rng=rng or random.Random(4),
            busy=busy or (lambda: False),
        )

    def test_parse_command_normalizes_apostrophes_and_alfred_prefixes(self):
        parse = self.companion._parse_command
        self.assertEqual(parse("I’m up"), "i'm up")
        self.assertEqual(parse("Alfred I'm up"), "i'm up")
        self.assertEqual(parse("alfred: good night"), "good night")
        self.assertEqual(parse("I’m going to bed"), "i'm going to bed")
        self.assertEqual(parse("Alfred's quiet mode"), "alfred's quiet mode")

    async def test_modes_cooldowns_daily_limit_and_blocking_order(self):
        busy = [False]
        companion = self.make_companion(busy=lambda: busy[0])
        companion.set(mode="quiet", quiet_hours="22:00-08:00")
        self.assertEqual(companion.blocked(self.clock()), "quiet mode")

        companion.set(mode="normal")
        companion.activity(visible=True)
        self.clock.now = datetime(2025, 1, 1, 22, 30).timestamp()
        self.assertIsNone(companion.blocked(self.clock()))
        self.clock.now = datetime(2025, 1, 2, 7, 59).timestamp()
        self.assertIsNone(companion.blocked(self.clock()))
        self.clock.now = datetime(2025, 1, 2, 8, 0).timestamp()
        self.assertIsNone(companion.blocked(self.clock()))

        companion.set(quiet_hours="")
        companion.set(snooze_minutes=5)
        companion.activity(speaking=True)
        self.assertEqual(companion.blocked(self.clock()), "snoozed")
        self.clock.advance(5 * 60 + 1)
        companion.activity(speaking=True)
        self.assertEqual(companion.blocked(self.clock()), "he's speaking")
        companion.activity(speaking=False)
        busy[0] = True
        self.assertEqual(companion.blocked(self.clock()), "you're mid-reply")
        busy[0] = False

        self.state.log_turn("User", "just spoke", at=self.clock() - 30)
        self.assertEqual(companion.blocked(self.clock()), "talked just now")
        self.clock.advance(100)
        companion.last_at = self.clock() - 60
        self.assertEqual(companion.blocked(self.clock()), "cooldown")
        companion.last_at = self.clock() - 46 * 60
        companion._daily_times = [self.clock() - 200 for _ in range(6)]
        self.state.log_turn("User", "after the remark", at=self.clock() - 100)
        self.assertEqual(companion.blocked(self.clock()), "daily limit")

        companion.set(test_mode=True)
        companion.last_at = self.clock()
        companion._daily_times = [self.clock() for _ in range(20)]
        self.state.log_turn("User", "still recent", at=self.clock())
        self.assertIsNone(companion.blocked(self.clock()))

    async def test_event_keeps_only_latest_and_test_mode_filters_events(self):
        companion = self.companion
        companion.event("project_opened", project_id="first", detail="one")
        companion.event("task_finished", project_id="second", detail="code.write ok")
        self.assertEqual(companion._event["kind"], "task_finished")
        self.assertEqual(companion._event["project_id"], "second")

        companion.set(test_mode=True)
        self.assertIsNone(companion._event)
        companion.event("project_opened", project_id="real-project")
        self.assertIsNone(companion._event)
        companion.event("test")
        self.assertEqual(companion._event["kind"], "test")

    async def test_waiting_for_user_until_a_turn_follows_last_delivery(self):
        self.companion.event("task_finished", detail="code.write ok")
        remark = await self.companion.maybe_remark()
        self.assertIsNotNone(remark)
        self.assertTrue(self.companion.take(remark["id"], delivered=True))
        self.assertEqual(
            self.companion.blocked(self.clock()), "waiting for you")

        self.clock.advance(46 * 60)
        self.assertEqual(
            self.companion.blocked(self.clock()), "waiting for you")
        self.assertIsNone(
            self.companion._next_ok_at(self.clock(), "waiting for you"))

        self.state.log_turn("User", "Thanks.", at=self.clock())
        self.clock.advance(91)
        self.assertIsNone(self.companion.blocked(self.clock()))

    async def test_persisted_delivery_starts_with_two_unanswered_remarks(self):
        self.companion.event("task_finished", detail="code.write ok")
        remark = await self.companion.maybe_remark()
        self.assertTrue(self.companion.take(remark["id"], delivered=True))

        reloaded = self.make_companion()

        self.assertEqual(reloaded._unanswered, 2)
        self.assertEqual(reloaded.blocked(self.clock()), "waiting for you")

    async def test_test_mode_is_not_blocked_by_waiting_for_user(self):
        self.companion.set(test_mode=True)
        self.companion._daily_times = [self.clock()]
        self.assertIsNone(self.companion.blocked(self.clock()))

    async def test_topics_are_validated_saved_and_returned(self):
        status = self.companion.set(topics=["  history  ", " engineering "])
        self.assertEqual(status["topics"], ["history", "engineering"])
        self.assertEqual(
            json.loads(self.state.setting("companion_topics")),
            ["history", "engineering"],
        )
        reloaded = self.make_companion()
        self.assertEqual(reloaded.status()["topics"], ["history", "engineering"])

        for topics in (
            "history", [" "], ["x" * 61], ["topic"] * 9, ["topic", 3],
        ):
            with self.subTest(topics=topics), self.assertRaises(ValueError):
                self.companion.set(topics=topics)

    async def test_topics_are_added_to_curious_remark_prompt(self):
        companion = self.make_companion(rng=FixedRng(value=0.99))
        companion.set(topics=["astronomy", "old maps"])
        companion.event("task_finished", detail="code.write ok")

        remark = await companion.maybe_remark()

        self.assertEqual(remark["kind"], "curious")
        prompt = self.llm.prompts[-1][0]
        self.assertIn(
            "He has said he is happy to hear about: astronomy, old maps. "
            "You may pick one of these, or something else genuinely interesting.",
            prompt,
        )

    async def test_topics_changed_in_test_mode_are_not_saved(self):
        self.companion.set(topics=["history"])
        saved = self.state.setting("companion_topics")

        self.companion.set(test_mode=True)
        status = self.companion.set(topics=["astronomy"])

        self.assertEqual(status["topics"], ["astronomy"])
        self.assertEqual(self.state.setting("companion_topics"), saved)

    async def test_activity_speaking_report_expires_after_twenty_seconds(self):
        companion = self.companion
        companion.activity(speaking=True)
        self.assertEqual(companion.blocked(self.clock()), "he's speaking")
        self.clock.advance(21)
        self.assertIsNone(companion.blocked(self.clock()))
        companion.activity(speaking=False, visible=True)
        self.assertEqual(companion._visible_at, self.clock())
        companion.activity(visible=False)
        self.assertIsNone(companion._visible_at)
        with self.assertRaises(ValueError):
            companion.activity(speaking="yes")

    async def test_remark_prompt_uses_project_context_and_limits_output(self):
        project_id = self.state.create_project(
            "Small Telescope", "Make a portable telescope mount.")
        for index in range(6):
            self.state.record_decision(
                project_id, f"Decision {index}", "A reason")
        self.state.ask(project_id, "Where should the tripod brace go?")
        for index in range(7):
            self.state.log_step(project_id, "done", f"Step {index}")
        self.state.learn("favorite_color", "teal")
        self.state.log_turn(
            "User", "The portable mount is taking shape.",
            project_id, at=self.clock() - 200,
        )
        self.state.log_turn(
            "Alfred", "The brace still needs a place.",
            project_id, at=self.clock() - 150,
        )
        self.llm.reply = (
            "**The base is unusually compact.** The brace may need a wider "
            "landing. This third sentence should be removed."
        )
        self.companion.event("project_opened", project_id=project_id)

        remark = await self.companion.maybe_remark()

        self.assertEqual(
            remark["text"],
            "The base is unusually compact. The brace may need a wider landing.",
        )
        prompt, cfg, kwargs = self.llm.prompts[0]
        self.assertIs(cfg, self.cfg)
        self.assertEqual(kwargs, {"system": "A calm friend.", "timeout": 120})
        self.assertIn("Project: Small Telescope", prompt)
        self.assertIn("Goal: Make a portable telescope mount.", prompt)
        self.assertNotIn("Decision 0", prompt)
        self.assertIn("Decision 5", prompt)
        self.assertNotIn("Step 0", prompt)
        self.assertIn("Step 6", prompt)
        self.assertIn("Where should the tripod brace go?", prompt)
        self.assertIn("User: The portable mount is taking shape.", prompt)
        self.assertNotIn("favorite_color", prompt)
        self.assertNotIn("teal", prompt)
        self.assertIn("Things you said lately:\nnothing yet", prompt)
        self.assertTrue(prompt.endswith(
            f"\n\n{REMARK_ASK[remark['kind']]}\n\n{REMARK_RULES}"))

    async def test_event_kind_weights_and_pause_without_project(self):
        project_id = self.state.create_project("Desk", "Organize the desk.")
        companion = self.make_companion(rng=FixedRng(0.2))
        self.assertEqual(
            companion._pick_kind({"kind": "project_opened", "project_id": project_id}),
            "project",
        )
        companion.rng = FixedRng(0.7)
        self.assertEqual(
            companion._pick_kind({"kind": "task_finished", "project_id": project_id}),
            "dry",
        )
        companion.rng = FixedRng(0.9)
        self.assertEqual(
            companion._pick_kind({"kind": "pause", "project_id": None}),
            "curious",
        )
        companion.rng = FixedRng(choice_index=2)
        self.assertEqual(companion._pick_kind({"kind": "test"}), "curious")
        self.assertEqual(
            EVENT_LINE["task_finished"].format(detail="code.write ok"),
            "A piece of work just finished: code.write ok.",
        )

    async def test_company_whim_can_speak_without_a_prior_user_turn(self):
        companion = self.make_companion(rng=FixedRng(value=0.5))
        companion.set(mode="company", quiet_hours="")
        companion.activity(visible=True)

        self.assertIsNone(await companion.maybe_remark())
        self.assertEqual(companion._next_whim_at, self.clock() + 12 * 60)

        self.clock.advance(12 * 60 + 1)
        companion.activity(visible=True)
        remark = await companion.maybe_remark()

        self.assertIsNotNone(remark)
        self.assertEqual(remark["event"]["kind"], "whim")
        self.assertIsNone(remark["event"]["project_id"])
        self.assertEqual(self.state.count_turns("User"), 0)
        self.assertIn(EVENT_LINE["whim"], self.llm.prompts[-1][0])

    async def test_normal_mode_does_not_schedule_whims(self):
        companion = self.make_companion(rng=FixedRng(value=0.5))
        companion.activity(visible=True)
        self.assertIsNone(await companion.maybe_remark())

        self.clock.advance(20 * 60)
        companion.activity(visible=True)

        self.assertIsNone(await companion.maybe_remark())
        self.assertIsNone(companion._next_whim_at)

    async def test_company_whims_ignore_quiet_hours_but_obey_snooze(self):
        companion = self.make_companion(rng=FixedRng(value=0.5))
        companion.set(mode="company", quiet_hours="11:00-13:00")
        companion.activity(visible=True)
        companion._next_whim_at = self.clock() - 1

        remark = await companion.maybe_remark()
        self.assertIsNotNone(remark)
        self.assertEqual(remark["event"]["kind"], "whim")

        companion.set(quiet_hours="")
        companion.set(snooze_minutes=5)
        companion.activity(visible=True)
        companion._next_whim_at = self.clock() - 1

        self.assertIsNone(await companion.maybe_remark())

    async def test_company_whims_require_a_recently_visible_panel(self):
        companion = self.make_companion(rng=FixedRng(value=0.5))
        companion.set(mode="company", quiet_hours="")
        companion.activity(visible=True)
        self.clock.advance(61)

        self.assertIsNone(await companion.maybe_remark())
        self.assertIsNone(companion._next_whim_at)

    async def test_whim_kind_weights_and_test_mode_can_choose_musing(self):
        companion = self.companion
        for value, expected in (
            (0.1, "musing"),
            (0.5, "curious"),
            (0.8, "dry"),
            (0.95, "musing"),
        ):
            with self.subTest(value=value):
                companion.rng = FixedRng(value=value)
                self.assertEqual(
                    companion._pick_kind({"kind": "whim", "project_id": None}),
                    expected,
                )

        project_id = self.state.create_project("Desk", "Organize the desk.")
        companion.rng = FixedRng(value=0.95)
        self.assertEqual(
            companion._pick_kind({"kind": "whim", "project_id": project_id}),
            "project",
        )
        companion.set(test_mode=True)
        companion.rng = FixedRng(choice_index=3)
        self.assertEqual(companion._pick_kind({"kind": "test"}), "musing")

    async def test_company_allows_two_unanswered_delivered_remarks(self):
        companion = self.make_companion(rng=FixedRng(value=0.1))
        companion.set(mode="company", quiet_hours="")
        companion.activity(visible=True)
        self.assertIsNone(await companion.maybe_remark())

        self.clock.advance(7 * 60 + 13)
        companion.activity(visible=True)
        first = await companion.maybe_remark()
        self.assertEqual(first["event"]["kind"], "whim")
        self.assertTrue(companion.take(first["id"], delivered=True))
        self.assertEqual(companion._unanswered, 1)

        self.clock.advance(7 * 60 + 13)
        companion.activity(visible=True)
        second = await companion.maybe_remark()
        self.assertEqual(second["event"]["kind"], "whim")
        self.assertTrue(companion.take(second["id"], delivered=True))
        self.assertEqual(companion._unanswered, 2)

        self.clock.advance(7 * 60 + 13)
        self.assertEqual(companion.blocked(self.clock()), "waiting for you")

        self.state.log_turn("User", "Thanks.", at=self.clock())
        companion.user_turn()
        self.clock.advance(91)
        companion.activity(visible=True)

        self.assertIsNone(companion.blocked(self.clock()))
        self.assertIsNotNone(await companion.maybe_remark())

    async def test_pause_requires_visible_panel_and_a_sufficient_silence(self):
        self.state.log_turn(
            "User", "Let me think.", at=self.clock() - 13 * 60)
        self.companion.activity(visible=False)
        self.assertIsNone(await self.companion.maybe_remark())
        self.companion.activity(visible=True)

        remark = await self.companion.maybe_remark()

        self.assertIsNotNone(remark)
        self.assertEqual(remark["event"]["kind"], "pause")
        self.assertIn("for 13 minutes", self.llm.prompts[0][0])
        self.companion.take(remark["id"], delivered=False)
        self.assertIsNone(await self.companion.maybe_remark())

    async def test_pass_consumes_event_and_starts_cooldown(self):
        self.llm.reply = "P.A.S.S!!!"
        self.companion.event("task_finished", detail="code.write ok")

        self.assertIsNone(await self.companion.maybe_remark())

        self.assertIsNone(self.companion.pending)
        self.assertIsNone(self.companion._event)
        self.assertEqual(self.companion.last_at, self.clock())
        self.assertEqual(self.companion.blocked(self.clock()), "cooldown")

    async def test_new_block_while_generating_prevents_storage(self):
        self.llm.callback = lambda: self.companion.activity(speaking=True)
        self.companion.event("task_finished", detail="code.write ok")

        self.assertIsNone(await self.companion.maybe_remark())

        self.assertIsNone(self.companion.pending)
        self.assertEqual(self.companion.blocked(self.clock()), "he's speaking")
        self.assertEqual(self.companion._event["kind"], "task_finished")

    async def test_concurrent_remark_checks_do_not_generate_twice(self):
        started = asyncio.Event()
        release = asyncio.Event()
        calls = []

        async def complete(*_args, **_kwargs):
            calls.append(True)
            started.set()
            await release.wait()
            return "One observation."

        self.companion.llm_complete = complete
        self.companion.event("task_finished", detail="code.write ok")
        first = asyncio.create_task(self.companion.maybe_remark())
        await started.wait()
        second = asyncio.create_task(self.companion.maybe_remark())
        release.set()
        first_result, second_result = await asyncio.gather(first, second)

        self.assertIsNotNone(first_result)
        self.assertIsNone(second_result)
        self.assertEqual(len(calls), 1)

    async def test_test_mode_uses_fake_context_and_does_not_touch_database(self):
        project_id = self.state.create_project(
            "Real workshop", "Real project goal.")
        self.state.learn("favorite_color", "teal")
        self.state.set_setting("companion_mode", "normal")
        self.state.set_setting("companion_quiet_hours", "")
        before = [
            tuple(row) for row in self.state.db.execute(
                "SELECT key,value FROM settings ORDER BY key")
        ]
        companion = self.make_companion()
        companion.set(test_mode=True)
        companion.event("project_opened", project_id=project_id)
        companion.event("test")

        remark = await companion.maybe_remark()

        prompt = self.llm.prompts[0][0]
        self.assertIn(TEST_PROJECT["name"], prompt)
        self.assertIn(TEST_RECENT, prompt)
        self.assertNotIn("Real workshop", prompt)
        self.assertNotIn("Real project goal", prompt)
        self.assertNotIn("favorite_color", prompt)
        self.assertNotIn("teal", prompt)
        self.assertTrue(companion.take(remark["id"], delivered=True))
        self.assertEqual(self.state.count_turns("Alfred"), 0)
        after = [
            tuple(row) for row in self.state.db.execute(
                "SELECT key,value FROM settings ORDER BY key")
        ]
        self.assertEqual(after, before)

    async def test_test_mode_change_during_generation_does_not_store_remark(self):
        self.companion.set(test_mode=True)
        self.companion.event("test")
        self.companion.last_at = self.clock() - 3600
        self.companion.recent = ["Earlier remark."]
        self.companion._daily_times = [self.clock() - 3600]
        event = self.companion._event
        before_settings = [
            tuple(row) for row in self.state.db.execute(
                "SELECT key,value FROM settings ORDER BY key")
        ]
        before_recent = list(self.companion.recent)
        before_daily_times = list(self.companion._daily_times)
        before_last_at = self.companion.last_at
        self.llm.callback = lambda: setattr(self.companion, "test_mode", False)

        self.assertIsNone(await self.companion.maybe_remark())

        self.assertIsNone(self.companion.pending)
        self.assertIs(self.companion._event, event)
        self.assertEqual(self.companion.last_at, before_last_at)
        self.assertEqual(self.companion.recent, before_recent)
        self.assertEqual(self.companion._daily_times, before_daily_times)
        self.assertEqual(
            [
                tuple(row) for row in self.state.db.execute(
                    "SELECT key,value FROM settings ORDER BY key")
            ],
            before_settings,
        )
        self.assertEqual(self.state.count_turns("Alfred"), 0)

    async def test_commands_are_anchored_and_settings_reload(self):
        for phrase in (
            "quiet for a bit", "be quiet", "shh", "hush",
            "give me some quiet", "leave me alone for a while",
            "not now", "Alfred, shh",
        ):
            with self.subTest(phrase=phrase):
                self.companion.set(snooze_minutes=0)
                self.assertIsNotNone(self.companion.command(phrase))
                self.assertEqual(
                    self.companion.snoozed_until, self.clock() + 60 * 60)
        self.companion.command("quiet for 12 minutes")
        self.assertEqual(
            self.companion.snoozed_until, self.clock() + 12 * 60)
        self.companion.command("quiet for 2 hours")
        self.assertEqual(
            self.companion.snoozed_until, self.clock() + 2 * 60 * 60)
        for phrase in ("you can talk again", "I'm back", "unmute"):
            self.assertIsNotNone(self.companion.command(phrase))
            self.assertIsNone(self.companion.snoozed_until)
        self.assertIsNotNone(self.companion.command("quiet mode"))
        self.assertEqual(self.companion.mode, "quiet")
        self.assertIsNotNone(self.companion.command("normal mode"))
        self.assertEqual(self.companion.mode, "normal")
        self.assertIsNotNone(self.companion.command("keep me company"))
        self.assertEqual(self.companion.mode, "company")
        self.assertIsNone(self.companion.command("be quiet about the PR"))
        self.assertIsNone(self.companion.command("I'll keep you company later"))

        self.companion.set(
            mode="company", quiet_hours="21:30-07:30", snooze_minutes=20)
        reloaded = self.make_companion()
        self.assertEqual(reloaded.mode, "company")
        self.assertEqual(reloaded.quiet_hours, "21:30-07:30")
        self.assertEqual(reloaded.snoozed_until, self.companion.snoozed_until)
        reloaded.set(test_mode=True)
        reloaded.set(mode="quiet", quiet_hours="")
        reloaded.set(test_mode=False)
        self.assertEqual(reloaded.mode, "company")
        self.assertEqual(reloaded.quiet_hours, "21:30-07:30")

        with self.assertRaises(ValueError):
            self.companion.set(mode="friendly")
        with self.assertRaises(ValueError):
            self.companion.set(quiet_hours="25:00-08:00")
        with self.assertRaises(ValueError):
            self.companion.set(test_mode="yes")
        with self.assertRaises(ValueError):
            self.companion.set(snooze_minutes=True)

    async def test_stop_talking_phrases_snooze_and_negations_do_not(self):
        for phrase in (
            "Please stop talking",
            "No, not at the moment. Please stop talking.",
            "stop talking",
            "that's enough",
            "Alfred, shut up",
        ):
            with self.subTest(phrase=phrase):
                self.companion.set(snooze_minutes=0)
                self.assertIsNotNone(self.companion.command(phrase))
                self.assertEqual(
                    self.companion.snoozed_until, self.clock() + 60 * 60)

        for phrase in (
            "don't stop talking",
            "stop talking about the case and check the fit",
            "not at the moment",
        ):
            with self.subTest(phrase=phrase):
                self.companion.set(snooze_minutes=0)
                self.assertIsNone(self.companion.command(phrase))
                self.assertIsNone(self.companion.snoozed_until)

    async def test_test_mode_settings_reload_from_config_defaults(self):
        companion = self.make_companion(cfg={
            "companion": {
                "mode": "normal",
                "quiet_hours": "22:00-08:00",
                "test_mode": False,
            }
        })
        companion.set(test_mode=True)
        companion.set(mode="company", quiet_hours="")

        companion.set(test_mode=False)

        self.assertEqual(companion.mode, "normal")
        self.assertEqual(companion.quiet_hours, "22:00-08:00")

    async def test_pending_delivery_dismissal_expiry_and_new_user_turn(self):
        project_id = self.state.create_project("Desk", "Organize the desk.")
        self.companion.event("project_opened", project_id=project_id)
        delivered = await self.companion.maybe_remark()
        self.assertTrue(self.companion.take(delivered["id"], delivered=True))
        self.assertEqual(
            self.state.recent_turns(project_id, 1),
            [("Alfred", delivered["text"])],
        )

        self.clock.advance(46 * 60)
        self.state.log_turn(
            "User", "Thanks for the thought.", project_id, at=self.clock())
        self.clock.advance(91)
        self.companion.event("task_finished", project_id=project_id)
        dismissed = await self.companion.maybe_remark()
        self.assertTrue(self.companion.take(dismissed["id"], delivered=False))
        self.assertEqual(self.state.count_turns("Alfred"), 1)

        self.clock.advance(46 * 60)
        self.state.log_turn(
            "User", "I see.", project_id, at=self.clock())
        self.clock.advance(91)
        self.companion.event("task_finished", project_id=project_id)
        expired = await self.companion.maybe_remark()
        self.clock.advance(180)
        self.assertIsNone(self.companion.status()["pending"])
        self.assertFalse(self.companion.take(expired["id"], delivered=True))

        self.clock.advance(46 * 60)
        self.state.log_turn(
            "User", "Carry on.", project_id, at=self.clock())
        self.clock.advance(91)
        self.companion.event("task_finished", project_id=project_id)
        replaced = await self.companion.maybe_remark()
        self.clock.advance(1)
        self.state.log_turn("User", "another question", project_id, at=self.clock())
        self.companion.user_turn()
        self.assertIsNone(self.companion.pending)
        self.assertFalse(self.companion.take(replaced["id"], delivered=True))

    async def test_waiting_for_you_tracks_only_delivered_remarks(self):
        self.companion.event("task_finished", detail="first result")
        dismissed = await self.companion.maybe_remark()
        self.assertIsNotNone(dismissed)
        self.assertTrue(self.companion.take(dismissed["id"], delivered=False))

        self.clock.advance(46 * 60)
        self.companion.event("task_finished", detail="second result")
        delivered = await self.companion.maybe_remark()
        self.assertIsNotNone(delivered)
        self.assertTrue(self.companion.take(delivered["id"], delivered=True))
        self.assertEqual(self.companion.blocked(self.clock()), "waiting for you")

        self.state.log_turn("User", "Thanks, I see.", at=self.clock())
        self.clock.advance(91)
        self.assertNotEqual(self.companion.blocked(self.clock()), "waiting for you")

    async def test_snooze_drops_pending_companion_remark(self):
        self.companion.event("task_finished", detail="code.write ok")
        remark = await self.companion.maybe_remark()

        self.assertIsNotNone(remark)
        self.companion.command("quiet for a bit")

        self.assertIsNone(self.companion.status()["pending"])
        self.assertFalse(self.companion.take(remark["id"], delivered=True))
        self.assertEqual(self.state.count_turns("Alfred"), 0)

    async def test_quiet_mode_drops_pending_companion_remark(self):
        self.companion.event("task_finished", detail="code.write ok")
        remark = await self.companion.maybe_remark()

        self.assertIsNotNone(remark)
        self.companion.command("quiet mode")

        self.assertIsNone(self.companion.status()["pending"])
        self.assertFalse(self.companion.take(remark["id"], delivered=True))
        self.assertEqual(self.state.count_turns("Alfred"), 0)


class AlfredCompanionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.base = Path(self.temp_dir.name)
        self.cfg = {
            "core": {
                "state_db": str(self.base / "state.db"),
                "artifact_dir": str(self.base / "artifacts"),
                "ollama_url": "http://127.0.0.1:9",
            },
            "worker": {"id": "companion-test"},
            "sight": {"enabled": False},
            "companion": {
                "mode": "normal", "quiet_hours": "", "test_mode": False,
            },
        }
        self.core = Alfred(LocalBus(), self.cfg)

    def tearDown(self):
        self.core.state.db.close()
        self.temp_dir.cleanup()

    async def test_companion_commands_are_model_free_and_project_open_fires_event(self):
        with patch(
            "alfred.core.alfred.llm.complete",
            new_callable=AsyncMock,
            side_effect=AssertionError("the command must not call the model"),
        ) as complete, patch(
            "alfred.core.alfred.planner.plan",
            new_callable=AsyncMock,
            side_effect=AssertionError("the command must not call the planner"),
        ) as plan:
            reply = await self.core.converse("keep me company")
        self.assertEqual(reply, "I'll keep you company.")
        complete.assert_not_awaited()
        plan.assert_not_awaited()

        project_id = self.core.state.create_project(
            "Companion project", "A project for this test.")
        with patch(
            "alfred.core.alfred.llm.complete",
            new_callable=AsyncMock,
            return_value="A concise greeting.",
        ):
            await self.core.converse("resume project Companion project")
        self.assertEqual(self.core.active_project, project_id)
        self.assertEqual(self.core.companion._event["kind"], "project_opened")
        self.assertEqual(
            self.core.companion._event["project_id"], project_id)

    async def test_pending_cat_handoff_does_not_block_regular_conversation(self):
        self.core.cat.ask("Which parts should I use?", None)
        with patch(
            "alfred.core.alfred.llm.complete",
            new_callable=AsyncMock,
            return_value="hi",
        ) as complete, patch(
            "alfred.core.alfred.planner.plan",
            new_callable=AsyncMock,
            side_effect=AssertionError("hello needs no plan"),
        ) as plan:
            reply = await self.core.converse("hello")
        self.assertEqual(reply, "hi")
        complete.assert_awaited()
        plan.assert_not_awaited()
        self.assertEqual(self.core.cat.list()[0]["status"], "pending")

    async def test_user_turn_drops_pending_companion_remark(self):
        self.core.companion.pending = {
            "id": "deadbeef",
            "kind": "dry",
            "text": "A remark.",
            "event": {"kind": "task_finished", "project_id": None},
            "created_at": self.core._asked_at - 1,
            "test": False,
        }
        with patch(
            "alfred.core.alfred.llm.complete",
            new_callable=AsyncMock,
            return_value="hi",
        ):
            await self.core.converse("hello")
        self.assertIsNone(self.core.companion.pending)

    async def test_task_finished_event_is_emitted_without_dispatching(self):
        spoken = Task(capability="speech.synthesize", prompt="say the remark")
        self.core.state.enqueue(spoken)
        self.core.state.finish(spoken.id, "ok", summary="spoken")
        screen = Task(capability="screen.grab", prompt="look at screen")
        self.core.state.enqueue(screen)
        self.core.state.finish(screen.id, "ok", summary="captured")

        await self.core._tick()

        self.assertIsNone(self.core.companion._event)
        self.assertIn(spoken.id, self.core._companion_seen_finished_ids)
        self.assertIn(screen.id, self.core._companion_seen_finished_ids)

        task = Task(capability="code.write", prompt="write a test")
        self.core.state.enqueue(task)
        self.core.state.finish(task.id, "ok", summary="done")

        await self.core._tick()

        self.assertEqual(self.core.companion._event["kind"], "task_finished")
        self.assertEqual(self.core.companion._event["detail"], "code.write ok")
        self.assertIsNone(self.core.companion._event["project_id"])

    async def test_remarks_through_alfred_never_create_tasks_or_actions(self):
        clock = Clock(1_700_000_000)
        self.core.companion.clock = clock
        self.core.companion.quiet_hours = ""
        self.core.companion.mode = "company"
        with patch(
            "alfred.core.alfred.llm.complete",
            new_callable=AsyncMock,
            return_value="A worthwhile thought.",
        ), patch.object(
            self.core.bus, "submit", new_callable=AsyncMock,
        ) as submit:
            for _ in range(3):
                self.core.companion.event(
                    "task_finished", detail="code.write ok")
                remark = await self.core.companion.maybe_remark()
                self.assertIsNotNone(remark)
                self.core.companion.take(remark["id"], delivered=False)
                clock.advance(91)
                self.core.state.log_turn("User", "Go on.", at=clock())
                clock.advance(13 * 60)

        self.assertEqual(self.core.state.recent_tasks(None), [])
        self.assertEqual(self.core.state.pending_actions(), [])
        submit.assert_not_awaited()


class CompanionHTTPTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.base = Path(self.temp_dir.name)
        cfg = {
            "core": {
                "state_db": str(self.base / "state.db"),
                "artifact_dir": str(self.base / "artifacts"),
                "ollama_url": "http://127.0.0.1:9",
            },
            "worker": {"id": "companion-http"},
            "bus": {"kind": "local", "url": "nats://127.0.0.1:4222"},
            "sight": {"enabled": False},
            "companion": {
                "mode": "normal", "quiet_hours": "", "test_mode": False,
            },
        }
        self.core = Alfred(LocalBus(), cfg)
        self.loop = asyncio.new_event_loop()
        self.loop_thread = threading.Thread(
            target=self._run_loop, daemon=True)
        self.loop_thread.start()
        self.bridge = run_server.Bridge(self.core, self.loop)
        self.bridge.voice_status = Mock(return_value={})
        self.server = ThreadingHTTPServer(
            ("127.0.0.1", 0), run_server.make_handler(self.bridge))
        self.server_thread = threading.Thread(
            target=self.server.serve_forever, daemon=True)
        self.server_thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"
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

    def request(self, path, payload=None, method="POST", extra_patches=()):
        data = json.dumps(payload).encode() if payload is not None else b""
        request = Request(
            self.url + path, data=data,
            headers={"Content-Type": "application/json"},
            method=method,
        )
        with ExitStack() as stack:
            for patcher in extra_patches:
                stack.enter_context(patcher)
            try:
                with urlopen(request, timeout=5) as response:
                    return response.status, json.loads(response.read())
            except HTTPError as exc:
                return exc.code, json.loads(exc.read())

    def test_status_and_settings_endpoints_validate_payloads(self):
        code, status = self.request("/api/status", method="GET")
        self.assertEqual(code, 200)
        self.assertIn("companion", status)
        self.assertEqual(status["companion"]["mode"], "normal")
        self.assertEqual(status["companion"]["topics"], [])

        code, status = self.request("/api/companion", method="GET")
        self.assertEqual(code, 200)
        self.assertIn("next_ok_at", status)

        code, status = self.request(
            "/api/companion", {"topics": ["  science  ", "history"]})
        self.assertEqual(code, 200)
        self.assertEqual(status["topics"], ["science", "history"])
        self.assertEqual(
            self.request("/api/companion", {"topics": "science"})[0], 400)

        self.assertEqual(self.request("/api/companion", [])[0], 400)
        code, error = self.request("/api/companion", {"mode": "friendly"})
        self.assertEqual(code, 400)
        self.assertIn("mode must be", error["error"])
        self.assertEqual(
            self.request("/api/companion/try", {})[0], 400)

    def test_activity_try_and_delivered_routes(self):
        code, status = self.request(
            "/api/companion/activity", {"speaking": True})
        self.assertEqual(code, 200)
        self.assertEqual(status["blocked"], "he's speaking")
        self.assertEqual(
            self.request(
                "/api/companion/activity", {"speaking": False})[0],
            200,
        )

        code, status = self.request(
            "/api/companion", {"test_mode": True})
        self.assertEqual(code, 200)
        self.assertTrue(status["test_mode"])

        complete = patch(
            "alfred.core.alfred.llm.complete",
            new_callable=AsyncMock,
            return_value="A test remark.",
        )
        code, result = self.request(
            "/api/companion/try", {}, extra_patches=(complete,))
        self.assertEqual(code, 200)
        remark = result["remark"]
        self.assertTrue(remark["test"])
        self.assertEqual(remark["text"], "A test remark.")

        code, result = self.request(
            f"/api/companion/{remark['id']}/delivered", {})
        self.assertEqual(code, 200)
        self.assertTrue(result["ok"])
        self.assertEqual(self.core.state.count_turns("Alfred"), 0)
        self.assertEqual(self.request(
            "/api/companion/00000000/dismissed", {})[0], 404)


if __name__ == "__main__":
    unittest.main()
