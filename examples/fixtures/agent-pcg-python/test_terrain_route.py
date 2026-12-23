from terrain_route import route


def cost(grid, path):
    return sum(1 + abs(grid[y][x] - grid[py][px])
               for (px, py), (x, y) in zip(path, path[1:]))


def assert_valid(grid, path, start, goal, max_climb=2):
    assert path[0] == start and path[-1] == goal
    for x, y in path:
        assert 0 <= y < len(grid) and 0 <= x < len(grid[y])
        assert grid[y][x] is not None
    for (px, py), (x, y) in zip(path, path[1:]):
        assert abs(px - x) + abs(py - y) == 1
        assert abs(grid[y][x] - grid[py][px]) <= max_climb


def test_flat_route():
    grid = [[0, 0, 0], [0, 0, 0]]
    path = route(grid, (0, 0), (2, 1))
    assert_valid(grid, path, (0, 0), (2, 1))
    assert cost(grid, path) == 3


def test_grade_detour():
    grid = [[0, 9, 0], [0, 1, 0]]
    path = route(grid, (0, 0), (2, 0))
    assert_valid(grid, path, (0, 0), (2, 0))
    assert cost(grid, path) == 6


def test_weighted_route():
    grid = [[0, 2, 2, 2, 0], [0, 0, 0, 0, 0]]
    path = route(grid, (0, 0), (4, 0))
    assert_valid(grid, path, (0, 0), (4, 0))
    assert cost(grid, path) == 6


def test_water_and_determinism():
    grid = [[0, None, 0], [0, 0, 0], [0, 0, 0]]
    paths = [route(grid, (0, 0), (2, 0)) for _ in range(3)]
    assert paths[0] == paths[1] == paths[2]
    assert_valid(grid, paths[0], (0, 0), (2, 0))
    assert cost(grid, paths[0]) == 4


def test_unreachable():
    assert route([[0, None, 0]], (0, 0), (2, 0)) == []


def test_invalid_and_same_endpoint():
    g = [[0, None]]
    assert route(g, (-1, 0), (0, 0)) == []
    assert route(g, (0, 0), (1, 0)) == []
    assert route(g, (0, 0), (0, 0)) == [(0, 0)]
