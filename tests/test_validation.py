from contextlib import redirect_stderr
from dataclasses import replace
import gzip
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from src.agv_nexus.engine import Simulation

from src.agv_nexus.models import Grid, Scenario, ScenarioEvent, TaskSpec, VehicleSpec
from src.agv_nexus.validation import TraceValidator, main, validate_trace


def example_scene():
    return Scenario('synthetic unit fixture', Grid(8, 6), (
        VehicleSpec('AGV1', 'omni', (1, 1)),
        VehicleSpec('AGV2', 'omni', (5, 4)),
    ), (
        TaskSpec('A', (3, 1), (5, 1), 0, vehicle_id='AGV1',
                 loading_seconds=3, unloading_seconds=2),
        TaskSpec('B', (4, 4), (1, 4), 1, vehicle_id='AGV2',
                 loading_seconds=2, unloading_seconds=3),
    ), 16, (0, 16))


def frames_with_changes():
    return Simulation(example_scene(), 'sta').run().history


class IndependentTraceTests(unittest.TestCase):
    def test_completion_cannot_be_reported_twice(self):
        frames = frames_with_changes()
        completed = next(e for e in frames[9]['events'] if e['kind'] == 'completed')
        frames[9]['events'].append(completed.copy())
        report = validate_trace(example_scene(), frames)
        self.assertFalse(report.passed)
        self.assertEqual(2, len(report.completed))

    def test_assignment_requires_unique_order_owner(self):
        frames = frames_with_changes()
        frames[0]['events'].append(dict(tick=0, kind='assigned', vehicle='AGV2', task='A', pos=[5, 4]))
        report = validate_trace(example_scene(), frames)
        self.assertFalse(report.passed)
        self.assertTrue(any('无法分配' in err for err in report.errors))

    def test_unload_without_loading_is_rejected(self):
        frames = frames_with_changes()
        next(e for e in frames[2]['events'] if e['kind'] == 'load_start')['kind'] = 'unload_start'
        report = validate_trace(example_scene(), frames)
        self.assertFalse(report.passed)
        self.assertTrue(any('载货阶段' in err for err in report.errors))

    def test_occupancy_covers_frozen_and_servicing_vehicles(self):
        frames = frames_with_changes()
        frames[4]['vehicles'][1]['pos'] = frames[4]['vehicles'][0]['pos']
        report = validate_trace(example_scene(), frames)
        self.assertGreater(report.collision_count, 0)
        self.assertTrue(any('在 load 时离开占用格' in err for err in report.errors))

    def test_edge_swap_with_unique_positions_is_detected(self):
        scene = Scenario('边交换', Grid(2, 1), (
            VehicleSpec('left', 'omni', (0, 0)), VehicleSpec('right', 'omni', (1, 0)),
        ), (), 1, (0, 1))

        def records(positions):
            return [dict(id=v.id, kind=v.kind, heading=0, pos=p, task=None, loaded=False)
                    for v, p in zip(scene.vehicles, positions)]

        report = validate_trace(scene, [
            dict(tick=0, vehicles=records([(0, 0), (1, 0)])),
            dict(tick=1, vehicles=records([(1, 0), (0, 0)])),
        ])
        self.assertEqual(1, report.collision_count)
        self.assertTrue(any('对向交换' in err for err in report.errors))

    def test_next_frame_cannot_move_faulted_vehicle(self):
        scene = replace(example_scene(), events=(ScenarioEvent(0, 'fault', vehicle_id='AGV1'),))
        frames = frames_with_changes()
        frames[0]['events'].append(dict(tick=0, kind='fault', vehicle='AGV1', pos=[1, 1]))
        report = validate_trace(scene, frames)
        self.assertTrue(any('在故障时移动' in err for err in report.errors))

    def test_invalid_resolution_input_is_rejected(self):
        frames = frames_with_changes()
        frames[2]['tick'] = 3
        frames[7]['vehicles'][1]['pos'] = [8, 2]
        report = validate_trace(example_scene(), frames[:-1])
        self.assertTrue(any('轨迹时刻不连续' in err for err in report.errors))
        self.assertTrue(any('地图外' in err for err in report.errors))
        self.assertTrue(any('轨迹帧数' in err for err in report.errors))

    def test_rolling_validator_recomputes_lateness_and_matches_summary(self):
        scene = example_scene()
        scene = replace(scene, tasks=tuple(replace(task, latest=8) if task.id == 'A' else task
                                           for task in scene.tasks))
        checker = TraceValidator(scene)
        for frame in frames_with_changes():
            checker.consume(frame)
        report = checker.finish({'A': 8, 'B': 10})
        self.assertEqual(1, report.on_time)
        self.assertEqual(1, report.late)
        self.assertTrue(any('运行结果的完成订单或完成时刻' in err for err in report.errors))

    def test_malformed_frame_data_is_reported_without_an_exception(self):
        for field, value, message in (
            ('vehicles', None, '车辆记录应为数组'),
            ('events', None, '事件记录应为数组'),
            ('metrics', [1], '统计应为对象'),
        ):
            with self.subTest(field=field):
                frames = frames_with_changes()
                frames[2][field] = value
                report = validate_trace(example_scene(), frames)
                self.assertFalse(report.passed)
                self.assertTrue(any(message in error for error in report.errors))
        frames = frames_with_changes()
        frames[2] = None
        self.assertIn('t=2: 轨迹帧应为对象', validate_trace(example_scene(), frames).errors)

    def test_event_tick_requires_an_integer(self):
        frames = frames_with_changes()
        frames[0]['events'][0]['tick'] = False
        report = validate_trace(example_scene(), frames)
        self.assertIn('t=0: 事件时刻或类型错误', report.errors)

    def test_invalid_event_fields_report_a_validation_failure(self):
        for kind, fields in (('released', {'task': []}), ('turn_end', {'vehicle': {}}),
                             ('service_delay', {'value': True})):
            with self.subTest(kind=kind):
                frames = frames_with_changes()
                frames[0]['events'].append(dict(tick=0, kind=kind, **fields))
                report = validate_trace(example_scene(), frames)
                self.assertFalse(report.passed)
                self.assertIn('t=0: 事件字段格式错误', report.errors)

    def test_cli_rejects_duplicate_json_fields_and_truncated_gzip(self):
        config = Path(__file__).resolve().parents[1] / 'configs/example/scene.json'
        with TemporaryDirectory() as scratch:
            trajectory = Path(scratch) / 'trajectory.jsonl'
            skeleton = json.dumps(frames_with_changes()[0], ensure_ascii=False)
            trajectory.write_text('{"tick": 0, ' + skeleton[1:] + '\n', encoding='utf-8')
            errors = StringIO()
            with redirect_stderr(errors), self.assertRaises(SystemExit) as caught:
                main([str(trajectory), '--scenario', str(config)])
            self.assertEqual(caught.exception.code, 2)
            self.assertIn('轨迹第 1 行：JSON 字段重复: tick', errors.getvalue())

            trajectory = trajectory.with_suffix('.jsonl.gz')
            trajectory.write_bytes(gzip.compress((skeleton + '\n').encode())[:-8])
            errors = StringIO()
            with redirect_stderr(errors), self.assertRaises(SystemExit) as caught:
                main([str(trajectory), '--scenario', str(config)])
            self.assertEqual(caught.exception.code, 2)
            self.assertIn('验收输入错误', errors.getvalue())

    def test_charge_must_use_a_charging_bay_and_follow_power_rate(self):
        scene = Scenario('充电校验', Grid(2, 1, chargers=((1, 0),)), (
            VehicleSpec('charge', 'omni', (1, 0), soc=0.15),
        ), (), 1, (0, 1), charging=True)
        row = dict(id='charge', kind='omni', heading=0, pos=[1, 0], task=None, loaded=False)
        frames = [dict(tick=0, vehicles=[dict(row, motion='charge', soc=0.15)]),
                  dict(tick=1, vehicles=[dict(row, motion='idle', soc=0.150556)])]
        self.assertTrue(validate_trace(scene, frames).passed)
        frames[1]['vehicles'][0]['soc'] = 1.0
        self.assertTrue(any('电量' in err for err in validate_trace(scene, frames).errors))
        frames[0]['vehicles'][0]['pos'] = [0, 0]
        self.assertTrue(any('不合法的位置' in err for err in validate_trace(scene, frames).errors))


if __name__ == '__main__':
    unittest.main()
