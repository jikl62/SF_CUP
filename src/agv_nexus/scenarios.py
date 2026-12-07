"""可复现的合成实验场景。外部场景由 scenario_io 读取。"""

from dataclasses import replace
from random import Random

from .models import Grid, Scenario, ScenarioEvent, TaskSpec, VehicleSpec


def benchmark(*, seed=42, width=28, height=18, fleet=10, tasks=36,
              duration=180, kind='omni', stress='none') -> Scenario:
    if min(width, height) < 8 or fleet < 1 or tasks < 1 or duration < 10:
        raise ValueError('合成场景的地图、车数、任务数或时长过小')
    rng = Random(seed)
    barrier = width // 2
    corridors = {height // 4, height // 2, 3 * height // 4}
    blocked = {(barrier, y) for y in range(height) if y not in corridors}
    pickups = {f'U{y}': (2, y) for y in range(2, height - 1, 3)}
    dropoffs = {f'D{y}': (width - 3, y) for y in range(2, height - 1, 3)}
    reserved = set(pickups.values()) | set(dropoffs.values())
    grid = Grid(width, height, frozenset(blocked), pickups, dropoffs)
    candidates = [(x, y) for y in range(height) for x in range(width)
                  if grid.free((x, y)) and (x, y) not in reserved and x != barrier]
    candidates.sort(key=lambda p: (p[0] > width // 2, (p[0] + p[1]) % 2, p[0], p[1]))
    if fleet > len(candidates):
        raise ValueError('车辆数超过可用初始格')
    vehicles = tuple(VehicleSpec(
        f'V{i + 1:03d}', ('omni' if i % 2 == 0 else 'diff') if kind == 'mixed' else kind, pos,
    ) for i, pos in enumerate(candidates[:fleet]))
    orders = []
    for i in range(tasks):
        release = min(duration // 3, i * (duration // 3) // tasks)
        if stress == 'burst' and i >= tasks // 2:
            release = duration // 5
        pickup = rng.choice(tuple(pickups.values()))
        dropoff = rng.choice(tuple(dropoffs.values()))
        orders.append(TaskSpec(f'T{i + 1:04d}', pickup, dropoff, release,
                               latest=min(duration, release + max(30, duration * 2 // 3)),
                               priority=1 + (i % 5 == 0), flow=f'{pickup[1]}-{dropoff[1]}'))
    events = []
    incident = duration // 6
    if stress in ('fault', 'combined'):
        events.extend([ScenarioEvent(incident, 'fault', vehicles[0].id),
                       ScenarioEvent(incident + 12, 'recover', vehicles[0].id)])
    if stress in ('closure', 'combined'):
        pos = (barrier, height // 2)
        events.extend([ScenarioEvent(incident, 'close', position=pos),
                       ScenarioEvent(incident + 18, 'open', position=pos)])
    if stress in ('slow', 'combined'):
        events.extend([ScenarioEvent(incident, 'service_delay', position=next(iter(pickups.values())), value=4),
                       ScenarioEvent(incident, 'move_delay', position=(barrier, height // 4), value=2)])
    return Scenario(
        f'benchmark-{seed}-{fleet}-{kind}-{stress}', grid, vehicles, tuple(orders),
        duration, (0, duration), tasks, 'synthetic', tuple(events),
    )


def with_fleet(scenario: Scenario, size: int, kind='configured') -> Scenario:
    if size < 1 or size > len(scenario.vehicles):
        raise ValueError(f'{scenario.name} 只有 {len(scenario.vehicles)} 台初态车辆，无法选取 {size} 台')
    vehicles = scenario.vehicles[:size]
    if kind != 'configured':
        vehicles = tuple(replace(v, kind=(('omni', 'diff')[i % 2] if kind == 'mixed' else kind))
                         for i, v in enumerate(vehicles))
    return replace(scenario, vehicles=vehicles)
