import asyncio
import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from alfred.bus.local import LocalBus
from alfred.bus.nats_bus import NatsBus, _durable_name
from alfred.contracts import Task, TaskResult, WorkerAdvert
from alfred.core import planner, scheduler
from alfred.core.alfred import Alfred
from alfred.worker import runtime


def advert(worker_id, capabilities, *, full=None, queue_depth=0):
    return WorkerAdvert(
        worker_id=worker_id, host="test", capabilities=capabilities,
        full=full or [], queue_depth=queue_depth,
    )


class MachineContractTests(unittest.IsolatedAsyncioTestCase):
    async def test_local_bus_only_claims_tasks_for_their_target(self):
        bus = LocalBus()
        task = Task(capability="code.test", prompt="run tests", target="zenbook")
        await bus.submit(task)

        self.assertIsNone(await bus.claim(["code.test"], "desktop", wait_s=0))
        self.assertEqual(
            (await bus.claim(["code.test"], "zenbook", wait_s=0)).id, task.id)

    async def test_nats_targeted_subject_and_direct_durable(self):
        class FakeJetStream:
            def __init__(self):
                self.published = []
                self.subscriptions = []

            async def publish(self, subject, body, headers):
                self.published.append((subject, body, headers))

            async def pull_subscribe(self, subject, **kwargs):
                self.subscriptions.append((subject, kwargs["durable"]))
                return object()

        bus = NatsBus.__new__(NatsBus)
        bus._results = {}
        bus._subs = {}
        bus._js = FakeJetStream()
        bus.connect = AsyncMock()
        task = Task(capability="code.test", prompt="run", target="zenbook")
        await bus.submit(task)
        self.assertEqual(
            bus._js.published[0][0],
            "alfred.task.direct.zenbook.code.test",
        )
        await bus.submit(Task(capability="code.test", prompt="shared"))
        self.assertEqual(bus._js.published[1][0], "alfred.task.code.test")

        await bus.claim(["code.test"], "zenbook", wait_s=0)
        self.assertEqual(
            bus._js.subscriptions,
            [
                ("alfred.task.direct.zenbook.code.test",
                 _durable_name("direct.zenbook.code.test")),
                ("alfred.task.code.test", _durable_name("code.test")),
            ],
        )

    async def test_nats_bus_ignores_untracked_results(self):
        bus = NatsBus.__new__(NatsBus)
        bus._results = {}

        unsolicited = TaskResult(
            task_id="remote-screenshot", worker_id="work",
            data={"image_b64": "large"},
        )
        await bus._on_result(
            SimpleNamespace(data=unsolicited.to_json().encode()))
        self.assertEqual(bus._results, {})

        task_id = "submitted-task"
        future = asyncio.get_running_loop().create_future()
        bus._results[task_id] = future
        expected = TaskResult(
            task_id=task_id, worker_id="work", summary="done")
        await bus._on_result(SimpleNamespace(data=expected.to_json().encode()))
        self.assertEqual(future.result().task_id, task_id)

    def test_contract_readers_ignore_unknown_json_keys(self):
        self.assertEqual(
            Task.from_json(
                '{"capability":"code.test","prompt":"run","new_field":1}'
            ).capability,
            "code.test",
        )
        self.assertEqual(
            TaskResult.from_json(
                '{"task_id":"t1","worker_id":"zenbook","status":"ok",'
                '"new_field":1}'
            ).worker_id,
            "zenbook",
        )
        self.assertEqual(
            WorkerAdvert.from_json(
                '{"worker_id":"zenbook","host":"test",'
                '"capabilities":["code.test"],"new_field":1}'
            ).full,
            [],
        )

    def test_worker_advert_reports_full_capability_slots(self):
        worker = runtime.WorkerRuntime.__new__(runtime.WorkerRuntime)
        worker._running = 1
        worker._running_long = 1
        worker.concurrency = 1
        worker.long_concurrency = 1
        worker.capabilities = ["code.test", "media.watch"]
        worker.long_capabilities = ["media.watch"]
        worker.worker_id = "desktop"
        worker.profile = type("Profile", (), {"node_id": "desktop"})()
        worker.software = []

        with (
            patch.object(runtime, "telemetry", return_value={}),
            patch.object(runtime, "vram_free_gb", return_value=0),
        ):
            self.assertEqual(worker.advert().full, ["code.test", "media.watch"])

        family = advert("zenbook", ["code.*"], full=["code.*"])
        self.assertTrue(family.can("code.test"))
        self.assertTrue(family.is_full("code.test"))

    def test_scheduler_never_falls_back_from_a_named_remote_target(self):
        task = Task(capability="code.test", prompt="test", target="zenbook")
        self.assertFalse(
            scheduler.should_run_locally(
                task, [advert("desktop", ["code.test"])],
                "desktop", waited_s=100, fallback_after_s=1,
            )
        )


class NamedMachineConversationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.temp_dir.name) / "state.db")
        self.bus = LocalBus()
        self.core = Alfred(self.bus, {
            "core": {
                "state_db": self.db_path,
                "ollama_url": "http://127.0.0.1:9",
                "fallback_after_s": 1,
            },
            "worker": {"id": "desktop"},
            "sight": {"enabled": False},
        })
        self.network = self.enterContext(
            patch.object(self.core, "_network_capabilities",
                         new_callable=AsyncMock, return_value=["code.test"])
        )
        self.enterContext(
            patch.object(self.core, "_offline_hands",
                         new_callable=AsyncMock, return_value={})
        )
        self.enterContext(patch.object(self.core, "_learn_in_background"))
        self.enterContext(patch.object(self.core.sight, "briefing", return_value=""))
        self.enterContext(patch.object(self.core.hands, "briefing", return_value=""))

    def tearDown(self):
        self.core.state.db.close()
        self.temp_dir.cleanup()

    def add_machine(self, name="zenbook"):
        self.core.state._write(
            "INSERT INTO nodes (node_id,name,capabilities,last_seen) "
            "VALUES (?,?,?,?)",
            (name, name, json.dumps(["code.test", "media.watch"]), time.time()),
        )

    def plan_task(self, task=None):
        planned = task or Task(capability="code.test", prompt="run tests")
        return self.enterContext(
            patch.object(planner, "plan", new_callable=AsyncMock,
                         return_value=[planned])
        ), planned

    def mock_execution(self):
        run = self.enterContext(
            patch.object(self.core, "_run_and_check", new_callable=AsyncMock,
                         return_value=([], []))
        )
        self.enterContext(
            patch.object(self.core, "_speak_and_attach",
                         new_callable=AsyncMock, return_value="Done.")
        )
        return run

    async def test_offline_named_machine_asks_without_submitting(self):
        self.add_machine()
        plan, _ = self.plan_task()
        run = self.mock_execution()
        submit = self.enterContext(
            patch.object(self.bus, "submit", new_callable=AsyncMock)
        )

        reply = await self.core.converse("Run tests on my zenbook")

        self.assertEqual(
            reply,
            "The zenbook's offline right now. Want me to do it on the desktop instead?",
        )
        run.assert_not_awaited()
        submit.assert_not_awaited()
        self.assertEqual(json.loads(self.core.state.setting("pending_reroute"))["reason"],
                         "offline")
        plan.assert_awaited_once()

    async def test_desktop_target_without_capability_is_not_dispatched(self):
        self.add_machine()
        await self.bus.heartbeat(advert("zenbook", ["code.test"]))
        await self.bus.heartbeat(advert("desktop", ["os.observe"]))
        self.plan_task()
        run = self.mock_execution()
        submit = self.enterContext(
            patch.object(self.bus, "submit", new_callable=AsyncMock)
        )

        reply = await self.core.converse("Run tests on the desktop")

        self.assertEqual(
            reply, "The desktop isn't set up for that (code.test).")
        self.assertEqual(self.core.state.setting("pending_reroute"), "")
        run.assert_not_awaited()
        submit.assert_not_awaited()

    async def test_yes_reroute_rejects_missing_desktop_worker(self):
        self.add_machine()
        plan, _ = self.plan_task()
        run = self.mock_execution()
        submit = self.enterContext(
            patch.object(self.bus, "submit", new_callable=AsyncMock)
        )

        await self.core.converse("Run tests on my zenbook")
        reply = await self.core.converse("yes")

        self.assertEqual(
            reply, "The desktop isn't set up for that (code.test).")
        self.assertEqual(self.core.state.setting("pending_reroute"), "")
        self.assertEqual(plan.await_count, 2)
        run.assert_not_awaited()
        submit.assert_not_awaited()

    async def test_busy_and_unsupported_machines_do_not_dispatch(self):
        self.add_machine()
        run = self.mock_execution()
        plan, _ = self.plan_task()
        await self.bus.heartbeat(advert(
            "zenbook", ["code.test"], full=["code.test"]))
        reply = await self.core.converse("Run tests on my zenbook")
        self.assertEqual(
            reply,
            "The zenbook's busy with something else right now. "
            "Want me to do it on the desktop instead?",
        )
        run.assert_not_awaited()

        self.core.state.set_setting("pending_reroute", "")
        plan.return_value = [Task(capability="code.test", prompt="run tests")]
        await self.bus.heartbeat(advert("zenbook", ["os.observe"]))
        reply = await self.core.converse("Run tests on my zenbook")
        self.assertEqual(
            reply,
            "The zenbook isn't set up for that (code.test). "
            "Want me to do it on the desktop instead?",
        )
        run.assert_not_awaited()
        plan.assert_awaited()

    async def test_busy_check_matches_full_capability_families(self):
        self.add_machine()
        plan, _ = self.plan_task()
        run = self.mock_execution()
        await self.bus.heartbeat(advert(
            "zenbook", ["code.*"], full=["code.*"]))

        reply = await self.core.converse("Run tests on my zenbook")

        self.assertEqual(
            reply,
            "The zenbook's busy with something else right now. "
            "Want me to do it on the desktop instead?",
        )
        run.assert_not_awaited()
        plan.assert_awaited_once()

    async def test_yes_reroutes_to_desktop_but_no_leaves_it(self):
        self.add_machine()
        await self.bus.heartbeat(advert("desktop", ["code.test"]))
        plan, _ = self.plan_task()
        run = self.mock_execution()
        await self.core.converse("Run tests on my zenbook")
        reply = await self.core.converse("yes")
        self.assertEqual(reply, "Done.")
        self.assertEqual(run.await_args.args[0][0].target, "desktop")
        self.assertEqual(self.core.state.setting("pending_reroute"), "")

        self.core.state.set_setting("pending_reroute", json.dumps({
            "message": "Run tests on my zenbook", "project_id": None,
            "machine": "zenbook", "reason": "offline", "at": time.time(),
        }))
        reply = await self.core.converse("no")
        self.assertEqual(reply, "Okay, I'll leave it for the zenbook.")
        self.assertEqual(self.core.state.setting("pending_reroute"), "")
        self.assertGreaterEqual(plan.await_count, 2)

    async def test_unrelated_and_stale_reroutes_are_cleared(self):
        self.add_machine()
        plan, _ = self.plan_task()
        self.mock_execution()
        await self.core.converse("Run tests on my zenbook")
        self.core.state.set_setting("pending_reroute", json.dumps({
            "message": "Run tests on my zenbook", "project_id": None,
            "machine": "zenbook", "reason": "offline", "at": time.time(),
        }))
        self.enterContext(
            patch("alfred.core.alfred.llm.complete",
                  new_callable=AsyncMock, return_value="A normal reply.")
        )
        plan.return_value = []
        reply = await self.core.converse("Tell me something unrelated")
        self.assertEqual(reply, "A normal reply.")
        self.assertEqual(self.core.state.setting("pending_reroute"), "")

        self.core.state.set_setting("pending_reroute", json.dumps({
            "message": "Run tests on my zenbook", "project_id": None,
            "machine": "zenbook", "reason": "offline", "at": time.time() - 601,
        }))
        reply = await self.core.converse("yes")
        self.assertEqual(reply, "A normal reply.")
        self.assertEqual(self.core.state.setting("pending_reroute"), "")

    async def test_online_named_machine_and_desktop_alias_set_targets(self):
        self.add_machine()
        await self.bus.heartbeat(advert("zenbook", ["code.test"]))
        await self.bus.heartbeat(advert("desktop", ["code.test"]))
        plan, task = self.plan_task()
        run = self.mock_execution()
        await self.core.converse("Run tests on my zenbook")
        self.assertEqual(run.await_args.args[0][0].target, "zenbook")

        plan.return_value = [Task(capability="code.test", prompt="run tests")]
        run.reset_mock()
        await self.core.converse("Run tests on the desktop")
        self.assertEqual(run.await_args.args[0][0].target, "desktop")
        self.assertTrue(self.core._might_need_work("on my zenbook"))
        self.assertEqual(task.target, "zenbook")
        self.assertIsNone(self.core._named_machine("what's up with the computer"))
        self.assertEqual(self.core._named_machine("Run it on my computer"), "desktop")
        self.assertEqual(self.core._named_machine("Run it on this computer"), "desktop")

    async def test_media_play_defaults_local_but_honors_named_machine(self):
        self.add_machine()
        workers = [
            advert("desktop", ["media.play"]),
            advert("zenbook", ["media.play"]),
        ]
        task = Task(
            capability="media.play",
            prompt="play this video",
            target="zenbook",
        )

        reroute = await self.core._route_tasks(
            [task], "Play this video", None, workers)

        self.assertIsNone(reroute)
        self.assertEqual(task.target, "desktop")

        task = Task(capability="media.play", prompt="play this video")
        reroute = await self.core._route_tasks(
            [task], "Play this video on my zenbook", None, workers)

        self.assertIsNone(reroute)
        self.assertEqual(task.target, "zenbook")

    async def test_machine_roles_listing_and_project_pinning(self):
        self.add_machine()
        await self.bus.heartbeat(advert(
            "zenbook", ["code.test"], full=["code.test"], queue_depth=1))
        project_id = self.core.state.create_project("Atlas")

        reply = await self.core.converse("the zenbook is for code and builds")
        self.assertEqual(reply, "Got it, the zenbook is for code and builds.")
        listing = await self.core.converse("what are my machines")
        self.assertIn("zenbook: busy", listing)
        self.assertIn("code and builds", listing)

        reply = await self.core.converse("Project Atlas lives on my zenbook")
        self.assertEqual(reply, "Okay, Atlas lives on the zenbook.")
        self.assertEqual(self.core.state.project(project_id)["machine"], "zenbook")

    async def test_project_pin_preserves_planner_target_for_hands_tasks(self):
        project_id = self.core.state.create_project("Atlas")
        self.core.state.set_project_machine(project_id, "zenbook")
        screen_task = Task(
            capability="screen.grab", prompt="look at the work screen",
            project_id=project_id, target="work",
        )
        plain_task = Task(
            capability="code.test", prompt="run tests", project_id=project_id,
        )
        workers = [
            advert("work", ["screen.grab"]),
            advert("zenbook", ["code.test"]),
        ]

        reroute = await self.core._route_tasks(
            [screen_task, plain_task], "Check the next project task",
            project_id, workers,
        )

        self.assertIsNone(reroute)
        self.assertEqual(screen_task.target, "work")
        self.assertEqual(plain_task.target, "zenbook")

    async def test_project_machine_offline_response_names_the_project(self):
        self.add_machine()
        project_id = self.core.state.create_project("Atlas")
        self.core.state.set_project_machine(project_id, "zenbook")
        self.plan_task()
        self.mock_execution()

        reply = await self.core.converse("Run tests", project_id=project_id)

        self.assertEqual(
            reply,
            "Atlas lives on the zenbook. The zenbook's offline right now. "
            "Want me to do it on the desktop instead?",
        )

    async def test_project_root_pins_local_and_continuity_uses_project_machine(self):
        self.add_machine()
        root = Path(self.temp_dir.name)
        reply = await self.core.converse(f"new project Rooted in {root}")
        self.assertIn("Created and switched", reply)
        rooted = self.core.state.find_project("Rooted")
        self.assertEqual(rooted["machine"], "desktop")

        project_id = self.core.state.create_project("Atlas")
        self.core.state.set_project_machine(project_id, "zenbook")
        self.core.state.log_step(project_id, "next", "Run the tests")
        await self.bus.heartbeat(advert("zenbook", ["code.test"]))
        plan, task = self.plan_task()
        result = TaskResult(
            task_id=task.id, worker_id="zenbook", status="ok", summary="passed")
        run = self.enterContext(
            patch.object(self.core, "_run_and_check", new_callable=AsyncMock,
                         return_value=([(task, result, "verified")], []))
        )
        self.enterContext(
            patch.object(self.core, "_speak_and_attach",
                         new_callable=AsyncMock, return_value="Done.")
        )

        reply = await self.core.converse(
            "continue working on Atlas", project_id=project_id)
        self.assertEqual(reply, "Done.")
        self.assertEqual(run.await_args.args[0][0].target, "zenbook")
        plan.assert_awaited_once()

    async def test_approved_resume_reroute_completes_project_step_on_desktop(self):
        self.add_machine()
        await self.bus.heartbeat(advert("desktop", ["calc.eval"]))
        project_id = self.core.state.create_project("Rover")
        self.core.state.set_project_machine(project_id, "zenbook")
        self.core.state.log_step(project_id, "next", "Calculate the next value")
        plan, _ = self.plan_task(Task(
            capability="calc.eval", prompt="calculate", inputs={"expression": "2+2"},
        ))

        async def complete_on_desktop(tasks, _offline):
            task = tasks[0]
            self.assertEqual(task.target, "desktop")
            return {
                task.id: TaskResult(
                    task_id=task.id, worker_id="desktop", status="ok",
                    summary="4",
                )
            }

        run = self.enterContext(
            patch.object(self.core, "_run_graph", new_callable=AsyncMock,
                         side_effect=complete_on_desktop)
        )
        self.enterContext(
            patch.object(self.core, "_speak_and_attach",
                         new_callable=AsyncMock, return_value="Done.")
        )

        question = await self.core.converse(
            "continue working on Rover", project_id=project_id)
        pending = json.loads(self.core.state.setting("pending_reroute"))
        self.assertIn("Want me to do it on the desktop instead?", question)
        self.assertEqual(pending["kind"], "resume")
        self.assertEqual(pending["project_id"], project_id)
        self.assertEqual(self.core.state.steps(project_id, "next")[0]["body"],
                         "Calculate the next value")

        reply = await self.core.converse("yes")

        self.assertEqual(reply, "Done.")
        self.assertEqual(self.core.state.setting("pending_reroute"), "")
        self.assertEqual(self.core.state.steps(project_id, "next"), [])
        done = self.core.state.steps(project_id, "done")
        self.assertEqual(
            done[0]["body"],
            "Calculate the next value — verified: calc.eval: 4",
        )
        self.assertEqual(run.await_count, 1)
        self.assertEqual(plan.await_count, 2)
        self.assertIn(("User", "yes"), self.core.state.recent_turns(project_id))

    async def test_accepted_machine_reroute_replays_attachment_paths(self):
        self.add_machine()
        await self.bus.heartbeat(advert("desktop", ["research.document"]))
        attachments = ["/tmp/notes.txt", "/tmp/diagram.pdf"]
        attachment_calls = []

        def attachment_tasks(paths, message, available):
            attachment_calls.append(list(paths))
            return [Task(
                capability="research.document", prompt=message,
                inputs={"paths": list(paths)},
            )]

        self.enterContext(
            patch.object(self.core, "_attachment_tasks",
                         side_effect=attachment_tasks)
        )
        run = self.mock_execution()

        await self.core.converse(
            "Summarize these on my zenbook", attachments=attachments)
        pending = json.loads(self.core.state.setting("pending_reroute"))
        self.assertEqual(pending["attachments"], attachments)

        reply = await self.core.converse("yes")

        self.assertEqual(reply, "Done.")
        self.assertEqual(attachment_calls, [attachments, attachments])
        self.assertEqual(run.await_args.args[0][0].target, "desktop")
        self.assertEqual(run.await_count, 1)

    async def test_accepted_image_reroute_uses_desktop_capabilities(self):
        self.add_machine()
        await self.bus.heartbeat(advert(
            "zenbook", ["vision.describe"], full=["vision.describe"]))
        await self.bus.heartbeat(advert("desktop", ["media.inspect"]))

        async def network_capabilities(*, only=None):
            return await Alfred._network_capabilities(self.core, only=only)

        self.network.side_effect = network_capabilities
        run = self.mock_execution()
        image = "/tmp/photo.png"

        question = await self.core.converse(
            "On my zenbook, what's in this?", attachments=[image])
        self.assertIn("The zenbook's busy", question)
        self.assertEqual(
            json.loads(self.core.state.setting("pending_reroute"))["attachments"],
            [image],
        )

        reply = await self.core.converse("yes")

        self.assertEqual(reply, "Done.")
        task = run.await_args.args[0][0]
        self.assertEqual(task.capability, "media.inspect")
        self.assertEqual(task.target, "desktop")
        self.assertEqual(
            [call.kwargs["only"] for call in self.network.await_args_list],
            [None, "desktop"],
        )

    async def test_planner_machine_is_accepted_only_when_online_and_capable(self):
        entries = [
            {"ref": "good", "capability": "code.test", "prompt": "test",
             "machine": "zenbook"},
            {"ref": "offline", "capability": "code.test", "prompt": "test",
             "machine": "offline"},
            {"ref": "unsupported", "capability": "code.test", "prompt": "test",
             "machine": "limited"},
        ]
        workers = [
            advert("zenbook", ["code.test"]),
            advert("limited", ["os.observe"]),
        ]
        tasks, rejected = planner._build(
            [
                {**entry, "prompt": f"{entry['ref']} test"}
                for entry in entries
            ],
            "run tests", None, ["code.test"], workers)
        self.assertFalse(rejected)
        self.assertEqual(
            {task.prompt: task.target for task in tasks},
            {
                "good test": "zenbook",
                "offline test": None,
                "unsupported test": None,
            },
        )

    async def test_synthesis_records_remote_worker_name(self):
        task = Task(capability="code.test", prompt="run tests")
        result = TaskResult(
            task_id=task.id, worker_id="zenbook", status="ok", summary="tests passed")
        graph = self.enterContext(
            patch.object(self.core, "_run_graph", new_callable=AsyncMock,
                         return_value={task.id: result})
        )
        records, checked = await self.core._run_and_check([task], {})
        self.assertTrue(any("done on zenbook" in item for item in checked))
        completion = self.enterContext(
            patch("alfred.core.alfred.llm.complete",
                  new_callable=AsyncMock, return_value="Done on the Zenbook.")
        )
        await self.core._speak("Run tests", "", "", checked)
        self.assertIn("done on zenbook", completion.await_args.args[0])
        self.assertIn("Mention which machine did the work", completion.await_args.args[0])
        graph.assert_awaited_once()
        self.assertEqual(records[0][1].worker_id, "zenbook")


class ZenbookBrainConversationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.bus = LocalBus()
        with patch("alfred.core.alfred.local_node_id", return_value="zenbook"):
            self.core = Alfred(self.bus, {
                "core": {
                    "state_db": str(Path(self.temp_dir.name) / "state.db"),
                    "ollama_url": "http://127.0.0.1:9",
                    "fallback_after_s": 1,
                },
                "worker": {"id": "zenbook"},
                "sight": {"enabled": False},
            })
        self.enterContext(
            patch.object(self.core, "_network_capabilities",
                         new_callable=AsyncMock, return_value=["code.test"])
        )
        self.enterContext(
            patch.object(self.core, "_offline_hands",
                         new_callable=AsyncMock, return_value={})
        )
        self.enterContext(patch.object(self.core, "_learn_in_background"))
        self.enterContext(patch.object(self.core.sight, "briefing", return_value=""))
        self.enterContext(patch.object(self.core.hands, "briefing", return_value=""))

    def tearDown(self):
        self.core.state.db.close()
        self.temp_dir.cleanup()

    def add_machine(self, name):
        self.core.state._write(
            "INSERT INTO nodes (node_id,name,capabilities,last_seen) "
            "VALUES (?,?,?,?)",
            (name, name, json.dumps(["code.test"]), time.time()),
        )

    def plan_task(self, tasks=None):
        return self.enterContext(
            patch.object(planner, "plan", new_callable=AsyncMock,
                         return_value=tasks or [
                             Task(capability="code.test", prompt="run tests")
                         ])
        )

    def mock_execution(self):
        run = self.enterContext(
            patch.object(self.core, "_run_and_check", new_callable=AsyncMock,
                         return_value=([], []))
        )
        self.enterContext(
            patch.object(self.core, "_speak_and_attach",
                         new_callable=AsyncMock, return_value="Done.")
        )
        return run

    async def test_offline_reroute_falls_back_to_the_named_brain(self):
        self.add_machine("rover")
        await self.bus.heartbeat(advert("zenbook", ["code.test"]))
        plan = self.plan_task([
            Task(capability="code.test", prompt="run tests"),
            Task(capability="code.test", prompt="run tests"),
        ])
        run = self.mock_execution()

        reply = await self.core.converse("Run tests on my rover")
        self.assertEqual(
            reply,
            "The rover's offline right now. Want me to do it on the zenbook instead?",
        )
        self.assertEqual(await self.core.converse("yes"), "Done.")
        self.assertEqual(run.await_args.args[0][0].target, "zenbook")
        self.assertEqual(plan.await_count, 2)

    async def test_busy_reroute_prompt_names_the_zenbook_brain(self):
        self.add_machine("rover")
        await self.bus.heartbeat(advert(
            "rover", ["code.test"], full=["code.test"], queue_depth=1))
        self.plan_task()
        run = self.mock_execution()

        reply = await self.core.converse("Run tests on my rover")

        self.assertEqual(
            reply,
            "The rover's busy with something else right now. "
            "Want me to do it on the zenbook instead?",
        )
        run.assert_not_awaited()

    async def test_desktop_is_a_separate_remote_machine_name(self):
        self.add_machine("desktop")
        self.plan_task()
        run = self.mock_execution()

        reply = await self.core.converse("Run tests on my desktop")

        self.assertEqual(
            reply,
            "The desktop's offline right now. Want me to do it on the zenbook instead?",
        )
        self.assertEqual(self.core._named_machine("Run tests on my desktop"), "desktop")
        self.assertEqual(
            json.loads(self.core.state.setting("pending_reroute"))["machine"],
            "desktop",
        )
        run.assert_not_awaited()

    async def test_this_computer_and_brain_aliases_target_the_zenbook(self):
        await self.bus.heartbeat(advert("zenbook", ["code.test"]))
        plan = self.plan_task()
        run = self.mock_execution()

        self.assertEqual(
            self.core._named_machine("Run tests on this computer"), "zenbook")
        self.assertEqual(
            self.core._named_machine("Run tests on my computer"), "zenbook")
        self.assertEqual(
            self.core._named_machine("Run tests on the brain"), "zenbook")
        await self.core.converse("Run tests on this computer")

        self.assertEqual(run.await_args.args[0][0].target, "zenbook")
        plan.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
