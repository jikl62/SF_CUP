"""单网格路径搜索及供优先级规划使用的绝对时间预约表。"""

from array import array
from collections import OrderedDict, defaultdict, deque
from heapq import heappop, heappush
from itertools import count
from math import inf
from typing import Iterable

from .models import Coord, DIRECTIONS, Direction, Grid, TimedAction, VehicleSpec
from .traffic import distance

ORIENTATIONS = tuple(Direction)


class ReservationTable:
    """在整数秒时刻预约节点，在一秒运动区间预约有向边。"""

    def __init__(self):
        self.vertices: dict[Coord, list[tuple[int, int, str | None]]] = defaultdict(list)
        self.edges: dict[tuple[Coord, Coord, int], set[str | None]] = defaultdict(set)

    def reserve_position(self, pos: Coord, start: int, end: int, *, owner: str | None = None):
        """在闭区间 [start, end] 内持有节点。"""
        if end < start:
            raise ValueError('预约结束时刻早于开始时刻')
        entries = self.vertices[pos]
        if entries and entries[-1][2] == owner:
            previous_start, previous_end, _ = entries[-1]
            if previous_start <= end + 1 and start <= previous_end + 1:
                entries[-1] = (min(start, previous_start), max(end, previous_end), owner)
                return
        entries.append((start, end, owner))

    def reserve_plan(self, actions: Iterable[TimedAction], *, owner: str | None = None):
        for action in actions:
            if action.origin == action.destination:
                self.reserve_position(action.origin, action.start, action.end, owner=owner)
                continue
            self.reserve_position(action.origin, action.start, action.start, owner=owner)
            self.reserve_position(action.destination, action.end, action.end, owner=owner)
            self.edges[action.origin, action.destination, action.start].add(owner)

    def position_available(self, pos: Coord, start: int, end: int, owner: str) -> bool:
        for reserved_start, reserved_end, other in self.vertices.get(pos, ()):
            if other != owner and start <= reserved_end and end >= reserved_start:
                return False
        return True

    def allows(self, action: TimedAction, owner: str) -> bool:
        return self.allows_interval(action.origin, action.destination, action.start, action.end, owner)

    def allows_interval(self, origin: Coord, destination: Coord, start: int, end: int, owner: str) -> bool:
        if origin == destination:
            return self.position_available(origin, start + 1, end, owner)
        reverse = self.edges.get((destination, origin, start))
        return ((not reverse or (len(reverse) == 1 and owner in reverse)) and
                self.position_available(destination, end, end, owner))


class Planner:
    """保留空间基线、带预约的时空搜索以及滚动窗口三种真实策略。"""

    def __init__(self, grid: Grid, algorithm: str, *, horizon: int = 24,
                 max_expansions: int = 8_000, window_limit: int = 768,
                 topology_heuristic: bool | None = None):
        if algorithm not in ('astar', 'sta', 'whca'):
            raise ValueError(f'未知规划算法 {algorithm}')
        if horizon < 1 or max_expansions < 1 or window_limit < 1:
            raise ValueError('规划窗口和展开上限必须为正数')
        self.grid = grid
        self.algorithm = algorithm
        self.horizon = horizon
        self.max_expansions = max_expansions
        self.window_limit = window_limit
        self.expansions = 0
        use_topology = grid.width * grid.height >= 10_000 if topology_heuristic is None else topology_heuristic
        self.distance_fields = DistanceFields(grid) if use_topology and algorithm == 'whca' and grid.blocked else None

    def plan(
        self, position: Coord, heading: Direction, goal: Coord, now: int, spec: VehicleSpec,
        reservations: ReservationTable, *, congestion: dict[Coord, float] | None = None, hold: int = 0,
        expansion_budget: int | None = None,
    ) -> list[TimedAction]:
        """返回连续的带时刻动作。空列表表示已经到达或在预算内未取得方案。"""
        self.expansions = 0
        if position == goal or not self.grid.free(goal):
            return []
        temporal = self.algorithm != 'astar'
        rolling = self.algorithm == 'whca'
        expansion_limit = min(self.max_expansions, self.window_limit) if rolling else self.max_expansions
        if expansion_budget is not None:
            expansion_limit = min(expansion_limit, expansion_budget)
        fields = self.distance_fields
        field = fields.get(goal) if fields and self.grid.free(position) else None
        if field is not None and field[fields.index(position)] < 0:
            return []

        def estimate_at(pos, direction):
            direct = _estimate(pos, direction, goal, spec)
            return max(direct, field[fields.index(pos)]) if field is not None else direct

        estimate = estimate_at(position, heading)
        # STA 搜索整段路径，窗口规划仅提交固定绝对时间范围内的前缀。
        end = now + (self.horizon if rolling else max(self.horizon, 2 * estimate + self.grid.width + self.grid.height))
        start = (position, heading, now if temporal else 0)
        serial = count()
        queue = [(estimate, estimate, next(serial), start, now, 0.0)]
        parents = {}
        best_cost = {start: 0.0}
        prefix = start
        prefix_key = (estimate, 0.0, 0)
        while queue and self.expansions < expansion_limit:
            _, remaining, _, state, tick, cost = heappop(queue)
            if cost != best_cost[state]:
                continue
            self.expansions += 1
            pos, orientation, _ = state
            if pos == goal and (not temporal or reservations.position_available(goal, tick, tick + hold, spec.id)):
                return _path(parents, state, start)
            rank = (remaining, cost + remaining, -(tick - now))
            if rolling and rank < prefix_key:
                prefix, prefix_key = state, rank
            if rolling and estimate > self.horizon and tick == end and remaining < estimate:
                # 目标在窗口外。优先队列已给出总估计代价最小的可交付窗口边界。
                return _path(parents, state, start)
            for kind, arrives, destination, next_heading in self._actions(pos, orientation, tick, spec, temporal):
                if temporal:
                    if arrives > end or not reservations.allows_interval(pos, destination, tick, arrives, spec.id):
                        continue
                    if destination == goal and hold and not reservations.position_available(
                        goal, arrives, arrives + hold, spec.id,
                    ):
                        continue
                step_cost = arrives - tick
                if congestion is not None and kind == 'move':
                    step_cost += 0.30 * min(6.0, max(0.0, congestion.get(destination, 0.0)))
                proposed = cost + step_cost
                next_state = (destination, next_heading, arrives if temporal else 0)
                if proposed >= best_cost.get(next_state, inf):
                    continue
                best_cost[next_state] = proposed
                parents[next_state] = (state, TimedAction(kind, tick, arrives, pos, destination, next_heading))
                heuristic = estimate_at(destination, next_heading)
                heappush(queue, (proposed + heuristic, heuristic, next(serial), next_state, arrives, proposed))
        if rolling and prefix != start:
            return _path(parents, prefix, start)
        return []

    def _actions(self, position: Coord, heading: Direction, tick: int, spec: VehicleSpec, temporal: bool):
        x, y = position
        orientations = (heading,) if spec.kind == 'diff' else ORIENTATIONS
        for orientation in orientations:
            dx, dy = DIRECTIONS[orientation]
            goal = (x + dx, y + dy)
            if self.grid.free(goal):
                yield 'move', tick + 1, goal, heading
        if spec.kind == 'diff':
            for offset in (1, -1):
                orientation = Direction((heading + offset) % 4)
                yield 'turn', tick + spec.turn_seconds, position, orientation
        if temporal:
            yield 'wait', tick + 1, position, heading


def _path(parents, state, start) -> list[TimedAction]:
    actions = []
    while state != start:
        state, action = parents[state]
        actions.append(action)
    actions.reverse()
    return actions


class DistanceFields:
    """按目标点缓存逆向网格距离，估计不含占用和转向耗时。"""

    def __init__(self, grid: Grid):
        self.stride = grid.width + 2
        self.offsets = (1, -1, self.stride, -self.stride)
        self.template = array('i', [-2]) * (self.stride * (grid.height + 2))
        open_row = array('i', [-1]) * grid.width
        for y in range(grid.height):
            start = self.index((0, y))
            self.template[start:start + grid.width] = open_row
        for point in grid.blocked:
            self.template[self.index(point)] = -2
        self.cache = OrderedDict()

    def index(self, pos: Coord):
        return self.stride * (pos[1] + 1) + pos[0] + 1

    def get(self, goal: Coord):
        if goal in self.cache:
            self.cache.move_to_end(goal)
            return self.cache[goal]
        field = self.template[:]
        target = self.index(goal)
        field[target] = 0
        queue = deque([target])
        while queue:
            point = queue.popleft()
            distance_to_goal = field[point] + 1
            for offset in self.offsets:
                neighbor = point + offset
                if field[neighbor] == -1:
                    field[neighbor] = distance_to_goal
                    queue.append(neighbor)
        self.cache[goal] = field
        if len(self.cache) > 32:
            self.cache.popitem(last=False)
        return field


def _estimate(pos: Coord, heading: Direction, goal: Coord, spec: VehicleSpec) -> int:
    steps = distance(pos, goal)
    if spec.kind == 'omni' or not steps:
        return steps
    required = []
    if pos[0] != goal[0]:
        required.append(Direction.E if pos[0] < goal[0] else Direction.W)
    if pos[1] != goal[1]:
        required.append(Direction.S if pos[1] < goal[1] else Direction.N)
    first_turn = min(min((heading - orientation) % 4, (orientation - heading) % 4)
                     for orientation in required)
    quarter_turns = first_turn + len(required) - 1
    return steps + quarter_turns * spec.turn_seconds
