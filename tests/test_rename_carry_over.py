import tempfile
import unittest
from pathlib import Path

import flint
from flint.core.state import State


class CarryOverTests(unittest.TestCase):
    def test_old_settings_read_as_new(self):
        env = {"ALFRED_PORT": "8720", "ALFRED_BUS_TOKEN": "x", "FLINT_BUS_TOKEN": "keep"}
        carried = flint.carry_over_settings(env)
        self.assertEqual(env["FLINT_PORT"], "8720")
        self.assertEqual(env["FLINT_BUS_TOKEN"], "keep")      # a new setting always wins
        self.assertEqual(carried, ["FLINT_PORT"])

    def test_saved_data_moves_once(self):
        with tempfile.TemporaryDirectory() as home:
            home = Path(home)
            (home / ".alfred").mkdir()
            (home / ".alfred" / "state.db").write_text("saved")
            self.assertEqual(flint.carry_over_home(home), "moved")
            self.assertEqual((home / ".flint" / "state.db").read_text(), "saved")
            self.assertFalse((home / ".alfred").exists())
            self.assertEqual(flint.carry_over_home(home), "nothing")

    def test_both_folders_leaves_old_alone(self):
        with tempfile.TemporaryDirectory() as home:
            home = Path(home)
            (home / ".alfred").mkdir(); (home / ".flint").mkdir()
            self.assertEqual(flint.carry_over_home(home), "both")
            self.assertTrue((home / ".alfred").exists())

    def test_failed_move_stops_instead_of_starting_empty(self):
        with tempfile.TemporaryDirectory() as home:
            home = Path(home)
            (home / ".alfred").mkdir()
            real = Path.rename
            try:
                Path.rename = lambda *a: (_ for _ in ()).throw(PermissionError("in use"))
                with self.assertRaises(SystemExit):
                    flint.carry_over_home(home)
            finally:
                Path.rename = real
            self.assertTrue((home / ".alfred").exists())
            self.assertFalse((home / ".flint").exists())

    def test_past_replies_relabelled(self):
        with tempfile.TemporaryDirectory() as d:
            db = str(Path(d) / "state.db")
            s = State(db)
            s.log_turn("User", "hi")
            s.log_turn("Alfred", "Hello.")        # saved before the rename
            s.db.close()
            s = State(db)
            self.assertEqual([r for r, _ in s.recent_turns(None)], ["User", "Flint"])
            s.db.close()


if __name__ == "__main__":
    unittest.main()
