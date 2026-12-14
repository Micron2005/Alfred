import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from alfred.bus.local import LocalBus
from alfred.contracts import Task, TaskResult
from alfred.core.alfred import Alfred, _drop_camera_opener
from alfred.core import planner
from alfred.core.state import State
from alfred.worker.handlers import files


class ConversationContextTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.temp_dir.name) / "state.db")
        self.states = []

    def tearDown(self):
        for state in self.states:
            state.db.close()
        self.temp_dir.cleanup()

    def make_core(self):
        cfg = {
            "core": {
                "state_db": self.db_path,
                "ollama_url": "http://127.0.0.1:9",
            },
            "worker": {"id": "test-worker"},
            "sight": {"enabled": False},
        }
        core = Alfred(LocalBus(), cfg)
        self.states.append(core.state)
        return core

    def close_core(self, core):
        core.state.db.close()
        self.states.remove(core.state)

    def mock_conversation_environment(self, core, capabilities=("os.observe",)):
        network = self.enterContext(
            patch.object(core, "_network_capabilities", new_callable=AsyncMock)
        )
        network.return_value = list(capabilities)
        offline = self.enterContext(
            patch.object(core, "_offline_hands", new_callable=AsyncMock)
        )
        offline.return_value = {}
        self.enterContext(patch.object(core.sight, "briefing", return_value=""))
        self.enterContext(patch.object(core.hands, "briefing", return_value=""))
        self.enterContext(patch.object(core, "_learn_in_background"))
        return network, offline

    def mock_file_delete_conversation(self, core):
        self.mock_conversation_environment(core, capabilities=("files.change",))
        plan = self.enterContext(patch.object(
            planner, "plan", new_callable=AsyncMock, return_value=[]))
        self.enterContext(patch.object(
            core, "_machine_context", new_callable=AsyncMock,
            return_value=("", [])))
        self.enterContext(patch.object(
            core, "_route_tasks", new_callable=AsyncMock, return_value=None))
        dispatch_now = self.enterContext(patch.object(
            core, "_dispatch_now", new_callable=AsyncMock))

        async def run(tasks, _offline):
            records = []
            for task in tasks:
                result = await core._dispatch(task)
                records.append((task, result, "pending"))
            return records, []

        run_and_check = self.enterContext(patch.object(
            core, "_run_and_check", new_callable=AsyncMock, side_effect=run))
        self.enterContext(patch.object(
            core, "_speak_and_attach", new_callable=AsyncMock,
            return_value="Waiting for approval."))
        self.enterContext(patch.object(
            core, "_speak", new_callable=AsyncMock, return_value="No change."))
        return plan, run_and_check, dispatch_now

    def test_drop_camera_opener_only_when_unprompted_and_not_empty(self):
        reply = "I can see you, sir. Let's take a break."
        self.assertEqual(
            _drop_camera_opener(reply, "please stop"),
            "Let's take a break.",
        )
        self.assertEqual(
            _drop_camera_opener(reply, "can you see me?"),
            reply,
        )
        empty_reply = "I see you're busy."
        self.assertEqual(
            _drop_camera_opener(empty_reply, "please stop"),
            empty_reply,
        )
        your_reply = "I see your point. Fair enough."
        self.assertEqual(
            _drop_camera_opener(your_reply, "please stop"),
            your_reply,
        )

    def test_recent_turns_are_scoped_and_chronological(self):
        state = State(self.db_path)
        self.states.append(state)
        for role, body, project_id in (
            ("User", "A first", "A"),
            ("User", "B first", "B"),
            ("User", "Unscoped first", None),
            ("Alfred", "A second", "A"),
            ("Alfred", "B second", "B"),
            ("Alfred", "Unscoped second", None),
            ("User", "A third", "A"),
        ):
            state.log_turn(role, body, project_id)

        self.assertEqual(
            state.recent_turns("A"),
            [("User", "A first"), ("Alfred", "A second"), ("User", "A third")],
        )
        self.assertEqual(
            state.recent_turns("B", limit=1),
            [("Alfred", "B second")],
        )
        self.assertEqual(
            state.recent_turns(None),
            [("User", "Unscoped first"), ("Alfred", "Unscoped second")],
        )

    def test_guest_turns_are_filtered_from_owner_context_but_kept_in_history(self):
        state = State(self.db_path)
        self.states.append(state)
        state.log_turn("User", "Owner message", "A")
        state.log_turn("User", "Guest message", "A", via="guest")
        state.log_turn("Alfred", "Guest reply", "A", via="guest")

        self.assertEqual(
            state.recent_turns("A"), [("User", "Owner message")])
        self.assertEqual(state.recent_user_messages(), ["Owner message"])
        self.assertEqual(state.count_turns("User"), 1)

        history = state.recent_turns_at("A")
        self.assertEqual(
            [(role, body, via) for role, body, _at, via in history],
            [
                ("User", "Owner message", None),
                ("User", "Guest message", "guest"),
                ("Alfred", "Guest reply", "guest"),
            ],
        )
        context_history = state.recent_turns_at("A", include_guests=False)
        self.assertEqual(
            [(role, body, via) for role, body, _at, via in context_history],
            [("User", "Owner message", None)],
        )

    def test_recent_conversation_limits_messages_and_preserves_edges(self):
        core = self.make_core()
        source = [
            f"BEGIN{index}" + ("x" * 800) + f"END{index}"
            for index in range(7)
        ]
        for index, body in enumerate(source):
            core.state.log_turn(f"Turn{index}", body, "project")

        recent = core._recent_conversation("project")
        lines = recent.splitlines()

        self.assertEqual(len(lines), 6)
        self.assertNotIn("BEGIN0", recent)
        for index, line in enumerate(lines, start=1):
            role, body = line.split(": ", 1)
            expected = source[index][:250] + " … " + source[index][-147:]
            self.assertEqual(role, f"Turn{index}")
            self.assertEqual(body, expected)
            self.assertEqual(len(body), 400)
            self.assertTrue(body.startswith(f"BEGIN{index}"))
            self.assertTrue(body.endswith(f"END{index}"))

    def test_restart_retains_history_for_the_current_project(self):
        first = self.make_core()
        first.state.log_turn("User", "Remember this for project A.", "A")
        first.state.log_turn("Alfred", "I will.", "A")
        self.close_core(first)

        restarted = self.make_core()
        self.assertEqual(
            restarted._recent_conversation("A"),
            "User: Remember this for project A.\nAlfred: I will.",
        )
        self.assertEqual(restarted._recent_conversation("B"), "")

    async def test_remember_logs_both_roles_for_sight_and_hands_commands(self):
        core = self.make_core()

        sight_reply = await core.converse("eyes off", project_id="sight-project")
        hands_reply = await core.converse("drive for 1 minute", project_id="hands-project")

        self.assertIn("Looking away", sight_reply)
        self.assertIn("Driving for", hands_reply)
        self.assertEqual(
            core.state.recent_turns("sight-project"),
            [
                ("User", "eyes off"),
                ("Alfred", sight_reply),
            ],
        )
        self.assertEqual(
            core.state.recent_turns("hands-project"),
            [
                ("User", "drive for 1 minute"),
                ("Alfred", hands_reply),
            ],
        )

    async def test_thanks_skips_planner_and_capability_lookup(self):
        core = self.make_core()
        network, offline = self.mock_conversation_environment(core)
        plan = self.enterContext(
            patch.object(planner, "plan", new_callable=AsyncMock)
        )
        speak = self.enterContext(
            patch("alfred.core.alfred.llm.complete", new_callable=AsyncMock)
        )
        speak.return_value = "You're welcome."

        reply = await core.converse("thanks!", project_id="A")

        self.assertEqual(reply, "You're welcome.")
        network.assert_not_awaited()
        offline.assert_not_awaited()
        plan.assert_not_awaited()
        speak.assert_awaited_once()

    async def test_follow_up_phrases_enter_planner_route(self):
        core = self.make_core()
        network, _ = self.mock_conversation_environment(core)
        plan = self.enterContext(
            patch.object(planner, "plan", new_callable=AsyncMock, return_value=[])
        )
        speak = self.enterContext(
            patch("alfred.core.alfred.llm.complete", new_callable=AsyncMock)
        )
        speak.return_value = "Could you clarify?"

        for message in ("yes", "ok", "okay", "do it", "shorter"):
            await core.converse(message, project_id="A")

        self.assertEqual(plan.await_count, 5)
        self.assertEqual(network.await_count, 5)

    async def test_follow_up_uses_prior_alternatives_in_real_planner_and_synthesis(self):
        core = self.make_core()
        self.mock_conversation_environment(core)
        planner_json = self.enterContext(
            patch("alfred.core.planner.llm.complete_json", new_callable=AsyncMock)
        )
        planner_json.side_effect = [
            {"tasks": []},
            {
                "tasks": [
                    {
                        "ref": "observe-memory",
                        "capability": "os.observe",
                        "prompt": "Check memory usage.",
                        "inputs": {"what": "memory"},
                        "depends_on": [],
                    }
                ]
            },
        ]
        speak = self.enterContext(
            patch("alfred.core.alfred.llm.complete", new_callable=AsyncMock)
        )
        speak.side_effect = [
            "1. Check disk. 2. Check memory.",
            "The memory check completed.",
        ]

        async def dispatch(task):
            return TaskResult(
                task_id=task.id,
                worker_id="test-worker",
                summary="Memory observation complete.",
            )

        dispatched = self.enterContext(
            patch.object(core, "_dispatch", new_callable=AsyncMock, side_effect=dispatch)
        )

        first_message = "What are two checks I could run?"
        await core.converse(first_message, project_id="A")
        reply = await core.converse("do the second one", project_id="A")

        self.assertEqual(reply, "The memory check completed.")
        self.assertEqual(planner_json.await_count, 2)
        self.assertEqual(dispatched.await_count, 1)
        task = dispatched.await_args.args[0]
        self.assertEqual(task.capability, "os.observe")
        self.assertEqual(task.inputs["what"], "memory")

        history = f"User: {first_message}\nAlfred: 1. Check disk. 2. Check memory."
        planner_prompt = planner_json.await_args_list[1].args[0]
        self.assertIn(f"Recent conversation (reference only):\n{history}", planner_prompt)
        self.assertIn("Latest user request:\ndo the second one", planner_prompt)
        self.assertIn(history, speak.await_args_list[1].args[0])

    async def test_project_b_ambiguous_follow_up_omits_project_a_and_does_not_dispatch(self):
        core = self.make_core()
        self.mock_conversation_environment(core)
        core.state.log_turn("User", "Project A private context.", "A")
        core.state.log_turn("Alfred", "1. First A choice. 2. Second A choice.", "A")
        planner_json = self.enterContext(
            patch("alfred.core.planner.llm.complete_json", new_callable=AsyncMock)
        )
        planner_json.return_value = {"tasks": []}
        speak = self.enterContext(
            patch("alfred.core.alfred.llm.complete", new_callable=AsyncMock)
        )
        speak.return_value = "Which item do you mean?"
        dispatched = self.enterContext(
            patch.object(core, "_dispatch", new_callable=AsyncMock)
        )

        reply = await core.converse("do the second one", project_id="B")

        self.assertEqual(reply, "Which item do you mean?")
        self.assertNotIn("Project A private context", planner_json.await_args.args[0])
        self.assertNotIn("Second A choice", planner_json.await_args.args[0])
        self.assertIn("(no prior turns)", planner_json.await_args.args[0])
        self.assertNotIn("Project A private context", speak.await_args.args[0])
        self.assertIn(
            "If the intended action or item is unclear, ask one specific question",
            speak.await_args.args[0],
        )
        dispatched.assert_not_awaited()

    async def test_explicit_empty_capabilities_skips_planner_model_call(self):
        core = self.make_core()
        planner_json = self.enterContext(
            patch("alfred.core.planner.llm.complete_json", new_callable=AsyncMock)
        )

        tasks = await planner.plan(
            "Check memory.",
            "",
            core.cfg,
            "A",
            available=[],
        )

        self.assertEqual(tasks, [])
        planner_json.assert_not_awaited()

    async def test_model_approval_flags_are_removed_and_apply_is_parked(self):
        core = self.make_core()
        planner_json = self.enterContext(
            patch("alfred.core.planner.llm.complete_json", new_callable=AsyncMock)
        )
        planner_json.return_value = {
            "tasks": [
                {
                    "ref": "propose-file",
                    "capability": "os.apply",
                    "prompt": "Propose a file change.",
                    "inputs": {
                        "action": "file_write",
                        "args": {"path": "~/never-written", "content": "safe test"},
                        "keep": "normal-input",
                        "_approved": True,
                        "_granted": True,
                    },
                    "depends_on": [],
                }
            ]
        }
        dispatch_now = self.enterContext(
            patch.object(core, "_dispatch_now", new_callable=AsyncMock)
        )

        tasks = await planner.plan(
            "Propose a file change.",
            "",
            core.cfg,
            "A",
            available=["os.apply"],
        )

        self.assertEqual(len(tasks), 1)
        task = tasks[0]
        self.assertEqual(
            task.inputs,
            {
                "action": "file_write",
                "args": {"path": "~/never-written", "content": "safe test"},
                "keep": "normal-input",
            },
        )
        result = await core._dispatch(task)

        self.assertEqual(result.status, "pending")
        dispatch_now.assert_not_awaited()
        self.assertEqual(core.state.pending_actions()[0]["project_id"], "A")
        parked = core.state.db.execute(
            "SELECT task_json FROM pending_actions"
        ).fetchone()
        self.assertNotIn("_approved", json.loads(parked["task_json"])["inputs"])
        self.assertNotIn("_granted", json.loads(parked["task_json"])["inputs"])

    async def test_file_change_plan_is_idempotent_and_approval_gated(self):
        core = self.make_core()
        planner_json = self.enterContext(
            patch("alfred.core.planner.llm.complete_json", new_callable=AsyncMock)
        )
        planner_json.return_value = {
            "tasks": [{
                "ref": "remove-file",
                "capability": "files.local",
                "prompt": "Delete the file.",
                "inputs": {
                    "action": "delete",
                    "path": "/tmp/never-deleted",
                    "_approved": True,
                    "_folders": ["/"],
                },
                "depends_on": [],
            }]
        }
        dispatch_now = self.enterContext(
            patch.object(core, "_dispatch_now", new_callable=AsyncMock)
        )

        tasks = await planner.plan(
            "Delete the file.",
            "",
            core.cfg,
            "A",
            available=["files.local", "files.change"],
        )

        self.assertEqual(len(tasks), 1)
        task = tasks[0]
        self.assertEqual(task.capability, "files.change")
        self.assertTrue(task.idempotency_key)
        self.assertNotIn("_approved", task.inputs)
        self.assertNotIn("_folders", task.inputs)
        result = await core._dispatch(task)
        self.assertEqual(result.status, "pending")
        dispatch_now.assert_not_awaited()
        parked_row = core.state.db.execute(
            "SELECT task_json FROM pending_actions"
        ).fetchone()
        parked = json.loads(parked_row["task_json"])
        self.assertEqual(parked["inputs"]["_folders"], [])
        self.assertNotIn("_approved", parked["inputs"])

    async def test_file_local_read_stays_local(self):
        core = self.make_core()
        planner_json = self.enterContext(
            patch("alfred.core.planner.llm.complete_json", new_callable=AsyncMock)
        )
        planner_json.return_value = {
            "tasks": [{
                "ref": "read-file",
                "capability": "files.local",
                "prompt": "Read the file.",
                "inputs": {
                    "action": "read",
                    "path": "/tmp/never-read",
                },
                "depends_on": [],
            }]
        }

        tasks = await planner.plan(
            "Read the file.",
            "",
            core.cfg,
            "A",
            available=["files.local", "files.change"],
        )

        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0].capability, "files.local")
        self.assertIsNone(tasks[0].idempotency_key)

    async def test_empty_delete_plan_is_parked_for_approval(self):
        core = self.make_core()
        approved = Path(self.temp_dir.name) / "approved"
        approved.mkdir()
        path = approved / "alfred-scratch.txt"
        path.write_text("scratch")
        core.state.set_setting("approved_folders", json.dumps([str(approved)]))
        plan, run, dispatch_now = self.mock_file_delete_conversation(core)
        message = f"Delete the file {path}."

        await core.converse(message, project_id="A")

        plan.assert_awaited_once()
        run.assert_awaited_once()
        dispatch_now.assert_not_awaited()
        pending = core.state.pending_actions()
        self.assertEqual(len(pending), 1)
        self.assertEqual(
            pending[0]["description"], f"Delete file {path.resolve()}")
        self.assertTrue(path.exists())
        task_row = core.state.db.execute(
            "SELECT task_json FROM pending_actions"
        ).fetchone()
        parked = json.loads(task_row["task_json"])
        self.assertTrue(
            parked["idempotency_key"].startswith(
                f"A:files-delete:{path.resolve()}:"))

    async def test_empty_delete_fallback_keys_are_unique(self):
        core = self.make_core()
        approved = Path(self.temp_dir.name) / "approved"
        approved.mkdir()
        path = approved / "alfred-scratch.txt"
        path.write_text("scratch")
        core.state.set_setting("approved_folders", json.dumps([str(approved)]))
        plan, run, _ = self.mock_file_delete_conversation(core)
        message = f"Delete the file {path}."

        await core.converse(message, project_id="A")
        await core.converse(message, project_id="A")

        rows = core.state.db.execute(
            "SELECT task_json FROM pending_actions ORDER BY id"
        ).fetchall()
        keys = [json.loads(row["task_json"])["idempotency_key"] for row in rows]
        self.assertEqual(len(keys), 2)
        self.assertNotEqual(keys[0], keys[1])
        self.assertTrue(all(
            key.startswith(f"A:files-delete:{path.resolve()}:") for key in keys))
        self.assertEqual(plan.await_count, 2)
        self.assertEqual(run.await_count, 2)

    async def test_delete_fallback_rejects_outside_multiple_and_missing_paths(self):
        core = self.make_core()
        approved = Path(self.temp_dir.name) / "approved"
        approved.mkdir()
        outside = Path(self.temp_dir.name) / "outside"
        outside.mkdir()
        core.state.set_setting("approved_folders", json.dumps([str(approved)]))
        plan, run, dispatch_now = self.mock_file_delete_conversation(core)
        messages = (
            f"Delete the file {outside / 'outside.txt'}",
            f"Delete {approved / 'first.txt'} and {approved / 'second.txt'}",
            "Remove the bug.",
        )

        for message in messages:
            with self.subTest(message=message):
                await core.converse(message)

        self.assertEqual(plan.await_count, len(messages))
        run.assert_not_awaited()
        dispatch_now.assert_not_awaited()
        self.assertEqual(core.state.pending_actions(), [])

    async def test_relative_delete_is_fixed_before_parking_for_approval(self):
        core = self.make_core()
        original = Path(self.temp_dir.name) / "first-approved"
        other = Path(self.temp_dir.name) / "second-approved"
        original.mkdir()
        other.mkdir()
        original_file = original / "same.txt"
        other_file = other / "same.txt"
        original_file.write_text("first")
        other_file.write_text("second")
        core.state.set_setting(
            "approved_folders", json.dumps([str(original), str(other)]))
        task = Task(
            capability="files.change",
            prompt="Delete same.txt",
            project_id="A",
            idempotency_key="relative-delete",
            inputs={"action": "delete", "path": "same.txt"},
        )

        result = await core._dispatch(task)

        self.assertEqual(result.status, "pending")
        pending = core.state.pending_actions()[0]
        self.assertEqual(
            pending["description"], f"Delete file {original_file.resolve()}")
        task_row = core.state.db.execute(
            "SELECT task_json FROM pending_actions WHERE id=?",
            (pending["id"],),
        ).fetchone()
        parked = Task.from_json(task_row["task_json"])
        self.assertEqual(parked.inputs["path"], str(original_file.resolve()))
        core.state.set_setting("approved_folders", json.dumps([str(other)]))
        parked.inputs["_approved"] = True

        async def dispatch(task):
            return await files.files_change(task, {})

        with patch.object(
            core, "_dispatch_now", new_callable=AsyncMock,
            side_effect=dispatch,
        ):
            result = await core._dispatch(parked)

        self.assertFalse(result.ok)
        self.assertEqual(original_file.read_text(), "first")
        self.assertEqual(other_file.read_text(), "second")

    async def test_relative_rename_destination_is_fixed_when_parked(self):
        core = self.make_core()
        approved = Path(self.temp_dir.name) / "approved"
        approved.mkdir()
        source = approved / "source.txt"
        destination = approved / "renamed.txt"
        source.write_text("source")
        core.state.set_setting("approved_folders", json.dumps([str(approved)]))
        task = Task(
            capability="files.change",
            prompt="Rename source.txt.",
            idempotency_key="relative-rename",
            inputs={
                "action": "rename",
                "path": "source.txt",
                "to": "renamed.txt",
            },
        )

        result = await core._dispatch(task)

        self.assertEqual(result.status, "pending")
        pending = core.state.pending_actions()[0]
        self.assertEqual(
            pending["description"],
            f"Rename {source.resolve()} → {destination.resolve()}",
        )
        task_row = core.state.db.execute(
            "SELECT task_json FROM pending_actions WHERE id=?",
            (pending["id"],),
        ).fetchone()
        parked = json.loads(task_row["task_json"])
        self.assertEqual(parked["inputs"]["path"], str(source.resolve()))
        self.assertEqual(parked["inputs"]["to"], str(destination.resolve()))


if __name__ == "__main__":
    unittest.main()
