"""Deliberately incomplete grid routing fixture; no Unreal Engine dependencies."""

from typing import Optional

Point = tuple[int, int]
Grid = list[list[Optional[int]]]


def route(grid: Grid, start: Point, goal: Point, max_climb: int = 2) -> list[Point]:
    """Return least-cost orthogonal path, including start and goal, or [].

    Coordinates are (x, y). None cells represent water/forbidden tiles.
    Each allowed step has cost 1 + absolute elevation difference.
    No step may exceed max_climb. Use stable tie-breaking by coordinate.
    Return [] if endpoints are invalid/unreachable. This fixture uses rectangular grids.
    """
    # INTENTIONAL BUG: an unrealistically direct Manhattan route ignores terrain.
    x, y = start
    gx, gy = goal
    points = [(x, y)]
    while x != gx:
        x += 1 if gx > x else -1
        points.append((x, y))
    while y != gy:
        y += 1 if gy > y else -1
        points.append((x, y))
    return points
