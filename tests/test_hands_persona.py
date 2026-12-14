import json
import tempfile
import time
import unittest
from collections import Counter
from pathlib import Path
from unittest.mock import AsyncMock, patch

from alfred.bus.local import LocalBus
from alfred.contracts import Task, TaskResult
from alfred.core.alfred import Alfred, PERSONA_PATH, _split_section


class HandsPersonaTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.cores = []
        self.core = self.make_core("state.db")

    def tearDown(self):
        for core in self.cores:
            core.state.db.close()
        self.temp_dir.cleanup()

    def make_core(self, name):
        cfg = {
            "core": {
                "state_db": str(Path(self.temp_dir.name) / name),
                "ollama_url": "http://127.0.0.1:9",
            },
            "worker": {"id": "test-worker"},
            "sight": {"enabled": False},
        }
        core = Alfred(LocalBus(), cfg)
        self.cores.append(core)
        return core

    async def speak(self, core=None):
        core = core or self.core
        with patch(
            "alfred.core.alfred.llm.complete",
            new_callable=AsyncMock,
            return_value="Hello.",
        ) as complete:
            await core._speak("hello", "", "", [])
        return complete.call_args.kwargs["system"], complete.call_args.args[0]

    def test_split_real_persona_and_missing_heading(self):
        original = PERSONA_PATH.read_text()
        base, section = _split_section(original, "## Hands")

        self.assertNotIn("## Hands", base)
        self.assertNotIn("You can move the mouse", base)
        self.assertIn("You can move the mouse", section)
        self.assertIn("## Sight", base)
        self.assertIn("## Writing for other people", base)
        self.assertEqual(
            Counter(line for line in original.splitlines() if line.strip()),
            Counter(
                line
                for part in (base, section)
                for line in part.splitlines()
                if line.strip()
            ),
        )
        self.assertEqual(_split_section("No special section.\n\n", "## Hands"),
                         ("No special section.\n\n", ""))

    async def test_plain_chat_omits_hands_but_planner_briefing_keeps_it(self):
        system, _ = await self.speak()
        briefing, _ = self.core._conversation_briefing(None)
        planner_briefing, _ = self.core._conversation_briefing(
            None, for_planner=True)

        self.assertNotIn("## Hands", system)
        self.assertNotIn("Hands: ", briefing)
        self.assertIn("Hands: ", planner_briefing)

    async def test_active_hands_grant_includes_persona_and_briefing(self):
        self.core.hands.grant(5)

        system, _ = await self.speak()
        briefing, _ = self.core._conversation_briefing(None)

        self.assertIn("## Hands", system)
        self.assertIn("Hands: ", briefing)

    async def test_pending_ui_act_includes_hands_but_file_change_does_not(self):
        ui_core = self.core
        ui_core.state.park_action(
            None, "pending UI action",
            json.dumps({"capability": "ui.act"}),
        )
        ui_system, _ = await self.speak(ui_core)
        self.assertIn("## Hands", ui_system)

        files_core = self.make_core("files-state.db")
        files_core.state.park_action(
            None, "pending file action",
            json.dumps({"capability": "files.change"}),
        )
        files_system, _ = await self.speak(files_core)
        self.assertNotIn("## Hands", files_system)

    async def test_stale_pending_ui_act_does_not_make_hands_relevant(self):
        action_id = self.core.state.park_action(
            None, "stale UI action", json.dumps({"capability": "ui.act"}))
        self.core.state._write(
            "UPDATE pending_actions SET created_at=? WHERE id=?",
            (time.time() - 1.5 * 24 * 60 * 60, action_id),
        )

        self.assertFalse(self.core._hands_relevant())

    async def test_recent_pending_ui_act_makes_hands_relevant(self):
        action_id = self.core.state.park_action(
            None, "recent UI action", json.dumps({"capability": "ui.act"}))
        self.core.state._write(
            "UPDATE pending_actions SET created_at=? WHERE id=?",
            (time.time() - 60, action_id),
        )

        self.assertTrue(self.core._hands_relevant())

    async def test_recent_hands_activity_expires_after_ten_minutes(self):
        self.core.hands.record("clicked", "done", True)
        recent_system, _ = await self.speak()
        self.assertIn("## Hands", recent_system)

        self.core.hands.recent[-1]["at"] = time.time() - 700
        old_system, _ = await self.speak()
        self.assertNotIn("## Hands", old_system)

    async def test_speak_and_attach_uses_hands_for_ui_task_and_adds_briefing(self):
        task = Task(
            capability="ui.act",
            prompt="click the button",
            inputs={"action": "click"},
        )

        with patch(
            "alfred.core.alfred.llm.complete",
            new_callable=AsyncMock,
            return_value="Clicked.",
        ) as complete:
            await self.core._speak_and_attach(
                "Click the button.",
                [task],
                [(task, TaskResult(task_id=task.id, worker_id="test-worker"), "ok")],
                [],
                "",
                "",
            )

        self.assertIn("## Hands", complete.call_args.kwargs["system"])
        self.assertIn("Hands: ", complete.call_args.args[0])

    async def test_companion_gets_base_and_greet_uses_it(self):
        self.assertNotIn("## Hands", self.core.companion.persona)

        with patch(
            "alfred.core.alfred.llm.complete",
            new_callable=AsyncMock,
            return_value="Hello.",
        ) as complete:
            await self.core.greet(5)

        self.assertEqual(
            complete.call_args.kwargs["system"], self.core._persona_base)


if __name__ == "__main__":
    unittest.main()
