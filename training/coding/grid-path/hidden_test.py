import math
import random
import time

from solution import shortest_path


def _cost(grid, r, c):
    ch = grid[r][c]
    return 1.0 if ch == "." else float(ch)


def _check_path(grid, start, goal, result, want_cost):
    assert result is not None, f"a path exists from {start} to {goal}; got None"
    cost, path = result
    assert path[0] == tuple(start) and path[-1] == tuple(goal), "path must run from start to goal inclusive"
    total = 0.0
    for (r0, c0), (r1, c1) in zip(path, path[1:]):
        dr, dc = r1 - r0, c1 - c0
        assert max(abs(dr), abs(dc)) == 1, f"step {(r0, c0)} -> {(r1, c1)} is not to a neighbour"
        assert grid[r1][c1] != "#", f"path walks through a wall at {(r1, c1)}"
        step = _cost(grid, r1, c1)
        if dr and dc:
            assert grid[r0 + dr][c0] != "#" and grid[r0][c0 + dc] != "#", f"{(r0, c0)} -> {(r1, c1)} cuts a corner"
            step *= math.sqrt(2)
        total += step
    assert abs(total - cost) < 1e-6, f"the reported cost {cost} doesn't match the path's real cost {total}"
    assert abs(cost - want_cost) < 1e-6, f"cost {cost} is not the cheapest; the cheapest is {want_cost:.6f}"


def test_open_field():
    grid = ["....", "....", "...."]
    _check_path(grid, (0, 0), (2, 3), shortest_path(grid, (0, 0), (2, 3)), 2 * math.sqrt(2) + 1)


def test_no_corner_cutting():
    grid = [".#", ".."]
    _check_path(grid, (0, 0), (1, 1), shortest_path(grid, (0, 0), (1, 1)), 2.0)


def test_detour_around_expensive_ground():
    grid = [".....", ".999.", ".999.", "....."]
    _check_path(grid, (1, 0), (1, 4), shortest_path(grid, (1, 0), (1, 4)), 2 * math.sqrt(2) + 2)


def test_maze():
    grid = ["..#.....",
            ".##.###.",
            "....#...",
            "###.#.#.",
            "....#.#."]
    _check_path(grid, (0, 0), (4, 7), shortest_path(grid, (0, 0), (4, 7)), 15.0)


def test_unreachable_and_bad_ends():
    grid = ["..#..", "..#..", "..#.."]
    assert shortest_path(grid, (0, 0), (0, 4)) is None, "a wall cuts the grid in two: expect None"
    assert shortest_path(grid, (0, 2), (0, 0)) is None, "start on a wall: expect None"
    assert shortest_path(grid, (0, 0), (5, 5)) is None, "goal outside the grid: expect None"
    assert shortest_path(grid, (0, 0), (0, 0)) == (0.0, [(0, 0)]), "start == goal gives (0.0, [start])"


def test_big_random_grid_is_cheapest_and_fast():
    rng = random.Random(42)
    grid = ["".join(rng.choice("....123456789#") for _ in range(200)) for _ in range(200)]
    grid[0] = "." + grid[0][1:]
    grid[-1] = grid[-1][:-1] + "."
    began = time.time()
    result = shortest_path(grid, (0, 0), (199, 199))
    took = time.time() - began
    assert took < 8, f"took {took:.1f} s on a 200 x 200 grid"
    assert result is not None, "this big grid has a path"
    _check_path(grid, (0, 0), (199, 199), result, WANT_BIG)


WANT_BIG = 457.9726547895313   # the true cheapest cost for this seeded grid
