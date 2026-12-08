import asyncio
import copy
import unittest
from unittest.mock import patch

from alfred.bus.local import LocalBus
from alfred.config import DEFAULTS
from alfred.contracts import Assignment, NodeProfile, Task, TaskResult
from alfred.worker import handlers
from alfred.worker import runtime


class WorkerLongConcurrencyTests(unittest.IsolatedAsyncioTestCase):
    def test_config_defaults_add_a_long_media_watch_slot(self):
        self.assertEqual(DEFAULTS["worker"]["long_capabilities"], ["media.watch"])
        self.assertEqual(DEFAULTS["worker"]["long_concurrency"], 1)

    async def test_long_work_has_its_own_slot(self):
        bus = LocalBus()
        first_watch = Task(capability="media.watch", prompt="first")
        second_watch = Task(capability="media.watch", prompt="second")
        code_test = Task(capability="code.test", prompt="test")
        watch_started = asyncio.Event()
        second_watch_started = asyncio.Event()
        release_watch = asyncio.Event()
        watch_calls = []
        active_watches = 0
        max_active_watches = 0

        async def watch_handler(task, _cfg):
            nonlocal active_watches, max_active_watches
            active_watches += 1
            max_active_watches = max(max_active_watches, active_watches)
            watch_calls.append(task.id)
            try:
                if task.id == first_watch.id:
                    watch_started.set()
                    await release_watch.wait()
                else:
                    second_watch_started.set()
                return TaskResult(task_id=task.id, worker_id="", summary="watched")
            finally:
                active_watches -= 1

        async def code_handler(task, _cfg):
            return TaskResult(task_id=task.id, worker_id="", summary="tested")

        cfg = {
            "worker": {
                "id": "long-slot-test",
                "capabilities": ["media.watch", "code.test"],
                "concurrency": 1,
                "long_capabilities": ["media.watch"],
                "long_concurrency": 1,
                "heartbeat_s": 60,
                "software": [],
            }
        }
        profile = NodeProfile(node_id="long-slot-test", hostname="test")

        with (
            patch.dict(handlers._REGISTRY, {
                "media.watch": watch_handler,
                "code.test": code_handler,
            }),
            patch.object(runtime, "probe", return_value=profile),
        ):
            worker = runtime.WorkerRuntime(bus, cfg)
            await bus.submit(first_watch)
            worker_task = asyncio.create_task(worker.run())
            try:
                await asyncio.wait_for(watch_started.wait(), timeout=0.5)
                await bus.submit(code_test)
                code_result = await bus.await_result(code_test.id, timeout=0.5)
                self.assertIsNotNone(code_result)
                self.assertEqual(code_result.summary, "tested")

                await bus.submit(second_watch)
                self.assertIsNone(
                    await bus.await_result(second_watch.id, timeout=0.05)
                )
                self.assertEqual(worker.advert().queue_depth, 1)
                self.assertEqual(watch_calls, [first_watch.id])

                release_watch.set()
                first_result = await bus.await_result(first_watch.id, timeout=0.6)
                second_result = await bus.await_result(second_watch.id, timeout=0.6)
                await asyncio.wait_for(second_watch_started.wait(), timeout=0.2)
                self.assertIsNotNone(first_result)
                self.assertIsNotNone(second_result)
                self.assertEqual(max_active_watches, 1)
            finally:
                release_watch.set()
                worker.stop()
                worker_task.cancel()
                try:
                    await worker_task
                except asyncio.CancelledError:
                    pass


class WorkerHandsOptInTests(unittest.TestCase):
    HANDS_CAPS = {"ui.windows", "ui.act", "screen.grab"}

    def worker(self, *, hands, capabilities):
        cfg = copy.deepcopy(DEFAULTS)
        cfg["worker"]["id"] = "work"
        cfg["worker"]["capabilities"] = capabilities
        cfg["worker"]["hands_opt_in"] = hands
        profile = NodeProfile(node_id="work-node", hostname="work")
        with (
            patch.dict(handlers._REGISTRY, {"code.test": lambda *_args: None}),
            patch.object(runtime, "probe", return_value=profile),
        ):
            return runtime.WorkerRuntime(LocalBus(), cfg)

    def test_opt_in_adds_hands_after_explicit_capability_resolution(self):
        worker = self.worker(hands=True, capabilities=["code.test"])
        self.assertTrue(self.HANDS_CAPS.issubset(worker.capabilities))
        self.assertIn("code.test", worker.capabilities)

    def test_opt_in_adds_hands_after_enrollment_assignment(self):
        worker = self.worker(hands=True, capabilities=[])
        self.assertTrue(worker.enrolling)
        worker._adopt(Assignment(
            node_id="work-node", name="work", capabilities=["code.test"],
        ))
        self.assertTrue(self.HANDS_CAPS.issubset(worker.capabilities))

    def test_hands_capabilities_are_absent_without_opt_in(self):
        explicit = self.worker(hands=False, capabilities=["code.test"])
        enrolling = self.worker(hands=False, capabilities=[])
        enrolling._adopt(Assignment(
            node_id="work-node", name="work", capabilities=["code.test"],
        ))
        self.assertTrue(self.HANDS_CAPS.isdisjoint(explicit.capabilities))
        self.assertTrue(self.HANDS_CAPS.isdisjoint(enrolling.capabilities))
