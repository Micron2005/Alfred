import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from alfred.bus import hosting
from alfred.bus.local import LocalBus
from alfred.config import load
from alfred.contracts import NodeProfile
from alfred.worker.handlers import screen
from alfred.worker.runtime import WorkerRuntime

REPO = Path(__file__).resolve().parents[1]


class ZenbookBrainConfigTests(unittest.TestCase):
    def test_config_loads_with_brain_worker_and_requested_capabilities(self):
        with tempfile.TemporaryDirectory() as home:
            with patch.dict(os.environ, {"HOME": home}):
                cfg = load(REPO / "configs" / "zenbook-brain.toml")

        self.assertEqual(cfg["worker"]["id"], "zenbook")
        self.assertIn("media.play", cfg["worker"]["capabilities"])
        self.assertIn("docs.google", cfg["worker"]["capabilities"])
        self.assertEqual(cfg["core"]["model"], "llama3.1:8b-instruct-q4_K_M")
        self.assertEqual(cfg["core"]["vision_model"], "llama3.2-vision")
        self.assertEqual(cfg["worker"]["claim_delay_s"], 0)

    def test_find_binary_uses_nats_server_exe_in_search_dirs(self):
        with tempfile.TemporaryDirectory() as directory:
            binary = Path(directory) / "nats-server.exe"
            binary.touch()
            with (
                patch.object(hosting.shutil, "which", return_value=None),
                patch.object(hosting, "SEARCH_DIRS", [Path(directory)]),
            ):
                self.assertEqual(hosting.find_binary(), str(binary))


class DesktopMediaCapabilityTests(unittest.TestCase):
    def test_desktop_worker_loads_media_play(self):
        with tempfile.TemporaryDirectory() as home:
            with patch.dict(os.environ, {"HOME": home}):
                cfg = load(REPO / "configs" / "desktop.toml")

        with patch(
            "alfred.worker.runtime.probe",
            return_value=NodeProfile(node_id="desktop", hostname="desktop"),
        ):
            worker = WorkerRuntime(LocalBus(), cfg)

        self.assertIn("media.play", cfg["worker"]["capabilities"])
        self.assertIn("media.play", worker.capabilities)


class NativeWindowsSightTests(unittest.IsolatedAsyncioTestCase):
    async def test_screen_capture_copies_from_windows_temp_path_without_wslpath(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "windows-shot.png"
            source.write_bytes(b"image")
            dest = Path(directory) / "screen.png"
            with (
                patch.object(screen.wsl, "is_wsl", return_value=False),
                patch.object(screen.platform, "system", return_value="Windows"),
                patch.object(screen.wsl, "powershell", new_callable=AsyncMock,
                             return_value=(0, str(source))),
                patch.object(screen, "_run", new_callable=AsyncMock) as run,
            ):
                captured, note = await screen.capture(dest)
                self.assertTrue(captured)
                self.assertEqual(note, "")
                self.assertEqual(dest.read_bytes(), b"image")
                self.assertFalse(source.exists())
                run.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
