import math
from collections import deque


def _seg_dist(ax, ay, bx, by, px, py):
    dx, dy = bx - ax, by - ay
    L = dx * dx + dy * dy
    t = 0.0 if L == 0 else max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / L))
    return math.hypot(ax + t * dx - px, ay + t * dy - py)


def free(l1, l2, obstacles, t1, t2):
    ex, ey = l1 * math.cos(t1), l1 * math.sin(t1)
    hx, hy = ex + l2 * math.cos(t1 + t2), ey + l2 * math.sin(t1 + t2)
    for cx, cy, r in obstacles:
        if _seg_dist(0, 0, ex, ey, cx, cy) <= r or _seg_dist(ex, ey, hx, hy, cx, cy) <= r:
            return False
    return True


def plan_path(l1, l2, obstacles, start, goal, step):
    if not free(l1, l2, obstacles, *start) or not free(l1, l2, obstacles, *goal):
        return None
    n = math.ceil(2 * math.pi / (step * 0.9))
    d = 2 * math.pi / n

    def cell(a):
        return round(a / d) % n

    def angle(i):
        return i * d

    s, g = (cell(start[0]), cell(start[1])), (cell(goal[0]), cell(goal[1]))
    cache = {}

    def ok(c):
        if c not in cache:
            cache[c] = free(l1, l2, obstacles, angle(c[0]), angle(c[1]))
        return cache[c]

    if not ok(s) or not ok(g):
        return None
    came = {s: None}
    q = deque([s])
    while q:
        c = q.popleft()
        if c == g:
            break
        for a in (-1, 0, 1):
            for b in (-1, 0, 1):
                nb = ((c[0] + a) % n, (c[1] + b) % n)
                if nb not in came and ok(nb):
                    came[nb] = c
                    q.append(nb)
    if g not in came:
        return None
    cells = [g]
    while came[cells[-1]] is not None:
        cells.append(came[cells[-1]])
    cells.reverse()
    path = [tuple(start)] + [(angle(a), angle(b)) for a, b in cells] + [tuple(goal)]
    return path
