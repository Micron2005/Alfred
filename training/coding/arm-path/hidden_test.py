import math
import time

from solution import plan_path


def _seg_dist(ax, ay, bx, by, px, py):
    dx, dy = bx - ax, by - ay
    L = dx * dx + dy * dy
    t = 0.0 if L == 0 else max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / L))
    return math.hypot(ax + t * dx - px, ay + t * dy - py)


def _free(l1, l2, obstacles, t1, t2):
    ex, ey = l1 * math.cos(t1), l1 * math.sin(t1)
    hx, hy = ex + l2 * math.cos(t1 + t2), ey + l2 * math.sin(t1 + t2)
    return all(_seg_dist(0, 0, ex, ey, cx, cy) > r and _seg_dist(ex, ey, hx, hy, cx, cy) > r
               for cx, cy, r in obstacles)


def _wrap(a):
    return abs(math.remainder(a, 2 * math.pi))


def _solve(l1, l2, obstacles, start, goal, step):
    began = time.time()
    path = plan_path(l1, l2, obstacles, start, goal, step)
    took = time.time() - began
    assert took < 20, f"took {took:.1f} s"
    return path


def _check(l1, l2, obstacles, start, goal, step):
    path = _solve(l1, l2, obstacles, start, goal, step)
    assert path is not None, f"a path exists from {start} to {goal}; got None"
    assert len(path) <= 200000, "the path is absurdly long"
    assert tuple(path[0]) == tuple(start), "the path must begin with exactly start"
    assert tuple(path[-1]) == tuple(goal), "the path must end with exactly goal"
    for i, (t1, t2) in enumerate(path):
        assert _free(l1, l2, obstacles, t1, t2), f"configuration {i} ({t1:.3f}, {t2:.3f}) hits an obstacle"
    for i, (a, b) in enumerate(zip(path, path[1:])):
        d1, d2 = _wrap(b[0] - a[0]), _wrap(b[1] - a[1])
        assert d1 <= step + 1e-9 and d2 <= step + 1e-9, \
            f"steps {i} -> {i + 1} move a joint by {max(d1, d2):.4f}, more than step {step}"


def test_no_obstacles_wraps_the_short_way():
    _check(1, 1, [], (3.0, 0.0), (-3.0, 0.2), 0.05)


def test_around_one_obstacle():
    _check(1.0, 0.8, [(1.2, 0.6, 0.25)], (0.0, 0.0), (1.4, 0.3), 0.05)


def test_through_a_cluttered_workspace():
    obstacles = [(1.2, 0.6, 0.25), (-0.3, 1.3, 0.3), (0.2, -1.4, 0.25), (-1.3, -0.4, 0.2)]
    _check(1.0, 0.8, obstacles, (0.0, 0.0), (2.6, 1.0), 0.04)


def test_must_fold_the_elbow_past_an_obstacle():
    obstacles = [(1.75, 0.0, 0.12), (0.0, 1.6, 0.15)]
    _check(1.0, 1.0, obstacles, (-0.3, 0.0), (0.5, 0.0), 0.05)


def test_start_or_goal_blocked():
    obstacles = [(1.5, 0.0, 0.2)]
    assert _solve(1, 1, obstacles, (0.0, 0.0), (1.5, 0.5), 0.05) is None, "the start hits an obstacle: expect None"
    assert _solve(1, 1, obstacles, (1.5, 0.5), (0.0, 0.0), 0.05) is None, "the goal hits an obstacle: expect None"
