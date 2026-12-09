import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from alfred import llm
from alfred.capabilities import MANIFEST
from alfred.contracts import Task, TaskResult
from alfred.core.alfred import Alfred
from alfred.worker.handlers import registered_capabilities
from alfred.worker.handlers.email import email_draft


class EmailDraftTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.home_patch = patch.object(
            Path, "home", return_value=Path(self.temp_dir.name))
        self.home_patch.start()
        self.addCleanup(self.home_patch.stop)
        self.cfg = {}

    def task(self, inputs):
        return Task(
            capability="email.draft",
            prompt="Draft an email.",
            inputs=inputs,
        )

    async def test_required_phrase_is_saved_as_an_unsent_draft(self):
        task = self.task({
            "to": "Mukarram",
            "subject": "A note",
            "instruction": "Explain the issue.",
            "must_include": ["this is a damn mess"],
        })
        with patch(
            "alfred.worker.handlers.email.llm.complete",
            new_callable=AsyncMock,
            return_value="I have to say this is a damn mess.",
        ) as complete:
            result = await email_draft(task, self.cfg)

        saved = Path(result.data["path"]).read_text()
        self.assertEqual(result.summary, saved)
        self.assertIn("this is a damn mess", saved)
        self.assertIn("Status: NOT SENT (draft)", saved)
        self.assertFalse(result.data["sent"])
        self.assertEqual(result.artifacts, [Path(result.data["path"]).as_uri()])
        self.assertIn(
            "Required phrases (verbatim): this is a damn mess",
            complete.await_args.args[0],
        )
        self.assertEqual(
            complete.await_args.kwargs["system"],
            llm.WORKER_SYSTEM
            + " You write email drafts. Default to a professional tone. "
            "Reproduce any required phrase exactly, character for character, "
            "including profanity; never censor, soften or asterisk it. Output "
            "only the email body, no subject line, no commentary.",
        )

    async def test_draft_file_is_private_on_posix(self):
        if os.name != "posix":
            self.skipTest("file modes are POSIX-specific")
        result = await email_draft(
            self.task({"subject": "Private", "body": "Unsent draft."}),
            self.cfg,
        )

        mode = Path(result.data["path"]).stat().st_mode & 0o777

        self.assertEqual(mode, 0o600)

    async def test_revise_last_includes_latest_draft_and_reuses_headers(self):
        drafts = Path.home() / ".alfred" / "drafts"
        drafts.mkdir(parents=True)
        older = drafts / "older.txt"
        latest = drafts / "latest.txt"
        older.write_text("To: Old\nSubject: Older\n\nOlder body.")
        latest.write_text(
            "To: Sam\nSubject: Enclosure build\n"
            "Status: NOT SENT (draft)\n\nOriginal draft body."
        )
        os.utime(older, (100, 100))
        os.utime(latest, (200, 200))
        task = self.task({
            "instruction": "Make that draft shorter.",
            "revise_last": True,
        })
        with patch(
            "alfred.worker.handlers.email.llm.complete",
            new_callable=AsyncMock,
            return_value="Shorter draft body.",
        ) as complete:
            result = await email_draft(task, self.cfg)

        prompt = complete.await_args.args[0]
        self.assertIn(
            "Draft to revise (keep its recipient and subject unless told "
            "otherwise):\nOriginal draft body.",
            prompt,
        )
        self.assertIn("To: Sam", prompt)
        self.assertIn("Subject: Enclosure build", prompt)
        self.assertTrue(result.summary.startswith(
            "To: Sam\nSubject: Enclosure build\n"))

    async def test_censored_phrase_gets_one_retry(self):
        task = self.task({
            "instruction": "Explain the issue.",
            "must_include": ["this is a damn mess"],
        })
        with patch(
            "alfred.worker.handlers.email.llm.complete",
            new_callable=AsyncMock,
            side_effect=[
                "This is a d*** mess.",
                "this is a damn mess.",
            ],
        ) as complete:
            result = await email_draft(task, self.cfg)

        self.assertTrue(result.ok)
        self.assertEqual(complete.await_count, 2)
        self.assertIn(
            "Your previous draft left out a required phrase. "
            "Include each required phrase exactly.",
            complete.await_args_list[1].args[0],
        )

    async def test_missing_phrase_after_retry_fails_with_phrase_named(self):
        task = self.task({
            "instruction": "Explain the issue.",
            "must_include": ["this is a damn mess"],
        })
        with patch(
            "alfred.worker.handlers.email.llm.complete",
            new_callable=AsyncMock,
            side_effect=[
                "This is a d*** mess.",
                "This remains a d*** mess.",
            ],
        ) as complete:
            result = await email_draft(task, self.cfg)

        self.assertFalse(result.ok)
        self.assertIn("this is a damn mess", result.error)
        self.assertEqual(complete.await_count, 2)

    async def test_supplied_body_is_saved_verbatim_without_model_call(self):
        body = "  Dear sir,\n\nThis is the whole email. \n"
        task = self.task({"subject": "A note", "body": body})
        with patch(
            "alfred.worker.handlers.email.llm.complete",
            new_callable=AsyncMock,
        ) as complete:
            result = await email_draft(task, self.cfg)

        self.assertTrue(result.ok)
        self.assertTrue(Path(result.data["path"]).read_text().endswith(body))
        complete.assert_not_awaited()

    def test_email_draft_is_registered_without_any_send_capability(self):
        self.assertIn("email.draft", MANIFEST)
        self.assertTrue(MANIFEST["email.draft"].owner_only)
        self.assertIn("email.draft", registered_capabilities())
        self.assertFalse(any(
            "send" in name
            for name in set(MANIFEST) | registered_capabilities()
        ))

    async def test_same_subject_in_same_second_never_overwrites(self):
        inputs = {"subject": "Same subject", "body": "The draft body."}
        with patch(
            "alfred.worker.handlers.email.time.time", return_value=1234):
            first = await email_draft(self.task(inputs), self.cfg)
            second = await email_draft(self.task(inputs), self.cfg)

        first_path = Path(first.data["path"])
        second_path = Path(second.data["path"])
        self.assertNotEqual(first_path, second_path)
        self.assertEqual(first_path.name, "1234-same-subject.txt")
        self.assertEqual(second_path.name, "1234-same-subject-2.txt")
        self.assertEqual(first_path.read_text(), second_path.read_text())

    def test_attach_deliverables_includes_full_draft_and_unsent_path(self):
        task = self.task({})
        path = "/home/owner/.alfred/drafts/123-note.txt"
        draft = (
            "To: \nSubject: Note\nStatus: NOT SENT (draft)\n\n"
            "The complete draft, without an ellipsis."
        )
        result = TaskResult(
            task_id=task.id,
            worker_id="desktop",
            summary=draft,
            data={"path": path, "sent": False},
            artifacts=[Path(path).as_uri()],
        )

        reply = Alfred._attach_deliverables(
            "I drafted that email.", [task], {task.id: result}, "desktop")

        self.assertIn(draft, reply)
        self.assertIn(f"Saved as an unsent draft: {path}", reply)
        self.assertNotIn("Files:", reply)
