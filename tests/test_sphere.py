import random
import unittest

from flint.sphere import Sphere, drift_step


class CommandTests(unittest.TestCase):
    def setUp(self):
        self.s = Sphere()
        self.s.available = True

    def test_nothing_without_a_sphere(self):
        self.s.available = False
        self.assertIsNone(self.s.command("stay still"))
        self.assertIsNone(self.s.command("float"))

    def test_float_and_come_back(self):
        self.assertEqual(self.s.command("Flint, float."), "Floating.")
        self.assertTrue(self.s.out)
        self.assertEqual(self.s.command("come back"), "Back in the window.")
        self.assertFalse(self.s.out)

    def test_still_and_wander_only_while_out(self):
        self.assertIsNone(self.s.command("stay still"))       # not floating: let the model answer
        self.s.set(out=True)
        for phrase in ("stay still", "Stop moving!", "stay there please", "don't move"):
            self.s.set(still=False)
            self.assertEqual(self.s.command(phrase), "Staying put.", phrase)
            self.assertTrue(self.s.still)
        for phrase in ("move around", "go wander", "you can move now"):
            self.s.set(still=True)
            self.assertEqual(self.s.command(phrase), "Off I go.", phrase)
            self.assertFalse(self.s.still)

    def test_ordinary_sentences_pass_through(self):
        self.s.set(out=True)
        for text in ("how do I stop moving files around", "the arm should stay still while printing", "float this idea"):
            self.assertIsNone(self.s.command(text), text)

    def test_listeners_hear_changes(self):
        seen = []
        self.s.listen(seen.append)
        self.s.set(out=True)
        self.s.set(still=True)
        self.assertEqual(seen[-1], {"available": True, "out": True, "still": True})

    def test_cannot_go_out_without_a_window(self):
        self.s.available = False
        self.assertFalse(self.s.set(out=True)["out"])


class DriftTests(unittest.TestCase):
    def test_stays_on_screen_and_keeps_moving(self):
        rng = random.Random(4)
        pos, target, area, size = (0.0, 0.0), (5000.0, -300.0), (1920, 1080), 180
        seen = set()
        for _ in range(20000):
            pos, target = drift_step(pos, target, area, size, rng)
            self.assertTrue(0 <= pos[0] <= area[0] - size and 0 <= pos[1] <= area[1] - size, pos)
            seen.add((int(pos[0]) // 200, int(pos[1]) // 200))
        self.assertGreater(len(seen), 6)          # he really wanders, not just one spot

    def test_eases_rather_than_jumps(self):
        (x, y), _ = drift_step((100.0, 100.0), (900.0, 100.0), (1920, 1080), 180, random.Random(1))
        self.assertLess(x - 100, 20)


if __name__ == "__main__":
    unittest.main()
