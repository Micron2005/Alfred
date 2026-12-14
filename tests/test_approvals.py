import asyncio
import copy
import json
import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from alfred import approvals, doctor
from alfred.bus.local import LocalBus
from alfred.config import DEFAULTS
from alfred.contracts import Task, TaskResult, NodeProfile, WorkerAdvert
from alfred.core.alfred import Alfred
from alfred.worker import handlers, runtime
from alfred.worker.handlers import files, hands, oscontrol


class ApprovalSignatureTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.cfg = {
            "core": {"state_db": str(self.root / "state.db")},
        }
        self.key = approvals.ensure_signing_key(self.cfg)
        self.public_key_env = patch.dict(os.environ, {
            "ALFRED_BRAIN_KEY": approvals.brain_public_key_b64(self.cfg),
        })
        self.public_key_env.start()
        self.addCleanup(self.public_key_env.stop)
        self.task = Task(
            capability="files.change",
            prompt="delete the note",
            target="desktop",
            idempotency_key="approved-delete",
            attempt=2,
            inputs={"_approved": True, "value": "original"},
        )

    def tearDown(self):
        self.temp_dir.cleanup()

    @unittest.skipIf(os.name == "nt", "POSIX file-mode assertion")
    def test_signing_key_is_private_and_public_key_is_written(self):
        private_path = self.root / "approval_key"
        public_path = self.root / "brain_public_key"

        self.assertEqual(len(private_path.read_bytes()), 32)
        self.assertEqual(private_path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(
            public_path.read_text(encoding="ascii").strip(),
            approvals.brain_public_key_b64(self.cfg),
        )

    def test_empty_signing_key_is_replaced_and_public_key_is_written(self):
        private_path = self.root / "approval_key"
        public_path = self.root / "brain_public_key"
        private_path.write_bytes(b"")

        approvals.ensure_signing_key(self.cfg)

        self.assertEqual(len(private_path.read_bytes()), 32)
        self.assertEqual(
            public_path.read_text(encoding="ascii").strip(),
            approvals.brain_public_key_b64(self.cfg),
        )

    def test_damaged_signing_key_is_rejected(self):
        (self.root / "approval_key").write_bytes(b"12345")

        with self.assertRaisesRegex(
            approvals.KeyProtectionError,
            "approval_key is damaged; delete it to make a new one",
        ):
            approvals.ensure_signing_key(self.cfg)

    def test_existing_signing_key_is_atomically_reprotected(self):
        private_path = self.root / "approval_key"
        original = private_path.read_bytes()

        with patch.object(
            approvals.secure_file, "create_private_file",
            wraps=approvals.secure_file.create_private_file,
        ) as create_private_file:
            approvals.ensure_signing_key(self.cfg)

        create_private_file.assert_called_once_with(private_path, original)
        self.assertEqual(private_path.read_bytes(), original)

    @unittest.skipUnless(os.name == "nt", "Windows ACL assertion")
    def test_signing_key_has_owner_only_acl_and_public_key_is_written(self):
        private_path = self.root / "approval_key"
        public_path = self.root / "brain_public_key"
        result = subprocess.run(
            ["icacls", str(private_path)],
            capture_output=True,
            text=True,
            check=True,
        )
        output = result.stdout
        lines = output.splitlines()
        ace_lines = [
            line for line in lines
            if re.search(r":\([A-Z]+\)", line, re.IGNORECASE)
        ]

        self.assertFalse(any("(I)" in line for line in lines), output)
        self.assertEqual(len(ace_lines), 1, output)
        self.assertIn(os.environ["USERNAME"].casefold(), ace_lines[0].casefold())
        for principal in (
            "BUILTIN\\Administrators",
            "NT AUTHORITY\\SYSTEM",
            "Everyone",
            "BUILTIN\\Users",
            "Authenticated Users",
        ):
            with self.subTest(principal=principal):
                self.assertNotIn(principal.casefold(), output.casefold())
        self.assertEqual(len(private_path.read_bytes()), 32)
        self.assertEqual(
            public_path.read_text(encoding="ascii").strip(),
            approvals.brain_public_key_b64(self.cfg),
        )

    def test_signature_covers_all_task_fields(self):
        changes = (
            ("input value", lambda task: task.inputs.__setitem__("value", "changed")),
            ("target", lambda task: setattr(task, "target", "work")),
            ("capability", lambda task: setattr(task, "capability", "os.apply")),
            ("attempt", lambda task: setattr(task, "attempt", task.attempt + 1)),
            ("prompt", lambda task: setattr(task, "prompt", "different prompt")),
            ("added input key", lambda task: task.inputs.__setitem__("extra", True)),
        )
        for name, mutate in changes:
            with self.subTest(field=name):
                task = copy.deepcopy(self.task)
                approvals.sign(task, self.key, now=1000)
                self.assertIsNone(
                    approvals.refusal(task, self.cfg, now=1001))
                mutate(task)
                reason = approvals.refusal(task, self.cfg, now=1001)
                self.assertIn("doesn't match", reason)

    def test_expired_signature_is_refused(self):
        approvals.sign(self.task, self.key, now=1000)

        reason = approvals.refusal(
            self.task, self.cfg, now=self.task.approval["exp"] + 1)

        self.assertEqual(reason, "approval expired; approve it again")

    def test_signature_from_another_key_is_refused(self):
        other_cfg = {
            "core": {"state_db": str(self.root / "other" / "state.db")},
        }
        other_key = approvals.ensure_signing_key(other_cfg)
        approvals.sign(self.task, other_key, now=1000)

        reason = approvals.refusal(self.task, self.cfg, now=1001)

        self.assertIn("doesn't match", reason)

    def test_missing_public_key_is_reported(self):
        verifier_cfg = {
            "core": {"state_db": str(self.root / "empty" / "state.db")},
        }
        approvals.sign(self.task, self.key, now=1000)
        with patch.dict(os.environ, {}, clear=True):
            reason = approvals.refusal(self.task, verifier_cfg, now=1001)

        self.assertIn("no copy", reason)

    def test_worker_target_is_checked_case_insensitively(self):
        self.task.target = "Desktop"
        approvals.sign(self.task, self.key, now=1000)

        self.assertIsNone(
            approvals.refusal(self.task, self.cfg, worker_id="dEsKtOp", now=1001))
        reason = approvals.refusal(
            self.task, self.cfg, worker_id="zenbook", now=1001)
        self.assertEqual(reason, "approved for Desktop, not this machine")

    def test_public_key_validation_and_environment_override(self):
        with self.assertRaises(ValueError):
            approvals.save_public_key(self.cfg, "not valid base64!")

        file_cfg = {
            "core": {"state_db": str(self.root / "file-key" / "state.db")},
        }
        approvals.ensure_signing_key(file_cfg)
        file_public = approvals.brain_public_key_b64(file_cfg)
        env_cfg = {
            "core": {"state_db": str(self.root / "env-key" / "state.db")},
        }
        env_key = approvals.ensure_signing_key(env_cfg)
        env_public = approvals.brain_public_key_b64(env_cfg)
        approvals.save_public_key(env_cfg, file_public)

        task = Task(
            capability="files.change",
            prompt="change",
            target="desktop",
            inputs={"_approved": True},
        )
        approvals.sign(task, env_key, now=1000)
        with patch.dict(os.environ, {"ALFRED_BRAIN_KEY": env_public}):
            self.assertIsNone(
                approvals.refusal(task, env_cfg, now=1001))
        with patch.dict(os.environ, {}, clear=True):
            self.assertIn(
                "doesn't match",
                approvals.refusal(task, env_cfg, now=1001),
            )

    def test_cryptography_import_failure_has_specific_reason(self):
        import builtins

        original_import = builtins.__import__

        def without_crypto(name, *args, **kwargs):
            if name.startswith("cryptography"):
                raise ImportError("blocked for test")
            return original_import(name, *args, **kwargs)

        with patch("builtins.__import__", side_effect=without_crypto):
            reason = approvals.refusal(Task(
                capability="files.change", prompt="change"), self.cfg)

        self.assertEqual(
            reason,
            "approvals need the 'cryptography' package on this machine",
        )


class ApprovalWorkerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.cfg = copy.deepcopy(DEFAULTS)
        self.cfg["core"]["state_db"] = str(self.root / "state.db")
        self.cfg["core"]["artifact_dir"] = str(self.root / "artifacts")
        self.cfg["worker"].update({
            "id": "desktop",
            "capabilities": ["files.change"],
            "concurrency": 1,
            "long_capabilities": [],
            "long_concurrency": 1,
            "heartbeat_s": 60,
            "software": [],
        })
        self.key = approvals.ensure_signing_key(self.cfg)
        self.public_key_env = patch.dict(os.environ, {
            "ALFRED_BRAIN_KEY": approvals.brain_public_key_b64(self.cfg),
        })
        self.public_key_env.start()
        self.addCleanup(self.public_key_env.stop)
        self.approved = self.root / "approved"
        self.approved.mkdir()

    def tearDown(self):
        self.temp_dir.cleanup()

    def make_worker(self, bus=None):
        profile = NodeProfile(node_id="desktop", hostname="test")
        with patch.object(runtime, "probe", return_value=profile):
            return runtime.WorkerRuntime(bus or LocalBus(), self.cfg)

    async def test_raw_approved_mark_cannot_run_worker_or_handler_actions(self):
        victim = self.approved / "keep.txt"
        victim.write_text("still here")
        file_task = Task(
            capability="files.change",
            prompt="delete file",
            target="desktop",
            idempotency_key="attacker-key",
            inputs={
                "action": "delete",
                "path": str(victim),
                "_folders": [str(self.approved)],
                "_approved": True,
            },
        )
        worker = self.make_worker()
        worker_result = await worker._execute(file_task)
        file_result = await files.files_change(file_task, self.cfg)

        self.assertEqual(worker_result.status, "rejected")
        self.assertIn("not approved by Alfred's brain", worker_result.error)
        self.assertEqual(file_result.status, "rejected")
        self.assertTrue(file_result.error.startswith(
            "files.change without owner approval: "))
        self.assertTrue(victim.exists())

        os_task = Task(
            capability="os.apply",
            prompt="write file",
            target="desktop",
            idempotency_key="attacker-os",
            inputs={
                "action": "file_write",
                "args": {"path": str(self.root / "bad.txt"), "content": "bad"},
                "_approved": True,
            },
        )
        os_write = AsyncMock(return_value=(0, "written"))
        with patch.dict(
            oscontrol.ACTIONS, {"file_write": (os_write, "write file")}
        ):
            os_result = await oscontrol.os_apply(os_task, self.cfg)
        self.assertEqual(os_result.status, "rejected")
        self.assertTrue(os_result.error.startswith(
            "os.apply without owner approval: "))
        os_write.assert_not_awaited()

        hands_task = Task(
            capability="ui.act",
            prompt="click",
            target="desktop",
            idempotency_key="attacker-hands",
            inputs={
                "action": "click", "args": {"x": 10, "y": 10},
                "_approved": True,
            },
        )
        hands_result = await hands.ui_act(hands_task, self.cfg)
        self.assertEqual(hands_result.status, "rejected")
        self.assertTrue(hands_result.error.startswith(
            "ui.act without owner approval: "))

    async def test_replay_is_rejected_but_cached_idempotent_success_replays(self):
        calls = []

        async def handler(task, _cfg):
            calls.append(task.id)
            return TaskResult(task_id=task.id, worker_id="", summary="done")

        with patch.dict(handlers._REGISTRY, {"files.change": handler}):
            worker = self.make_worker()
            task = Task(
                capability="files.change",
                prompt="approved change",
                target="desktop",
                inputs={"_approved": True},
            )
            approvals.sign(task, self.key)
            first = await worker._execute(task)
            replay = await worker._execute(task)

            cached_task = Task(
                capability="files.change",
                prompt="approved idempotent change",
                target="desktop",
                idempotency_key="cached-effect",
                inputs={"_approved": True},
            )
            approvals.sign(cached_task, self.key)
            cached_first = await worker._execute(cached_task)
            cached_replay = await worker._execute(cached_task)

        self.assertTrue(first.ok)
        self.assertEqual(replay.status, "rejected")
        self.assertEqual(replay.error, "approval already used")
        self.assertTrue(cached_first.ok)
        self.assertTrue(cached_replay.ok)
        self.assertEqual(cached_replay.task_id, cached_task.id)
        self.assertEqual(len(calls), 2)

    async def test_non_gated_tasks_need_no_approval(self):
        async def handler(task, _cfg):
            return TaskResult(task_id=task.id, worker_id="", summary="done")

        cfg = copy.deepcopy(self.cfg)
        cfg["worker"]["capabilities"] = ["code.test"]
        handlers.registered_capabilities()
        with patch.dict(handlers._REGISTRY, {"code.test": handler}):
            profile = NodeProfile(node_id="desktop", hostname="test")
            with patch.object(runtime, "probe", return_value=profile):
                worker = runtime.WorkerRuntime(LocalBus(), cfg)
            result = await worker._execute(
                Task(capability="code.test", prompt="run tests"))

        self.assertTrue(result.ok)


class BrainApprovalIntegrationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.cfg = copy.deepcopy(DEFAULTS)
        self.cfg["core"]["state_db"] = str(self.root / "state.db")
        self.cfg["core"]["artifact_dir"] = str(self.root / "artifacts")
        self.cfg["worker"].update({
            "id": "desktop",
            "capabilities": ["files.change"],
            "concurrency": 1,
            "long_capabilities": [],
            "long_concurrency": 1,
            "heartbeat_s": 60,
            "software": [],
        })
        approvals.ensure_signing_key(self.cfg)
        self.public_key_env = patch.dict(os.environ, {
            "ALFRED_BRAIN_KEY": approvals.brain_public_key_b64(self.cfg),
        })
        self.public_key_env.start()
        self.addCleanup(self.public_key_env.stop)
        self.bus = LocalBus()
        self.core = Alfred(self.bus, self.cfg)

    def tearDown(self):
        self.core.state.db.close()
        self.temp_dir.cleanup()

    async def _dispatch_approved_os_task(self, adverts, result_worker):
        for advert in adverts:
            await self.bus.heartbeat(advert)
        task = Task(
            capability="os.apply",
            prompt="apply an approved change",
            inputs={"_approved": True, "action": "file_write"},
        )

        async def result_for(task_id, timeout):
            del timeout
            return TaskResult(
                task_id=task_id, worker_id=result_worker, summary="done")

        with (
            patch.object(
                self.bus, "submit", new_callable=AsyncMock,
            ) as submit,
            patch.object(
                self.bus, "await_result", new_callable=AsyncMock,
                side_effect=result_for,
            ),
        ):
            result = await self.core._dispatch(task)

        self.assertTrue(result.ok)
        return Task.from_json(submit.await_args.args[0].to_json())

    async def _park_untargeted_os_task(self, adverts):
        for advert in adverts:
            await self.bus.heartbeat(advert)
        task = Task(
            capability="os.apply",
            prompt="apply a change",
            inputs={"action": "file_write"},
        )
        pending = await self.core._dispatch(task)
        self.assertEqual(pending.status, "pending")
        action = self.core.state.pending_actions()[0]
        task_json = self.core.state.db.execute(
            "SELECT task_json FROM pending_actions WHERE id=?",
            (action["id"],),
        ).fetchone()["task_json"]
        return action, Task.from_json(task_json)

    async def test_untargeted_os_apply_target_is_saved_before_approval(self):
        action, parked = await self._park_untargeted_os_task([
            WorkerAdvert(
                worker_id="desktop", host="local", node_id="desktop-node",
                capabilities=["files.change"],
            ),
            WorkerAdvert(
                worker_id="zenbook", host="remote", node_id="zenbook-node",
                capabilities=["os.apply"], queue_depth=2,
            ),
        ])

        self.assertTrue(action["description"].startswith("On zenbook:"))
        self.assertEqual(parked.target, "zenbook")

        async def result_for(task_id, timeout):
            del timeout
            return TaskResult(
                task_id=task_id, worker_id="zenbook", summary="done")

        with (
            patch.object(
                self.bus, "submit", new_callable=AsyncMock,
            ) as submit,
            patch.object(
                self.bus, "await_result", new_callable=AsyncMock,
                side_effect=result_for,
            ),
        ):
            await self.core.approve_action(action["id"])

        signed = Task.from_json(submit.await_args.args[0].to_json())
        self.assertEqual(signed.target, "zenbook")
        self.assertIsNone(approvals.refusal(
            signed, self.cfg, worker_id="zenbook"))

    async def test_untargeted_os_apply_parks_for_capable_local_worker(self):
        action, parked = await self._park_untargeted_os_task([
            WorkerAdvert(
                worker_id="DESKTOP", host="local", node_id="desktop-node",
                capabilities=["os.apply"], queue_depth=8,
            ),
            WorkerAdvert(
                worker_id="zenbook", host="remote", node_id="zenbook-node",
                capabilities=["os.apply"], queue_depth=0,
            ),
        ])

        self.assertFalse(action["description"].startswith("On "))
        self.assertEqual(parked.target, "desktop")

    async def test_untargeted_os_apply_falls_back_to_local_without_adverts(self):
        submitted = await self._dispatch_approved_os_task([
            WorkerAdvert(
                worker_id="desktop", host="local", node_id="desktop-node",
                capabilities=["files.change"],
            ),
            WorkerAdvert(
                worker_id="zenbook", host="remote", node_id="zenbook-node",
                capabilities=["code.test"],
            ),
        ], result_worker="desktop")

        self.assertEqual(submitted.target, "desktop")
        self.assertIsNone(approvals.refusal(
            submitted, self.cfg, worker_id="desktop"))

    async def test_untargeted_os_apply_breaks_remote_queue_ties_by_worker_id(self):
        submitted = await self._dispatch_approved_os_task([
            WorkerAdvert(
                worker_id="desktop", host="local", node_id="desktop-node",
                capabilities=["files.change"],
            ),
            WorkerAdvert(
                worker_id="zenbook", host="remote", node_id="zenbook-node",
                capabilities=["os.apply"], queue_depth=2,
            ),
            WorkerAdvert(
                worker_id="work", host="other", node_id="work-node",
                capabilities=["os.apply"], queue_depth=2,
            ),
        ], result_worker="work")

        self.assertEqual(submitted.target, "work")
        self.assertIsNone(approvals.refusal(
            submitted, self.cfg, worker_id="work"))

    async def test_approved_file_change_and_retry_have_fresh_signatures(self):
        approved = self.root / "approved"
        approved.mkdir()
        target = approved / "note.txt"
        target.write_text("remove me")
        self.core.state.set_setting(
            "approved_folders", json.dumps([str(approved)]))

        task = Task(
            capability="files.change",
            prompt="Delete note.txt",
            idempotency_key="delete-note",
            inputs={"action": "delete", "path": str(target)},
        )
        pending = await self.core._dispatch(task)
        self.assertEqual(pending.status, "pending")
        action_id = self.core.state.pending_actions()[0]["id"]

        seen = []

        async def retry_once(approved_task, cfg):
            seen.append(Task.from_json(approved_task.to_json()))
            if approved_task.attempt == 0:
                return TaskResult(
                    task_id=approved_task.id,
                    worker_id="",
                    status="error",
                    error="retry this action",
                )
            return await files.files_change(approved_task, cfg)

        profile = NodeProfile(node_id="desktop", hostname="test")
        with (
            patch.dict(handlers._REGISTRY, {"files.change": retry_once}),
            patch.object(runtime, "probe", return_value=profile),
        ):
            worker = runtime.WorkerRuntime(self.bus, self.cfg)
            worker_task = asyncio.create_task(worker.run())
            submitted = []
            original_submit = self.bus.submit

            async def record_submit(submitted_task):
                submitted.append(Task.from_json(submitted_task.to_json()))
                await original_submit(submitted_task)

            try:
                with patch.object(
                    self.bus, "submit", side_effect=record_submit):
                    await self.core.approve_action(action_id)
            finally:
                worker.stop()
                worker_task.cancel()
                try:
                    await worker_task
                except asyncio.CancelledError:
                    pass

        self.assertFalse(target.exists())
        self.assertEqual(len(seen), 2)
        self.assertEqual(len(submitted), 2)
        self.assertEqual([item.attempt for item in submitted], [0, 1])
        self.assertNotEqual(submitted[0].id, submitted[1].id)
        self.assertNotEqual(
            submitted[0].approval["sig"], submitted[1].approval["sig"])
        for submitted_task in submitted:
            self.assertEqual(submitted_task.target, "desktop")
            self.assertIsNone(approvals.refusal(
                submitted_task, self.cfg, worker_id="desktop"))

    async def test_key_protection_failure_rejects_approval_without_submission(self):
        approved = self.root / "approved"
        approved.mkdir()
        target = approved / "note.txt"
        target.write_text("keep me")
        self.core.state.set_setting(
            "approved_folders", json.dumps([str(approved)]))
        task = Task(
            capability="files.change",
            prompt="Delete note.txt",
            idempotency_key="delete-note",
            inputs={"action": "delete", "path": str(target)},
        )
        pending = await self.core._dispatch(task)
        self.assertEqual(pending.status, "pending")
        action_id = self.core.state.pending_actions()[0]["id"]
        expected_error = (
            "couldn't make approval_key private on this machine: test"
        )
        dispatch_results = []
        original_dispatch_now = self.core._dispatch_now

        async def capture_dispatch(approved_task):
            result = await original_dispatch_now(approved_task)
            dispatch_results.append(result)
            return result

        with (
            patch.object(
                approvals, "ensure_signing_key",
                side_effect=approvals.KeyProtectionError(expected_error),
            ),
            patch.object(
                self.core, "_dispatch_now", side_effect=capture_dispatch,
            ),
            patch.object(self.bus, "submit", new_callable=AsyncMock) as submit,
        ):
            response = await self.core.approve_action(action_id)

        self.assertEqual(len(dispatch_results), 1)
        self.assertEqual(dispatch_results[0].status, "rejected")
        self.assertEqual(dispatch_results[0].error, expected_error)
        self.assertIn(expected_error, response)
        submit.assert_not_awaited()
        self.assertIsNone(self.core._approval_key)
        self.assertTrue(target.exists())

    async def test_damaged_key_rejects_approval_without_submission(self):
        approved = self.root / "approved"
        approved.mkdir()
        target = approved / "note.txt"
        target.write_text("keep me")
        self.core.state.set_setting(
            "approved_folders", json.dumps([str(approved)]))
        private_path = self.root / "approval_key"
        private_path.write_bytes(b"12345")
        task = Task(
            capability="files.change",
            prompt="Delete note.txt",
            idempotency_key="delete-note",
            inputs={"action": "delete", "path": str(target)},
        )
        pending = await self.core._dispatch(task)
        self.assertEqual(pending.status, "pending")
        action_id = self.core.state.pending_actions()[0]["id"]
        dispatch_results = []
        original_dispatch_now = self.core._dispatch_now

        async def capture_dispatch(approved_task):
            result = await original_dispatch_now(approved_task)
            dispatch_results.append(result)
            return result

        with (
            patch.object(
                self.core, "_dispatch_now", side_effect=capture_dispatch,
            ),
            patch.object(self.bus, "submit", new_callable=AsyncMock) as submit,
        ):
            response = await self.core.approve_action(action_id)

        expected_error = (
            "approval_key is damaged; delete it to make a new one")
        self.assertEqual(len(dispatch_results), 1)
        self.assertEqual(dispatch_results[0].status, "rejected")
        self.assertEqual(dispatch_results[0].error, expected_error)
        self.assertIn(expected_error, response)
        submit.assert_not_awaited()
        self.assertIsNone(self.core._approval_key)
        self.assertTrue(target.exists())


class ApprovalDoctorTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_missing_cryptography_warns_without_blocking_startup(self):
        with patch.object(
            doctor, "_present",
            side_effect=lambda module: module != "cryptography",
        ):
            checks = doctor.check_packages()

        check = next(item for item in checks if item.name == "cryptography")
        self.assertEqual(check.status, doctor.WARN)
        self.assertEqual(
            check.detail,
            "not installed; owner approvals (file changes, OS changes, hands) "
            "are refused until it's installed",
        )
        self.assertEqual(doctor.blocking(checks), [])
