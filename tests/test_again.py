import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from alfred.bus.local import LocalBus
from alfred.contracts import Task, TaskResult, WorkerAdvert
from alfred.core import planner
from alfred.core.alfred import Alfred, _AGAIN


class AgainTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.base = Path(self.temp_dir.name)
        self.bus = LocalBus()
        self.core = Alfred(self.bus, {
            "core": {
                "state_db": str(self.base / "state.db"),
                "artifact_dir": str(self.base / "artifacts"),
                "ollama_url": "http://127.0.0.1:9",
            },
            "worker": {"id": "desktop"},
            "sight": {"enabled": False},
        })
        self.enterContext(patch.object(
            self.core, "_network_capabilities", new_callable=AsyncMock,
            return_value=["code.test", "os.apply"],
        ))
        self.enterContext(patch.object(
            self.core, "_offline_hands", new_callable=AsyncMock,
            return_value={},
        ))
        self.enterContext(patch.object(self.core, "_learn_in_background"))
        self.enterContext(patch.object(
            self.core, "_speak_and_attach", new_callable=AsyncMock,
            return_value="Done.",
        ))
        self.enterContext(patch.object(
            self.core.sight, "briefing", return_value=""))
        self.enterContext(patch.object(
            self.core.hands, "briefing", return_value=""))

    def tearDown(self):
        self.core.state.db.close()
        self.temp_dir.cleanup()

    async def add_worker(self, worker_id, capabilities):
        await self.bus.heartbeat(WorkerAdvert(
            worker_id=worker_id,
            host="test",
            capabilities=capabilities,
        ))

    async def test_repeat_replans_the_same_task_with_a_fresh_id(self):
        await self.add_worker("zenbook", ["code.test"])
        task = Task(
            capability="code.test",
            prompt="Run the unit tests",
            project_id="project-1",
            target="zenbook",
            inputs={"command": "pytest", "_approved": True},
        )
        run = self.enterContext(patch.object(
            self.core, "_run_and_check", new_callable=AsyncMock,
            return_value=([], []),
        ))
        plan = self.enterContext(patch.object(
            planner, "plan", new_callable=AsyncMock, return_value=[task],
        ))

        first_reply = await self.core.converse("Run tests on my zenbook")
        again_reply = await self.core.converse("again")

        self.assertEqual(first_reply, "Done.")
        self.assertEqual(again_reply, "Done.")
        self.assertEqual(run.await_count, 2)
        original = run.await_args_list[0].args[0][0]
        repeated = run.await_args_list[1].args[0][0]
        self.assertEqual(repeated.capability, original.capability)
        self.assertEqual(repeated.inputs, {"command": "pytest"})
        self.assertEqual(repeated.target, original.target)
        self.assertEqual(repeated.project_id, original.project_id)
        self.assertNotEqual(repeated.id, original.id)
        self.assertIsNone(repeated.idempotency_key)
        self.assertEqual(repeated.attempt, 0)
        plan.assert_awaited_once()
        saved = json.loads(self.core.state.setting("last_run"))
        self.assertNotIn("_approved", saved["tasks"][0]["inputs"])

    async def test_again_without_a_prior_run_does_not_submit(self):
        run = self.enterContext(patch.object(
            self.core, "_run_and_check", new_callable=AsyncMock,
            return_value=([], []),
        ))

        reply = await self.core.converse("again")

        self.assertEqual(
            reply, "I haven't done anything recently to do again. What should I do?")
        run.assert_not_awaited()

    async def test_again_ignores_a_run_older_than_24_hours(self):
        self.core._save_last_run(
            "Run tests", None, [], [Task(capability="code.test", prompt="Run")])
        saved = json.loads(self.core.state.setting("last_run"))
        saved["at"] = time.time() - 24 * 60 * 60 - 1
        self.core.state.set_setting("last_run", json.dumps(saved))
        run = self.enterContext(patch.object(
            self.core, "_run_and_check", new_callable=AsyncMock,
            return_value=([], []),
        ))

        reply = await self.core.converse("again")

        self.assertEqual(
            reply, "I haven't done anything recently to do again. What should I do?")
        run.assert_not_awaited()

    async def test_dependencies_are_remapped_to_fresh_task_ids(self):
        tasks = [
            Task(capability="code.test", prompt="First", id="old-first"),
            Task(
                capability="code.test", prompt="Second", id="old-second",
                depends_on=["old-first"],
            ),
        ]
        self.core._save_last_run("Run both checks", None, [], tasks)
        run = self.enterContext(patch.object(
            self.core, "_run_and_check", new_callable=AsyncMock,
            return_value=([], []),
        ))

        await self.core.converse("one more time")

        repeated = run.await_args.args[0]
        self.assertEqual(len(repeated), 2)
        self.assertNotEqual(repeated[0].id, "old-first")
        self.assertNotEqual(repeated[1].id, "old-second")
        self.assertEqual(repeated[1].depends_on, [repeated[0].id])

    async def test_offline_target_returns_a_reroute_prompt(self):
        task = Task(
            capability="code.test", prompt="Run tests", target="zenbook")
        self.core._save_last_run(
            "Run tests on my zenbook", None, [], [task])
        run = self.enterContext(patch.object(
            self.core, "_run_and_check", new_callable=AsyncMock,
            return_value=([], []),
        ))

        reply = await self.core.converse("again")

        self.assertEqual(
            reply,
            "The zenbook's offline right now. Want me to do it on the desktop instead?",
        )
        run.assert_not_awaited()
        pending = json.loads(self.core.state.setting("pending_reroute"))
        self.assertEqual(pending["machine"], "zenbook")

    async def test_again_preserves_saved_desktop_target_over_project_pin(self):
        project_id = self.core.state.create_project("Rover")
        self.core.state.set_project_machine(project_id, "zenbook")
        await self.add_worker("desktop", ["code.test"])
        task = Task(
            capability="code.test", prompt="Run tests",
            project_id=project_id, target="desktop",
        )
        self.core._save_last_run("Run tests", project_id, [], [task])
        run = self.enterContext(patch.object(
            self.core, "_run_and_check", new_callable=AsyncMock,
            return_value=([], []),
        ))

        reply = await self.core.converse("again")

        self.assertEqual(reply, "Done.")
        self.assertEqual(run.await_args.args[0][0].target, "desktop")
        self.assertFalse(self.core.state.setting("pending_reroute"))

    async def test_approved_gated_task_repeats_as_a_new_pending_action(self):
        await self.add_worker("desktop", ["os.apply"])
        task = Task(
            capability="os.apply",
            prompt="Write the protected file",
            idempotency_key="original-effect",
            inputs={"action": "file_write", "args": {
                "path": str(self.base / "protected.txt"),
                "content": "approved only",
            }},
        )
        submitted = []

        async def dispatch_now(replayed):
            submitted.append(replayed)
            await self.bus.submit(replayed)
            return TaskResult(
                task_id=replayed.id, worker_id="desktop", summary="file written")

        with (
            patch.object(planner, "plan", new_callable=AsyncMock,
                         return_value=[task]),
            patch.object(self.core, "_dispatch_now", new_callable=AsyncMock,
                         side_effect=dispatch_now) as dispatch,
        ):
            await self.core.converse("Write the protected file")
            first_action = self.core.state.pending_actions()[0]
            self.assertNotIn(
                "_approved",
                json.loads(self.core.state.setting("last_run"))["tasks"][0]["inputs"],
            )

            await self.core.approve_action(first_action["id"])
            approved_run = json.loads(self.core.state.setting("last_run"))
            self.assertNotIn("_approved", approved_run["tasks"][0]["inputs"])

            await self.core.converse("do that again")

        pending_actions = self.core.state.pending_actions()
        self.assertEqual(len(pending_actions), 1)
        pending_task = self.core.state.db.execute(
            "SELECT task_json FROM pending_actions WHERE id=?",
            (pending_actions[0]["id"],),
        ).fetchone()["task_json"]
        repeated = Task.from_json(pending_task)
        self.assertNotEqual(repeated.id, task.id)
        self.assertNotIn("_approved", repeated.inputs)
        self.assertTrue(repeated.idempotency_key.startswith("again:"))
        self.assertNotEqual(repeated.idempotency_key, task.idempotency_key)
        self.assertEqual(dispatch.await_count, 1)
        self.assertEqual(len(submitted), 1)
        self.assertEqual(submitted[0].capability, "os.apply")
        saved = json.loads(self.core.state.setting("last_run"))
        self.assertNotIn("_approved", saved["tasks"][0]["inputs"])

    async def test_approved_replay_preserves_desktop_target_over_project_pin(self):
        project_id = self.core.state.create_project("Rover")
        self.core.state.set_project_machine(project_id, "zenbook")
        await self.add_worker("desktop", ["os.apply"])
        task = Task(
            capability="os.apply",
            prompt="Write the protected file",
            project_id=project_id,
            idempotency_key="original-effect",
            inputs={"action": "file_write", "args": {
                "path": str(self.base / "protected.txt"),
                "content": "approved only",
            }},
        )
        dispatch_now = self.enterContext(patch.object(
            self.core, "_dispatch_now", new_callable=AsyncMock,
            return_value=TaskResult(
                task_id=task.id, worker_id="desktop", summary="file written"),
        ))

        with patch.object(
            planner, "plan", new_callable=AsyncMock, return_value=[task],
        ):
            first_reply = await self.core.converse(
                "Write the protected file", project_id=project_id)
            self.assertIn("lives on the zenbook", first_reply)

            fallback_reply = await self.core.converse("yes")
            self.assertEqual(fallback_reply, "Done.")
            first_action = self.core.state.pending_actions()[0]
            first_task_json = self.core.state.db.execute(
                "SELECT task_json FROM pending_actions WHERE id=?",
                (first_action["id"],),
            ).fetchone()["task_json"]
            self.assertEqual(Task.from_json(first_task_json).target, "desktop")

            await self.core.approve_action(first_action["id"])
            await self.core.converse("again")

        pending_actions = self.core.state.pending_actions()
        self.assertEqual(len(pending_actions), 1)
        pending_task_json = self.core.state.db.execute(
            "SELECT task_json FROM pending_actions WHERE id=?",
            (pending_actions[0]["id"],),
        ).fetchone()["task_json"]
        self.assertEqual(Task.from_json(pending_task_json).target, "desktop")
        self.assertFalse(self.core.state.setting("pending_reroute"))
        dispatch_now.assert_awaited_once()

    async def test_approved_dependent_action_repeats_without_old_dependency(self):
        await self.add_worker("desktop", ["os.apply"])
        prerequisite = Task(
            capability="code.test", prompt="Check prerequisites", id="prerequisite")
        task = Task(
            capability="os.apply",
            prompt="Write the protected file",
            id="dependent-action",
            depends_on=[prerequisite.id],
            inputs={"action": "file_write", "args": {
                "path": str(self.base / "protected.txt"),
                "content": "approved only",
            }},
        )
        original_dispatch = self.core._dispatch
        submitted = []

        async def dispatch(replayed):
            if replayed.capability == "code.test":
                return TaskResult(
                    task_id=replayed.id, worker_id="desktop",
                    summary="prerequisite passed")
            return await original_dispatch(replayed)

        async def dispatch_now(replayed):
            submitted.append(replayed)
            await self.bus.submit(replayed)
            return TaskResult(
                task_id=replayed.id, worker_id="desktop", summary="file written")

        with (
            patch.object(planner, "plan", new_callable=AsyncMock,
                         return_value=[prerequisite, task]),
            patch.object(self.core, "_dispatch", new_callable=AsyncMock,
                         side_effect=dispatch),
            patch.object(self.core, "_dispatch_now", new_callable=AsyncMock,
                         side_effect=dispatch_now) as dispatch_now_mock,
        ):
            await self.core.converse("Run the prerequisite and write the file")
            first_action = self.core.state.pending_actions()[0]
            first_task_json = self.core.state.db.execute(
                "SELECT task_json FROM pending_actions WHERE id=?",
                (first_action["id"],),
            ).fetchone()["task_json"]
            self.assertEqual(
                Task.from_json(first_task_json).depends_on, [prerequisite.id])

            await self.core.approve_action(first_action["id"])
            saved = json.loads(self.core.state.setting("last_run"))
            self.assertEqual(saved["tasks"][0]["depends_on"], [])

            await self.core.converse("again")

        pending_actions = self.core.state.pending_actions()
        self.assertEqual(len(pending_actions), 1)
        repeated_task_json = self.core.state.db.execute(
            "SELECT task_json FROM pending_actions WHERE id=?",
            (pending_actions[0]["id"],),
        ).fetchone()["task_json"]
        repeated = Task.from_json(repeated_task_json)
        self.assertNotEqual(repeated.id, task.id)
        self.assertEqual(repeated.depends_on, [])
        self.assertEqual(dispatch_now_mock.await_count, 1)
        self.assertEqual(len(submitted), 1)

    def test_again_phrases_match_only_the_requested_full_patterns(self):
        positive = (
            "again",
            "again please",
            "do that again",
            "do it again",
            "do this again",
            "run that again",
            "run it again",
            "try that again",
            "try again",
            "redo that",
            "redo it",
            "one more time",
            "do that one more time",
            "run it one more time",
            "ok, again",
            "okay again please",
            "alright, do that again",
            "yeah try again",
            "now run it one more time",
        )
        negative = (
            "again, what's your name",
            "i'm sad again",
            "do the second one",
            "try again later tomorrow with the zenbook",
        )

        for phrase in positive:
            normalized = phrase.strip().rstrip(" .!?").casefold()
            with self.subTest(phrase=phrase):
                self.assertIsNotNone(_AGAIN.fullmatch(normalized))
        for phrase in negative:
            normalized = phrase.strip().rstrip(" .!?").casefold()
            with self.subTest(phrase=phrase):
                self.assertIsNone(_AGAIN.fullmatch(normalized))

    def test_last_run_keeps_attachment_paths_and_strips_private_inputs(self):
        task = Task(
            capability="code.test",
            prompt="Run tests",
            inputs={"command": "pytest", "_approved": True, "_private": "no"},
        )

        self.core._save_last_run(
            "Run tests", "project-1", [Path("/tmp/input.zip")], [task])

        saved = json.loads(self.core.state.setting("last_run"))
        self.assertEqual(saved["attachments"], ["/tmp/input.zip"])
        self.assertEqual(saved["project_id"], "project-1")
        self.assertEqual(saved["tasks"][0]["inputs"], {"command": "pytest"})


if __name__ == "__main__":
    unittest.main()
