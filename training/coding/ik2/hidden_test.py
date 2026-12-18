import math
import random

from solution import solve_ik


def _fk(l1, l2, t1, t2):
    return (l1 * math.cos(t1) + l2 * math.cos(t1 + t2), l1 * math.sin(t1) + l2 * math.sin(t1 + t2))


def _check(l1, l2, x, y, want):
    sols = solve_ik(l1, l2, x, y)
    assert isinstance(sols, list), f"must return a list, got {type(sols).__name__}"
    assert len(sols) == want, f"solve_ik({l1}, {l2}, {x}, {y}) should give {want} solution(s), gave {len(sols)}"
    for s in sols:
        assert len(s) == 2, "each solution is a (theta1, theta2) pair"
        t1, t2 = s
        for a in (t1, t2):
            assert -math.pi < a <= math.pi + 1e-12, f"angle {a} is not normalised to (-pi, pi]"
        hx, hy = _fk(l1, l2, t1, t2)
        assert math.hypot(hx - x, hy - y) < 1e-6, f"({t1:.4f}, {t2:.4f}) puts the hand at ({hx:.4f}, {hy:.4f}), not ({x}, {y})"
    return sols


def test_two_ways_to_reach():
    sols = _check(1, 1, 1.2, 0.5, 2)
    assert abs(sols[0][1] + sols[1][1]) < 1e-6, "the two elbow solutions should have opposite theta2"


def test_other_quadrant():
    _check(1.5, 1, -1.2, -1.4, 2)


def test_out_of_reach():
    _check(1, 1, 2.5, 0, 0)


def test_inside_the_hole():
    _check(2, 0.5, 1.0, 0.0, 0)


def test_fully_stretched():
    sols = _check(1, 1, 2, 0, 1)
    assert abs(sols[0][1]) < 1e-6, "fully stretched means theta2 = 0"


def test_fully_folded():
    sols = _check(2, 1, 0, 1, 1)
    assert abs(abs(sols[0][1]) - math.pi) < 1e-6, "fully folded means theta2 = pi"


def test_within_tolerance_of_the_edge():
    _check(1, 1, 2 - 1e-12, 0, 1)


def test_many_random_points():
    rng = random.Random(7)
    for _ in range(300):
        l1, l2 = rng.uniform(0.3, 2), rng.uniform(0.3, 2)
        lo, hi = abs(l1 - l2), l1 + l2
        d = rng.uniform(lo + 1e-3, hi - 1e-3)
        a = rng.uniform(-math.pi, math.pi)
        sols = _check(l1, l2, d * math.cos(a), d * math.sin(a), 2)
        assert abs(sols[0][1] - sols[1][1]) > 1e-6, "the two solutions must differ"
