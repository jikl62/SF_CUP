"""确定性仿真与轨迹记录。"""

from collections import Counter, defaultdict
from dataclasses import replace
from time import perf_counter

from .charging import BATTERY_WORK_SECONDS, CHARGE_POWER_KW, LOW_SOC, ChargingEnergy
from .dispatch import STRATEGIES, Strategy, select_order
from .models import DIRECTIONS, Coord, Direction, Order, Phase, Scenario, TimedAction, Vehicle
from .planning import Planner, ReservationTable
from .station_control import StationControl, idle_relief
from .traffic import arbitrate, check_commit, distance, waiting_cycles


class Simulation:
    def __init__(self, scenario: Scenario, algorithm='astar', *, ablation='full', horizon=24,
                 include_reservations=False, coordination=True, diagnostics=False):
        if algorithm not in ('astar', 'sta', 'whca', 'cdtr'):
            raise ValueError(f'未实现算法: {algorithm}')
        self.scenario = scenario
        self.algorithm = algorithm
        self.horizon = horizon
        self.include_reservations = include_reservations
        self.diagnostics = diagnostics
        self.strategy = STRATEGIES[ablation] if algorithm == 'cdtr' else Strategy(
            rolling=algorithm == 'whca',
        )
        self.ablation = ablation
        self.planner = self._make_planner()
        self.grid = scenario.grid
        stations = (*self.grid.pickups.values(), *self.grid.dropoffs.values())
        self.station_control = StationControl(stations) if coordination else None
        self.staged = set()
        self.plans_this_tick = []
        self.plan_failures = set()
        self.deferred_this_tick = set()
        self.plan_budget = 2_400 if coordination and len(scenario.vehicles) >= 100 else None
        self.last_plan_turn: dict[str, int] = {}
        self.dispatch_limit = 2 if self.plan_budget is not None else None
        self.vehicles = {v.id: Vehicle(v) for v in scenario.vehicles}
        self.orders = {t.id: Order(t) for t in scenario.tasks}
        self.pending: dict[str, Order] = {}
        self.releases = defaultdict(list)
        for order in self.orders.values():
            self.releases[order.spec.release].append(order)
        self.scene_events = defaultdict(list)
        for event in scenario.events:
            self.scene_events[event.tick].append(event)
        self.closed: set[Coord] = set()
        self.service_delay: dict[Coord, int] = {}
        self.move_delay: dict[Coord, int] = {}
        self.charging_energy = ChargingEnergy(self.grid) if scenario.charging else None
        self.charge_arrivals = {}
        self.charge_destinations = {}
        self.charge_exiting = set()
        self.tick = 0
        self.events: list[dict] = []
        self.history: list[dict] = []
        self.completed: dict[str, int] = {}
        self.totals = Counter()
        self.heat: dict[Coord, float] = {}
        self.decision_ms = []
        self.elapsed_by_tick = []
        self.planner_expansions: Counter = Counter()
        self.cycle_ticks: dict[tuple[str, ...], int] = {}
        self.reported_cycles: set[tuple[str, ...]] = set()
        self.peak_wait = 0
        self.wall_seconds = 0.0

    def _make_planner(self):
        # 滚动策略复用窗口规划。CDTR 的道路热度在需要时由调度器另外传入。
        algorithm = self.algorithm
        if algorithm == 'cdtr':
            algorithm = 'whca' if self.strategy.rolling else 'sta'
        grid = self.scenario.grid
        if getattr(self, 'closed', None):
            grid = replace(grid, blocked=grid.blocked | self.closed)
        return Planner(grid, algorithm, horizon=self.horizon)

    def _event(self, kind, vehicle=None, order=None, pos=None, **extra):
        event = {'tick': self.tick, 'kind': kind, **extra}
        if vehicle is not None:
            event['vehicle'] = vehicle.spec.id
        if order is not None:
            event['task'] = order.spec.id
        if pos is not None:
            event['pos'] = list(pos)
        self.events.append(event)

    def _phase(self, vehicle, phase):
        vehicle.phase = phase
        if vehicle.order is not None:
            self.orders[vehicle.order].phase = phase

    def _release(self):
        for order in self.releases[self.tick]:
            order.phase = Phase.PENDING
            self.pending[order.spec.id] = order
            self._event('released', order=order)

    def _external_events(self):
        for event in self.scene_events[self.tick]:
            if event.kind in ('fault', 'recover'):
                vehicle = self.vehicles[event.vehicle_id]
                vehicle.fault = event.kind == 'fault'
                vehicle.path.clear()
                vehicle.parking = None
                vehicle.motion = 'fault' if vehicle.fault else 'idle'
                self._event(event.kind, vehicle, pos=vehicle.position)
                # 载货或正在取放的车辆保留订单，恢复后原地续作。
                if vehicle.fault and vehicle.phase == Phase.TO_PICKUP and vehicle.action is None:
                    order = self.orders[vehicle.order]
                    self._phase(vehicle, Phase.PENDING)
                    order.owner = None
                    self.pending[order.spec.id] = order
                    self._event('unassigned', vehicle, order, vehicle.position)
                    vehicle.order = None
                    vehicle.recent_positions.clear()
            elif event.kind in ('close', 'open'):
                if event.kind == 'close':
                    self.closed.add(event.position)
                else:
                    self.closed.discard(event.position)
                self.planner = self._make_planner()
                if self.charging_energy is not None:
                    self.charging_energy = ChargingEnergy(self.grid, self.closed)
                for vehicle in self.vehicles.values():
                    if any(a.destination == event.position for a in vehicle.path):
                        vehicle.path.clear()
                    if event.kind == 'close' and vehicle.charge_goal == event.position:
                        vehicle.path.clear()
                        if vehicle.position != event.position:
                            vehicle.charge_goal = None
                            self.charge_arrivals.pop(vehicle.spec.id, None)
                self._event(event.kind, pos=event.position)
            else:
                delays = self.service_delay if event.kind == 'service_delay' else self.move_delay
                delays[event.position] = event.value
                self._event(event.kind, pos=event.position, value=event.value)

    def _assign(self):
        if not self.pending:
            return
        station_use = Counter()
        for vehicle in self.vehicles.values():
            if vehicle.order is not None:
                task = self.orders[vehicle.order].spec
                station_use[task.dropoff if vehicle.loaded else task.pickup] += 1
        ready = {tid: order for tid, order in self.pending.items()
                 if order.spec.predecessor is None or order.spec.predecessor in self.completed}
        candidates = self.vehicles.values()
        if self.dispatch_limit is not None and ready:
            idle = [v for v in candidates if v.order is None and not v.fault and v.action is None
                    and v.charge_goal is None and v.spec.id not in self.charge_exiting]
            if not idle:
                return
            pickups = tuple({o.spec.pickup for o in ready.values()
                             if station_use[o.spec.pickup] < self.dispatch_limit and o.spec.pickup not in self.closed})
            if not pickups:
                return
            occupied = {v.position: v for v in candidates}
            pickup_cells = set(pickups)
            # 在大车队中，按可服务工位的距离优先考察车辆，避免按编号塞满起始通道。
            def accessible(v):
                return (v.position in pickup_cells or any(
                    p not in occupied and p not in self.closed for p in self.grid.neighbors(v.position)
                ))

            candidates = sorted(
                (v for v in idle if accessible(v)),
                key=lambda v: (min(distance(v.position, p) for p in pickups), v.spec.id),
            )
        for vehicle in candidates:
            if not ready:
                break
            if (vehicle.order is not None or vehicle.fault or vehicle.action is not None
                    or vehicle.charge_goal is not None or vehicle.spec.id in self.charge_exiting):
                continue
            if self.charging_energy is not None and vehicle.soc < LOW_SOC:
                continue
            order = select_order(
                vehicle, ready, self.tick, self.strategy, self.heat, station_use,
                self.charging_energy, self.service_delay,
                self.dispatch_limit, self.closed if self.dispatch_limit is not None else (),
            )
            if order is None:
                continue
            del self.pending[order.spec.id]
            del ready[order.spec.id]
            vehicle.parking = None
            vehicle.path.clear()
            vehicle.order = order.spec.id
            order.owner = vehicle.spec.id
            self._phase(vehicle, Phase.ASSIGNED)
            self._event('assigned', vehicle, order, vehicle.position)
            self._phase(vehicle, Phase.TO_PICKUP)
            station_use[order.spec.pickup] += 1

    def _send_to_charge(self):
        if self.charging_energy is None:
            return
        for vehicle in self.vehicles.values():
            if (vehicle.soc >= LOW_SOC or vehicle.order is not None or vehicle.fault or
                    vehicle.charge_goal is not None or vehicle.action is not None):
                continue
            available = vehicle.soc * BATTERY_WORK_SECONDS
            closest = self.charging_energy.nearest_charger(vehicle.position, vehicle.spec,
                                                           vehicle.heading, available)
            if closest is None:
                continue
            station, _ = closest
            vehicle.path.clear()
            vehicle.parking = None
            vehicle.charge_goal = station

    def _charge_targets(self, occupants):
        requests = defaultdict(list)
        for vehicle in self.vehicles.values():
            station = vehicle.charge_goal
            if station is not None and vehicle.position != station:
                requests[station].append(vehicle)
        targets = {}
        for station, vehicles in requests.items():
            if station in self.closed:
                continue
            queue = self.grid.charger_queues.get(station, ())
            for vehicle in vehicles:
                if vehicle.position not in queue:
                    self.charge_arrivals.pop(vehicle.spec.id, None)
            for rank, point in enumerate(queue):
                vid = occupants.get(point)
                if vid is not None and self.vehicles[vid].charge_goal == station:
                    tie = rank if station in self.grid.charger_exits else 0
                    self.charge_arrivals.setdefault(vid, (self.tick, tie, vid))
            claimed = set()
            ordered = sorted(vehicles, key=lambda v: self.charge_arrivals.get(
                v.spec.id, (float('inf'), distance(v.position, station), v.spec.id),
            ))
            for vehicle in ordered:
                if vehicle.fault:
                    continue
                vid = vehicle.spec.id
                if (vid == ordered[0].spec.id and station not in occupants
                        and (not queue or vehicle.position == queue[0])):
                    targets[vid] = station
                    continue
                slots = queue[:queue.index(vehicle.position) + 1] if vehicle.position in queue else queue
                target = next((p for p in slots if p not in claimed and p not in self.closed
                               and occupants.get(p) in (None, vid)), None)
                if target is not None:
                    targets[vid] = target
                    claimed.add(target)
        for vid in self.charge_destinations.keys() | targets.keys():
            if self.charge_destinations.get(vid) != targets.get(vid):
                self.vehicles[vid].path.clear()
                self.vehicles[vid].resume_at = self.tick
        self.charge_destinations = targets
        return targets

    def _task_goal(self, vehicle):
        if vehicle.order is None:
            return None, 0
        task = self.orders[vehicle.order].spec
        if vehicle.loaded:
            return task.dropoff, (task.unloading_seconds or vehicle.spec.unloading_seconds)
        return task.pickup, (task.loading_seconds or vehicle.spec.loading_seconds)

    def _start_service(self, vehicle):
        order = self.orders[vehicle.order]
        if vehicle.phase == Phase.TO_PICKUP and not vehicle.loaded and vehicle.position == order.spec.pickup:
            kind = 'load'
            phase = Phase.LOADING
            elapsed = order.spec.loading_seconds or vehicle.spec.loading_seconds
        elif vehicle.phase == Phase.TO_DROPOFF and vehicle.loaded and vehicle.position == order.spec.dropoff:
            kind = 'unload'
            phase = Phase.UNLOADING
            elapsed = order.spec.unloading_seconds or vehicle.spec.unloading_seconds
        else:
            return
        elapsed += self.service_delay.get(vehicle.position, 0)
        if self.charging_energy is not None and vehicle.soc * BATTERY_WORK_SECONDS + 1e-7 < elapsed:
            vehicle.motion = 'waiting'
            return
        self._phase(vehicle, phase)
        vehicle.action = TimedAction(kind, self.tick, self.tick + elapsed, vehicle.position,
                                     vehicle.position, vehicle.heading)
        vehicle.motion = kind
        vehicle.path.clear()
        vehicle.blocked_for = 0
        self._event(kind + '_start', vehicle, order, vehicle.position, duration=elapsed)

    def _settle(self):
        occupants = None
        exit_claims = set()
        for vehicle in self.vehicles.values():
            if vehicle.fault or vehicle.action is not None:
                continue
            vid = vehicle.spec.id
            if vid in self.charge_exiting and vehicle.position != vehicle.charge_goal:
                self.charge_exiting.remove(vid)
                self.charge_arrivals.pop(vid, None)
                vehicle.charge_goal = None
                vehicle.parking = None
                vehicle.motion = 'idle'
            if vehicle.charge_goal == vehicle.position:
                if vehicle.position in self.closed:
                    vehicle.motion = 'waiting'
                    continue
                if vehicle.soc < 1 - 1e-10:
                    vehicle.motion = 'charge'
                    continue
                if vid not in self.charge_exiting:
                    self._event('charge_end', vehicle, pos=vehicle.position)
                    self.charge_exiting.add(vid)
                vehicle.motion = 'waiting'
                exits = self.grid.charger_exits.get(vehicle.position, ())
                if exits:
                    if occupants is None:
                        occupants = {v.position: v.spec.id for v in self.vehicles.values()}
                    vehicle.parking = next((p for p in exits
                                            if p not in occupants and p not in self.closed and p not in exit_claims), None)
                    if vehicle.parking is None:
                        for point in exits:
                            if point in occupants and point not in self.closed:
                                self._blocked_idle(self.vehicles[occupants[point]])
                        vehicle.motion = 'waiting'
                        continue
                    exit_claims.add(vehicle.parking)
                else:
                    vehicle.parking = self._vacancy(vehicle, excluded=self.grid.charger_queues.get(vehicle.position, ()))
                continue
            if vehicle.parking == vehicle.position:
                vehicle.parking = None
            if vehicle.order is not None and vehicle.parking is None:
                self._start_service(vehicle)

    def _priority(self):
        def key(vehicle):
            deadline = self.orders[vehicle.order].spec.deadline if vehicle.order else float('inf')
            urgency = deadline if self.strategy.urgency else 0
            return (-vehicle.blocked_for, not vehicle.loaded, urgency, vehicle.spec.id)
        return sorted(self.vehicles.values(), key=key)

    def _reserve(self, priority, goals, holds):
        table = ReservationTable()
        for vehicle in priority:
            # 移动在下一整秒抵达。故障车与服务中的车辆则持续占格。
            horizon = (self.horizon if vehicle.fault or vehicle.motion == 'charge' else 1)
            if vehicle.action is not None:
                horizon = max(1, min(self.horizon, vehicle.action.end - self.tick))
            goal = goals[vehicle.spec.id]
            if (goal is None or (vehicle.charge_goal is not None and goal == vehicle.position)) and vehicle.action is None:
                horizon = self.horizon
            table.reserve_position(vehicle.position, self.tick, self.tick + horizon, owner=vehicle.spec.id)
            if vehicle.path:
                table.reserve_plan(vehicle.path, owner=vehicle.spec.id)
                last = vehicle.path[-1]
                goal = goals[vehicle.spec.id]
                hold = holds[vehicle.spec.id]
                if hold and last.destination == goal:
                    table.reserve_position(goal, last.end, last.end + hold, owner=vehicle.spec.id)
        return table

    def _plan_actions(self, priority, goals, holds):
        needs_plan = [
            v for v in priority if goals[v.spec.id] is not None and goals[v.spec.id] != v.position
            and not v.fault and v.action is None and not v.path and self.tick >= v.resume_at
        ]
        if not needs_plan:
            return
        table = self._reserve(priority, goals, holds)
        heat = self.heat if self.strategy.congestion else None
        budget = self.plan_budget
        cold_targets = 0
        if budget is not None:
            # 连续碰壁的旧订单不垄断预算；同秒轮到的车辆保持既有交通优先顺序。
            needs_plan.sort(key=lambda v: self.last_plan_turn.get(v.spec.id, -1))
        for vehicle in needs_plan:
            vid = vehicle.spec.id
            goal = goals[vid]
            hold = holds[vid] if vehicle.parking is None else 0
            if goal in self.closed or (self.scenario.charging and vehicle.soc <= 1e-10):
                vehicle.resume_at = self.tick + 3
                continue
            if vehicle.charge_goal is not None and distance(vehicle.position, goal) == 1:
                x, y = vehicle.position
                heading = Direction(DIRECTIONS.index((goal[0] - x, goal[1] - y)))
                if vehicle.spec.kind == 'diff' and vehicle.heading != heading:
                    step = -1 if (heading - vehicle.heading) % 4 == 3 else 1
                    action = TimedAction('turn', self.tick, self.tick + vehicle.spec.turn_seconds,
                                         vehicle.position, vehicle.position, Direction((vehicle.heading + step) % 4))
                else:
                    action = TimedAction('move', self.tick, self.tick + 1, vehicle.position, goal, vehicle.heading)
                if table.allows(action, vid):
                    vehicle.path = [action]
                    table.reserve_plan(vehicle.path, owner=vid)
                    self.totals['plans'] += 1
                continue
            fields = self.planner.distance_fields
            cold = fields is not None and goal not in fields.cache
            if budget is not None and (budget <= 0 or cold and cold_targets):
                self.totals['deferred_plans'] += 1
                self.deferred_this_tick.add(vid)
                if self.diagnostics:
                    self.plans_this_tick.append({'vehicle': vid, 'goal': list(goal),
                                                 'expansions': 0, 'outcome': 'deferred'})
                continue
            planning_started = perf_counter() if self.diagnostics else 0
            if budget is not None:
                self.last_plan_turn[vid] = self.tick
            vehicle.path = self.planner.plan(
                vehicle.position, vehicle.heading, goal, self.tick, vehicle.spec, table,
                congestion=heat, hold=hold,
                expansion_budget=budget,
            )
            if budget is not None:
                budget -= self.planner.expansions
                cold_targets += int(cold)
            self.planner_expansions[vid] = max(self.planner_expansions[vid], self.planner.expansions)
            self.totals['plans'] += 1
            if not vehicle.path:
                self.totals['empty_plans'] += 1
                self.plan_failures.add(vid)
            if self.diagnostics:
                if not vehicle.path:
                    outcome = 'no_path'
                elif all(a.kind == 'wait' for a in vehicle.path):
                    outcome = 'wait'
                else:
                    outcome = 'goal' if vehicle.path[-1].destination == goal else 'partial'
                self.plans_this_tick.append({
                    'vehicle': vid, 'goal': list(goal), 'expansions': self.planner.expansions,
                    'outcome': outcome, 'elapsed_ms': (perf_counter() - planning_started) * 1000,
                })
            if vehicle.path:
                table.reserve_plan(vehicle.path, owner=vid)
                last = vehicle.path[-1]
                if last.destination == goal and hold:
                    table.reserve_position(goal, last.end, last.end + hold, owner=vid)
            else:
                vehicle.resume_at = self.tick + 3

    def _vacancy(self, vehicle, occupied=None, excluded=()):
        if occupied is None:
            occupied = {v.position for v in self.vehicles.values()}
        stations = set(self.grid.pickups.values()) | set(self.grid.dropoffs.values()) | set(self.grid.chargers)
        return next((p for p in self.grid.neighbors(vehicle.position)
                     if p not in occupied and p not in stations and p not in self.closed and p not in excluded), None)

    def _stage_requests(self, goals, holds, occupants):
        self.staged.clear()
        control = self.station_control
        if control is None:
            return
        for vid, staging, exit_id in control.clear_approaches(
                self.grid, self.vehicles, occupants, self.closed, goals):
            vehicle = self.vehicles[vid]
            vehicle.path.clear()
            vehicle.parking = staging
            vehicle.resume_at = self.tick
            goals[vid], holds[vid] = staging, 0
            self._event('station_yield', vehicle, pos=staging, exiting=exit_id)
        denied = control.allocate(self.vehicles, goals, occupants)
        claimed = set(occupants)
        for vid in denied:
            vehicle = self.vehicles[vid]
            if vehicle.fault or vehicle.action is not None:
                continue
            goal = goals[vid]
            span = distance(vehicle.position, goal)
            if span > 2:
                continue
            self.staged.add(vid)
            staging = self._vacancy(vehicle, claimed, control.approaches) if span <= 1 else None
            if staging is not None:
                claimed.add(staging)
            # 等待只保留原业务阶段。在工位口触发实际可执行的侧移。
            chosen = staging if staging is not None else None
            if chosen is None or (vehicle.path and vehicle.path[-1].destination != chosen):
                vehicle.path.clear()
            if chosen is not None:
                vehicle.parking = chosen
            goals[vid], holds[vid] = chosen, 0

    def _free_packed_vehicles(self, priority, goals, holds, occupants):
        if self.station_control is None:
            return
        claimed = set()
        protected = self.station_control.approaches | set(self.grid.chargers)
        for vehicle in priority:
            vid = vehicle.spec.id
            if (vehicle.order is None or vehicle.fault or vehicle.action is not None
                    or vehicle.blocked_for < 3 or vehicle.path or vid in self.staged
                    or goals[vid] in (None, vehicle.position)
                    or any(p not in occupants for p in self.grid.neighbors(vehicle.position)
                           if p not in self.closed)):
                continue
            result = idle_relief(self.grid, self.vehicles, occupants, claimed, self.closed, vehicle, protected)
            if result is None:
                continue
            idle, destination = result
            idle.parking = destination
            idle.resume_at = self.tick
            goals[idle.spec.id], holds[idle.spec.id] = destination, 0
            claimed.add(destination)
            self.totals['idle_reliefs'] += 1
            self._event('idle_yield', idle, pos=destination, requesting=vid)
        for station, vid in self.station_control.admission.items():
            vehicle = self.vehicles[vid]
            if vehicle.blocked_for < 3 or vehicle.path or vehicle.action is not None:
                continue
            approaches = [p for p in self.grid.neighbors(station) if p not in self.closed]
            if not approaches or any(p not in occupants for p in approaches):
                continue
            for p in approaches:
                blocker = self.vehicles[occupants[p]]
                if blocker.spec.id == vid:
                    continue
                self._blocked_idle(blocker)
                if blocker.parking is not None and blocker.parking not in claimed:
                    goals[blocker.spec.id], holds[blocker.spec.id] = blocker.parking, 0
                    claimed.add(blocker.parking)
                    break

    def _blocked_idle(self, vehicle):
        if (vehicle.order is None and vehicle.action is None and
                vehicle.charge_goal is None and not vehicle.fault and vehicle.parking is None):
            protected = self.station_control.approaches if self.station_control else ()
            vehicle.parking = self._vacancy(vehicle, excluded=protected) or self._vacancy(vehicle)

    def _intentions(self):
        priority = self._priority()
        occupants = {v.position: v.spec.id for v in priority}
        goals = {}
        holds = {}
        dependencies = {}
        charge_targets = self._charge_targets(occupants) if self.charging_energy is not None else {}
        for vehicle in priority:
            vid = vehicle.spec.id
            goal, hold = self._task_goal(vehicle)
            if vehicle.charge_goal is not None:
                goal, hold = charge_targets.get(vid), 0
            if vehicle.parking is not None:
                goal, hold = vehicle.parking, 0
            goals[vid], holds[vid] = goal, hold + self.service_delay.get(goal, 0)
            occupant = occupants.get(goal)
            if occupant is not None and occupant != vid and not vehicle.fault:
                self._blocked_idle(self.vehicles[occupant])
                nearby = distance(vehicle.position, goal) <= 1 if self.station_control else True
                if nearby and self.vehicles[occupant].parking is None:
                    dependencies[vid] = occupant
        for vehicle in priority:
            if vehicle.parking is not None:
                goals[vehicle.spec.id] = vehicle.parking
        self._stage_requests(goals, holds, occupants)
        self._free_packed_vehicles(priority, goals, holds, occupants)
        self._plan_actions(priority, goals, holds)
        proposals = {}
        for vehicle in priority:
            vid = vehicle.spec.id
            if vehicle.fault:
                vehicle.motion = 'fault'
                continue
            if vehicle.action is not None:
                continue
            if vehicle.charge_goal == vehicle.position and vehicle.motion == 'charge':
                continue
            if not vehicle.path:
                vehicle.motion = 'waiting' if goals[vid] is not None or vehicle.charge_goal or vid in self.staged else 'idle'
                continue
            action = vehicle.path[0]
            if action.start != self.tick or action.origin != vehicle.position:
                vehicle.path.clear()
                vehicle.motion = 'replanning'
                continue
            vehicle.path.pop(0)
            if (self.charging_energy is not None and action.kind != 'wait'
                    and vehicle.soc * BATTERY_WORK_SECONDS + 1e-7 < action.end - action.start):
                vehicle.path.clear()
                vehicle.motion = 'waiting'
                continue
            delay = self.move_delay.get(action.destination, 0) if action.kind == 'move' else 0
            if delay and not vehicle.blocked_for:
                vehicle.path.clear()
                vehicle.action = TimedAction('delay', self.tick, self.tick + delay, vehicle.position,
                                             vehicle.position, vehicle.heading)
                vehicle.motion = 'waiting'
                continue
            if action.kind == 'move':
                proposals[vid] = action.destination
                vehicle.motion = 'move'
            elif action.kind == 'turn':
                vehicle.action = action
                vehicle.motion = 'turn'
                self._event('turn_start', vehicle, pos=vehicle.position,
                            duration=action.end - action.start, heading=int(action.heading))
            else:
                vehicle.motion = 'waiting'
        return priority, proposals, dependencies

    def _execute(self, capture):
        start = perf_counter()
        self.plans_this_tick = []
        self.plan_failures.clear()
        self.deferred_this_tick.clear()
        self._send_to_charge()
        self._assign()
        dispatched = perf_counter()
        self._settle()
        priority, proposals, dependencies = self._intentions()
        planned = perf_counter()
        before = {v.spec.id: v.position for v in priority}
        decision = arbitrate(self.grid, before, proposals, list(before), self.closed)
        self.totals['rejected_moves'] += len(decision.rejected)
        for vid, reason in decision.rejected.items():
            vehicle = self.vehicles[vid]
            vehicle.path.clear()
            vehicle.motion = 'blocked'
            if vehicle.blocked_for in (0, 7):
                self._event('blocked', vehicle, pos=proposals[vid], reason=reason)
            if reason == 'occupied' and vehicle.blocked_for >= 2:
                self._blocked_idle(self.vehicles[decision.dependencies[vid]])
        frame = self._frame([]) if capture else None
        after = before | decision.accepted
        check_commit(self.grid, before, after, self.closed)
        moved = set(decision.accepted)
        for vid, destination in decision.accepted.items():
            vehicle = self.vehicles[vid]
            vehicle.position = destination
            self.totals['loaded_distance' if vehicle.loaded else 'empty_distance'] += 1
        self._account(priority, moved)
        dependencies.update(decision.dependencies)
        self._detect_deadlock({v: o for v, o in dependencies.items() if v not in moved and o not in moved})
        if frame is not None:
            frame['traffic'] = {'wait_for': dependencies}
            if self.diagnostics:
                frame['traffic'].update({
                    'plans': self.plans_this_tick,
                    'rejections': {
                        vid: {'reason': reason, 'destination': list(proposals[vid]),
                              'blocker': decision.dependencies.get(vid)}
                        for vid, reason in decision.rejected.items()
                    },
                    'wait_causes': {
                        v.spec.id: (
                            'station_admission' if v.spec.id in self.staged else
                            'planning_deferred' if v.spec.id in self.deferred_this_tick else
                            'planning_no_path' if v.spec.id in self.plan_failures else
                            'waiting_for_vehicle' if v.spec.id in dependencies else 'planned_wait'
                        )
                        for v in priority if v.motion in ('waiting', 'blocked', 'replanning')
                    },
                    'decision_stages_ms': {'dispatch': (dispatched - start) * 1000,
                                           'intentions': (planned - dispatched) * 1000,
                                           'commit': (perf_counter() - planned) * 1000},
                })
            if self.include_reservations and self.algorithm != 'astar':
                frame['traffic']['reservations'] = {
                    v.spec.id: [
                        {'start': a.start, 'end': a.end, 'origin': list(a.origin),
                         'destination': list(a.destination), 'kind': a.kind}
                        for a in v.path[:self.horizon]
                    ]
                    for v in priority if v.path
                }
        self.decision_ms.append((perf_counter() - start) * 1000)
        return frame

    def _account(self, priority, moved):
        for vehicle in priority:
            vid = vehicle.spec.id
            if vehicle.fault:
                if vehicle.action is not None:
                    vehicle.action = replace(vehicle.action, end=vehicle.action.end + 1)
                continue
            if vehicle.motion == 'charge':
                vehicle.soc = min(1.0, vehicle.soc + CHARGE_POWER_KW / BATTERY_WORK_SECONDS)
                self.totals['charge_vehicle_seconds'] += 1
                continue
            working = vid in moved or (vehicle.action is not None and vehicle.action.kind != 'delay')
            if working:
                vehicle.blocked_for = 0
                self.totals['working_vehicle_seconds'] += 1
                self.totals['energy_vehicle_seconds'] += 1
                if self.charging_energy is not None:
                    vehicle.soc = max(0.0, vehicle.soc - 1 / BATTERY_WORK_SECONDS)
            elif vehicle.order is not None or vehicle.parking is not None or vehicle.charge_goal is not None:
                vehicle.blocked_for += 1
                self.totals['wait_vehicle_seconds'] += 1
                self.peak_wait = max(self.peak_wait, vehicle.blocked_for)
                if vehicle.blocked_for % 12 == 0:
                    vehicle.path.clear()
                    self._event('long_wait', vehicle, pos=vehicle.position, seconds=vehicle.blocked_for)
            if vid in moved and vehicle.order is not None:
                recent = vehicle.recent_positions
                recent.append(vehicle.position)
                del recent[:-8]
                if (len(recent) == 8 and recent[:4] == recent[4:]
                        and self.tick - vehicle.last_oscillation >= 8):
                    vehicle.last_oscillation = self.tick
                    self.totals['oscillations'] += 1
                    self._event('oscillation', vehicle, pos=vehicle.position)
            if vehicle.loaded:
                self.totals['loaded_vehicle_seconds'] += 1
        if self.strategy.congestion:
            self.heat = {p: value * 0.85 for p, value in self.heat.items() if value > 0.08}
            for vehicle in priority:
                p = vehicle.position
                self.heat[p] = self.heat.get(p, 0.0) + (0.5 if vehicle.spec.id in moved else 1.0)

    def _detect_deadlock(self, dependencies):
        self.cycle_ticks = {c: self.cycle_ticks.get(c, 0) + 1 for c in waiting_cycles(dependencies)}
        self.reported_cycles.intersection_update(self.cycle_ticks)
        for cycle, elapsed in self.cycle_ticks.items():
            if elapsed >= 6 and cycle not in self.reported_cycles:
                self.reported_cycles.add(cycle)
                self.totals['deadlocks'] += 1
                self._event('deadlock', cycle=list(cycle))
                for vid in reversed(cycle):
                    vehicle = self.vehicles[vid]
                    if not vehicle.fault and vehicle.action is None:
                        vehicle.parking = self._vacancy(vehicle)
                        if vehicle.parking is not None:
                            vehicle.path.clear()
                            self._event('yield', vehicle, pos=vehicle.parking)
                            break

    def _finish_actions(self):
        for vehicle in self.vehicles.values():
            action = vehicle.action
            if action is None or action.end != self.tick or vehicle.fault:
                continue
            vehicle.action = None
            vehicle.motion = 'idle'
            if action.kind == 'turn':
                vehicle.heading = action.heading
                self._event('turn_end', vehicle, pos=vehicle.position, heading=int(action.heading))
            elif action.kind == 'load':
                order = self.orders[vehicle.order]
                if vehicle.position != order.spec.pickup or order.phase != Phase.LOADING:
                    raise AssertionError('取笼地点或状态错误')
                vehicle.loaded = True
                self._phase(vehicle, Phase.TO_DROPOFF)
                self._event('load_end', vehicle, order, vehicle.position)
            elif action.kind == 'unload':
                self._complete(vehicle)

    def _complete(self, vehicle):
        order = self.orders[vehicle.order]
        if (not vehicle.loaded or vehicle.position != order.spec.dropoff
                or order.phase != Phase.UNLOADING or order.spec.id in self.completed):
            raise AssertionError('非法放笼或重复完成')
        self._phase(vehicle, Phase.COMPLETED)
        order.completed = self.tick
        self.completed[order.spec.id] = self.tick
        self._event('completed', vehicle, order, vehicle.position)
        vehicle.loaded = False
        vehicle.order = None
        vehicle.phase = Phase.PENDING
        vehicle.recent_positions.clear()

    def check_invariants(self):
        owners = {v.order: v.spec.id for v in self.vehicles.values() if v.order is not None}
        if len(owners) != sum(v.order is not None for v in self.vehicles.values()):
            raise AssertionError('同一订单同时属于多车')
        assigned_phases = {Phase.ASSIGNED, Phase.TO_PICKUP, Phase.LOADING, Phase.TO_DROPOFF, Phase.UNLOADING}
        expected = {tid: order.owner for tid, order in self.orders.items() if order.phase in assigned_phases}
        if owners != expected:
            raise AssertionError('车辆和订单的归属记录不一致')
        if set(self.pending) != {tid for tid, order in self.orders.items() if order.phase == Phase.PENDING}:
            raise AssertionError('待派订单与状态记录不一致')
        if set(self.completed) != {tid for tid, order in self.orders.items() if order.phase == Phase.COMPLETED}:
            raise AssertionError('完成量与订单状态不一致')

    def _frame(self, events):
        return {
            'tick': self.tick,
            'vehicles': [
                {'id': v.spec.id, 'pos': list(v.position), 'heading': int(v.heading), 'kind': v.spec.kind,
                 'task': v.order, 'phase': v.phase.value if v.order is not None else 'IDLE',
                 'motion': v.motion, 'loaded': v.loaded, 'soc': round(v.soc, 6)}
                for v in self.vehicles.values()
            ],
            'events': events,
            'metrics': {
                'completed': len(self.completed),
                'backlog': self.totals['released'] - len(self.completed),
                'rejected': self.totals['rejected_moves'],
                'deadlocks': self.totals['deadlocks'],
            },
        }

    def run(self, on_frame=None, *, keep_trace=True, verify_state=True):
        start = perf_counter()
        logged = 0
        for self.tick in range(self.scenario.duration + 1):
            self._finish_actions()
            self._release()
            self._external_events()
            self.totals['released'] += len(self.releases[self.tick])
            # 帧展示时刻 t 的实际位置。调度事件追加到同一时刻，
            # 动作终点在 t+1 帧才对外可见。
            capture = keep_trace or on_frame is not None
            if self.tick < self.scenario.duration:
                frame = self._execute(capture)
            else:
                frame = self._frame([]) if capture else None
            if verify_state:
                self.check_invariants()
            if frame is not None:
                frame['events'] = self.events[logged:]
                if keep_trace:
                    self.history.append(frame)
                if on_frame is not None:
                    on_frame(frame)
            logged = len(self.events)
            self.elapsed_by_tick.append(perf_counter() - start)
        self.wall_seconds = perf_counter() - start
        return self
