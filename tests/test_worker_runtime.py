import asyncio
import copy
import time
import unittest
from unittest.mock import patch

from alfred.bus.local import LocalBus
from alfred.config import DEFAULTS
from alfred.contracts import (
    Assignment, NodeProfile, Task, TaskResult, WorkerAdvert,
)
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


class WorkerClaimDelayTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.bus = LocalBus()
        self.cfg = copy.deepcopy(DEFAULTS)
        self.cfg["worker"].update({
            "id": "claim-delay-test",
            "capabilities": ["code.test"],
            "heartbeat_s": 60,
            "software": [],
        })
        self.profile = NodeProfile(node_id="claim-delay-test", hostname="test")
        self.registry_patch = patch.dict(
            handlers._REGISTRY, {"code.test": self._code_handler})
        self.probe_patch = patch.object(
            runtime, "probe", return_value=self.profile)
        self.registry_patch.start()
        self.probe_patch.start()
        self.addCleanup(self.probe_patch.stop)
        self.addCleanup(self.registry_patch.stop)

    @staticmethod
    async def _code_handler(task, _cfg):
        return TaskResult(
            task_id=task.id, worker_id="claim-delay-test", summary="done")

    def _worker(self, delay):
        self.cfg["worker"]["claim_delay_s"] = delay
        return runtime.WorkerRuntime(self.bus, self.cfg)

    async def _run_and_stop(self, worker, task, timeout):
        await self.bus.submit(task)
        started = time.monotonic()
        worker_task = asyncio.create_task(worker.run())
        try:
            result = await self.bus.await_result(task.id, timeout=timeout)
            return result, time.monotonic() - started
        finally:
            worker.stop()
            worker_task.cancel()
            try:
                await worker_task
            except asyncio.CancelledError:
                pass

    async def test_skips_delay_when_no_other_worker_offers_the_task(self):
        worker = self._worker(3)
        result, elapsed = await self._run_and_stop(
            worker, Task(capability="code.test", prompt="test"), timeout=1.5)

        self.assertIsNotNone(result)
        self.assertLess(elapsed, 1.5)

    async def test_waits_when_another_live_worker_offers_the_task(self):
        await self.bus.heartbeat(WorkerAdvert(
            worker_id="other-worker",
            host="other",
            capabilities=["code.test"],
        ))
        worker = self._worker(0.5)
        result, elapsed = await self._run_and_stop(
            worker, Task(capability="code.test", prompt="test"), timeout=1.5)

        self.assertIsNotNone(result)
        self.assertGreaterEqual(elapsed, 0.5)

    async def test_workers_error_keeps_the_delay(self):
        worker = self._worker(0.5)

        async def fail_workers():
            raise RuntimeError("bus unavailable")

        with patch.object(self.bus, "workers", side_effect=fail_workers):
            self.assertTrue(await worker._someone_else_can(["code.test"]))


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
