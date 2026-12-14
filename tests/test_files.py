import errno
import json
import os
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from unittest.mock import patch

import run_server
from alfred import approvals
from alfred.bus.local import LocalBus
from alfred.capabilities import MANIFEST
from alfred.contracts import NodeProfile, Task
from alfred.core import planner
from alfred.core.alfred import GATED
from alfred.core.state import State
from alfred.worker.handlers import files
from alfred.worker.runtime import WorkerRuntime


class FileCapabilityTests(unittest.TestCase):
    def test_file_capability_metadata_and_gate(self):
        local = MANIFEST["files.local"]
        change = MANIFEST["files.change"]
        self.assertEqual(local.weight, "light")
        self.assertFalse(local.needs_model)
        self.assertTrue(local.owner_only)
        self.assertEqual(change.weight, "light")
        self.assertFalse(change.needs_model)
        self.assertTrue(change.owner_only)
        self.assertNotIn("files.local", GATED)
        self.assertIn("files.change", GATED)


class LocalFilesTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.base = Path(self.temp_dir.name)
        self.approved = self.base / "approved"
        self.approved.mkdir()
        self.outside = self.base / "outside"
        self.outside.mkdir()
        self.approval_cfg = {
            "core": {"state_db": str(self.base / "approval-state.db")}
        }
        self.approval_key = approvals.ensure_signing_key(self.approval_cfg)
        public_key = approvals.brain_public_key_b64(self.approval_cfg)
        self.public_key_env = patch.dict(
            os.environ, {"ALFRED_BRAIN_KEY": public_key})
        self.public_key_env.start()
        self.addCleanup(self.public_key_env.stop)

    def tearDown(self):
        self.temp_dir.cleanup()

    def task(self, capability, action, **inputs):
        return Task(
            capability=capability,
            prompt=action,
            inputs={"action": action, **inputs},
            idempotency_key="test-change",
        )

    def local_task(self, action, **inputs):
        return self.task(
            "files.local", action, _folders=[str(self.approved)], **inputs)

    def change_task(self, action, **inputs):
        task = self.task(
            "files.change", action, _folders=[str(self.approved)],
            _approved=True, **inputs)
        approvals.sign(task, self.approval_key)
        return task

    def test_resolver_rejects_parent_absolute_symlink_protected_and_no_folder(self):
        outside_file = self.outside / "outside.txt"
        outside_file.write_text("outside")
        with self.assertRaisesRegex(ValueError, "outside the approved folders"):
            files._resolve_inside("../outside/outside.txt", [str(self.approved)])
        with self.assertRaisesRegex(ValueError, "outside the approved folders"):
            files._resolve_inside(str(outside_file), [str(self.approved)])

        link = self.approved / "escape"
        link.symlink_to(self.outside, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "outside the approved folders"):
            files._resolve_inside(str(link / "outside.txt"), [str(self.approved)])

        fake_home = self.base / "home"
        protected = fake_home / ".ssh"
        protected.mkdir(parents=True)
        with patch.object(Path, "home", return_value=fake_home):
            with self.assertRaisesRegex(ValueError, "protected"):
                files._resolve_inside(
                    str(protected / "key"), [str(fake_home)])

        with self.assertRaisesRegex(
            ValueError,
            "No approved folders yet. Add one under Devices & Permissions → Approved folders.",
        ):
            files._resolve_inside("note.txt", [])

    def test_resolver_rejects_approved_folder_replaced_by_symlink(self):
        self.approved.rmdir()
        self.approved.symlink_to(self.outside, target_is_directory=True)

        with self.assertRaisesRegex(ValueError, "No approved folders"):
            files._resolve_inside(
                str(self.approved / "outside.txt"), [str(self.approved)])

    async def test_find_matches_names_and_text_and_skips_dot_directories(self):
        named = self.approved / "Needle-notes.md"
        named.write_text("ordinary")
        content = self.approved / "journal.txt"
        content.write_text("The needle is in this text.")
        hidden = self.approved / ".private"
        hidden.mkdir()
        (hidden / "needle.txt").write_text("hidden")

        result = await files.files_local(
            self.local_task("find", query="needle"), {})

        self.assertEqual(
            result.data["matches"], [str(named), str(content)])
        result = await files.files_local(
            self.local_task("find", query="needle", path=str(content)), {})
        self.assertEqual(result.data["matches"], [str(content)])

    async def test_find_stops_at_hit_and_scan_limits(self):
        for index in range(55):
            (self.approved / f"match-{index:02}.txt").write_text("x")
        result = await files.files_local(
            self.local_task("find", query="match"), {})
        self.assertEqual(len(result.data["matches"]), 50)

        for child in self.approved.iterdir():
            child.unlink()
        (self.approved / "a.txt").write_text("none")
        (self.approved / "b.txt").write_text("none")
        (self.approved / "z.txt").write_text("needle in content")
        with patch.object(files, "MAX_SCANNED_FILES", 2):
            result = await files.files_local(
                self.local_task("find", query="needle"), {})
        self.assertEqual(result.data["matches"], [])

    async def test_read_size_cap_and_create_refuses_existing_file(self):
        text = self.approved / "text.txt"
        text.write_bytes(b"caf\xe9")
        result = await files.files_local(
            self.local_task("read", path=str(text)), {})
        self.assertEqual(result.summary, "caf\ufffd")

        large = self.approved / "large.txt"
        large.write_bytes(b"x" * (files.MAX_READ_BYTES + 1))
        result = await files.files_local(
            self.local_task("read", path=str(large)), {})
        self.assertIn(str(files.MAX_READ_BYTES + 1), result.error)

        existing = self.approved / "existing.txt"
        existing.write_text("original")
        result = await files.files_local(
            self.local_task(
                "create", path=str(existing), content="replacement"), {})
        self.assertIn("already exists; changing it needs your OK", result.error)
        self.assertEqual(existing.read_text(), "original")

    async def test_create_and_append_add_a_newline_when_needed(self):
        created = self.approved / "nested" / "note.txt"
        result = await files.files_local(
            self.local_task("create", path=str(created), content="first"), {})
        self.assertTrue(result.ok)
        result = await files.files_local(
            self.local_task("append", path=str(created), content="second"), {})
        self.assertTrue(result.ok)
        self.assertEqual(created.read_text(), "first\nsecond")

    async def test_local_file_action_reports_exact_no_folder_message(self):
        task = Task(
            capability="files.local",
            prompt="find note",
            inputs={"action": "find", "query": "note", "_folders": []},
        )
        result = await files.files_local(task, {})
        self.assertEqual(result.error, files.NO_APPROVED_FOLDERS)

    async def test_change_requires_owner_approval(self):
        task = self.task(
            "files.change", "delete", path=str(self.approved / "note.txt"))
        result = await files.files_change(task, {})
        self.assertEqual(result.status, "rejected")

        task = Task(
            capability="files.change",
            prompt="delete",
            inputs={
                "action": "delete",
                "path": str(self.approved / "note.txt"),
                "_folders": [str(self.approved)],
                "_approved": True,
            },
        )
        approvals.sign(task, self.approval_key)
        result = await files.files_change(task, {})
        self.assertIn("without an idempotency_key", result.error)

    def test_change_approval_descriptions(self):
        self.assertEqual(
            files.describe_action("delete", {"path": "/a"}),
            "Delete file /a",
        )
        self.assertEqual(
            files.describe_action("overwrite", {"path": "/a"}),
            "Overwrite /a",
        )
        self.assertEqual(
            files.describe_action("replace", {"path": "/a"}),
            "Replace text in /a",
        )
        self.assertEqual(
            files.describe_action(
                "rename", {"path": "/a", "to": "/b"}),
            "Rename /a → /b",
        )

    async def test_replace_requires_exactly_one_occurrence(self):
        path = self.approved / "replace.txt"
        path.write_text("same and same")
        result = await files.files_change(
            self.change_task(
                "replace", path=str(path), old="same", new="new"), {})
        self.assertIn("exactly once (found 2)", result.error)
        self.assertEqual(path.read_text(), "same and same")

        path.write_text("one same")
        result = await files.files_change(
            self.change_task(
                "replace", path=str(path), old="same", new="new"), {})
        self.assertTrue(result.ok)
        self.assertEqual(path.read_text(), "one new")

    async def test_replace_preserves_crlf_and_refuses_non_utf8(self):
        path = self.approved / "line-endings.txt"
        path.write_bytes(b"first\r\none same\r\nlast\r\n")

        result = await files.files_change(
            self.change_task(
                "replace", path=str(path), old="same", new="new"), {})

        self.assertTrue(result.ok)
        self.assertEqual(
            path.read_bytes(), b"first\r\none new\r\nlast\r\n")

        original = b"not utf-8: \xff same"
        path.write_bytes(original)
        result = await files.files_change(
            self.change_task(
                "replace", path=str(path), old="same", new="new"), {})
        self.assertEqual(
            result.error, f"{path} isn't UTF-8 text; not editing it")
        self.assertEqual(path.read_bytes(), original)

    async def test_replace_write_failure_keeps_original_file(self):
        path = self.approved / "atomic.txt"
        path.write_text("one match")

        with patch(
            "alfred.worker.handlers.files.os.fdopen",
            side_effect=OSError("simulated write failure"),
        ):
            result = await files.files_change(
                self.change_task(
                    "replace", path=str(path), old="match", new="changed"), {})

        self.assertIn("simulated write failure", result.error)
        self.assertEqual(path.read_text(), "one match")
        self.assertEqual(list(self.approved.iterdir()), [path])

    async def test_replace_matches_multiline_lf_input_in_crlf_file(self):
        path = self.approved / "multiline-crlf.txt"
        path.write_bytes(b"first\r\nalpha\r\nbeta\r\nlast\r\n")

        result = await files.files_change(
            self.change_task(
                "replace",
                path=str(path),
                old="alpha\nbeta",
                new="gamma\ndelta",
            ),
            {},
        )

        self.assertTrue(result.ok, result.error)
        self.assertEqual(
            path.read_bytes(), b"first\r\ngamma\r\ndelta\r\nlast\r\n")

        duplicate = b"alpha\r\nbeta\r\nalpha\r\nbeta\r\n"
        path.write_bytes(duplicate)
        result = await files.files_change(
            self.change_task(
                "replace", path=str(path), old="alpha\nbeta", new="gamma"), {})
        self.assertIn("exactly once (found 2)", result.error)
        self.assertEqual(path.read_bytes(), duplicate)

        mixed = b'header\r\n"line1\nline2",old\r\nfooter\r\n'
        path.write_bytes(mixed)
        result = await files.files_change(
            self.change_task(
                "replace",
                path=str(path),
                old='"line1\nline2",old\nfooter',
                new='"line1\nline2",new\nfooter',
            ),
            {},
        )
        self.assertTrue(result.ok, result.error)
        self.assertEqual(
            path.read_bytes(), b'header\r\n"line1\nline2",new\nfooter\r\n')

    async def test_overwrite_checks_utf8_in_chunks(self):
        path = self.approved / "large.log"
        chunk = files.UTF8_CHECK_CHUNK_CHARS
        # Place a multi-byte UTF-8 character across the chunk boundary.
        text = ("a" * (chunk - 1)) + "é" + ("b" * 128)
        path.write_text(text, encoding="utf-8")

        read_sizes = []
        original_open = Path.open

        def tracking_open(self_path, *args, **kwargs):
            handle = original_open(self_path, *args, **kwargs)
            if self_path == path and args and args[0] == "r":
                original_read = handle.read

                def tracked_read(size=-1):
                    read_sizes.append(size)
                    return original_read(size)

                handle.read = tracked_read
            return handle

        with patch.object(Path, "open", tracking_open):
            result = await files.files_change(
                self.change_task("overwrite", path=str(path), content="cleared"),
                {},
            )

        self.assertTrue(result.ok, result.error)
        self.assertEqual(path.read_text(encoding="utf-8"), "cleared")
        self.assertTrue(read_sizes)
        self.assertTrue(all(size == chunk for size in read_sizes))

        bad_tail = (b"x" * (chunk + 10)) + b"\xff"
        path.write_bytes(bad_tail)
        result = await files.files_change(
            self.change_task("overwrite", path=str(path), content="cleared"), {})
        self.assertEqual(
            result.error, f"{path} isn't UTF-8 text; not editing it")
        self.assertEqual(path.read_bytes(), bad_tail)

    async def test_text_edits_preserve_user_xattrs_and_fail_before_publish(self):
        if not (
            hasattr(os, "listxattr")
            and hasattr(os, "getxattr")
            and hasattr(os, "setxattr")
        ):
            self.skipTest("xattr APIs unavailable on this platform")

        path = self.approved / "tagged.txt"
        path.write_text("hello world", encoding="utf-8")
        try:
            os.setxattr(path, "user.project", b"Invoices")
        except OSError as exc:
            if exc.errno in (
                getattr(errno, "ENOTSUP", None),
                getattr(errno, "EOPNOTSUPP", None),
                getattr(errno, "ENOSYS", None),
            ):
                self.skipTest("filesystem does not support user xattrs")
            raise

        result = await files.files_change(
            self.change_task(
                "replace", path=str(path), old="world", new="alfred"), {})
        self.assertTrue(result.ok, result.error)
        self.assertEqual(path.read_text(encoding="utf-8"), "hello alfred")
        self.assertEqual(os.getxattr(path, "user.project"), b"Invoices")

        result = await files.files_change(
            self.change_task(
                "overwrite", path=str(path), content="replaced all"), {})
        self.assertTrue(result.ok, result.error)
        self.assertEqual(path.read_text(encoding="utf-8"), "replaced all")
        self.assertEqual(os.getxattr(path, "user.project"), b"Invoices")

        with patch(
            "alfred.worker.handlers.files.os.setxattr",
            side_effect=OSError(errno.ENOSPC, "no space for xattr"),
        ):
            result = await files.files_change(
                self.change_task(
                    "replace", path=str(path), old="all", new="nothing"), {})
        self.assertIn("no space for xattr", result.error)
        self.assertEqual(path.read_text(encoding="utf-8"), "replaced all")
        self.assertEqual(os.getxattr(path, "user.project"), b"Invoices")
        self.assertEqual(list(self.approved.iterdir()), [path])

    async def test_delete_refuses_directories_and_rename_refuses_outside_target(self):
        directory = self.approved / "folder"
        directory.mkdir()
        result = await files.files_change(
            self.change_task("delete", path=str(directory)), {})
        self.assertIn("refusing to delete a directory", result.error)
        self.assertTrue(directory.is_dir())

        source = self.approved / "source.txt"
        source.write_text("safe")
        result = await files.files_change(
            self.change_task(
                "rename", path=str(source),
                to=str(self.outside / "renamed.txt")), {})
        self.assertIn("outside the approved folders", result.error)
        self.assertTrue(source.exists())

    async def test_delete_refuses_symlinks_without_touching_target(self):
        target = self.approved / "target.txt"
        link = self.approved / "link.txt"
        target.write_text("safe")
        link.symlink_to(target)

        result = await files.files_change(
            self.change_task("delete", path=str(link)), {})

        self.assertEqual(
            result.error,
            f"{link} is a symlink; Alfred won't delete or rename links",
        )
        self.assertTrue(link.is_symlink())
        self.assertEqual(target.read_text(), "safe")

    async def test_planned_deletes_of_recreated_path_run_independently(self):
        path = self.approved / "recreated.txt"

        def planned_delete():
            tasks, _ = planner._build(
                [{
                    "ref": "delete",
                    "capability": "files.change",
                    "prompt": "Delete the file.",
                    "inputs": {"action": "delete", "path": str(path)},
                }],
                "Delete the file.",
                "test-project",
                ["files.change"],
            )
            task = tasks[0]
            task.inputs.update({
                "_approved": True,
                "_folders": [str(self.approved)],
            })
            task.target = "file-change-test"
            approvals.sign(task, self.approval_key)
            return task

        cfg = {
            "core": {"state_db": str(self.base / "approval-state.db")},
            "worker": {
                "id": "file-change-test",
                "capabilities": ["files.change"],
                "concurrency": 1,
                "long_capabilities": [],
                "long_concurrency": 1,
                "heartbeat_s": 60,
                "software": [],
            }
        }
        with patch(
            "alfred.worker.runtime.probe",
            return_value=NodeProfile(node_id="file-change-test", hostname="test"),
        ):
            worker = WorkerRuntime(LocalBus(), cfg)

        path.write_text("first")
        first_task = planned_delete()
        first_key = first_task.idempotency_key
        first_result = await worker._execute(first_task)
        self.assertTrue(first_result.ok)
        self.assertFalse(path.exists())
        self.assertEqual(first_task.idempotency_key, first_key)

        path.write_text("second")
        second_task = planned_delete()
        self.assertNotEqual(first_key, second_task.idempotency_key)
        second_result = await worker._execute(second_task)
        self.assertTrue(second_result.ok)
        self.assertFalse(path.exists())


class ApprovedFoldersAPITests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.base = Path(self.temp_dir.name)
        self.state = State(str(self.base / "state.db"))
        bridge = SimpleNamespace(
            alfred=SimpleNamespace(state=self.state),
            _presence_call=lambda action: action(),
        )
        self.server = ThreadingHTTPServer(
            ("127.0.0.1", 0), run_server.make_handler(bridge))
        self.thread = threading.Thread(
            target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        self.state.db.close()
        self.temp_dir.cleanup()

    def request(self, method, path, payload=None):
        data = json.dumps(payload).encode() if payload is not None else None
        request = Request(
            self.url + path, data=data,
            headers={"Content-Type": "application/json"},
            method=method,
        )
        try:
            with urlopen(request, timeout=5) as response:
                return response.status, json.loads(response.read())
        except HTTPError as exc:
            return exc.code, json.loads(exc.read())

    def test_add_remove_and_get_approved_folders(self):
        folder = self.base / "approved"
        folder.mkdir()
        status, payload = self.request("GET", "/api/folders")
        self.assertEqual((status, payload), (200, {"folders": []}))

        status, payload = self.request(
            "POST", "/api/folders", {"add": str(folder)})
        self.assertEqual(status, 200)
        self.assertEqual(payload["folders"], [str(folder.resolve())])

        _, payload = self.request("POST", "/api/folders", {"add": str(folder)})
        self.assertEqual(payload["folders"], [str(folder.resolve())])
        status, payload = self.request(
            "POST", "/api/folders", {"remove": str(folder.resolve())})
        self.assertEqual((status, payload), (200, {"folders": []}))

    def test_add_expands_home_and_stores_resolved_path(self):
        home = self.base / "home"
        folder = home / "notes"
        folder.mkdir(parents=True)
        with patch.dict("os.environ", {"HOME": str(home)}):
            status, payload = self.request(
                "POST", "/api/folders", {"add": "~/notes"})
        self.assertEqual(status, 200)
        self.assertEqual(payload["folders"], [str(folder.resolve())])

    def test_folder_api_rejects_invalid_paths_and_payloads(self):
        folder = self.base / "approved"
        folder.mkdir()
        home = self.base / "home"
        (home / ".ssh").mkdir(parents=True)

        for payload in (
            {"add": "relative"},
            {"add": str(self.base / "missing")},
            {"add": "/"},
            {"add": str(home / ".ssh")},
            {"add": str(folder), "remove": str(folder)},
            {"other": str(folder)},
        ):
            if payload == {"add": str(home / ".ssh")}:
                with patch.object(Path, "home", return_value=home):
                    status, _ = self.request("POST", "/api/folders", payload)
            else:
                status, _ = self.request("POST", "/api/folders", payload)
            self.assertEqual(status, 400, payload)


if __name__ == "__main__":
    unittest.main()
