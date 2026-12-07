"""读取规范化的场景配置、地图 JSON 及任务与车辆 CSV。"""

import csv
import json
from dataclasses import replace
from pathlib import Path

from .models import Coord, Direction, Grid, Scenario, ScenarioEvent, TaskSpec, VehicleSpec


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f'JSON 字段重复: {key}')
        result[key] = value
    return result


def _read_json(path: Path) -> dict:
    try:
        with path.open(encoding='utf-8-sig') as stream:
            value = json.load(stream, object_pairs_hook=_unique_object)
        if not isinstance(value, dict):
            raise ValueError('需要 JSON 对象')
        return value
    except (OSError, ValueError) as exc:
        raise ValueError(f'{path}: {exc}') from exc


def _point(value) -> Coord:
    if (not isinstance(value, (list, tuple)) or len(value) != 2
            or any(type(axis) is not int for axis in value)):
        raise ValueError(f'坐标必须是两个整数: {value!r}')
    return value[0], value[1]


def _csv_point(x: str, y: str) -> Coord:
    return int(x), int(y)


def _integer(value, name):
    if type(value) is not int:
        raise ValueError(f'{name} 必须是整数')
    return value


def _point_map(values: dict) -> dict[str, Coord]:
    if not isinstance(values, dict) or any(not key.strip() for key in values):
        raise ValueError('站点必须按非空 ID 映射坐标')
    return {name: _point(point) for name, point in values.items()}


def load_grid(path: str | Path) -> Grid:
    path = Path(path)
    raw = _read_json(path)
    try:
        width = _integer(raw['width'], 'width')
        height = _integer(raw['height'], 'height')
        blocked = frozenset(_point(point) for point in raw.get('blocked', []))
        pickups = _point_map(raw.get('pickups', {}))
        dropoffs = _point_map(raw.get('dropoffs', {}))
        cards = _point_map(raw.get('cards', {}))
        chargers = tuple(_point(point) for point in raw.get('chargers', []))
        queues = {}
        for station, values in raw.get('charger_queues', {}).items():
            location = _csv_point(*station.split(','))
            if location in queues or location not in chargers:
                raise ValueError(f'充电排队格的充电位无效或重复: {station}')
            queues[location] = tuple(_point(point) for point in values)
        raw_cards = raw.get('card_for_drop', {})
        if not isinstance(raw_cards, dict):
            raise ValueError('card_for_drop 必须按 D 点 ID 映射 C 卡位 ID')
        for drop, card in raw_cards.items():
            if (drop not in dropoffs or not isinstance(card, str) or not card.strip()
                    or (cards and card not in cards)):
                raise ValueError(f'无效的 D 点与 C 卡位关系: {drop!r}, {card!r}')
        exits = {}
        for station, values in raw.get('charger_exits', {}).items():
            location = _csv_point(*station.split(','))
            if location in exits or location not in chargers:
                raise ValueError(f'充电退出格的充电位无效或重复: {station}')
            points = tuple(_point(point) for point in values)
            if len(set(points)) != len(points) or any(
                    abs(x - location[0]) + abs(y - location[1]) != 1 for x, y in points):
                raise ValueError(f'充电退出格必须是相邻且不重复的格子: {station}')
            exits[location] = points
        charger_ids = {}
        for station, name in raw.get('charger_ids', {}).items():
            location = _csv_point(*station.split(','))
            if location in charger_ids or location not in chargers or not isinstance(name, str) or not name.strip():
                raise ValueError(f'无效的充电位编号: {station!r}, {name!r}')
            charger_ids[location] = name
        if len(set(charger_ids.values())) != len(charger_ids):
            raise ValueError('充电位编号重复')
        grid = Grid(width, height, blocked, pickups, dropoffs, chargers, queues, raw_cards, cards, exits,
                    charger_ids)
        if width < 1 or height < 1:
            raise ValueError('地图宽高必须大于零')
        if any(not (0 <= x < width and 0 <= y < height) for x, y in blocked):
            raise ValueError('障碍格越界')
        if any(not (0 <= x < width and 0 <= y < height) for x, y in cards.values()):
            raise ValueError('发运卡位坐标越界')
        queue_points = [point for points in queues.values() for point in points]
        if len(set((*chargers, *queue_points))) != len(chargers) + len(queue_points):
            raise ValueError('充电位与等候格存在重复或重叠')
        if any(not grid.free(point) for point in (
            *pickups.values(), *dropoffs.values(), *chargers, *queue_points,
            *(p for seq in exits.values() for p in seq),
        )):
            raise ValueError('站点、充电位或等候格越界或位于障碍格')
        return grid
    except (AttributeError, TypeError, KeyError, ValueError) as exc:
        raise ValueError(f'{path}: {exc}') from exc


def _read_csv(path: Path, columns: dict, required: set[str], encoding: str):
    """CSV 中未映射的字段沿用原名，未知的额外列可以保留。"""
    try:
        if (not isinstance(columns, dict)
                or any(not isinstance(v, str) or not v.strip() for v in columns.values())
                or len(set(columns.values())) != len(columns)):
            raise ValueError('字段映射需从规范名称指向互异的原始表头')
        with path.open(encoding=encoding, newline='') as stream:
            reader = csv.DictReader(stream, strict=True)
            headers = reader.fieldnames or []
            if any(not field.strip() for field in headers) or len(set(headers)) != len(headers):
                raise ValueError('CSV 表头为空或存在重复列')
            missing = {columns.get(name, name) for name in required} - set(headers)
            missing.update(set(columns.values()) - set(headers))
            if missing:
                raise ValueError('缺少表头: ' + ', '.join(sorted(missing)))
            aliases = {csv_key: key for key, csv_key in columns.items()}
            mapped_headers = [aliases.get(key, key) for key in headers]
            if len(set(mapped_headers)) != len(mapped_headers):
                raise ValueError('映射后 CSV 表头发生冲突')
            for values in reader:
                if None in values or any(value is None for value in values.values()):
                    raise ValueError(f'第 {reader.line_num} 行的列数与表头不符')
                yield reader.line_num, {aliases.get(key, key): value.strip() for key, value in values.items()}
    except (LookupError, OSError, ValueError, csv.Error) as exc:
        raise ValueError(f'{path}: {exc}') from exc


def _optional_int(row: dict, name: str) -> int | None:
    value = row.get(name, '')
    return int(value) if value else None


def _station(row: dict, name: str, stations: dict[str, Coord], allowed: set[Coord]) -> Coord:
    station_id = row.get(name, '')
    if station_id:
        if station_id not in stations:
            raise ValueError(f'未知 {name} 站点: {station_id}')
        return stations[station_id]
    point = _csv_point(row[f'{name}_x'], row[f'{name}_y'])
    if allowed and point not in allowed:
        raise ValueError(f'{name} 坐标不在地图工位中: {point}')
    return point


def _same_batch(batches, label, signature):
    if label and batches.setdefault(label, signature) != signature:
        raise ValueError(f'同批次 {label} 的工位或时刻不一致')


def load_tasks(path: str | Path, grid: Grid, *, columns=None, encoding='utf-8-sig', task_round=None):
    tasks = []
    arrival_batches = {}
    departure_batches = {}
    pickups = set(grid.pickups.values())
    dropoffs = set(grid.dropoffs.values())
    cards_at: dict[Coord, set[str]] = {}
    for drop, card in grid.card_for_drop.items():
        cards_at.setdefault(grid.dropoffs[drop], set()).add(card)
    required = {'id', 'release'} | ({'round'} if task_round is not None else set())
    for line, row in _read_csv(Path(path), columns if columns is not None else {}, required, encoding):
        if task_round is not None and row['round'] != str(task_round):
            continue
        try:
            if not row['id']:
                raise ValueError('任务 ID 不能为空')
            pickup = _station(row, 'pickup', grid.pickups, pickups)
            dropoff = _station(row, 'dropoff', grid.dropoffs, dropoffs)
            drop_id = row.get('dropoff', '')
            candidates = cards_at.get(dropoff, set())
            if drop_id:
                candidates = {grid.card_for_drop[drop_id]} if drop_id in grid.card_for_drop else set()
            mapped_card = next(iter(candidates)) if len(candidates) == 1 else ''
            selected_card = row.get('card', '')
            if selected_card and grid.card_for_drop and selected_card not in candidates:
                raise ValueError(f'发运卡位与 D 点不匹配: {selected_card}')
            task = TaskSpec(
                id=row['id'], pickup=pickup, dropoff=dropoff, release=int(row['release']),
                departure=_optional_int(row, 'departure'), latest=_optional_int(row, 'latest'),
                priority=int(row.get('priority') or 1), vehicle_id=row.get('vehicle_id') or None,
                loading_seconds=_optional_int(row, 'loading_seconds'),
                unloading_seconds=_optional_int(row, 'unloading_seconds'),
                flow=row.get('flow', ''), arrival_batch=row.get('arrival_batch', ''),
                departure_batch=row.get('departure_batch', ''),
                predecessor=row.get('predecessor') or None,
            )
            _same_batch(arrival_batches, task.arrival_batch, (task.release, task.pickup))
            dispatch_point = selected_card or mapped_card or task.dropoff
            _same_batch(departure_batches, task.departure_batch, (task.departure, dispatch_point))
            tasks.append(task)
        except (KeyError, ValueError) as exc:
            raise ValueError(f'{path}: 第 {line} 行任务无效: {exc}') from exc
    if task_round is not None and not tasks:
        raise ValueError(f'{path}: 找不到任务回合 {task_round!r}')
    return tuple(tasks)


def _heading(value: str) -> Direction:
    if not value:
        return Direction.E
    if value in ('0', '1', '2', '3'):
        return Direction(int(value))
    return Direction[{'东': 'E', '南': 'S', '西': 'W', '北': 'N'}.get(value, value.upper())]


def load_vehicles(path: str | Path, *, columns=None, encoding='utf-8-sig'):
    vehicles = []
    kinds = {'全向': 'omni', '全向车': 'omni', '差速': 'diff', '差速车': 'diff'}
    required = {'id', 'kind', 'x', 'y'}
    for line, row in _read_csv(Path(path), columns if columns is not None else {}, required, encoding):
        try:
            if not row['id']:
                raise ValueError('车辆 ID 不能为空')
            charge = row.get('soc', '')
            if charge.endswith('%'):
                soc = float(charge[:-1]) / 100
            else:
                soc = float(charge) if charge else 1.0
            vehicles.append(VehicleSpec(
                id=row['id'], kind=kinds.get(row['kind'], row['kind'].lower()),
                position=_csv_point(row['x'], row['y']), heading=_heading(row.get('heading', '')), soc=soc,
            ))
        except (KeyError, ValueError) as exc:
            raise ValueError(f'{path}: 第 {line} 行车辆无效: {exc}') from exc
    return tuple(vehicles)


def _events(values):
    return tuple(ScenarioEvent(
        tick=_integer(event['tick'], '事件 tick'), kind=event['kind'], vehicle_id=event.get('vehicle_id'),
        position=_point(event['position']) if 'position' in event else None,
        value=_integer(event['value'], '事件 value') if 'value' in event else None,
    ) for event in values)


def load_scenario(path: str | Path, *, fleet_size: int | None = None) -> Scenario:
    """按车辆 CSV 顺序取前 N 台，路径均相对配置文件所在目录。"""
    path = Path(path)
    raw = _read_json(path)
    try:
        source = raw.get('source', 'external')
        if source not in ('synthetic', 'manual', 'external'):
            raise ValueError('场景来源必须为 synthetic、manual 或 external')
        grid = load_grid(path.parent / raw['map'])
        encoding = raw.get('csv_encoding', 'utf-8-sig')
        vehicles = load_vehicles(path.parent / raw['vehicles'], columns=raw.get('vehicle_columns'),
                                 encoding=encoding)
        tasks = load_tasks(path.parent / raw['tasks'], grid, columns=raw.get('task_columns'),
                           encoding=encoding, task_round=raw.get('task_round'))
        duration = _integer(raw['duration'], 'duration')
        window = _point(raw.get('window', [0, duration]))
        target = _integer(raw['target'], 'target') if raw.get('target') is not None else None
        name = raw.get('name', path.stem)
        charging = raw.get('charging', False)
        if not isinstance(name, str) or not name.strip():
            raise ValueError('name 必须是非空文本')
        if type(charging) is not bool or (target is not None and target < 0):
            raise ValueError('charging 必须是布尔值，target 必须非负')
        if not vehicles or len({v.id for v in vehicles}) != len(vehicles):
            raise ValueError('需要至少一台车，且车辆表 ID 不得重复')
        if charging and not grid.chargers:
            raise ValueError('充电场景需要地图提供充电位')
        events = _events(raw.get('events', []))
        arguments = (name, grid, vehicles, tasks, duration, window, target, source, events, charging)
        full_scene = Scenario(*arguments)
        if fleet_size is not None:
            if not 1 <= _integer(fleet_size, 'fleet_size') <= len(vehicles):
                raise ValueError(f'车数必须在 1 至 {len(vehicles)} 之间')
            return replace(full_scene, vehicles=vehicles[:fleet_size])
        return full_scene
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(f'{path}: {exc}') from exc
