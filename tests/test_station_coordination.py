import unittest

from src.agv_nexus.engine import Simulation
from src.agv_nexus.models import Grid, Scenario, TaskSpec, VehicleSpec
from src.agv_nexus.validation import validate_trace


class StationCoordinationTests(unittest.TestCase):
    def test_queued_cars_leave_exit_for_loaded_vehicle(self):
        pickup = (3, 3)
        grid = Grid(10, 7, pickups={'U': pickup}, dropoffs={'D': (8, 3)})
        vehicles = tuple(
            VehicleSpec(vid, 'omni', point)
            for vid, point in (
                ('a', pickup), ('b', (3, 2)), ('c', (3, 4)),
                ('d', (2, 3)), ('e', (4, 3)),
            )
        )
        tasks = tuple(
            TaskSpec(vid, pickup, (8, 3), 0, vehicle_id=vid,
                     loading_seconds=2, unloading_seconds=1)
            for vid in 'abcde'
        )
        scene = Scenario('shared pickup', grid, vehicles, tasks, 100, (0, 100))
        sim = Simulation(scene, 'cdtr', diagnostics=True).run()
        report = validate_trace(scene, iter(sim.history), completed=sim.completed)
        self.assertTrue(report.ok, report.errors)
        self.assertEqual(report.collision_count, 0)
        self.assertEqual(len(report.completed), 5)
        self.assertTrue(any(frame.get('traffic', {}).get('plans') for frame in sim.history))
        self.assertEqual(sim.totals['rejected_moves'], sum(
            len(frame.get('traffic', {}).get('rejections', {})) for frame in sim.history
        ))

    def test_clear_idle_chain_does_not_move_fault_vehicle(self):
        from src.agv_nexus.models import Vehicle
        from src.agv_nexus.station_control import idle_relief

        grid = Grid(6, 1)
        vehicles = {vid: Vehicle(VehicleSpec(vid, 'omni', (x, 0)))
                    for x, vid in enumerate(('active', 'middle', 'edge'))}
        active, edge = vehicles['active'], vehicles['edge']
        active.order = 'order'
        occupants = {v.position: v.spec.id for v in vehicles.values()}
        edge.fault = True
        self.assertIsNone(idle_relief(grid, vehicles, occupants, set(), set(), active, set()))
        edge.fault = False
        self.assertEqual(idle_relief(grid, vehicles, occupants, set(), set(), active, set()),
                         (edge, (3, 0)))

    def test_large_fleet_does_not_dispatch_entombed_vehicle(self):
        grid = Grid(12, 12, pickups={'U': (0, 5)}, dropoffs={'D': (0, 10)})
        trapped = (2, 5)
        positions = [trapped, (0, 6), (1, 5), (2, 4), (2, 6), (3, 5)]
        positions.extend((x, y) for y in range(12) for x in range(1, 12)
                         if (x, y) not in positions)
        vehicles = tuple(VehicleSpec(f'{i:03}', 'omni', p) for i, p in enumerate(positions[:100]))
        task = TaskSpec('a', (0, 5), (0, 10), 0, loading_seconds=1, unloading_seconds=1)
        scene = Scenario('packed fleet', grid, vehicles, (task,), 20, (0, 20))
        sim = Simulation(scene, 'whca').run()
        owner = next(event['vehicle'] for event in sim.events if event['kind'] == 'assigned')
        self.assertNotEqual(owner, '000')
        self.assertTrue(validate_trace(scene, iter(sim.history), completed=sim.completed).ok)

    def test_exhausted_planning_budget_rotates_between_eligible_cars(self):
        grid = Grid(8, 4)
        specs = (VehicleSpec('a', 'omni', (1, 1)), VehicleSpec('b', 'omni', (1, 2)))
        scene = Scenario('planner fairness', grid, specs, (), 8, (0, 8))
        sim = Simulation(scene, 'whca', diagnostics=True)
        sim.plan_budget = 1
        goals = {'a': (6, 1), 'b': (6, 2)}
        for tick in range(8):
            sim.tick = tick
            sim._plan_actions(list(sim.vehicles.values()), goals, dict.fromkeys(goals, 0))
        attempted = [row['vehicle'] for row in sim.plans_this_tick if row['outcome'] != 'deferred']
        self.assertEqual(attempted[:2], ['a', 'b'])
        self.assertGreaterEqual(attempted.count('b'), 2)
