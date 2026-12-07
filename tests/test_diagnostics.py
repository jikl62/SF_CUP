import unittest

from src.agv_nexus.diagnostics import completion_upper_bound, diagnose
from src.agv_nexus.models import Grid, Scenario, TaskSpec, VehicleSpec
from src.agv_nexus.scenarios import benchmark


class DiagnosticsTests(unittest.TestCase):
    def test_trace_distinguishes_waiting_dependency_from_service_and_attributes_rejections(self):
        vehicles = (VehicleSpec('A', 'omni', (1, 1)), VehicleSpec('B', 'omni', (2, 1)))
        tasks = (TaskSpec('X', (2, 1), (3, 1), 0),
                 TaskSpec('Y', (1, 1), (3, 2), 0))
        scene = Scenario('queue', Grid(5, 5, pickups={'X': (2, 1), 'Y': (1, 1)}),
                         vehicles, tasks, 3, (0, 3))

        def row(vehicle, task, pos):
            return {'id': vehicle, 'kind': 'omni', 'heading': 0, 'task': task, 'pos': pos,
                    'phase': 'TO_PICKUP', 'loaded': False, 'soc': 1.0, 'motion': 'blocked'}

        def actions(tick):
            if tick:
                return []
            return [
                {'tick': 0, 'kind': 'released', 'task': 'X'},
                {'tick': 0, 'kind': 'released', 'task': 'Y'},
                {'tick': 0, 'kind': 'assigned', 'task': 'X', 'vehicle': 'A', 'pos': [1, 1]},
                {'tick': 0, 'kind': 'assigned', 'task': 'Y', 'vehicle': 'B', 'pos': [2, 1]},
            ]

        frames = ({
            'tick': t, 'vehicles': [row('A', 'X', [1, 1]), row('B', 'Y', [2, 1])],
            'events': actions(t), 'metrics': {'rejected': min(t + 1, 3) * 2, 'completed': 0, 'backlog': 2},
            'traffic': {
                'wait_for': {'A': 'B', 'B': 'A'},
                'rejections': {'A': {'destination': [2, 1], 'reason': 'edge_swap'},
                               'B': {'destination': [1, 1], 'reason': 'edge_swap'}},
                'plans': [{'vehicle': 'A', 'outcome': 'partial', 'elapsed_ms': 2.5, 'expansions': 12},
                          {'vehicle': 'B', 'outcome': 'deferred'}],
            },
        } for t in range(4))
        report = diagnose(scene, frames)
        summary = report['summary']
        self.assertTrue(summary['validation']['passed'])
        self.assertEqual(summary['wait_vehicle_seconds'], 6)
        self.assertEqual(summary['observed_wait_attribution'], {'stalled_on_station': 6})
        self.assertEqual(summary['observed_wait_cycle_ticks'], [{
            'vehicles': ('A', 'B'), 'ticks': 3, 'max_continuous_seconds': 3,
        }])
        self.assertEqual(summary['rejections_by_reason'], {'edge_swap': 6})
        self.assertEqual(summary['plan_records_by_outcome'], {'partial': 3, 'deferred': 3})
        self.assertEqual(summary['max_continuous_planning_deferral_seconds'], 3)
        self.assertEqual(report['vehicles'][1]['max_plan_streak_at_same_pose'], 0)
        self.assertEqual(report['vehicles'][0]['longest_wait_end'], 3)
        self.assertEqual(report['cells'][0]['exact_rejection_target'], 3)
        self.assertEqual(report['cells'][0]['peak_local_queue'], 1)

    def test_capacity_bound_uses_empty_return_after_first_task(self):
        scene = benchmark(width=40, height=28, fleet=25, tasks=200, duration=300, seed=42)
        bound = completion_upper_bound(scene)
        self.assertGreater(bound, 0)
        self.assertLess(bound, len(scene.tasks))
