"""派单时只考虑可归属的订单，并在 CDTR 中估计不同任务的成本。"""

from collections import Counter
from dataclasses import dataclass
from math import inf

from .charging import BATTERY_WORK_SECONDS, ChargingEnergy
from .models import Coord, Order, Vehicle
from .traffic import distance


@dataclass(frozen=True)
class Strategy:
    congestion: bool = False
    urgency: bool = False
    rolling: bool = False
    station_wait: bool = False


STRATEGIES = {
    'base': Strategy(),
    'congestion': Strategy(congestion=True),
    'urgency': Strategy(urgency=True),
    'rolling': Strategy(rolling=True),
    'station': Strategy(station_wait=True),
    'full': Strategy(True, True, True, True),
}


def select_order(
    vehicle: Vehicle, pending: dict[str, Order], now: int,
    strategy: Strategy, heat: dict[Coord, float], station_use: Counter,
    charging_energy: ChargingEnergy | None, service_delay: dict[Coord, int],
    station_limit: int | None = None, closed=(),
) -> Order | None:
    best = None
    best_key = (inf, inf, '')
    source = vehicle.position
    for order in pending.values():
        task = order.spec
        if task.vehicle_id is not None and task.vehicle_id != vehicle.spec.id:
            continue
        if station_limit is not None and station_use[task.pickup] >= station_limit:
            continue
        if task.pickup in closed or task.dropoff in closed:
            continue
        empty = distance(source, task.pickup)
        loaded = distance(task.pickup, task.dropoff)
        load = task.loading_seconds or vehicle.spec.loading_seconds
        unload = task.unloading_seconds or vehicle.spec.unloading_seconds
        drive_time = rough_trip(vehicle, task.pickup, task.dropoff, empty, loaded)
        service = load + unload + service_delay.get(task.pickup, 0) + service_delay.get(task.dropoff, 0)
        eta = drive_time + service
        if charging_energy is not None and not charging_energy.can_accept(
            source, vehicle.heading, vehicle.spec, task.pickup, task.dropoff, service,
            vehicle.soc * BATTERY_WORK_SECONDS,
        ):
            continue
        score = empty - min(4, task.priority)
        if strategy.congestion or strategy.urgency or strategy.station_wait:
            score = eta + 0.30 * empty - 2 * task.priority
        if strategy.congestion:
            score += 2 * (corridor_heat(source, task.pickup, heat)
                          + corridor_heat(task.pickup, task.dropoff, heat))
        if strategy.station_wait:
            score += load * station_use[task.pickup] + unload * station_use[task.dropoff]
        if strategy.urgency:
            slack = task.deadline - now - eta
            score -= min(40, max(0, 40 - slack) * 0.35)
            score -= min(15, (now - task.release) * 0.04)
        key = (score, task.release, task.id)
        if key < best_key:
            best = order
            best_key = key
    return best


def rough_trip(vehicle: Vehicle, pickup: Coord, dropoff: Coord, empty: int, loaded: int) -> int:
    turns = 0
    if vehicle.spec.kind == 'diff':
        x, y = vehicle.position
        turns += int(x != pickup[0] and y != pickup[1])
        turns += int(pickup[0] != dropoff[0] and pickup[1] != dropoff[1])
        # 估算用于派单，实际转向由规划器表达为独立占用动作。
        if empty and vehicle.heading % 2 != (0 if x != pickup[0] else 1):
            turns += 1
    return empty + loaded + turns * vehicle.spec.turn_seconds


def corridor_heat(a: Coord, b: Coord, heat: dict[Coord, float]) -> float:
    dx, dy = b[0] - a[0], b[1] - a[1]
    return sum(heat.get((a[0] + dx * i // 4, a[1]), 0) for i in (1, 2, 3)) + sum(
        heat.get((b[0], a[1] + dy * i // 4), 0) for i in (1, 2, 3)
    )
