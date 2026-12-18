import math


def _norm(a):
    a = math.remainder(a, 2 * math.pi)
    return math.pi if a <= -math.pi else a


def solve_ik(l1, l2, x, y):
    d = math.hypot(x, y)
    hi, lo = l1 + l2, abs(l1 - l2)
    if d > hi + 1e-9 or d < lo - 1e-9:
        return []
    c = max(-1.0, min(1.0, (d * d - l1 * l1 - l2 * l2) / (2 * l1 * l2)))
    edge = abs(d - hi) <= 1e-9 or abs(d - lo) <= 1e-9
    out = []
    for sign in ([1] if edge else [1, -1]):
        t2 = sign * math.acos(c)
        t1 = math.atan2(y, x) - math.atan2(l2 * math.sin(t2), l1 + l2 * math.cos(t2))
        out.append((_norm(t1), _norm(t2)))
    return out
