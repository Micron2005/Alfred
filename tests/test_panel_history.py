import json
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from urllib.request import urlopen
from unittest.mock import patch

import run_server
from alfred.contracts import Task
from alfred.core.state import State


class PanelHistoryTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.state = State(str(Path(self.temp_dir.name) / "state.db"))

    def tearDown(self):
        self.state.db.close()
        self.temp_dir.cleanup()

    def add_turns(self):
        for role, body, project_id, at in (
            ("User", "A first", "A", 1.0),
            ("User", "B first", "B", 2.0),
            ("User", "Unscoped", None, 3.0),
            ("Alfred", "A second", "A", 4.0),
            ("Alfred", "B second", "B", 5.0),
            ("User", "A third", "A", 6.0),
        ):
            self.state.log_turn(role, body, project_id, at=at)

    def test_recent_turns_at_scopes_orders_and_limits(self):
        self.add_turns()

        self.assertEqual(
            self.state.recent_turns_at("A"),
            [
                ("User", "A first", 1.0, None),
                ("Alfred", "A second", 4.0, None),
                ("User", "A third", 6.0, None),
            ],
        )
        self.assertEqual(
            self.state.recent_turns_at("A", limit=2),
            [("Alfred", "A second", 4.0, None), ("User", "A third", 6.0, None)],
        )
        self.assertEqual(
            self.state.recent_turns_at("B"),
            [("User", "B first", 2.0, None), ("Alfred", "B second", 5.0, None)],
        )
        self.assertEqual(
            self.state.recent_turns_at(None),
            [("User", "Unscoped", 3.0, None)],
        )

    def test_history_endpoint_uses_the_default_project(self):
        self.add_turns()
        bridge = SimpleNamespace(
            alfred=SimpleNamespace(state=self.state),
            default_project="A",
        )
        server = ThreadingHTTPServer(
            ("127.0.0.1", 0), run_server.make_handler(bridge))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        url = f"http://127.0.0.1:{server.server_port}/api/history"
        no_lock = Path(self.temp_dir.name) / "no-lock.json"

        def get_turns():
            with urlopen(url, timeout=5) as response:
                return json.loads(response.read())["turns"]

        try:
            with patch.object(run_server.shell_lock, "LOCK_FILE", no_lock):
                self.assertEqual(
                    get_turns(),
                    [
                        ["User", "A first", 1.0, None],
                        ["Alfred", "A second", 4.0, None],
                        ["User", "A third", 6.0, None],
                    ],
                )
                bridge.default_project = "B"
                self.assertEqual(
                    get_turns(),
                    [
                        ["User", "B first", 2.0, None],
                        ["Alfred", "B second", 5.0, None],
                    ],
                )
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    def test_workshop_endpoint_returns_project_context_and_tasks(self):
        older = self.state.create_project(
            "Older", "Older goal", root="/work/older", machine="zenbook")
        current = self.state.create_project(
            "Current", "Current goal", root="/work/current", machine="work")
        decision_ids = []
        for index in range(10):
            decision_id = self.state.record_decision(
                current, f"Decision {index}", f"Reason {index}")
            self.state.db.execute(
                "UPDATE decisions SET made_at=? WHERE id=?",
                (float(index + 1), decision_id),
            )
            decision_ids.append(decision_id)
        self.state.ask(current, "What should happen next?", blocking=True)
        self.state.log_step(current, "note", "step " * 120)
        tasks = [
            Task(capability="work.current", prompt="current", project_id=current),
            Task(capability="work.older", prompt="older", project_id=older),
        ]
        for task, created_at in zip(tasks, (2.0, 1.0)):
            self.state.enqueue(task)
            self.state.finish(
                task.id, "done", summary="summary " * 50, error="error " * 50)
            self.state.db.execute(
                "UPDATE tasks SET created_at=? WHERE id=?",
                (created_at, task.id),
            )
        self.state.db.commit()
        bridge = SimpleNamespace(
            alfred=SimpleNamespace(state=self.state),
            default_project=current,
        )
        server = ThreadingHTTPServer(
            ("127.0.0.1", 0), run_server.make_handler(bridge))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        url = f"http://127.0.0.1:{server.server_port}/api/workshop"
        no_lock = Path(self.temp_dir.name) / "no-lock-workshop.json"

        try:
            with patch.object(run_server.shell_lock, "LOCK_FILE", no_lock):
                with urlopen(url, timeout=5) as response:
                    payload = json.loads(response.read())
            self.assertEqual(set(payload), {"current", "projects", "tasks"})
            self.assertEqual(payload["current"], current)
            self.assertEqual(
                [project["id"] for project in payload["projects"]],
                [project["id"] for project in self.state.active_projects()],
            )
            current_project = next(
                project for project in payload["projects"]
                if project["id"] == current
            )
            self.assertEqual(set(current_project), {
                "id", "name", "goal", "status", "machine", "root",
                "created_at", "updated_at", "decisions", "questions",
                "steps", "tasks",
            })
            self.assertEqual(current_project["name"], "Current")
            self.assertEqual(
                [decision["id"] for decision in current_project["decisions"]],
                decision_ids[-8:],
            )
            self.assertEqual(set(current_project["decisions"][0]), {
                "id", "decision", "rationale", "made_at",
            })
            self.assertEqual(set(current_project["questions"][0]), {
                "id", "question", "blocking", "asked_at",
            })
            self.assertEqual(len(current_project["steps"][0]["body"]), 500)
            self.assertEqual(set(current_project["steps"][0]), {
                "id", "kind", "body", "status", "created_at",
            })
            self.assertEqual(
                [task["id"] for task in current_project["tasks"]],
                [tasks[0].id],
            )
            self.assertEqual([task["id"] for task in payload["tasks"]], [
                tasks[0].id, tasks[1].id,
            ])
            self.assertEqual(set(payload["tasks"][0]), {
                "id", "project_id", "capability", "status", "summary", "error",
                "created_at", "finished_at",
            })
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)


if __name__ == "__main__":
    unittest.main()
