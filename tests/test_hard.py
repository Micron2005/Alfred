"""The hard questions' answers, worked out again by trying every case, and the marking."""

import itertools
import tempfile
import unittest
from functools import lru_cache
from pathlib import Path
from unittest.mock import AsyncMock, patch

import check_hard
from alfred import llm

RIGHT = {title: right for title, right, _ in check_hard.QUESTIONS}


def tilings(height, width):
    @lru_cache(None)
    def fill(filled):
        spot = next((s for s in range(height * width) if not filled >> s & 1), None)
        if spot is None:
            return 1
        ways = 0
        if (spot + 1) % height and not filled >> (spot + 1) & 1:
            ways += fill(filled | 3 << spot)
        if spot + height < height * width:
            ways += fill(filled | 1 << spot | 1 << (spot + height))
        return ways
    return fill(0)


@lru_cache(None)
def paths(x, y):
    if y > x or min(x, y) < 0 or (x, y) == (4, 4):
        return 0
    return 1 if (x, y) == (0, 0) else paths(x - 1, y) + paths(x, y - 1)


class Answers(unittest.TestCase):
    def test_every_right_answer_is_right(self):
        self.assertEqual(RIGHT["Tower of powers"], pow(7, 7 ** 7, 1000))
        self.assertEqual(RIGHT["Domino tilings"], tilings(3, 12))
        self.assertEqual(RIGHT["Four couples"], sum(
            all(a // 2 != b // 2 for a, b in zip((0, *rest), (*rest, 0)))
            for rest in itertools.permutations(range(1, 8))))
        # Rolls still needed = a + b * (rolls needed from the start), worked back from three sixes.
        a = b = 0
        for _ in range(3):
            a, b = 1 + a / 6, 5 / 6 + b / 6
        self.assertAlmostEqual(RIGHT["Three sixes"], a / (1 - b))
        self.assertEqual(RIGHT["Forbidden crossing"], paths(8, 8))


class Marking(unittest.IsolatedAsyncioTestCase):
    def test_reads_only_the_final_answer(self):
        self.assertEqual(check_hard.answer("343 at first.\n**ANSWER: 1,488**"), 1488)
        self.assertEqual(check_hard.answer("ANSWER: 5\nno wait\nANSWER: 7."), 7)
        self.assertIsNone(check_hard.answer("It is 343."))

    async def test_right_wrong_and_no_quantum_numbers(self):
        cfg = {"core": {"model": "m", "ollama_url": "http://127.0.0.1:9"}, "worker": {"id": "pc"},
               "sight": {"enabled": False}, "presence": {"enabled": False},
               "quantum": {"enabled": True}}
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(llm, "warm", AsyncMock()), \
                patch.object(llm, "complete", AsyncMock(return_value="So, ANSWER: 343")):
            rows = await check_hard.side("x", cfg, check_hard.QUESTIONS[:2], Path(tmp) / "x")
        self.assertEqual([r["right"] for r in rows], [True, False])
        self.assertTrue(cfg["quantum"]["enabled"], "the caller's settings are left alone")


if __name__ == "__main__":
    unittest.main()
