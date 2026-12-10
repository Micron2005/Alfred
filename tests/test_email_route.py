import tempfile
import unittest
from contextlib import ExitStack, contextmanager
from pathlib import Path
from unittest.mock import AsyncMock, patch

from alfred.bus.local import LocalBus
from alfred.contracts import Task, TaskResult
from alfred.core.alfred import Alfred, _quoted_phrases
from alfred.worker.handlers.email import email_draft


class EmailRouteTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.base = Path(self.temp_dir.name)
        self.home_patch = patch.object(
            Path, "home", return_value=self.base / "home")
        self.home_patch.start()
        self.addCleanup(self.home_patch.stop)
        self.cfg = {
            "core": {
                "state_db": str(self.base / "state.db"),
                "ollama_url": "http://127.0.0.1:9",
            },
            "worker": {"id": "email-route-test"},
            "sight": {"enabled": False},
            "presence": {"enabled": False},
        }
        self.core = Alfred(LocalBus(), self.cfg)
        self.last_tasks = []
        self.last_records = []

    def tearDown(self):
        self.core.state.db.close()

    async def _run_drafts(self, tasks, _offline):
        self.last_tasks = list(tasks)
        self.last_records = []
        checked = []
        for task in tasks:
            result = await email_draft(task, self.cfg)
            label = "done" if result.ok else "failed"
            self.last_records.append((task, result, label))
            checked.append(result.summary or result.error or "")
        return self.last_records, checked

    @contextmanager
    def _mock_conversation(
        self, planned_tasks, *, available=("email.draft",), runner=None,
    ):
        with ExitStack() as stack:
            plan = stack.enter_context(patch(
                "alfred.core.alfred.planner.plan",
                new_callable=AsyncMock,
                return_value=planned_tasks,
            ))
            stack.enter_context(patch.object(
                self.core, "_network_capabilities",
                new_callable=AsyncMock, return_value=list(available)))
            stack.enter_context(patch.object(
                self.core, "_offline_hands",
                new_callable=AsyncMock, return_value={}))
            stack.enter_context(patch.object(
                self.core, "_machine_context",
                new_callable=AsyncMock, return_value=("", [])))
            stack.enter_context(patch.object(
                self.core, "_route_tasks",
                new_callable=AsyncMock, return_value=None))
            run = stack.enter_context(patch.object(
                self.core, "_run_and_check",
                new_callable=AsyncMock,
                side_effect=runner or self._run_drafts,
            ))
            speak = stack.enter_context(patch.object(
                self.core, "_speak",
                new_callable=AsyncMock, return_value="Narrated response"))
            stack.enter_context(patch.object(
                self.core, "_learn_in_background"))
            yield plan, run, speak

    def test_quoted_phrases_support_straight_curly_and_bounded_single_quotes(self):
        message = (
            'Say "this is direct", then “keep these words”, and \'one more\' '
            "Also, don't quote this."
        )

        self.assertEqual(
            _quoted_phrases(message),
            ["this is direct", "keep these words", "one more"],
        )
        self.assertEqual(_quoted_phrases("don't quote this"), [])
        self.assertEqual(
            _quoted_phrases('"one" "one" "two" "three" "four" "five" "six"'),
            ["one", "two", "three", "four", "five"],
        )

    async def test_empty_plan_falls_back_to_exact_unsent_email_draft(self):
        message = (
            'Draft an email to Sam about the enclosure build that says '
            '"this is a damn mess" and asks for a call tomorrow. Do not send it.'
        )
        generated = (
            "Hi Sam,\n\nthis is a damn mess. Could we talk tomorrow?\n\nThanks"
        )
        with (
            self._mock_conversation([]) as (plan, run, speak),
            patch(
                "alfred.worker.handlers.email.llm.complete",
                new_callable=AsyncMock, return_value=generated,
            ) as complete,
        ):
            reply = await self.core.converse(message)

        plan.assert_awaited_once()
        run.assert_awaited_once()
        speak.assert_not_awaited()
        task = self.last_tasks[0]
        result = self.last_records[0][1]
        self.assertEqual(task.capability, "email.draft")
        self.assertNotIn("revise_last", task.inputs)
        self.assertEqual(task.inputs["to"], "Sam")
        self.assertEqual(task.inputs["subject"], "Enclosure build")
        self.assertEqual(task.inputs["must_include"], ["this is a damn mess"])
        self.assertIn("Required phrases (verbatim): this is a damn mess",
                      complete.await_args.args[0])
        self.assertEqual(reply.count("this is a damn mess"), 1)
        self.assertNotIn("This is a damn mess", reply)
        self.assertIn("not sent", reply.casefold())
        self.assertIn(result.data["path"], reply)
        saved = Path(result.data["path"])
        self.assertTrue(saved.is_file())
        self.assertIn("Status: NOT SENT (draft)", saved.read_text())
        self.assertEqual(self.core.state.count_turns("User"), 1)
        self.assertEqual(self.core.state.count_turns("Alfred"), 1)

    async def test_email_fallback_extracts_only_a_recipient_after_email_noun(self):
        cases = (
            ("Draft an email to the team about switching to Google Workspace",
             "the team"),
            ("Draft an email to Sam about switching to Google Workspace", "Sam"),
            ("Draft an Email to Sam about the build", "Sam"),
            ("Draft an email about switching to Google Workspace", ""),
        )
        for message, recipient in cases:
            with self.subTest(message=message):
                with (
                    self._mock_conversation([]) as (plan, run, _),
                    patch(
                        "alfred.worker.handlers.email.llm.complete",
                        new_callable=AsyncMock, return_value="A draft.",
                    ),
                ):
                    await self.core.converse(message)

                plan.assert_awaited_once()
                run.assert_awaited_once()
                self.assertEqual(self.last_tasks[0].inputs["to"], recipient)

    async def test_email_opt_out_skips_deterministic_fallback(self):
        for message in ("Don't draft an email yet.", "Don’t draft an email yet."):
            with self.subTest(message=message):
                with self._mock_conversation([]) as (plan, run, speak):
                    await self.core.converse(message)

                plan.assert_awaited_once()
                run.assert_not_awaited()
                speak.assert_awaited_once()
        self.assertEqual(self.last_tasks, [])

    async def test_quoted_opt_out_phrase_does_not_suppress_draft_fallback(self):
        message = 'Draft an email to Sam that says "don\'t write back until Friday"'
        with (
            self._mock_conversation([]) as (plan, run, _),
            patch(
                "alfred.worker.handlers.email.llm.complete",
                new_callable=AsyncMock, return_value="A draft.",
            ),
        ):
            await self.core.converse(message)

        plan.assert_awaited_once()
        run.assert_awaited_once()
        self.assertEqual(len(self.last_tasks), 1)
        self.assertEqual(
            self.last_tasks[0].inputs["must_include"],
            ["don't write back until Friday"],
        )

    async def test_revision_request_sets_revise_last(self):
        message = "Make that draft shorter."
        task = Task(
            capability="email.draft",
            prompt=message,
            inputs={"instruction": message},
        )
        with (
            self._mock_conversation([task]) as (_, run, _),
            patch(
                "alfred.worker.handlers.email.llm.complete",
                new_callable=AsyncMock, return_value="A shorter draft.",
            ),
        ):
            await self.core.converse(message)

        self.assertTrue(self.last_tasks[0].inputs["revise_last"])
        run.assert_awaited_once()

    async def test_revision_detection_does_not_treat_every_shorter_email_as_revision(self):
        cases = (
            ("Draft a shorter email to Sam about the meeting", False),
            ("Make this draft shorter", True),
            ("make it shorter", True),
            ("Draft the email to Sam", False),
            ("Draft this email to Sam", False),
        )
        for message, expected in cases:
            with self.subTest(message=message):
                task = Task(
                    capability="email.draft",
                    prompt=message,
                    inputs={"instruction": message},
                )
                with (
                    self._mock_conversation([task]) as (_, run, _),
                    patch(
                        "alfred.worker.handlers.email.llm.complete",
                        new_callable=AsyncMock, return_value="A draft.",
                    ),
                ):
                    await self.core.converse(message)

                self.assertEqual(
                    "revise_last" in self.last_tasks[0].inputs, expected)
                run.assert_awaited_once()

    async def test_planned_email_draft_filters_non_verbatim_phrases(self):
        message = 'Write an email reply with “use this wording”.'
        task = Task(
            capability="email.draft",
            prompt=message,
            inputs={"instruction": message, "must_include": ["planner phrase"]},
        )
        with (
            self._mock_conversation([task]) as (_, run, speak),
            patch(
                "alfred.worker.handlers.email.llm.complete",
                new_callable=AsyncMock,
                return_value="use this wording",
            ),
        ):
            reply = await self.core.converse(message)

        self.assertEqual(
            self.last_tasks[0].inputs["must_include"],
            ["use this wording"],
        )
        self.assertIn("use this wording", reply)
        run.assert_awaited_once()
        speak.assert_not_awaited()

    async def test_planned_email_draft_overrides_instruction_tone_and_body(self):
        message = "Draft an email to Sam about the enclosure."
        task = Task(
            capability="email.draft",
            prompt=message,
            inputs={
                "instruction": "Nothing has been sent yet; call tomorrow.",
                "tone": "blunt",
                "body": "This is a stale dictated email.",
                "to": "sam@example.com",
                "subject": "Enclosure",
            },
        )
        with (
            self._mock_conversation([task]) as (_, run, _),
            patch(
                "alfred.worker.handlers.email.llm.complete",
                new_callable=AsyncMock, return_value="Draft body",
            ),
        ):
            await self.core.converse(message)

        inputs = self.last_tasks[0].inputs
        self.assertEqual(inputs["instruction"], message)
        self.assertEqual(inputs["tone"], "professional")
        self.assertNotIn("body", inputs)
        self.assertEqual(inputs["to"], "Sam")
        self.assertEqual(inputs["subject"], "Enclosure")
        run.assert_awaited_once()

    async def test_planned_email_draft_only_keeps_user_provided_addresses(self):
        cases = (
            (
                "Draft an email to Sam saying this is a damn mess",
                "sam@example.com",
                "Sam",
            ),
            (
                "Draft an email to sam@acme.com about the invoice",
                "sam@acme.com",
                "sam@acme.com",
            ),
            ("Draft an email to Sam", "Sam", "Sam"),
        )
        for message, planned_to, expected_to in cases:
            with self.subTest(message=message):
                task = Task(
                    capability="email.draft",
                    prompt=message,
                    inputs={"instruction": message, "to": planned_to},
                )
                with (
                    self._mock_conversation([task]),
                    patch(
                        "alfred.worker.handlers.email.llm.complete",
                        new_callable=AsyncMock,
                        return_value="Draft body",
                    ),
                ):
                    await self.core.converse(message)

                self.assertEqual(self.last_tasks[0].inputs["to"], expected_to)

    async def test_planned_email_draft_derives_blunt_tone_and_filters_phrases(self):
        message = 'Write an email reply saying "call tomorrow". Be blunt.'
        task = Task(
            capability="email.draft",
            prompt=message,
            inputs={
                "instruction": "stale",
                "tone": "professional",
                "must_include": ["call tomorrow", "made up", "Be blunt"],
            },
        )
        with (
            self._mock_conversation([task]) as (_, run, _),
            patch(
                "alfred.worker.handlers.email.llm.complete",
                new_callable=AsyncMock, return_value="Draft body",
            ),
        ):
            await self.core.converse(message)

        inputs = self.last_tasks[0].inputs
        self.assertEqual(inputs["tone"], "blunt")
        self.assertEqual(inputs["instruction"], message)
        self.assertEqual(inputs["must_include"], ["call tomorrow", "Be blunt"])
        run.assert_awaited_once()

    async def test_planned_email_draft_uses_casual_tone_when_requested(self):
        message = "Write a casual email reply to Sam."
        task = Task(
            capability="email.draft",
            prompt=message,
            inputs={"instruction": "stale", "tone": "blunt"},
        )
        with (
            self._mock_conversation([task]),
            patch(
                "alfred.worker.handlers.email.llm.complete",
                new_callable=AsyncMock, return_value="Draft body",
            ),
        ):
            await self.core.converse(message)

        self.assertEqual(self.last_tasks[0].inputs["tone"], "casual")

    async def test_non_email_request_does_not_get_email_fallback(self):
        with self._mock_conversation([]) as (plan, run, speak):
            reply = await self.core.converse("write a poem")

        self.assertEqual(reply, "Narrated response")
        plan.assert_awaited_once()
        run.assert_not_awaited()
        speak.assert_awaited_once()

    async def test_failed_email_uses_narration_and_includes_error(self):
        message = "Draft an email reply."
        task = Task(
            capability="email.draft", prompt=message,
            inputs={"instruction": message},
        )

        async def fail_draft(tasks, _offline):
            return [
                (tasks[0], TaskResult(
                    task_id=tasks[0].id,
                    worker_id="desktop",
                    status="error",
                    error="the draft left out a required phrase",
                ), "failed")
            ], ["email.draft failed"]

        with self._mock_conversation(
            [task], runner=fail_draft,
        ) as (_, run, speak):
            reply = await self.core.converse(message)

        self.assertEqual(
            reply,
            "Narrated response\n\n"
            "The draft failed: the draft left out a required phrase",
        )
        run.assert_awaited_once()
        speak.assert_awaited_once()


class QuotedRecipientTests(unittest.TestCase):
    def test_recipient_ignores_quoted_text(self):
        import re
        from alfred.core import alfred as core
        message = 'Draft an email that says "Note to Self is out" to Sam'
        match = re.search(
            r"\b(?i:e-?mail|reply|message|note)\s+(?:(?i:back)\s+)?(?i:to)\s+"
            r"([\w.+-]+@[\w-]+(?:\.[\w-]+)+|the\s+[a-z]\w*|"
            r"[A-Z][\w'-]*(?:\s+[A-Z][\w'-]*)?)",
            core._QUOTED_PHRASES_RE.sub("", message),
        )
        self.assertIsNone(match)
