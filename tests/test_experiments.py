import csv
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from src.agv_nexus.analytics import fleet_recommendation, matrix_recommendations
from src.agv_nexus.experiments import iter_frames, run_experiment
from src.agv_nexus.models import Grid, Scenario, TaskSpec, VehicleSpec
from src.agv_nexus.validation import validate_trace


class ExperimentTests(unittest.TestCase):
    def test_saved_trace_is_repeatable_and_independently_verified(self):
        scene = Scenario(
            'boundaries', Grid(4, 4),
            (VehicleSpec('a', 'omni', (0, 1)),),
            (TaskSpec('before', (0, 1), (1, 1), 0, loading_seconds=1, unloading_seconds=1),
             TaskSpec('end', (1, 1), (2, 1), 3, loading_seconds=1, unloading_seconds=1),
             TaskSpec('tail', (2, 1), (3, 1), 6, loading_seconds=1, unloading_seconds=1)),
            9, (3, 6), target=1,
        )
        with TemporaryDirectory() as temporary:
            directory = Path(temporary)
            one = run_experiment(scene, 'sta', directory / 'one', replay=True, seed=43)
            run_experiment(scene, 'sta', directory / 'two', replay=True, seed=43)
            one_frames = list(iter_frames(directory / 'one' / 'trajectory.jsonl.gz'))
            self.assertEqual(one_frames, list(iter_frames(directory / 'two' / 'trajectory.jsonl.gz')))
            verified = validate_trace(scene, iter(one_frames))
            self.assertTrue(verified.ok)
            self.assertEqual(verified.completed, {'before': 3, 'end': 6, 'tail': 9})
            self.assertEqual((one['warmup_completed'], one['window_completed'], one['tail_completed']), (1, 1, 1))
            self.assertEqual((one['window_open_backlog'], one['window_close_backlog']), (1, 1))
            self.assertTrue(one['target_met'])
            with (directory / 'one' / 'schedule.csv').open() as stream:
                self.assertEqual(len(list(csv.DictReader(stream))), 3)
            replay = json.loads((directory / 'one' / 'replay.json').read_text())
            self.assertEqual(replay['frames'], one_frames)
            self.assertEqual(replay['metrics']['seed'], 43)

    def test_fleet_size_and_cost_rank_only_verified_targets(self):
        rows = [
            {'fleet': 10, 'operating_yuan': 10, 'target_met': False, 'window_completed': 12, 'distance_m': 8},
            {'fleet': 11, 'operating_yuan': 12, 'target_met': True, 'window_completed': 12, 'distance_m': 8},
            {'fleet': 12, 'operating_yuan': 11, 'target_met': True, 'window_completed': 12, 'distance_m': 8},
        ]
        result = fleet_recommendation(rows)
        self.assertEqual(result['minimum_fleet']['fleet'], 11)
        self.assertEqual(result['minimum_cost']['fleet'], 12)
        self.assertIsNone(fleet_recommendation(rows[:1])['minimum_fleet'])

    def test_matrix_requires_every_seed_to_meet_target(self):
        row = dict(stress='none', fleet=7, kind_mix='omni', algorithm='sta', ablation=None,
                   target_met=True, seed=42, window_completed=12, operating_yuan=1, distance_m=40)
        rows = [row, dict(row, seed=43, target_met=False), dict(row, seed=43, fleet=10)]
        result = matrix_recommendations(rows)['none']
        self.assertEqual(result['minimum_fleet']['fleet'], 10)
