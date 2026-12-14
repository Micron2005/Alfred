import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from alfred import config
from alfred.config import load, machine_config

REPO = Path(__file__).resolve().parents[1]


class MachineConfigTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(self.home))
        self.file = self.home / ".alfred" / "machine_config"
        patcher = patch.object(config, "machine_config_file", return_value=self.file)
        patcher.start()
        self.addCleanup(patcher.stop)

    def write(self, text):
        self.file.parent.mkdir(parents=True, exist_ok=True)
        self.file.write_text(text, encoding="utf-8")

    def test_no_file_means_the_desktop_alfreds_home(self):
        self.assertEqual(machine_config(), REPO / "configs" / "desktop.toml")

    def test_the_zenbook_names_its_own_settings(self):
        self.write("zenbook-brain\n")
        self.assertEqual(machine_config(), REPO / "configs" / "zenbook-brain.toml")

    def test_an_empty_file_falls_back_to_the_desktop(self):
        self.write("  \n")
        self.assertEqual(machine_config(), REPO / "configs" / "desktop.toml")

    def test_a_missing_config_is_a_plain_error(self):
        self.write("garage")
        with self.assertRaisesRegex(ValueError, "garage"):
            machine_config()

    def test_a_path_is_refused(self):
        for text in ("..\\..\\evil", "../x", "C:/x"):
            self.write(text)
            with self.assertRaisesRegex(ValueError, "just a config name"):
                machine_config()


class ConfigsMatchTheirMachinesTests(unittest.TestCase):
    def load(self, name):
        with tempfile.TemporaryDirectory() as home:
            with patch.dict(os.environ, {"HOME": home, "USERPROFILE": home}):
                return load(REPO / "configs" / f"{name}.toml")

    def test_desktop_is_the_hub_with_its_own_models(self):
        cfg = self.load("desktop")
        self.assertIs(cfg["bus"]["network"], True)
        self.assertEqual(cfg["core"]["model"], "qwen2.5:7b")
        self.assertEqual(cfg["worker"]["id"], "desktop")

    def test_zenbook_test_brain_keeps_its_bus_home_and_eyes_off(self):
        cfg = self.load("zenbook-brain")
        self.assertNotIn("network", cfg["bus"])
        self.assertEqual(cfg["core"]["ollama_url"], "http://[::1]:11434")
        self.assertFalse(cfg["sight"]["enabled"])
        self.assertEqual(cfg["worker"]["id"], "zenbook")


if __name__ == "__main__":
    unittest.main()
