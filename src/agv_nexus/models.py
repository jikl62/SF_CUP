"""场景输入及仿真与规划共享的数据契约。"""

from dataclasses import dataclass, field
from enum import Enum, IntEnum

Coord = tuple[int, int]


class Direction(IntEnum):
    E = 0
    S = 1
    W = 2
    N = 3


DIRECTIONS = ((1, 0), (0, 1), (-1, 0), (0, -1))


class Phase(str, Enum):
    CREATED = 'CREATED'
    PENDING = 'PENDING'
    ASSIGNED = 'ASSIGNED'
    TO_PICKUP = 'TO_PICKUP'
    LOADING = 'LOADING'
    TO_DROPOFF = 'TO_DROPOFF'
    UNLOADING = 'UNLOADING'
    COMPLETED = 'COMPLETED'
    FAILED = 'FAILED'
    CANCELLED = 'CANCELLED'


@dataclass(frozen=True)
class Grid:
    width: int
    height: int
    blocked: frozenset[Coord] = frozenset()
    pickups: dict[str, Coord] = field(default_factory=dict)
    dropoffs: dict[str, Coord] = field(default_factory=dict)
    chargers: tuple[Coord, ...] = ()
    charger_queues: dict[Coord, tuple[Coord, ...]] = field(default_factory=dict)
    card_for_drop: dict[str, str] = field(default_factory=dict)

    cards: dict[str, Coord] = field(default_factory=dict)
    charger_exits: dict[Coord, tuple[Coord, ...]] = field(default_factory=dict)
    charger_ids: dict[Coord, str] = field(default_factory=dict)

    def free(self, pos: Coord) -> bool:
        x, y = pos
        return 0 <= x < self.width and 0 <= y < self.height and pos not in self.blocked

    def neighbors(self, pos: Coord):
        x, y = pos
        for dx, dy in DIRECTIONS:
            target = (x + dx, y + dy)
            if self.free(target):
                yield target


@dataclass(frozen=True)
class VehicleSpec:
    id: str
    kind: str
    position: Coord
    heading: Direction = Direction.E
    soc: float = 1.0

    def __post_init__(self):
        if self.kind not in ('omni', 'diff') or not 0 <= self.soc <= 1:
            raise ValueError(f'车辆 {self.id} 的车型或电量无效')

    @property
    def loading_seconds(self) -> int:
        return 8 if self.kind == 'omni' else 7

    @property
    def unloading_seconds(self) -> int:
        return 6

    @property
    def turn_seconds(self) -> int:
        return 3 if self.kind == 'omni' else 2

    @property
    def purchase_price(self) -> int:
        return 70_000 if self.kind == 'omni' else 55_000


@dataclass(frozen=True)
class TaskSpec:
    id: str
    pickup: Coord
    dropoff: Coord
    release: int
    departure: int | None = None
    latest: int | None = None
    priority: int = 1
    vehicle_id: str | None = None
    loading_seconds: int | None = None
    unloading_seconds: int | None = None
    flow: str = ''
    arrival_batch: str = ''
    departure_batch: str = ''
    predecessor: str | None = None

    @property
    def deadline(self) -> int:
        return min(t for t in (self.release + 900, self.departure, self.latest) if t is not None)


@dataclass(frozen=True)
class ScenarioEvent:
    tick: int
    kind: str
    vehicle_id: str | None = None
    position: Coord | None = None
    value: int | None = None


@dataclass(frozen=True)
class Scenario:
    name: str
    grid: Grid
    vehicles: tuple[VehicleSpec, ...]
    tasks: tuple[TaskSpec, ...]
    duration: int
    window: tuple[int, int]
    target: int | None = None
    source: str = 'synthetic'
    events: tuple[ScenarioEvent, ...] = ()
    charging: bool = False

    def __post_init__(self):
        start, end = self.window
        if self.grid.width < 1 or self.grid.height < 1 or not 0 <= start < end <= self.duration:
            raise ValueError('地图大小或计量窗无效')
        vehicles = {v.id for v in self.vehicles}
        if len(vehicles) != len(self.vehicles):
            raise ValueError('车辆 ID 重复')
        starts = {v.position for v in self.vehicles}
        if len(starts) != len(self.vehicles) or any(not self.grid.free(p) for p in starts):
            raise ValueError('车辆初始位置重叠或不可通行')
        if len({t.id for t in self.tasks}) != len(self.tasks):
            raise ValueError('订单 ID 重复')
        known_tasks = {t.id: t for t in self.tasks}
        for task in self.tasks:
            if not (self.grid.free(task.pickup) and self.grid.free(task.dropoff)):
                raise ValueError(f'任务 {task.id} 的取放笼点不可通行')
            if not 0 <= task.release <= self.duration or task.deadline < task.release:
                raise ValueError(f'任务 {task.id} 的释放或截止时间无效')
            if task.vehicle_id is not None and task.vehicle_id not in vehicles:
                raise ValueError(f'任务 {task.id} 的指定车辆不存在')
            if any(n is not None and n < 1 for n in (task.loading_seconds, task.unloading_seconds)):
                raise ValueError(f'任务 {task.id} 的作业时间必须为正整数')
            chain = {task.id}
            previous = task.predecessor
            while previous is not None:
                if previous not in known_tasks or previous in chain:
                    raise ValueError(f'任务 {task.id} 的前序关系无效')
                chain.add(previous)
                previous = known_tasks[previous].predecessor
        self._validate_events(vehicles)

    def _validate_events(self, vehicles):
        for event in self.events:
            if not 0 <= event.tick <= self.duration:
                raise ValueError(f'事件时间越界: {event.tick}')
            if event.kind in ('fault', 'recover'):
                if event.vehicle_id not in vehicles:
                    raise ValueError(f'事件车辆不存在: {event.vehicle_id}')
            elif event.kind in ('close', 'open', 'service_delay', 'move_delay'):
                if event.position is None or not self.grid.free(event.position):
                    raise ValueError(f'事件位置无效: {event.position}')
                if event.kind.endswith('_delay') and (event.value is None or event.value < 0):
                    raise ValueError(f'事件延迟无效: {event.value}')
            else:
                raise ValueError(f'未知事件: {event.kind}')


@dataclass(frozen=True)
class TimedAction:
    kind: str
    start: int
    end: int
    origin: Coord
    destination: Coord
    heading: Direction


@dataclass
class Order:
    spec: TaskSpec
    phase: Phase = Phase.CREATED
    owner: str | None = None
    completed: int | None = None


@dataclass
class Vehicle:
    spec: VehicleSpec
    position: Coord = field(init=False)
    heading: Direction = field(init=False)
    soc: float = field(init=False)
    order: str | None = None
    phase: Phase = Phase.PENDING
    motion: str = 'idle'
    loaded: bool = False
    fault: bool = False
    path: list[TimedAction] = field(default_factory=list)
    action: TimedAction | None = None
    blocked_for: int = 0
    charge_goal: Coord | None = None
    resume_at: int = 0
    parking: Coord | None = None
    last_oscillation: int = -8
    recent_positions: list[Coord] = field(default_factory=list)

    def __post_init__(self):
        self.position = self.spec.position
        self.heading = self.spec.heading
        self.soc = self.spec.soc
