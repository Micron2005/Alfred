"""One test per problem found in the end-to-end test of 2026-12-22."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from alfred import llm
from alfred.bus.local import LocalBus
from alfred.config import DEFAULTS
from alfred.contracts import Task, TaskResult
from alfred.core import planner
from alfred.core.alfred import Alfred, _spoken_project_name
from alfred.core.preview import LIMIT, preview
from alfred.speech_text import speakable
from alfred.worker.handlers import code, docs, oscontrol, plain_filename
from alfred.worker.runtime import WorkerRuntime

import copy


class RepeatedActionTests(unittest.IsolatedAsyncioTestCase):
    async def test_the_same_request_twice_runs_twice_but_a_retry_runs_once(self):
        entry = [{"ref": "t1", "capability": "ui.act", "prompt": "click the button",
                  "inputs": {"action": "click"}}]
        first = planner._build(entry, "click", "A", ["ui.act"])[0][0]
        second = planner._build(entry, "click", "A", ["ui.act"])[0][0]
        for task in (first, second):
            self.assertTrue(task.idempotency_key)
        cfg = copy.deepcopy(DEFAULTS)
        cfg["worker"]["id"], cfg["worker"]["capabilities"] = "w", ["ui.act"]
        worker = WorkerRuntime(LocalBus(), cfg)
        clicks = []

        async def click(task, _cfg):
            clicks.append(task.id)
            return TaskResult(task_id=task.id, worker_id="", summary="clicked")

        with patch("alfred.worker.runtime.get_handler", return_value=click):
            await worker._execute(first)
            await worker._execute(first)      # redelivered: must not click again
            await worker._execute(second)     # asked again: must click
        self.assertEqual(clicks, [first.id, second.id])


class OwnFolderTests(unittest.IsolatedAsyncioTestCase):
    def test_plain_filename(self):
        for raw, want in {
            "../../../escaped.py": "escaped.py", "/etc/passwd": "passwd",
            "..\\..\\evil.bat": "evil.bat", "C:evil.py": "C_evil.py",
            "src/app.py": "app.py", "..": "d", "": "d", None: "d", "a/..": "d",
            ".gitignore": ".gitignore", "my report.md": "my report.md",
        }.items():
            self.assertEqual(plain_filename(raw, "d"), want, raw)

    async def test_code_and_documents_stay_in_the_task_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = copy.deepcopy(DEFAULTS)
            artifacts = Path(tmp) / "home" / "artifacts"
            cfg["core"]["artifact_dir"] = str(artifacts)
            with patch.object(llm, "complete", new=AsyncMock(return_value="x = 1")):
                for handler, name in ((code.code_write, "../../out.py"),
                                      (docs.docs_write, "../../out.md")):
                    task = Task(capability="x", prompt="p",
                                inputs={"filename": name, "helpers": False})
                    self.assertTrue((await handler(task, cfg)).ok)
                    self.assertTrue((artifacts / task.id / Path(name).name).is_file())
            self.assertEqual([p.name for p in Path(tmp).iterdir()], ["home"])
            self.assertEqual([p.name for p in (Path(tmp) / "home").iterdir()], ["artifacts"])


class HisOwnSettingsTests(unittest.TestCase):
    def test_approval_cannot_unlock_his_settings_or_code(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            with patch.object(Path, "home", return_value=home), \
                    patch("alfred.worker.handlers.files.CODE_ROOT", home / "Alfred"):
                def denied(path):
                    return oscontrol._deny_reason("file_write", {"path": str(path)})
                for path in (".alfred/house.toml", ".alfred/skills/x.md", ".alfred/bus_token",
                             "notes/../.alfred/a", "Alfred/alfred/llm.py", ".ssh/config"):
                    self.assertIsNotNone(denied(home / path), path)
                self.assertIsNone(denied(home / "notes.txt"))


class PreviewTests(unittest.TestCase):
    def card(self, capability, **inputs):
        return preview(Task(capability=capability, prompt="p", inputs=inputs).to_json())

    def test_the_card_carries_what_will_be_written(self):
        self.assertEqual(self.card("os.apply", action="file_write",
                                   args={"path": "a", "content": "hello"}), "hello")
        self.assertEqual(self.card("files.change", action="overwrite", content="new"), "new")
        both = self.card("files.change", action="replace", old="cat", new="dog")
        self.assertIn("cat", both)
        self.assertIn("dog", both)
        self.assertIn("x" * 250, self.card("code.test", command="x" * 250))
        self.assertEqual(self.card("files.change", action="delete", path="a"), "")
        self.assertEqual(preview("not json"), "")

    def test_a_cut_is_announced(self):
        shown = self.card("files.change", action="overwrite", content="y" * (LIMIT + 5))
        self.assertIn("5 more characters NOT shown", shown)


class SpokenPathTests(unittest.TestCase):
    def test_only_the_file_name_is_spoken(self):
        for text, want in {
            "Done.\n\nFiles:\n  /home/m/.alfred/artifacts/task_1/add.py": "Done. Files: add.py",
            "Files:\n  /home/m/a/my_add.py  (on laptop)": "Files: my add.py (on laptop)",
            "Files:\n  C:\\Users\\Jo Smith\\.alfred\\t\\add.py": "Files: add.py",
            "Saved as an unsent draft: /Users/m/My Files/x.eml": "Saved as an unsent draft: x.eml",
            "I wrote C:\\Users\\Jo Smith\\a.py and ran it.": "I wrote a.py and ran it.",
            "I wrote `/home/m/a.py`, then /home/m/b.py.": "I wrote a.py, then b.py.",
            "Look in ~/notes/today.md first.": "Look in today.md first.",
        }.items():
            self.assertEqual(speakable(text), want)

    def test_other_slashes_are_left_alone(self):
        for text in ("It's 24/7 and/or 3/4 of an inch.", "See https://example.com/a/b.html now.",
                     "On 2026/12/22 at 5 km/h."):
            self.assertEqual(speakable(text), text)


class CoreTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        cfg = copy.deepcopy(DEFAULTS)
        cfg["core"]["state_db"] = str(self.base / "state.db")
        cfg["core"]["artifact_dir"] = str(self.base / "artifacts")
        cfg["worker"]["id"] = "desktop"
        cfg["bus"]["kind"] = "local"
        self.core = Alfred(LocalBus(), cfg)
        self.addCleanup(self.core.state.db.close)

    def wrote_code(self, project_id, name):
        folder = self.base / "artifacts" / name
        folder.mkdir(parents=True)
        (folder / "add.py").write_text("print(5)")
        task = Task(capability="code.write", prompt="p", project_id=project_id)
        self.core.state.enqueue(task)
        self.core.state.finish(task.id, "ok", "done")
        self.core.state._write(
            "INSERT INTO artifacts (project_id,task_id,uri,kind,created_at) VALUES (?,?,?,?,0)",
            (project_id, task.id, (folder / "add.py").as_uri(), "code.write"))
        return folder

    async def test_run_it_uses_the_code_he_wrote_earlier(self):
        folder = self.wrote_code("A", "mine")
        self.wrote_code("B", "other-project")
        task = Task(capability="code.test", prompt="run it", project_id="A",
                    inputs={"command": "python add.py"})
        self.assertEqual((await self.core._dispatch(task)).status, "pending")
        card = self.core.state.pending_actions()[0]
        self.assertIn(str(folder), card["description"])
        self.assertNotIn("task_json", card)
        parked = json.loads(self.core.state.db.execute(
            "SELECT task_json FROM pending_actions").fetchone()[0])
        self.assertEqual(parked["inputs"]["workdir"], str(folder))

    async def test_run_it_with_no_code_says_so(self):
        result = await code.code_test(
            Task(capability="code.test", prompt="run it"), self.core.cfg)
        self.assertIn("no code of his from earlier", result.error)

    async def test_start_a_project_called(self):
        with patch.object(llm, "complete", new=AsyncMock(return_value="Certainly.")):
            reply = await self.core.converse("Start a project called Drone.")
        self.assertIn("Created and switched to project Drone", reply)
        self.assertEqual([p["name"] for p in self.core.state.active_projects()], ["Drone"])

    def test_which_messages_only_start_a_project(self):
        for text, name in {
            "can you create a new project named “Oak shelf” please": "Oak shelf",
            "make me a project called Made in Leeds": "Made in Leeds",
            "start a project called Salt and Pepper": "Salt and Pepper",
            "start a project called Drone and write a parts list": None,
            "what is a project called": None,
            "I might start a project called Drone": None,
        }.items():
            self.assertEqual(_spoken_project_name(text), name, text)


if __name__ == "__main__":
    unittest.main()
