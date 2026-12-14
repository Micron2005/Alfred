import asyncio
import copy
import json
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from alfred.bus.local import LocalBus
from alfred.capabilities import MANIFEST
from alfred.config import DEFAULTS
from alfred.contracts import NodeProfile, Task, WorkerAdvert
from alfred.core import planner
from alfred.core.alfred import Alfred
from alfred.worker import runtime
from alfred.worker.handlers import registered_capabilities
from alfred.worker.handlers import oscontrol


class RemovesTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)

    def tearDown(self):
        self.temp_dir.cleanup()

    @staticmethod
    def git(repo, *args):
        result = subprocess.run(
            ["git", "-C", str(repo), *args],
            check=True,
            capture_output=True,
            text=True,
        )
        return result.stdout.strip()

    async def test_removed_os_actions_are_refused_without_file_or_git_changes(self):
        repo = self.root / "repo"
        repo.mkdir()
        tracked = repo / "tracked.txt"
        tracked.write_text("safe")
        self.git(repo, "init", "--quiet")
        self.git(repo, "config", "user.name", "Removal test")
        self.git(repo, "config", "user.email", "removal-test@example.invalid")
        self.git(repo, "add", "tracked.txt")
        self.git(repo, "-c", "user.name=Removal test", "-c",
                 "user.email=removal-test@example.invalid", "commit", "-m", "initial")
        head = self.git(repo, "rev-parse", "HEAD")

        actions = {
            "house_edit": {
                "repo": str(repo),
                "path": "tracked.txt",
                "content": "changed",
            },
            "self_update": {
                "repo": str(repo),
                "house": str(repo),
                "restart": False,
            },
        }
        for name, args in actions.items():
            with self.subTest(action=name):
                task = Task(
                    capability="os.apply",
                    prompt=f"run {name}",
                    idempotency_key=f"removed-{name}",
                    inputs={"action": name, "args": args, "_approved": True},
                )
                with patch.object(
                    oscontrol, "_run", new_callable=AsyncMock,
                    return_value=(0, "Already up to date"),
                ) as run:
                    result = await oscontrol.os_apply(task, {})

                self.assertEqual(result.status, "rejected")
                self.assertIn("not in the catalog", result.error)
                run.assert_not_awaited()
                self.assertEqual(tracked.read_text(), "safe")
                self.assertEqual(self.git(repo, "rev-parse", "HEAD"), head)
                self.assertEqual(self.git(repo, "status", "--porcelain"), "")

    async def test_removed_capabilities_are_not_registered_but_onshape_remains(self):
        capabilities = registered_capabilities()

        for removed in (
            "marketing.audit", "marketing.draft", "cad.generate", "cad.inspect",
        ):
            with self.subTest(capability=removed):
                self.assertNotIn(removed, capabilities)
                self.assertNotIn(removed, MANIFEST)
        for retained in (
            "cad.measure", "cad.variables", "cad.export", "cad.evaluate",
        ):
            with self.subTest(capability=retained):
                self.assertIn(retained, capabilities)

    async def test_runtime_drops_stale_config_capabilities_from_advert(self):
        cfg = copy.deepcopy(DEFAULTS)
        cfg["worker"].update({
            "id": "removal-test",
            "capabilities": ["marketing.draft", "cad.generate", "code.test"],
            "concurrency": 1,
            "long_capabilities": [],
            "long_concurrency": 1,
            "heartbeat_s": 60,
            "software": [],
        })
        bus = LocalBus()
        profile = NodeProfile(node_id="removal-test", hostname="test")
        with patch.object(runtime, "probe", return_value=profile):
            with self.assertLogs("alfred.worker", level="WARNING") as logs:
                worker = runtime.WorkerRuntime(bus, cfg)

        self.assertIn("declared but unimplemented, not advertising", logs.output[0])
        self.assertIn("marketing.draft", logs.output[0])
        self.assertIn("cad.generate", logs.output[0])

        worker_task = asyncio.create_task(worker.run())
        try:
            adverts = []
            for _ in range(100):
                adverts = await bus.workers()
                if adverts:
                    break
                await asyncio.sleep(0.01)
            self.assertTrue(adverts)
            self.assertEqual(adverts[0].capabilities, ["code.test"])
        finally:
            worker.stop()
            worker_task.cancel()
            try:
                await worker_task
            except asyncio.CancelledError:
                pass

    async def test_planner_prompt_excludes_removed_capabilities_and_names(self):
        available = sorted(registered_capabilities())
        with patch.object(
            planner.llm, "complete_json", new_callable=AsyncMock,
            return_value={"tasks": []},
        ) as complete_json:
            tasks = await planner.plan(
                "Summarize what is available.", "", {}, None,
                available=available,
            )

        self.assertEqual(tasks, [])
        prompt = complete_json.await_args.args[0]
        for removed in (
            "house_edit", "self_update", "cad.generate", "cad.inspect",
            "marketing", "FreeCAD", "list_briefs", "vultrix",
        ):
            with self.subTest(name=removed):
                self.assertNotIn(removed, prompt)


class RemovedReplayTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        cfg = copy.deepcopy(DEFAULTS)
        cfg["core"]["state_db"] = str(
            Path(self.temp_dir.name) / "state.db")
        cfg["worker"]["id"] = "desktop"
        self.bus = LocalBus()
        self.core = Alfred(self.bus, cfg)
        self.addCleanup(self.temp_dir.cleanup)
        self.addCleanup(self.core.state.db.close)

    async def test_replay_refuses_saved_removed_capability_without_dispatch(self):
        task = Task(
            capability="marketing.draft",
            prompt="Draft a marketing campaign",
        )
        saved = {
            "message": "Draft a marketing campaign",
            "project_id": None,
            "attachments": [],
            "tasks": [json.loads(task.to_json())],
            "at": time.time(),
        }
        self.core.state.set_setting("last_run", json.dumps(saved))

        with (
            patch.object(
                self.core, "_route_tasks", new_callable=AsyncMock,
                return_value=None,
            ) as route,
            patch.object(
                self.core, "_run_and_check", new_callable=AsyncMock,
                return_value=([], []),
            ) as run,
            patch.object(
                self.core, "_dispatch", new_callable=AsyncMock,
            ) as dispatch,
            patch.object(
                self.core, "_dispatch_now", new_callable=AsyncMock,
            ) as dispatch_now,
            patch.object(
                self.bus, "submit", new_callable=AsyncMock,
            ) as submit,
            patch.object(
                self.core, "_speak_and_attach", new_callable=AsyncMock,
                return_value="Done.",
            ),
        ):
            reply = await self.core.converse("do it again")

        self.assertEqual(
            reply,
            "I can't do that one again: marketing.draft isn't something I do "
            "any more. What should I do?",
        )
        route.assert_not_awaited()
        run.assert_not_awaited()
        dispatch.assert_not_awaited()
        dispatch_now.assert_not_awaited()
        submit.assert_not_awaited()

    async def test_manifest_capability_is_not_refused_without_local_handler(self):
        self.assertIn("hw.mqtt", MANIFEST)
        await self.bus.heartbeat(WorkerAdvert(
            worker_id="zenbook", host="remote",
            capabilities=["hw.mqtt"],
        ))
        task = Task(capability="hw.mqtt", prompt="Publish a message")
        saved = {
            "message": "Publish a message",
            "project_id": None,
            "attachments": [],
            "tasks": [json.loads(task.to_json())],
            "at": time.time(),
        }
        self.core.state.set_setting("last_run", json.dumps(saved))

        with (
            patch(
                "alfred.core.alfred.registered_capabilities",
                return_value=set(),
            ) as capabilities,
            patch.object(
                self.core, "_route_tasks", new_callable=AsyncMock,
                return_value=None,
            ) as route,
            patch.object(
                self.core, "_run_and_check", new_callable=AsyncMock,
                return_value=([], []),
            ) as run,
            patch.object(
                self.core, "_dispatch", new_callable=AsyncMock,
            ) as dispatch,
            patch.object(
                self.core, "_dispatch_now", new_callable=AsyncMock,
            ) as dispatch_now,
            patch.object(
                self.bus, "submit", new_callable=AsyncMock,
            ) as submit,
            patch.object(
                self.core, "_speak_and_attach", new_callable=AsyncMock,
                return_value="Done.",
            ),
        ):
            reply = await self.core.converse("do it again")

        self.assertNotIn("isn't something I do any more", reply)
        capabilities.assert_called_once_with()
        route.assert_awaited_once()
        self.assertEqual(route.await_args.args[0][0].capability, "hw.mqtt")
        self.assertTrue(any(
            worker.can("hw.mqtt") for worker in route.await_args.args[3]
        ))
        run.assert_awaited_once()
        dispatch.assert_not_awaited()
        dispatch_now.assert_not_awaited()
        submit.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
