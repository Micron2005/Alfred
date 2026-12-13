import tomllib
import unittest
from pathlib import Path

import check_pc


class HelperTests(unittest.TestCase):
    def test_heard_fraction(self):
        said = "Alfred, where were we on the workshop shelf?"
        self.assertEqual(check_pc.heard_fraction(said, "alfred where were we on the workshop shelf"), 1.0)
        self.assertLess(check_pc.heard_fraction(said, "Alfred, hello"), 0.5)

    def test_only_connections_off_this_pc_count(self):
        seen = ["::1:11434", "127.0.0.1:50183", "0.0.0.0:0", ":::0",
                "192.168.1.50:4222", "140.82.112.3:443"]
        self.assertEqual(check_pc.off_this_pc(seen), ["140.82.112.3:443", "192.168.1.50:4222"])
        self.assertEqual(check_pc.off_this_pc([]), [])

    def test_failures_are_compared_with_main(self):
        new, old, fixed = check_pc.compare_failures({"a", "b"}, {"b", "c"})
        self.assertEqual((new, old, fixed), (["a"], ["b"], ["c"]))

    def test_without_main_every_failure_counts(self):
        self.assertEqual(check_pc.compare_failures({"a"}, None), (["a"], [], []))

    def test_throwaway_config_keeps_model_and_nothing_personal(self):
        real = {"core": {"model": "llama3.1:8b", "ollama_url": "http://[::1]:11434",
                         "num_ctx": 4096, "state_db": "~/.alfred/state.db"},
                "sight": {"enabled": True}, "presence": {"enabled": True},
                "worker": {"capabilities": ["os.control"]}}
        home = Path("C:/temp/alfred check")
        cfg = tomllib.loads(check_pc.throwaway_config(real, home))
        self.assertEqual(cfg["core"]["model"], "llama3.1:8b")
        self.assertEqual(cfg["core"]["num_ctx"], 4096)
        self.assertEqual(Path(cfg["core"]["state_db"]), home / ".alfred" / "state.db")
        self.assertEqual(cfg["bus"]["kind"], "local")
        self.assertFalse(cfg["sight"]["enabled"])
        self.assertFalse(cfg["presence"]["enabled"])
        self.assertEqual(cfg["worker"]["capabilities"], [])

    def test_throwaway_config_can_point_at_a_dead_ollama(self):
        cfg = tomllib.loads(check_pc.throwaway_config({"core": {}}, Path("x"), "http://127.0.0.1:9"))
        self.assertEqual(cfg["core"]["ollama_url"], "http://127.0.0.1:9")


if __name__ == "__main__":
    unittest.main()
