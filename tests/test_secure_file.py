import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from alfred import secure_file


class SecureFileTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_windows_restricts_acl_to_the_current_user_sid(self):
        path = self.root / "approval_key"
        commands = [
            subprocess.CompletedProcess(
                [], 0,
                stdout='"desktop\\mukar","S-1-5-21-1-2-3-1001"\n',
                stderr="",
            ),
            subprocess.CompletedProcess([], 0, stdout="", stderr=""),
        ]

        with (
            patch.object(secure_file, "_is_windows", return_value=True),
            patch.object(
                secure_file.subprocess, "run", side_effect=commands,
            ) as run,
        ):
            secure_file.restrict_to_owner(path)

        self.assertEqual(
            run.call_args_list[1].args[0],
            [
                "icacls", str(path), "/inheritance:r", "/grant:r",
                "*S-1-5-21-1-2-3-1001:F",
            ],
        )
        expected_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        for call in run.call_args_list:
            self.assertEqual(call.kwargs["creationflags"], expected_flags)
            self.assertEqual(call.kwargs["timeout"], 10)

    def test_windows_icacls_failure_raises_protection_error(self):
        path = self.root / "approval_key"
        commands = [
            subprocess.CompletedProcess(
                [], 0, stdout='"desktop\\mukar","S-1-5-21-1-2-3-1001"\n',
                stderr="",
            ),
            subprocess.CompletedProcess(
                [], 5, stdout="", stderr="Access is denied",
            ),
        ]

        with (
            patch.object(secure_file, "_is_windows", return_value=True),
            patch.object(
                secure_file.subprocess, "run", side_effect=commands,
            ),
        ):
            with self.assertRaisesRegex(
                secure_file.KeyProtectionError, "Access is denied",
            ):
                secure_file.restrict_to_owner(path)

    def test_windows_garbage_whoami_output_never_calls_icacls(self):
        path = self.root / "approval_key"
        result = subprocess.CompletedProcess(
            [], 0, stdout="garbage\n", stderr="",
        )

        with (
            patch.object(secure_file, "_is_windows", return_value=True),
            patch.object(
                secure_file.subprocess, "run", return_value=result,
            ) as run,
        ):
            with self.assertRaises(secure_file.KeyProtectionError):
                secure_file.restrict_to_owner(path)

        run.assert_called_once()
        self.assertEqual(run.call_args.args[0][0], "whoami")

    def test_create_private_file_restricts_before_writing_and_cleans_on_error(self):
        path = self.root / "approval_key"
        sizes = []
        protected_paths = []

        def check_empty(file_path):
            protected_paths.append(file_path)
            sizes.append(file_path.stat().st_size)

        with patch.object(
            secure_file, "restrict_to_owner", side_effect=check_empty,
        ):
            secure_file.create_private_file(path, b"secret key bytes")

        self.assertEqual(sizes, [0])
        self.assertEqual(
            protected_paths, [path.with_name(path.name + ".tmp")])
        self.assertEqual(path.read_bytes(), b"secret key bytes")
        self.assertFalse(path.with_name(path.name + ".tmp").exists())

        failed_path = self.root / "failed_key"
        with patch.object(
            secure_file, "restrict_to_owner",
            side_effect=secure_file.KeyProtectionError("denied"),
        ):
            with self.assertRaises(secure_file.KeyProtectionError):
                secure_file.create_private_file(failed_path, b"secret")
        self.assertFalse(failed_path.exists())
        self.assertFalse(
            failed_path.with_name(failed_path.name + ".tmp").exists())
