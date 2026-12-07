"""障碍物与转向约束下的充电可达性和派单用电余量。"""

from array import array
from collections import deque
from heapq import heappop, heappush
from itertools import chain
from math import inf

from .models import DIRECTIONS, Coord, Direction, Grid, VehicleSpec

BATTERY_WORK_SECONDS = 10_800
LOW_SOC = 0.25
CHARGE_POWER_KW = 6


class ChargingEnergy:
    """估算静态网格上完成任务并进入充电位所需的最低作业秒数。"""

    def __init__(self, grid: Grid, closed=()):
        self.grid = grid
        self.closed = frozenset(closed)
        self.chargers = tuple(charger for charger in grid.chargers if self._free(charger))
        self._charger_cache = {}
        self._task_cache = {}
        self.width = grid.width
        self.size = grid.width * grid.height
        self._components = array('i', [-1]) * self.size
        self._depths = array('i', [-1]) * self.size
        self._build_components()

    def _free(self, pos):
        return self.grid.free(pos) and pos not in self.closed

    def _index(self, pos):
        return pos[0] + self.width * pos[1]

    def _build_components(self):
        midpoint = (self.width // 2, self.grid.height // 2)
        positions = ((x, y) for y in range(self.grid.height) for x in range(self.width))
        for position in chain((midpoint,), self.chargers, positions):
            root = self._index(position)
            if not self._free(position) or self._components[root] != -1:
                continue
            self._components[root] = root
            self._depths[root] = 0
            queue = deque([position])
            while queue:
                pos = queue.popleft()
                index = self._index(pos)
                for neighbor in self._neighbors(pos):
                    offset = self._index(neighbor)
                    if self._components[offset] == -1:
                        self._components[offset] = root
                        self._depths[offset] = self._depths[index] + 1
                        queue.append(neighbor)

    def _neighbors(self, pos):
        return (n for n in self.grid.neighbors(pos) if n not in self.closed)

    def _component(self, pos):
        return self._components[self._index(pos)] if self._free(pos) else -1

    def _tree_bound(self, a, b):
        """同连通区内经 BFS 根构造相连路径；距离上界易于检查。"""
        component = self._component(a)
        if component < 0 or self._component(b) != component:
            return inf
        if a == b:
            return 0
        return self._depths[self._index(a)] + self._depths[self._index(b)]

    def _reverse(self, seeds, diff, charger_selection=False):
        """从目标沿逆向运动图获得作业秒数，包含差速车转向。"""
        distances = array('i', [-1]) * (self.size * (4 if diff else 1))
        queue = []
        closest = array('i', [-1]) * len(distances) if charger_selection else None
        for position, heading, seconds in seeds:
            index = self._index(position) * (4 if diff else 1) + (heading if diff else 0)
            if distances[index] < 0 or seconds < distances[index]:
                distances[index] = seconds
                if closest is not None:
                    closest[index] = self.chargers.index(position)
                heappush(queue, (seconds, position, heading))
        while queue:
            seconds, position, heading = heappop(queue)
            index = self._index(position) * (4 if diff else 1) + (heading if diff else 0)
            if distances[index] != seconds:
                continue
            if diff:
                x, y = position
                dx, dy = DIRECTIONS[heading]
                previous = (x - dx, y - dy)
                predecessors = [(position, (heading + turn) % 4, 2) for turn in (-1, 1)]
                if self._free(previous):
                    predecessors.append((previous, heading, 1))
            else:
                predecessors = [(neighbor, 0, 1) for neighbor in self._neighbors(position)]
            for pos, angle, duration in predecessors:
                n = self._index(pos) * (4 if diff else 1) + (angle if diff else 0)
                candidate = seconds + duration
                if distances[n] < 0 or candidate < distances[n]:
                    distances[n] = candidate
                    if closest is not None:
                        closest[n] = closest[index]
                    heappush(queue, (candidate, pos, angle))
        return (distances, closest) if charger_selection else distances

    def _lookup(self, field, position, heading, diff):
        if not self._free(position):
            return inf
        index = self._index(position) * (4 if diff else 1) + (heading if diff else 0)
        result = field[index]
        return result if result >= 0 else inf

    def charger_distance(self, position: Coord, spec: VehicleSpec, heading: Direction):
        diff = spec.kind == 'diff'
        if not self.chargers:
            return inf
        distances, _ = self._closest_field(diff)
        return self._lookup(distances, position, heading, diff)

    def _closest_field(self, diff):
        if diff not in self._charger_cache:
            angles = range(4) if diff else (0,)
            self._charger_cache[diff] = self._reverse(
                ((bay, angle, 0) for bay in self.chargers for angle in angles),
                diff, charger_selection=True,
            )
        return self._charger_cache[diff]

    def nearest_charger(self, position, spec, heading, available_seconds):
        """搜索最近可达充电位，并复用需要时建立的全图距离场。"""
        if not self.chargers or not self._free(position):
            return None
        diff = spec.kind == 'diff'
        if not diff and diff not in self._charger_cache:
            # 起步即处于充电区时，局部搜索即可取得精确距离，避免首步建立全图距离场。
            bays = set(self.chargers)
            reached = {position}
            frontier = deque([position])
            for distance in range(int(min(12, available_seconds + 1e-7)) + 1):
                for _ in range(len(frontier)):
                    point = frontier.popleft()
                    if point in bays:
                        return point, distance
                    for neighbor in self._neighbors(point):
                        if neighbor not in reached:
                            reached.add(neighbor)
                            frontier.append(neighbor)
                if not frontier:
                    return None
            if available_seconds < 13 - 1e-7:
                return None
        distances, closest = self._closest_field(diff)
        index = self._index(position) * (4 if diff else 1) + (heading if diff else 0)
        distance = distances[index]
        if 0 <= distance <= available_seconds + 1e-7:
            return self.chargers[closest[index]], distance
        return None

    def can_accept(self, position, heading, spec, pickup, dropoff, service_seconds, available_seconds):
        """先测试可行路线耗电上界，电量临界时再搜索精确路径。"""
        before = self._tree_bound(position, pickup)
        loaded = self._tree_bound(pickup, dropoff)
        home = min((self._tree_bound(dropoff, bay) for bay in self.chargers), default=inf)
        if not (before < inf and loaded < inf and home < inf):
            return False
        diff = spec.kind == 'diff'
        # 每格可先转最多 180° 再走，故差速车的保守上界为每格五秒。
        bound = (before + loaded + home) * (5 if diff else 1) + service_seconds
        if bound <= available_seconds + 1e-7:
            return True
        key = (diff, pickup, dropoff)
        if key not in self._task_cache:
            angles = range(4) if diff else (0,)
            onward = [(dropoff, angle, self.charger_distance(dropoff, spec, angle)) for angle in angles]
            from_dropoff = self._reverse(onward, diff)
            pickup_seeds = ((pickup, angle, self._lookup(from_dropoff, pickup, angle, diff)) for angle in angles)
            if len(self._task_cache) >= 16:
                self._task_cache.pop(next(iter(self._task_cache)))
            self._task_cache[key] = self._reverse(pickup_seeds, diff)
        required = self._lookup(self._task_cache[key], position, heading, diff) + service_seconds
        return required <= available_seconds + 1e-7
