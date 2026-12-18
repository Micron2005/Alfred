import heapq
import math


def shortest_path(grid, start, goal):
    rows = len(grid)
    cols = len(grid[0]) if rows else 0

    def ok(r, c):
        return 0 <= r < rows and 0 <= c < cols and grid[r][c] != "#"

    def cost(r, c):
        ch = grid[r][c]
        return 1.0 if ch == "." else float(ch)

    if not ok(*start) or not ok(*goal):
        return None
    if start == goal:
        return (0.0, [start])
    best = {start: 0.0}
    came = {}
    heap = [(0.0, start)]
    while heap:
        d, (r, c) = heapq.heappop(heap)
        if (r, c) == goal:
            path = [goal]
            while path[-1] != start:
                path.append(came[path[-1]])
            return (d, path[::-1])
        if d > best.get((r, c), math.inf):
            continue
        for dr in (-1, 0, 1):
            for dc in (-1, 0, 1):
                if not dr and not dc:
                    continue
                nr, nc = r + dr, c + dc
                if not ok(nr, nc):
                    continue
                step = cost(nr, nc)
                if dr and dc:
                    if not ok(r + dr, c) or not ok(r, c + dc):
                        continue
                    step *= math.sqrt(2)
                nd = d + step
                if nd < best.get((nr, nc), math.inf) - 1e-12:
                    best[(nr, nc)] = nd
                    came[(nr, nc)] = (r, c)
                    heapq.heappush(heap, (nd, (nr, nc)))
    return None
