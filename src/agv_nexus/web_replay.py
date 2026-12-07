"""逐帧编码网页回放，避免为每辆车每秒重复存储 JSON 字段名。"""

from base64 import b64decode, b64encode
import json
from pathlib import Path
from struct import Struct


ENCODING = 'packed-vehicles/le-v1'
PHASES = ('IDLE', 'CREATED', 'PENDING', 'ASSIGNED', 'TO_PICKUP', 'LOADING',
          'TO_DROPOFF', 'UNLOADING', 'COMPLETED', 'FAILED', 'CANCELLED')
MOTIONS = ('idle', 'move', 'turn', 'waiting', 'blocked', 'fault', 'charge',
           'replanning', 'load', 'unload')
PHASE_INDEX = {phase: index for index, phase in enumerate(PHASES)}
MOTION_INDEX = {motion: index for index, motion in enumerate(MOTIONS)}
SAMPLE = Struct('<HHHHI')


def save_compact_replay(path, header, frames):
    """保留完整逐秒实测位置、状态、事件和交通信息。"""
    path = Path(path)
    temporary = path.with_name(path.name + '.tmp')
    frames = iter(frames)
    first = next(frames)
    fleet = [{'id': vehicle['id'], 'kind': vehicle['kind']} for vehicle in first['vehicles']]
    packed_header = {
        **header, 'vehicle_encoding': ENCODING, 'fleet': fleet,
        'vehicle_phases': PHASES, 'vehicle_motions': MOTIONS,
    }
    task_index = {task['id']: index for index, task in enumerate(header['tasks'], 1)}
    task_index[None] = 0
    sample_data = bytearray(len(fleet) * SAMPLE.size)

    def encode(frame):
        for index, (vehicle, initial) in enumerate(zip(frame['vehicles'], fleet, strict=True)):
            if vehicle['id'] != initial['id'] or vehicle['kind'] != initial['kind']:
                raise ValueError(f'车辆顺序或车型在第 {frame["tick"]} 帧发生变化')
            state = (vehicle['heading'] | (int(vehicle['loaded']) << 2)
                     | (PHASE_INDEX[vehicle['phase']] << 3)
                     | (MOTION_INDEX[vehicle['motion']] << 7))
            SAMPLE.pack_into(sample_data, index * SAMPLE.size, *vehicle['pos'], state,
                             task_index[vehicle['task']], round(vehicle['soc'] * 1_000_000))
        return {**frame, 'vehicles': b64encode(sample_data).decode('ascii')}

    try:
        with temporary.open('w', encoding='utf-8') as stream:
            header_text = json.dumps(packed_header, ensure_ascii=False, separators=(',', ':'))
            stream.write(header_text[:-1] + ',"frames":[\n')
            if first['tick'] != 0:
                raise ValueError('回放必须从第 0 秒开始')
            stream.write(json.dumps(encode(first), ensure_ascii=False, separators=(',', ':')))
            tick = 0
            for tick, frame in enumerate(frames, 1):
                if frame['tick'] != tick or tick > header['duration']:
                    raise ValueError(f'回放第 {tick} 帧超出时段或时刻不连续')
                stream.write(',\n')
                stream.write(json.dumps(encode(frame), ensure_ascii=False, separators=(',', ':')))
            if tick != header['duration']:
                raise ValueError(f'回放在第 {tick} 秒结束，预期运行至第 {header["duration"]} 秒')
            stream.write('\n]}\n')
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def replay_frames(replay):
    """将紧凑回放还原成独立验证器使用的逐帧记录。"""
    encoding = replay.get('vehicle_encoding')
    if encoding is None:
        yield from replay['frames']
        return
    if encoding != ENCODING:
        raise ValueError(f'不支持的车辆编码: {encoding}')
    fleet = replay['fleet']
    tasks = replay['tasks']
    phases, motions = replay['vehicle_phases'], replay['vehicle_motions']
    for frame in replay['frames']:
        raw = b64decode(frame['vehicles'], validate=True)
        if len(raw) != len(fleet) * SAMPLE.size:
            raise ValueError(f'第 {frame["tick"]} 帧的车辆记录长度错误')
        rows = []
        for initial, (x, y, flags, task, soc) in zip(fleet, SAMPLE.iter_unpack(raw), strict=True):
            phase, motion = (flags >> 3) & 15, (flags >> 7) & 15
            if flags >> 11 or phase >= len(phases) or motion >= len(motions) or task > len(tasks):
                raise ValueError(f'第 {frame["tick"]} 帧包含无效的车辆状态索引')
            rows.append({**initial, 'pos': [x, y], 'heading': flags & 3,
                         'loaded': bool(flags & 4), 'phase': phases[phase], 'motion': motions[motion],
                         'task': tasks[task - 1]['id'] if task else None, 'soc': soc / 1_000_000})
        yield {**frame, 'vehicles': rows}
