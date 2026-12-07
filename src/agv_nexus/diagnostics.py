"""从同步轨迹复算等待、订单流转与路口冲突。"""

from collections import Counter
from dataclasses import dataclass, field
from math import ceil

from .models import Coord, Scenario
from .traffic import distance, waiting_cycles
from .validation import TraceValidator

WAITING = frozenset({'waiting', 'blocked', 'replanning'})
PICKUP = 'TO_PICKUP'
DROPOFF = 'TO_DROPOFF'
SERVICE = frozenset({'load', 'unload'})
MOTION_ALIASES = {'loading': 'load', 'unloading': 'unload'}


@dataclass
class VehicleStats:
    counts: Counter = field(default_factory=Counter)
    waits: Counter = field(default_factory=Counter)
    current_wait: int = 0
    max_wait: int = 0
    longest_wait_start: int | None = None
    longest_wait_end: int | None = None
    longest_wait_cell: Coord | None = None
    longest_wait_task: str | None = None
    plan_max_ms: float = 0.0
    plan_max_expansions: int = 0
    last_plan_key: tuple | None = None
    plan_attempt_streak: int = 0
    plan_time_sum_ms: float = 0.0
    plan_expansions_sum: int = 0
    current_deferral_ticks: int = 0
    last_deferral_tick: int | None = None

    def record_wait(self, tick, pos, task):
        self.current_wait += 1
        self.counts['wait_seconds'] += 1
        if self.current_wait > self.max_wait:
            if tick + 1 - self.current_wait != self.longest_wait_start:
                self.longest_wait_task = task
                self.longest_wait_start = tick + 1 - self.current_wait
                self.longest_wait_cell = pos
            self.max_wait = self.current_wait
            self.longest_wait_end = tick + 1


@dataclass
class OrderStats:
    counts: Counter = field(default_factory=Counter)
    assignments: list[tuple[int, str]] = field(default_factory=list)
    pending_since: int | None = None
    first_pickup: int | None = None
    picked_up: int | None = None
    first_dropoff: int | None = None
    completed: int | None = None
    assigned_vehicle: str | None = None


@dataclass
class CellStats:
    counts: Counter = field(default_factory=Counter)
    incoming: Counter = field(default_factory=Counter)
    outgoing: Counter = field(default_factory=Counter)
    rejection_reasons: Counter = field(default_factory=Counter)
    rejected_directions: Counter = field(default_factory=Counter)
    peak_local_queue: int = 0


class RunDiagnostics:
    """每次只保留相邻两帧及统计状态，适用于压缩的正式逐秒轨迹。"""

    def __init__(self, scenario: Scenario):
        self.scenario = scenario
        self.vehicles = {v.id: VehicleStats() for v in scenario.vehicles}
        self.orders = {t.id: OrderStats() for t in scenario.tasks}
        self.tasks = {t.id: t for t in scenario.tasks}
        self.cells: dict[Coord, CellStats] = {}
        self.links = Counter()
        self.wait_reasons = Counter()
        self.reported_wait_causes = Counter()
        self.wait_phases = Counter()
        self.cycles = Counter()
        self.current_cycles = Counter()
        self.max_cycles = Counter()
        self.planning = Counter()
        self.plan_times: list[float] = []
        self.rejection_reasons = Counter()
        self.station_labels = self._stations()
        self.pending_depth = 0
        self.peak_pending = 0
        self.last_frame = None
        self.frames = 0
        self.observability = Counter()
        self.stage_times = Counter()
        self.stage_max_times = Counter()
        self.first_progress = None
        self.last_progress = 0
        self.max_no_completion = 0
        self.metric_rejected = None
        self.validator = TraceValidator(scenario)

    def _stations(self):
        labels = {}
        station_groups = (
            ('pickup', self.scenario.grid.pickups.items()),
            ('dropoff', self.scenario.grid.dropoffs.items()),
            ('charger', ((str(i), p) for i, p in enumerate(self.scenario.grid.chargers, 1))),
        )
        for role, locations in station_groups:
            for name, pos in locations:
                labels.setdefault(pos, []).append(f'{role}:{name}')
        return labels

    def cell(self, pos):
        if pos not in self.cells:
            self.cells[pos] = CellStats()
        return self.cells[pos]

    def consume(self, frame):
        self.validator.consume(frame)
        self.frames += 1
        if self.last_frame is not None:
            self._interval(self.last_frame, frame)
        self._events(frame)
        self.peak_pending = max(self.peak_pending, self.pending_depth)
        self.last_frame = frame

    def _events(self, frame):
        tick = frame['tick']
        rejected = frame.get('metrics', {}).get('rejected')
        if rejected is not None:
            self.metric_rejected = rejected
        for event in frame.get('events', ()):
            task, vehicle = event.get('task'), event.get('vehicle')
            order, car = self.orders.get(task), self.vehicles.get(vehicle)
            kind = event['kind']
            if kind == 'blocked' and event.get('pos') is not None:
                self.cell(tuple(event['pos'])).counts['sampled_rejection_events'] += 1
            if kind == 'deadlock':
                self.observability['engine_deadlock_events'] += 1
                for member in event.get('cycle', []):
                    if member in self.vehicles:
                        self.vehicles[member].counts['engine_deadlock_events'] += 1
            if kind == 'oscillation' and car is not None:
                car.counts['oscillation_events'] += 1
            if order is None:
                continue
            if kind == 'released':
                order.pending_since = tick
                self.pending_depth += 1
            elif kind == 'assigned':
                if order.pending_since is not None:
                    order.counts['pending_seconds'] += tick - order.pending_since
                    order.pending_since = None
                    self.pending_depth -= 1
                order.assignments.append((tick, vehicle))
                order.assigned_vehicle = vehicle
                if car is not None:
                    car.counts['assigned_orders'] += 1
            elif kind == 'unassigned':
                order.pending_since = tick
                self.pending_depth += 1
                order.assigned_vehicle = None
                if car is not None:
                    car.counts['unassigned_orders'] += 1
            elif kind == 'load_start':
                order.first_pickup = tick if order.first_pickup is None else order.first_pickup
            elif kind == 'load_end':
                order.picked_up = tick
            elif kind == 'unload_start':
                order.first_dropoff = tick if order.first_dropoff is None else order.first_dropoff
            elif kind == 'completed':
                order.completed = tick
                order.assigned_vehicle = None
                if car is not None:
                    car.counts['completed_orders'] += 1
                    if tick <= self.tasks[task].deadline:
                        car.counts['on_time_orders'] += 1
                self.max_no_completion = max(self.max_no_completion, tick - self.last_progress)
                self.first_progress = tick if self.first_progress is None else self.first_progress
                self.last_progress = tick

    def _interval(self, previous, current):
        tick = previous['tick']
        rows = {v['id']: v for v in previous['vehicles']}
        next_positions = {v['id']: tuple(v['pos']) for v in current['vehicles']}
        traffic = previous.get('traffic', {})
        dependencies = traffic.get('wait_for', {})
        causes = traffic.get('wait_causes', {})
        if 'wait_causes' in traffic:
            self.observability['ticks_with_wait_causes'] += 1
        active_wait = {}
        local_queue = Counter()
        for vehicle, row in rows.items():
            if vehicle not in next_positions or vehicle not in self.vehicles:
                continue
            motion, phase = row.get('motion'), row.get('phase')
            motion = MOTION_ALIASES.get(motion, motion)
            pos = tuple(row['pos'])
            next_pos = next_positions[vehicle]
            car = self.vehicles[vehicle]
            counts = car.counts
            cell = self.cell(pos)
            cell.counts['occupied_seconds'] += 1
            order = self.orders.get(row.get('task'))
            if row.get('task') is not None:
                counts['task_seconds'] += 1
            else:
                counts['unassigned_seconds'] += 1
                if motion == 'idle' and self.pending_depth:
                    counts['idle_with_pending_seconds'] += 1
            if motion in SERVICE:
                counts[f'{motion}_seconds'] += 1
                cell.counts[f'{motion}_seconds'] += 1
                if order is not None:
                    order.counts[f'{motion}_seconds'] += 1
            elif motion in ('turn', 'charge', 'fault', 'idle'):
                counts[f'{motion}_seconds'] += 1
            if next_pos != pos:
                self._movement(vehicle, row, pos, next_pos, order)
            elif motion in WAITING:
                self._waiting(tick, vehicle, row, pos, order, rows, dependencies, local_queue, active_wait)
                if vehicle in causes:
                    self.reported_wait_causes[causes[vehicle]] += 1
                    car.counts[f'cause_{causes[vehicle]}_seconds'] += 1
            else:
                car.current_wait = 0
        for station, depth in local_queue.items():
            cell = self.cell(station)
            cell.peak_local_queue = max(depth, cell.peak_local_queue)
        self._track_cycles(active_wait)
        self._telemetry(tick, traffic, rows)

    def _movement(self, vehicle, row, pos, next_pos, order):
        car = self.vehicles[vehicle]
        car.current_wait = 0
        steps = distance(pos, next_pos)
        counter = 'loaded_distance' if row.get('loaded') else 'empty_distance'
        car.counts[counter] += steps
        if order is not None:
            order.counts[counter] += steps
        unit = f'{next_pos[0] - pos[0]},{next_pos[1] - pos[1]}'
        self.cell(pos).outgoing[unit] += 1
        self.cell(next_pos).incoming[unit] += 1

    def _waiting(self, tick, vehicle, row, pos, order, rows, deps, local_queue, active_wait):
        motion, phase = row['motion'], row['phase']
        self.wait_phases[phase] += 1
        car = self.vehicles[vehicle]
        car.record_wait(tick, pos, row.get('task'))
        car.waits[phase] += 1
        cell = self.cell(pos)
        cell.counts['wait_seconds'] += 1
        if motion == 'blocked':
            car.counts['rejected_move_seconds'] += 1
            cell.counts['rejected_origin_seconds'] += 1
        if order is not None:
            order.counts['wait_seconds'] += 1
            order.counts[f'wait_{phase.lower()}_seconds'] += 1
            task = self.tasks[row['task']]
            goal = {PICKUP: task.pickup, DROPOFF: task.dropoff}.get(phase)
            if goal is not None and goal != pos and distance(goal, pos) <= 2:
                self.cell(goal).counts['local_queue_vehicle_seconds'] += 1
                local_queue[goal] += 1
        blocker = deps.get(vehicle)
        if blocker in rows and blocker != vehicle:
            other = rows[blocker]
            active_wait[vehicle] = blocker
            self.links[vehicle, blocker] += 1
            self.vehicles[blocker].counts['attributed_blocker_seconds'] += 1
            other_pos = tuple(other['pos'])
            self.cell(other_pos).counts['attributed_blocker_seconds'] += 1
            reason = self._blocker_category(other_pos, other)
        else:
            reason = 'no_dependency_observed'
        self.wait_reasons[reason] += 1
        car.waits[reason] += 1

    def _blocker_category(self, pos, vehicle):
        motion = vehicle.get('motion')
        motion = MOTION_ALIASES.get(motion, motion)
        if motion in SERVICE:
            return 'service_occupancy'
        if motion in WAITING and pos in self.station_labels:
            return 'stalled_on_station'
        if motion in WAITING:
            return 'waiting_vehicle'
        if motion == 'fault':
            return 'fault_vehicle'
        return 'other_vehicle_state'

    def _track_cycles(self, waiting):
        active = waiting_cycles(waiting)
        for cycle in active:
            self.cycles[cycle] += 1
        self.current_cycles = Counter({c: self.current_cycles[c] + 1 for c in active})
        for cycle, length in self.current_cycles.items():
            self.max_cycles[cycle] = max(length, self.max_cycles[cycle])

    def _telemetry(self, tick, traffic, vehicles):
        if 'rejections' in traffic:
            self.observability['ticks_with_explicit_rejections'] += 1
        if 'plans' in traffic:
            self.observability['ticks_with_plan_statistics'] += 1
        if 'decision_stages_ms' in traffic:
            self.observability['ticks_with_stage_timings'] += 1
        for stage, elapsed in traffic.get('decision_stages_ms', {}).items():
            self.stage_times[stage] += elapsed
            self.stage_max_times[stage] = max(self.stage_max_times[stage], elapsed)
        for vehicle, info in traffic.get('rejections', {}).items():
            self.observability['explicit_rejections'] += 1
            reason = info.get('reason', 'unknown')
            self.rejection_reasons[reason] += 1
            destination = info.get('destination')
            if destination is not None:
                cell = self.cell(tuple(destination))
                cell.counts['exact_rejection_target'] += 1
                cell.rejection_reasons[reason] += 1
                if vehicle in vehicles:
                    x, y = vehicles[vehicle]['pos']
                    cell.rejected_directions[f'{destination[0] - x},{destination[1] - y}'] += 1
        for info in traffic.get('plans', ()):
            outcome = info.get('outcome', 'unknown')
            self.planning[outcome] += 1
            elapsed = info.get('elapsed_ms')
            if elapsed is not None:
                self.plan_times.append(elapsed)
            car = self.vehicles.get(info.get('vehicle'))
            if car is None:
                continue
            car.counts['plan_records'] += 1
            if outcome in ('no_path', 'deferred', 'partial'):
                car.counts[f'plans_{outcome}'] += 1
            if outcome == 'deferred':
                car.current_deferral_ticks = (
                    car.current_deferral_ticks + 1 if car.last_deferral_tick == tick - 1 else 1
                )
                car.last_deferral_tick = tick
                car.counts['max_consecutive_planning_deferrals'] = max(
                    car.counts['max_consecutive_planning_deferrals'], car.current_deferral_ticks,
                )
                continue
            row = vehicles.get(info['vehicle'], {})
            key = (row.get('task'), tuple(row.get('pos', ())), tuple(info.get('goal') or ()))
            car.plan_attempt_streak = car.plan_attempt_streak + 1 if key == car.last_plan_key else 1
            car.last_plan_key = key
            car.counts['max_plan_streak_at_same_pose'] = max(
                car.counts['max_plan_streak_at_same_pose'], car.plan_attempt_streak,
            )
            if elapsed is not None:
                car.plan_max_ms = max(car.plan_max_ms, elapsed)
                car.plan_time_sum_ms += elapsed
            car.plan_expansions_sum += info.get('expansions') or 0
            car.plan_max_expansions = max(car.plan_max_expansions, info.get('expansions') or 0)

    def result(self):
        validation = self.validator.finish()
        duration = self.scenario.duration
        vehicle_rows = self._vehicle_rows()
        order_rows = self._order_rows()
        cell_rows = self._cell_rows()
        dependency_rows = [
            {'vehicle': waiter, 'observed_blocker': blocker, 'attributed_vehicle_seconds': seconds}
            for (waiter, blocker), seconds in self.links.most_common()
        ]
        elapsed = sorted(self.plan_times)
        stage_is_present = self.observability['ticks_with_stage_timings']
        summary = {
            'scenario': self.scenario.name,
            'source': self.scenario.source,
            'duration': duration,
            'fleet': len(self.vehicles),
            'orders': len(self.orders),
            'validation': validation.to_dict(),
            'never_assigned': sum(not state.assignments for state in self.orders.values()),
            'vehicles_with_no_completions': sum(not row['completed_orders'] for row in vehicle_rows),
            'first_completion_second': self.first_progress,
            'longest_interval_without_completion_seconds': max(
                self.max_no_completion, duration - self.last_progress,
            ),
            'peak_released_unassigned_orders': self.peak_pending,
            'wait_vehicle_seconds': sum(self.wait_phases.values()),
            'wait_by_phase': dict(self.wait_phases),
            'observed_wait_attribution': dict(self.wait_reasons),
            'reported_wait_causes': dict(self.reported_wait_causes),
            'rejected_moves': self.metric_rejected,
            'rejections_by_reason': dict(self.rejection_reasons),
            'engine_deadlock_events': self.observability['engine_deadlock_events'],
            'observed_wait_cycle_ticks': [
                {'vehicles': cycle, 'ticks': ticks, 'max_continuous_seconds': self.max_cycles[cycle]}
                for cycle, ticks in self.cycles.most_common()
            ],
            'plan_records_by_outcome': dict(self.planning),
            'plan_ms_p95': elapsed[max(0, ceil(len(elapsed) * .95) - 1)] if elapsed else None,
            'plan_ms_max': elapsed[-1] if elapsed else None,
            'max_continuous_planning_deferral_seconds': (
                max((row['max_consecutive_planning_deferrals'] for row in vehicle_rows), default=0)
                if self.observability['ticks_with_plan_statistics'] else None
            ),
            'decision_stages_ms': {
                name: {'total': round(total, 4), 'max': round(self.stage_max_times[name], 4)}
                for name, total in self.stage_times.items()
            } if stage_is_present else None,
            'observability': {
                'action_intervals': self.frames - 1,
                'ticks_with_explicit_rejections': self.observability['ticks_with_explicit_rejections'],
                'explicit_rejections': self.observability['explicit_rejections'],
                'ticks_with_plan_statistics': self.observability['ticks_with_plan_statistics'],
                'ticks_with_stage_timings': stage_is_present,
                'ticks_with_wait_causes': self.observability['ticks_with_wait_causes'],
                'sampled_vs_exact_rejection_targets': {
                    'sampled': sum(row['sampled_rejection_events'] for row in cell_rows),
                    'exact': sum(row['exact_rejection_target'] for row in cell_rows),
                },
            },
            'optimistic_completion_upper_bound': completion_upper_bound(self.scenario),
        }
        return {
            'summary': summary, 'vehicles': vehicle_rows, 'orders': order_rows,
            'cells': cell_rows, 'dependencies': dependency_rows,
        }

    def _vehicle_rows(self):
        rows = []
        numeric_fields = (
            'assigned_orders', 'unassigned_orders', 'completed_orders', 'on_time_orders', 'task_seconds',
            'wait_seconds', 'rejected_move_seconds', 'attributed_blocker_seconds', 'empty_distance',
            'loaded_distance', 'load_seconds', 'unload_seconds', 'turn_seconds', 'charge_seconds',
            'fault_seconds', 'idle_seconds', 'unassigned_seconds', 'idle_with_pending_seconds',
            'oscillation_events', 'engine_deadlock_events', 'plan_records', 'plans_no_path',
            'plans_partial', 'plans_deferred', 'max_plan_streak_at_same_pose',
            'max_consecutive_planning_deferrals',
            'cause_station_admission_seconds', 'cause_planning_no_path_seconds',
            'cause_waiting_for_vehicle_seconds', 'cause_planned_wait_seconds',
        )
        for spec in self.scenario.vehicles:
            state = self.vehicles[spec.id]
            start_cell = state.longest_wait_cell
            row = {
                'vehicle': spec.id, 'kind': spec.kind,
                **{key: state.counts[key] for key in numeric_fields},
                'max_continuous_wait_seconds': state.max_wait,
                'longest_wait_start': state.longest_wait_start,
                'longest_wait_end': state.longest_wait_end,
                'longest_wait_cell': f'{start_cell[0]},{start_cell[1]}' if start_cell else None,
                'longest_wait_task': state.longest_wait_task,
                'waiting_to_pickup_seconds': state.waits[PICKUP],
                'waiting_to_dropoff_seconds': state.waits[DROPOFF],
                'plan_max_expansions': state.plan_max_expansions,
                'plan_expansions_total': state.plan_expansions_sum,
                'plan_ms_total': round(state.plan_time_sum_ms, 4) if state.counts['plan_records'] else None,
                'plan_max_ms': round(state.plan_max_ms, 4) if state.counts['plan_records'] else None,
            }
            rows.append(row)
        return sorted(rows, key=lambda row: (-row['wait_seconds'], row['vehicle']))

    def _order_rows(self):
        rows = []
        duration = self.scenario.duration
        for spec in self.scenario.tasks:
            state = self.orders[spec.id]
            pending = state.counts['pending_seconds']
            if state.pending_since is not None:
                pending += duration - state.pending_since
            complete = state.completed
            rows.append({
                'task': spec.id, 'release': spec.release, 'deadline': spec.deadline,
                'first_assigned': state.assignments[0][0] if state.assignments else None,
                'last_assigned': state.assignments[-1][0] if state.assignments else None,
                'assignments': ';'.join(f'{tick}={vehicle}' for tick, vehicle in state.assignments),
                'current_vehicle': state.assigned_vehicle,
                'loading_started': state.first_pickup, 'loading_completed': state.picked_up,
                'unloading_started': state.first_dropoff, 'completed': complete,
                'state': self._order_state(state),
                'on_time': complete <= spec.deadline if complete is not None else None,
                'deadline_missed': complete > spec.deadline if complete is not None else duration >= spec.deadline,
                'observed_lead_seconds': (complete if complete is not None else duration) - spec.release,
                'pending_seconds': pending, 'wait_seconds': state.counts['wait_seconds'],
                'waiting_to_pickup_seconds': state.counts['wait_to_pickup_seconds'],
                'waiting_to_dropoff_seconds': state.counts['wait_to_dropoff_seconds'],
                'empty_distance': state.counts['empty_distance'], 'loaded_distance': state.counts['loaded_distance'],
                'load_seconds': state.counts['load_seconds'], 'unload_seconds': state.counts['unload_seconds'],
            })
        return rows

    @staticmethod
    def _order_state(state):
        if state.completed is not None:
            return 'COMPLETED'
        if state.assigned_vehicle is None:
            return 'PENDING'
        if state.first_dropoff is not None:
            return 'UNLOADING'
        if state.picked_up is not None:
            return DROPOFF
        if state.first_pickup is not None:
            return 'LOADING'
        return PICKUP

    def _cell_rows(self):
        numeric_fields = (
            'occupied_seconds', 'load_seconds', 'unload_seconds', 'wait_seconds',
            'rejected_origin_seconds', 'attributed_blocker_seconds', 'local_queue_vehicle_seconds',
            'sampled_rejection_events', 'exact_rejection_target',
        )
        rows = []
        for pos in self.cells.keys() | self.station_labels.keys():
            cell = self.cells.get(pos, CellStats())
            neighbors = tuple(self.scenario.grid.neighbors(pos))
            is_axis_lane = len(neighbors) == 2 and distance(*neighbors) == 2 and (
                neighbors[0][0] == neighbors[1][0] or neighbors[0][1] == neighbors[1][1]
            )
            rows.append({
                'x': pos[0], 'y': pos[1], 'adjacent_open_cells': len(neighbors),
                'topology': 'lane' if is_axis_lane else 'branch' if len(neighbors) >= 3 else 'other',
                'stations': '|'.join(self.station_labels.get(pos, ())),
                **{name: cell.counts[name] for name in numeric_fields},
                'peak_local_queue': cell.peak_local_queue,
                'entries': sum(cell.incoming.values()), 'exits': sum(cell.outgoing.values()),
                'entries_by_direction': self._compact(cell.incoming),
                'exits_by_direction': self._compact(cell.outgoing),
                'exact_rejections_by_reason': self._compact(cell.rejection_reasons),
                'exact_rejections_by_direction': self._compact(cell.rejected_directions),
            })
        return sorted(rows, key=lambda r: (-r['wait_seconds'], -r['exact_rejection_target'], r['x'], r['y']))

    @staticmethod
    def _compact(counter):
        return '|'.join(f'{key}={value}' for key, value in sorted(counter.items()))


def completion_upper_bound(scene):
    """保留任务出入点与服务时间的乐观累计产能上界。"""
    if not scene.tasks or not scene.vehicles:
        return 0
    fleet = len(scene.vehicles)
    smallest_loading = min(v.loading_seconds for v in scene.vehicles)
    smallest_unloading = min(v.unloading_seconds for v in scene.vehicles)
    pickups, dropoffs = {t.pickup for t in scene.tasks}, {t.dropoff for t in scene.tasks}
    shortest_return = min(distance(a, b) for a in dropoffs for b in pickups)
    optimistic_task_seconds = sorted(
        distance(t.pickup, t.dropoff) + (t.loading_seconds or smallest_loading)
        + (t.unloading_seconds or smallest_unloading) for t in scene.tasks
    )
    service_budget = fleet * scene.duration
    cumulative = 0
    for count, seconds in enumerate(optimistic_task_seconds, 1):
        cumulative += seconds
        if cumulative + max(0, count - fleet) * shortest_return > service_budget:
            return count - 1
    return len(scene.tasks)


def diagnose(scene, frames):
    diagnostics = RunDiagnostics(scene)
    for frame in frames:
        diagnostics.consume(frame)
    return diagnostics.result()
