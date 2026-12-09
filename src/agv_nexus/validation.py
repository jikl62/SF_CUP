"""从逐秒轨迹独立复核位置、作业顺序和完工口径。"""

from collections import Counter, defaultdict
from dataclasses import dataclass, field

from .charging import BATTERY_WORK_SECONDS, CHARGE_POWER_KW, LOW_SOC, ChargingEnergy
from .models import Coord, Scenario

INPUT_EVENTS = frozenset(('fault', 'recover', 'close', 'open', 'service_delay', 'move_delay'))


@dataclass
class ValidationReport:
    errors: list[str] = field(default_factory=list)
    frames: int = 0
    collision_count: int = 0
    completed: dict[str, int] = field(default_factory=dict)
    on_time: int = 0
    late: int = 0
    unfinished: int = 0

    @property
    def passed(self) -> bool:
        return not self.errors

    @property
    def ok(self) -> bool:
        return self.passed

    @property
    def makespan(self) -> int | None:
        if self.unfinished or not self.completed:
            return None
        return max(self.completed.values())

    def to_dict(self) -> dict:
        return {
            'passed': self.passed,
            'frames': self.frames,
            'collision_count': self.collision_count,
            'completed': dict(self.completed),
            'on_time': self.on_time,
            'late': self.late,
            'unfinished': self.unfinished,
            'makespan': self.makespan,
            'errors': list(self.errors),
        }


@dataclass
class Work:
    kind: str
    start: int
    duration: int
    position: Coord
    paused: int = 0
    heading: int | None = None


def _position(raw) -> Coord | None:
    if isinstance(raw, (tuple, list)) and len(raw) == 2 and all(type(n) is int for n in raw):
        return raw[0], raw[1]
    return None


def _heading(raw) -> bool:
    return type(raw) is int and 0 <= raw < 4


class TraceValidator:
    """流式复核运行记录，内存与车辆、任务和异常数有关。"""

    def __init__(self, scenario: Scenario):
        self.scenario = scenario
        self.vehicles = {vehicle.id: vehicle for vehicle in scenario.vehicles}
        self.tasks = {task.id: task for task in scenario.tasks}
        self.external = defaultdict(list)
        self.releases = defaultdict(set)
        for event in scenario.events:
            self.external[event.tick].append(event)
        for task in scenario.tasks:
            self.releases[task.release].add(task.id)
        self.report = ValidationReport(unfinished=len(self.tasks))
        self.tick = -1
        self.positions = {}
        self.headings = {}
        self.battery = {v.id: v.soc for v in self.vehicles.values()}
        self.charging = set()
        self.charge_bays: dict[str, Coord] = {}
        self.charge_waits: dict[str, tuple[Coord, tuple[int, int, str]]] = {}
        grid = scenario.grid
        self.charge_entries = {
            point: (bay, rank if bay in grid.charger_exits else 0)
            for bay, queue in grid.charger_queues.items()
            for rank, point in enumerate(queue)
        }
        self.charge_energy = ChargingEnergy(scenario.grid) if scenario.charging else None
        self.fault = set()
        self.closed = set()
        self.service_delay = {}
        self.released = set()
        self.work: dict[str, Work] = {}
        self.carried: set[str] = set()
        self.task_by_vehicle: dict[str, str] = {}
        self.vehicle_by_task: dict[str, str] = {}

    def _error(self, message):
        # 大场景中的坏轨迹可能每秒都出错，保留首批细节即可定位。
        if len(self.report.errors) < 100:
            self.report.errors.append(f't={self.tick}: {message}')

    def _collision(self, message, count=1):
        self.report.collision_count += count
        self._error(message)

    def _read_vehicles(self, frame):
        positions = {}
        headings = {}
        records = {}
        occupants: dict[Coord, list[str]] = defaultdict(list)
        rows = frame.get('vehicles', ())
        if not isinstance(rows, (list, tuple)):
            self._error('帧内车辆记录应为数组')
            rows = ()
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get('id'), str):
                self._error('车辆记录格式无效')
                continue
            vid = row['id']
            if vid not in self.vehicles or vid in records:
                self._error(f'车辆 {vid} 未登记或重复记录')
                continue
            records[vid] = row
            pos = _position(row.get('pos'))
            if pos is None or not self.scenario.grid.free(pos):
                self._error(f'车辆 {vid} 在地图外或进入障碍格 {pos}')
            if pos is not None:
                others = occupants[pos]
                if others:
                    self._collision(f'车辆 {others} 与 {vid} 同格 {pos}', len(others))
                others.append(vid)
                positions[vid] = pos
            heading = row.get('heading')
            if not _heading(heading):
                self._error(f'车辆 {vid} 朝向无效')
            else:
                headings[vid] = heading
            if row.get('kind') != self.vehicles[vid].kind:
                self._error(f'车辆 {vid} 车型与初态不一致')
        if records.keys() != self.vehicles.keys():
            self._error('帧内车辆集合与初态不一致')
        return positions, headings, records

    def _motion(self, positions, headings):
        edges = {}
        for vid, new in positions.items():
            spec = self.vehicles[vid]
            if self.tick == 0:
                if new != spec.position or headings.get(vid) != int(spec.heading):
                    self._error(f'车辆 {vid} 初始位置或朝向不符')
                continue
            old = self.positions.get(vid)
            if vid in self.work:
                action = self.work[vid]
                if vid in self.fault:
                    action.paused += 1
                if new != action.position:
                    self._error(f'车辆 {vid} 在 {action.kind} 时离开占用格')
            if old is None or old == new:
                continue
            dx, dy = new[0] - old[0], new[1] - old[1]
            if abs(dx) + abs(dy) != 1:
                self._error(f'车辆 {vid} 未按每秒一格的四邻接规则移动')
            if new in self.closed:
                self._error(f'车辆 {vid} 进入封闭格 {new}')
            if vid in self.fault:
                self._error(f'车辆 {vid} 在故障时移动')
            if (new, old) in edges:
                self._collision(f'车辆 {edges[new, old]} 与 {vid} 对向交换 {old} 和 {new}')
            edges[old, new] = vid
            if spec.kind == 'diff':
                heading = self.headings.get(vid)
                if heading is None or (dx, dy) != ((1, 0), (0, 1), (-1, 0), (0, -1))[heading]:
                    self._error(f'差速车 {vid} 未朝前移动')

    def _battery(self, positions, records):
        if not self.scenario.charging:
            return
        for vid, row in records.items():
            expected = self.battery[vid]
            if self.tick and vid not in self.fault:
                moved = positions.get(vid) != self.positions.get(vid)
                if vid in self.charging:
                    if moved:
                        self._error(f'车辆 {vid} 在充电期间驶离充电位')
                    expected = min(1.0, expected + CHARGE_POWER_KW / BATTERY_WORK_SECONDS)
                elif moved or vid in self.work:
                    expected -= 1 / BATTERY_WORK_SECONDS
                    if expected < -1e-9:
                        self._error(f'车辆 {vid} 在本步可用电量不足')
                    expected = max(0.0, expected)
            self.battery[vid] = expected
            value = row.get('soc')
            # 回放仅保留六位小数。使用独立累计值避免逐帧四舍五入误差叠加。
            if type(value) not in (int, float) or not 0 <= value <= 1 or abs(value - expected) > 1e-6:
                self._error(f'车辆 {vid} 的电量与行驶、作业或充电动作不一致')

    def _charge_stations(self, positions, records):
        if not self.scenario.charging:
            return
        self.charging = {vid for vid, row in records.items() if row.get('motion') == 'charge'}
        grid = self.scenario.grid
        for vid, bay in tuple(self.charge_bays.items()):
            if positions.get(vid) != bay:
                if self.battery[vid] < 1 - 1 / BATTERY_WORK_SECONDS - 1e-9:
                    self._error(f'车辆 {vid} 未充满即离开充电位')
                exits = grid.charger_exits.get(bay)
                if exits and positions.get(vid) not in exits:
                    self._error(f'车辆 {vid} 未使用规定的充电退出格')
                del self.charge_bays[vid]
            elif (vid not in self.charging and vid not in self.fault and bay not in self.closed
                    and self.tick < self.scenario.duration and self.battery[vid] < 1 - 1e-9):
                self._error(f'车辆 {vid} 在充满前停止充电')
            if positions.get(vid) == bay and vid in self.task_by_vehicle:
                self._error(f'车辆 {vid} 未离开充电位即接单')

        next_waits = {}
        for vid, position in positions.items():
            if vid in self.charge_bays or vid in self.task_by_vehicle or self.battery[vid] >= LOW_SOC - 1e-9:
                continue
            previous = self.charge_waits.get(vid)
            entry = self.charge_entries.get(position)
            if entry is not None:
                bay, rank = entry
                next_waits[vid] = previous if previous and previous[0] == bay else (bay, (self.tick, rank, vid))
            elif previous and position == previous[0]:
                next_waits[vid] = previous  # 已从等待格移入充电位，保留最初的排队时刻。
        self.charge_waits = next_waits
        heads = {}
        for bay, arrival in next_waits.values():
            heads[bay] = min(heads.get(bay, arrival), arrival)
        for vid in self.charging:
            bay = positions.get(vid)
            if (bay not in grid.chargers or bay in self.closed
                    or vid in self.fault
                    or vid in self.task_by_vehicle or vid in self.work):
                self._error(f'车辆 {vid} 在不合法的位置或状态充电')
                continue
            if self.tick < self.scenario.duration and self.battery[vid] >= 1 - 1e-9:
                self._error(f'车辆 {vid} 满电后仍执行充电动作')
            if vid not in self.charge_bays:
                head = heads.get(bay)
                if head is not None and head[-1] != vid:
                    self._error(f'车辆 {vid} 未按先到先充次序开始充电')
                self.charge_bays[vid] = bay
                self.charge_waits.pop(vid, None)

    def _event_position(self, event, positions, expected=None):
        vid = event.get('vehicle')
        pos = _position(event.get('pos'))
        if pos is None or positions.get(vid) != pos or (expected is not None and pos != expected):
            self._error(f'事件 {event.get("kind")} 的车辆 {vid} 位置不符')
            return None
        return pos

    def _complete_work(self, event, positions, headings):
        kind = event['kind']
        work_kind = {'completed': 'unload', 'load_end': 'load', 'turn_end': 'turn'}[kind]
        vid = event.get('vehicle')
        action = self.work.get(vid)
        expected = action.position if action is not None else None
        if self._event_position(event, positions, expected) is None:
            return
        if action is None or action.kind != work_kind:
            self._error(f'车辆 {vid} 缺少对应的 {work_kind} 开始事件')
            return
        if self.tick != action.start + action.duration + action.paused:
            self._error(f'车辆 {vid} 的 {work_kind} 持续时间与规则不符')
        if work_kind == 'turn':
            if action.heading != headings.get(vid) or event.get('heading') != action.heading:
                self._error(f'车辆 {vid} 转向结果与计划朝向不一致')
            del self.work[vid]
            return
        task = self.tasks.get(event.get('task'))
        if task is None or self.task_by_vehicle.get(vid) != task.id:
            self._error(f'车辆 {vid} 的 {kind} 事件没有合法订单归属')
            return
        del self.work[vid]
        if kind == 'load_end':
            self.carried.add(vid)
            return
        if vid not in self.carried or task.id in self.report.completed:
            self._error(f'订单 {task.id} 未取笼或被重复完成')
            return
        del self.task_by_vehicle[vid]
        del self.vehicle_by_task[task.id]
        self.carried.remove(vid)
        self.report.completed[task.id] = self.tick

    def _start_work(self, event, positions, headings):
        kind = event['kind'].removesuffix('_start')
        vid = event.get('vehicle')
        spec = self.vehicles.get(vid)
        if spec is None or vid in self.work or vid in self.fault:
            self._error(f'车辆 {vid} 无法开始 {kind}')
            return
        heading = None
        if kind == 'turn':
            expected_pos = None
            duration = spec.turn_seconds
            heading = event.get('heading')
            old_heading = headings.get(vid)
            if not _heading(heading) or old_heading is None or (heading - old_heading) % 4 not in (1, 3):
                self._error(f'车辆 {vid} 的转向不是一次 90 度旋转')
        else:
            tid = event.get('task')
            task = self.tasks.get(tid)
            if task is None or self.task_by_vehicle.get(vid) != tid:
                self._error(f'车辆 {vid} 的 {kind} 没有合法订单归属')
                return
            if (vid in self.carried) != (kind == 'unload'):
                self._error(f'车辆 {vid} 的 {kind} 与载货阶段不符')
                return
            if kind == 'load':
                expected_pos = task.pickup
                duration = task.loading_seconds or spec.loading_seconds
            else:
                expected_pos = task.dropoff
                duration = task.unloading_seconds or spec.unloading_seconds
            duration += self.service_delay.get(expected_pos, 0)
        pos = self._event_position(event, positions, expected_pos)
        recorded_duration = event.get('duration')
        if type(recorded_duration) is not int or recorded_duration != duration:
            self._error(f'车辆 {vid} 的 {kind} 记录了错误的作业时长')
        if pos is not None:
            self.work[vid] = Work(kind, self.tick, duration, pos, heading=heading)

    def _ownership(self, event, positions, headings):
        kind = event['kind']
        vid, tid = event.get('vehicle'), event.get('task')
        task = self.tasks.get(tid)
        if task is None or vid not in self.vehicles:
            self._error(f'事件 {kind} 引用未知车辆或订单')
            return
        if self._event_position(event, positions) is None:
            return
        if kind == 'assigned':
            if (tid not in self.released or tid in self.vehicle_by_task or tid in self.report.completed
                    or vid in self.task_by_vehicle or vid in self.fault or vid in self.work
                    or (task.predecessor is not None and task.predecessor not in self.report.completed)
                    or (task.vehicle_id is not None and task.vehicle_id != vid)):
                self._error(f'订单 {tid} 无法分配给车辆 {vid}')
                return
            if self.charge_energy is not None:
                spec = self.vehicles[vid]
                load = task.loading_seconds or spec.loading_seconds
                unload = task.unloading_seconds or spec.unloading_seconds
                work = load + unload + self.service_delay.get(task.pickup, 0) + self.service_delay.get(task.dropoff, 0)
                if self.battery[vid] < LOW_SOC - 1e-10 or not self.charge_energy.can_accept(
                    positions[vid], headings.get(vid, spec.heading), spec, task.pickup, task.dropoff,
                    work, self.battery[vid] * BATTERY_WORK_SECONDS,
                ):
                    self._error(f'车辆 {vid} 派单时的电量不足以完成 {tid} 并前往可达充电位')
            self.task_by_vehicle[vid] = tid
            self.vehicle_by_task[tid] = vid
        else:
            if self.task_by_vehicle.get(vid) != tid or vid in self.carried or vid in self.work:
                self._error(f'订单 {tid} 无法从车辆 {vid} 转移')
                return
            del self.task_by_vehicle[vid]
            del self.vehicle_by_task[tid]

    def _inputs(self, events, positions):
        released = [event.get('task') for event in events if event['kind'] == 'released']
        required = self.releases.get(self.tick, set())
        if set(released) != required or len(released) != len(required):
            self._error('释放事件与场景订单的释放时刻不一致')
        self.released.update(required)
        observed = [(e['kind'], e.get('vehicle'), _position(e.get('pos')) if 'pos' in e else None,
                     e.get('value')) for e in events if e['kind'] in INPUT_EVENTS]
        required_events = []
        changed_grid = False
        for event in self.external.get(self.tick, ()):
            pos = event.position
            if event.kind in ('fault', 'recover'):
                pos = positions.get(event.vehicle_id)
                if event.kind == 'fault':
                    self.fault.add(event.vehicle_id)
                else:
                    self.fault.discard(event.vehicle_id)
            elif event.kind == 'close':
                self.closed.add(pos)
                changed_grid = True
            elif event.kind == 'open':
                self.closed.discard(pos)
                changed_grid = True
            elif event.kind == 'service_delay':
                self.service_delay[pos] = event.value
            required_events.append((event.kind, event.vehicle_id, pos, event.value))
        if Counter(observed) != Counter(required_events):
            self._error('外部事件与场景输入不一致')
        if changed_grid and self.charge_energy is not None:
            self.charge_energy = ChargingEnergy(self.scenario.grid, self.closed)

    def _read_events(self, frame):
        raw_events = frame.get('events', ())
        if not isinstance(raw_events, (list, tuple)):
            self._error('帧内事件记录应为数组')
            return []
        events = []
        for event in raw_events:
            if (not isinstance(event, dict) or type(event.get('tick')) is not int
                    or event['tick'] != self.tick or not isinstance(event.get('kind'), str)):
                self._error('事件时刻或类型错误')
            elif (any(event.get(key) is not None and not isinstance(event[key], str)
                      for key in ('task', 'vehicle'))
                  or (event['kind'] in INPUT_EVENTS and event.get('value') is not None
                      and type(event['value']) is not int)):
                self._error('事件字段格式错误')
            else:
                events.append(event)
        return events

    def consume(self, frame):
        """核验单帧。位置为时刻 t；当前帧的动作影响 t+1。"""
        self.tick += 1
        self.report.frames += 1
        if not isinstance(frame, dict):
            self._error('轨迹帧应为对象')
            return
        if type(frame.get('tick')) is not int or frame['tick'] != self.tick:
            self._error('轨迹时刻不连续或单位错误')
        positions, headings, records = self._read_vehicles(frame)
        self._motion(positions, headings)
        self._battery(positions, records)
        events = self._read_events(frame)
        heading_changes = {event.get('vehicle') for event in events if event['kind'] == 'turn_end'}
        for vid, heading in headings.items():
            if vid in self.headings and heading != self.headings[vid] and vid not in heading_changes:
                self._error(f'车辆 {vid} 朝向改变却没有完成转向动作')
        for event in events:
            if event['kind'] in ('load_end', 'completed', 'turn_end'):
                self._complete_work(event, positions, headings)
        for vid, action in self.work.items():
            if self.tick >= action.start + action.duration + action.paused:
                self._error(f'车辆 {vid} 的 {action.kind} 到期却没有完成事件')
        self._inputs(events, positions)
        for event in events:
            if event['kind'] == 'unassigned':
                self._ownership(event, positions, headings)
            elif event['kind'] == 'assigned':
                self._ownership(event, positions, headings)
            elif event['kind'] in ('load_start', 'unload_start', 'turn_start'):
                self._start_work(event, positions, headings)
        self._charge_stations(positions, records)
        for vid, row in records.items():
            if row.get('task') != self.task_by_vehicle.get(vid) or row.get('loaded') is not (vid in self.carried):
                self._error(f'车辆 {vid} 的快照与订单归属或载货事件不一致')
            action = self.work.get(vid)
            if vid not in self.task_by_vehicle:
                phase = 'IDLE'
            elif action is not None and action.kind == 'load':
                phase = 'LOADING'
            elif action is not None and action.kind == 'unload':
                phase = 'UNLOADING'
            else:
                phase = 'TO_DROPOFF' if vid in self.carried else 'TO_PICKUP'
            if row.get('phase', phase) != phase:
                self._error(f'车辆 {vid} 的业务阶段与订单或取放笼动作不一致')
        metrics = frame.get('metrics', {})
        if not isinstance(metrics, dict):
            self._error('帧内统计应为对象')
        elif metrics and (metrics.get('completed') != len(self.report.completed)
                        or metrics.get('backlog') != len(self.released) - len(self.report.completed)):
            self._error('帧内完成量或积压量不符合订单守恒')
        self.positions, self.headings = positions, headings

    def finish(self, completed=None) -> ValidationReport:
        """对齐总时长和汇总完成记录，并重算按时率。"""
        if self.report.frames != self.scenario.duration + 1:
            self._error('轨迹帧数与场景总时长不一致')
        if completed is not None and completed != self.report.completed:
            self._error('运行结果的完成订单或完成时刻与轨迹不一致')
        self.report.on_time = sum(self.tasks[tid].deadline >= tick for tid, tick in self.report.completed.items())
        self.report.late = len(self.report.completed) - self.report.on_time
        self.report.unfinished = len(self.tasks) - len(self.report.completed)
        return self.report


def validate_trace(scenario: Scenario, frames, completed=None) -> ValidationReport:
    verifier = TraceValidator(scenario)
    for frame in frames:
        verifier.consume(frame)
    return verifier.finish(completed)


def main(argv=None):
    """脱离仿真入口，从已保存的回放或逐秒轨迹文件重新验收。"""
    import argparse
    import gzip
    import json
    from pathlib import Path

    from .scenario_io import _unique_object, load_scenario
    from .scenarios import benchmark, with_fleet
    from .web_replay import replay_frames

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('trajectory', type=Path, help='回放 JSON 或轨迹 JSONL、JSONL.GZ 文件')
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument('--scenario', type=Path)
    source.add_argument('--synthetic-run', type=Path, help='按合成实验的 run.json 重建对应输入')
    parser.add_argument('--fleet-size', type=int, help='采用场景车辆表的前 N 台车辆')
    parser.add_argument('--vehicle-mix', choices=('configured', 'omni', 'diff', 'mixed'), default='configured')
    parser.add_argument('--summary', type=Path, help='可选的完工时刻字典，用于逐单核对')
    args = parser.parse_args(argv)
    if not args.scenario and (args.fleet_size is not None or args.vehicle_mix != 'configured'):
        parser.error('--fleet-size 和 --vehicle-mix 需要指定 --scenario')
    def frames():
        path = args.trajectory
        if path.suffix == '.json':
            content = json.loads(path.read_text(encoding='utf-8'), object_pairs_hook=_unique_object)
            yield from (replay_frames(content) if isinstance(content, dict) else content)
            return
        open_file = gzip.open if path.suffix == '.gz' else open
        with open_file(path, 'rt', encoding='utf-8') as stream:
            for number, line in enumerate(stream, 1):
                try:
                    yield json.loads(line, object_pairs_hook=_unique_object)
                except ValueError as exc:
                    raise ValueError(f'轨迹第 {number} 行：{exc}') from exc

    try:
        completed = (json.loads(args.summary.read_text(encoding='utf-8'), object_pairs_hook=_unique_object)
                     if args.summary else None)
        if args.synthetic_run:
            run = json.loads(args.synthetic_run.read_text(encoding='utf-8'), object_pairs_hook=_unique_object)
            if not run.get('synthetic_input'):
                parser.error('run.json 未记录可复建的合成场景参数')
            scene = benchmark(**run['synthetic_input'])
        else:
            scene = load_scenario(args.scenario)
            if args.fleet_size is not None or args.vehicle_mix != 'configured':
                fleet = len(scene.vehicles) if args.fleet_size is None else args.fleet_size
                scene = with_fleet(scene, fleet, args.vehicle_mix)
        report = validate_trace(scene, frames(), completed)
    except (EOFError, OSError, KeyError, TypeError, ValueError) as exc:
        parser.exit(2, f'验收输入错误。{exc}\n')
    print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
    return 0 if report.passed else 1


if __name__ == '__main__':
    raise SystemExit(main())
