"""单格工位入场控制。等待车辆保留原业务阶段，工位出场车辆优先通行。"""

from collections import defaultdict, deque

from .models import Phase
from .traffic import distance


class StationControl:
    def __init__(self, stations):
        self.stations = frozenset(stations)
        self.admission = {}
        self.approaches = {
            (x + dx, y + dy) for x, y in self.stations
            for dx, dy in ((0, 0), (1, 0), (0, 1), (-1, 0), (0, -1))
        }

    def allocate(self, vehicles, goals, occupants):
        requests = defaultdict(list)
        for vid, goal in goals.items():
            vehicle = vehicles[vid]
            if (goal in self.stations and not vehicle.fault and vehicle.order is not None
                    and vehicle.phase in (Phase.TO_PICKUP, Phase.TO_DROPOFF)
                    and vehicle.parking is None):
                requests[goal].append(vid)

        previous = self.admission
        self.admission = {}
        denied = {}
        for station, candidates in requests.items():
            occupant = occupants.get(station)
            if occupant is not None and occupant not in candidates:
                # 装卸、离场、故障或停车都仍然占据实际工位。
                chosen = None
            elif occupant in candidates:
                chosen = occupant
            elif previous.get(station) in candidates:
                chosen = previous[station]
            else:
                chosen = min(candidates, key=lambda vid: (
                    distance(vehicles[vid].position, station), not vehicles[vid].loaded,
                    -vehicles[vid].blocked_for, vid,
                ))
            if chosen is not None and chosen in candidates:
                self.admission[station] = chosen
            for vid in candidates:
                if vid != chosen:
                    denied[vid] = chosen or occupant
        return denied

    def clear_approaches(self, grid, vehicles, occupants, closed, goals):
        """找一个能真实挪到侧边格的排队车，为装卸完成的车辆腾出口。"""
        yields = []
        occupied = set(occupants)
        for pos, exit_id in occupants.items():
            exit_vehicle = vehicles[exit_id]
            if (pos not in self.stations or exit_vehicle.fault or exit_vehicle.action is not None
                    or goals[exit_id] in (None, pos) or exit_vehicle.blocked_for < 2):
                continue
            adjacent = [p for p in grid.neighbors(pos) if p not in closed]
            if not adjacent or any(p not in occupants for p in adjacent):
                continue
            candidates = []
            for neighbor in adjacent:
                vid = occupants[neighbor]
                candidate = vehicles[vid]
                if (candidate.fault or candidate.action is not None or candidate.parking is not None
                        or candidate.charge_goal is not None
                        or (candidate.order is not None and goals[vid] != pos)):
                    continue
                for dest in grid.neighbors(neighbor):
                    if dest not in occupied and dest not in self.approaches and dest not in closed:
                        candidates.append((distance(pos, dest), not candidate.loaded, vid, dest))
            if candidates:
                _, _, vid, dest = min(candidates)
                yields.append((vid, dest, exit_id))
                occupied.add(dest)
        return yields


def idle_relief(grid, vehicles, occupants, claimed, closed, waiting, protected):
    """沿闲车形成的短链寻找空位，只命令离空位最近的闲车让行。"""
    root = waiting.position
    next_to = deque([(root, 0)])
    seen = {root}
    while next_to:
        cell, hops = next_to.popleft()
        for neighbor in grid.neighbors(cell):
            if neighbor in seen or neighbor in closed or neighbor in claimed:
                continue
            seen.add(neighbor)
            if neighbor not in occupants:
                if hops and neighbor not in protected:
                    return vehicles[occupants[cell]], neighbor
                continue
            candidate = vehicles[occupants[neighbor]]
            if (hops < 3 and candidate.order is None and not candidate.fault and candidate.action is None
                    and candidate.parking is None and candidate.charge_goal is None):
                next_to.append((neighbor, hops + 1))
    return None
