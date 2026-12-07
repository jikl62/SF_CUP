"""统一读取位置、仲裁一秒移动并验证最终状态。"""

from dataclasses import dataclass

from .models import Coord, Grid


def distance(a: Coord, b: Coord) -> int:
    return abs(a[0] - b[0]) + abs(a[1] - b[1])


@dataclass(frozen=True)
class TrafficDecision:
    accepted: dict[str, Coord]
    rejected: dict[str, str]
    dependencies: dict[str, str]


def arbitrate(
    grid: Grid, positions: dict[str, Coord], proposals: dict[str, Coord],
    priority: list[str], closed: set[Coord],
) -> TrafficDecision:
    occupants = {pos: vehicle for vehicle, pos in positions.items()}
    accepted: dict[str, Coord] = {}
    rejected: dict[str, str] = {}
    dependencies: dict[str, str] = {}
    winners: dict[Coord, str] = {}
    for vehicle in priority:
        if vehicle not in proposals:
            continue
        goal = proposals[vehicle]
        if distance(positions[vehicle], goal) != 1 or not grid.free(goal) or goal in closed:
            rejected[vehicle] = 'unavailable'
            continue
        if goal in winners:
            rejected[vehicle] = 'destination'
            dependencies[vehicle] = winners[goal]
            continue
        winners[goal] = vehicle
        accepted[vehicle] = goal

    for vehicle, destination in tuple(accepted.items()):
        occupant = occupants.get(destination)
        if occupant is not None and accepted.get(occupant) == positions[vehicle]:
            rejected[vehicle] = 'edge_swap'
            rejected[occupant] = 'edge_swap'
            dependencies[vehicle] = occupant
            dependencies[occupant] = vehicle
    for vehicle in rejected:
        accepted.pop(vehicle, None)

    # 沿等待关系反向移除无法离开的车，直到所有保留移动可以一起执行。
    followers = {occupants[dest]: v for v, dest in accepted.items() if dest in occupants}
    queue = [v for v in followers if v not in accepted]
    while queue:
        occupant = queue.pop()
        follower = followers[occupant]
        if follower in accepted:
            accepted.pop(follower)
            rejected[follower] = 'occupied'
            dependencies[follower] = occupant
            if follower in followers:
                queue.append(follower)
    return TrafficDecision(accepted, rejected, dependencies)


def check_commit(grid: Grid, before: dict[str, Coord], after: dict[str, Coord], closed: set[Coord]):
    if len(set(after.values())) != len(after):
        raise AssertionError('车辆在提交后同格')
    edges = set()
    for vehicle, start in before.items():
        end = after[vehicle]
        if end == start:
            continue
        if not grid.free(end) or end in closed or distance(start, end) != 1:
            raise AssertionError(f'{vehicle} 移动到非法位置 {end}')
        if (end, start) in edges:
            raise AssertionError('车辆在提交后发生对向换位')
        edges.add((start, end))


def waiting_cycles(dependencies: dict[str, str]) -> list[tuple[str, ...]]:
    seen = set()
    cycles = []
    for start in dependencies:
        path: dict[str, int] = {}
        node = start
        while node in dependencies and node not in seen and node not in path:
            path[node] = len(path)
            node = dependencies[node]
        if node in path:
            cycles.append(tuple(sorted(list(path)[path[node]:])))
        seen.update(path)
    return sorted(cycles)
