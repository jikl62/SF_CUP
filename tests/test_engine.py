import unittest
from dataclasses import replace

from src.agv_nexus.engine import Simulation
from src.agv_nexus.models import Direction, Grid, Scenario, ScenarioEvent, TaskSpec, VehicleSpec
from src.agv_nexus.traffic import arbitrate, check_commit, waiting_cycles


def scene(vehicles, tasks, events=(), duration=16):
    return Scenario('tiny', Grid(7, 3), tuple(vehicles), tuple(tasks),
                    duration, (0, duration), events=tuple(events))


class TrafficTests(unittest.TestCase):
    def test_stationary_priority_and_swap(self):
        grid = Grid(6, 3)
        before = {'a': (0, 1), 'b': (1, 1), 'c': (2, 1), 'd': (3, 1)}
        decision = arbitrate(grid, before, {'a': (1, 1), 'b': (2, 1)}, list(before), set())
        self.assertEqual(decision.accepted, {})
        self.assertEqual(decision.dependencies, {'a': 'b', 'b': 'c'})
        decision = arbitrate(grid, before, {'a': (1, 1), 'b': (0, 1)}, list(before), set())
        self.assertEqual(decision.accepted, {})
        self.assertEqual(waiting_cycles(decision.dependencies), [('a', 'b')])
        with self.assertRaises(AssertionError):
            check_commit(grid, before, before | {'a': (1, 1), 'b': (0, 1)}, set())

    def test_competing_destination_and_following(self):
        grid = Grid(6, 3)
        before = {'a': (0, 1), 'b': (1, 1), 'c': (2, 2), 'd': (2, 0)}
        decision = arbitrate(grid, before, {'a': (1, 1), 'b': (2, 1),
                                          'c': (2, 1), 'd': (2, 1)}, list(before), set())
        self.assertEqual(decision.accepted, {'a': (1, 1), 'b': (2, 1)})
        check_commit(grid, before, before | decision.accepted, set())

    def test_bounds_obstacle_and_closed_road(self):
        grid = Grid(3, 3, frozenset({(0, 1)}))
        before = {'a': (0, 0), 'b': (0, 2), 'c': (2, 0)}
        decision = arbitrate(grid, before, {'a': (-1, 0), 'b': (0, 1), 'c': (2, 1)},
                             list(before), {(2, 1)})
        self.assertEqual(len(decision.rejected), 3)


class SimulationTests(unittest.TestCase):
    def test_one_ownership_one_completion(self):
        original = scene(
            [VehicleSpec('a', 'omni', (0, 1)), VehicleSpec('b', 'omni', (4, 1))],
            [TaskSpec('t', (1, 1), (3, 1), 0, latest=6, loading_seconds=2, unloading_seconds=2)],
        )
        sim = Simulation(original).run()
        assigned = [e for e in sim.events if e['kind'] == 'assigned']
        self.assertEqual([(e['task'], e['vehicle']) for e in assigned], [('t', 'a')])
        self.assertEqual(sim.completed, {'t': 7})
        self.assertGreater(sim.completed['t'], sim.orders['t'].spec.deadline)
        self.assertEqual(sim.events[-1]['pos'], [3, 1])
        sim.check_invariants()
        self.assertEqual(Simulation(original).run().history, sim.history)

    def test_closure_cannot_skip_pickup(self):
        original = scene(
            [VehicleSpec('a', 'omni', (0, 1))],
            [TaskSpec('t', (2, 1), (5, 1), 0, loading_seconds=2, unloading_seconds=2)],
            [ScenarioEvent(0, 'close', position=(2, 1)), ScenarioEvent(3, 'open', position=(2, 1))],
        )
        sim = Simulation(original, 'sta').run()
        events = {e['kind']: e for e in sim.events if 'task' in e}
        self.assertGreaterEqual(events['load_start']['tick'], 3)
        self.assertEqual(events['load_start']['pos'], [2, 1])
        self.assertEqual(events['unload_start']['pos'], [5, 1])
        self.assertGreater(events['completed']['tick'], events['load_end']['tick'])

    def test_fault_occupies_cell_and_keeps_cargo(self):
        original = scene(
            [VehicleSpec('a', 'omni', (0, 1)), VehicleSpec('b', 'omni', (2, 1))],
            [TaskSpec('t', (1, 1), (4, 1), 0, vehicle_id='a', loading_seconds=1, unloading_seconds=2)],
            [ScenarioEvent(0, 'fault', 'b'), ScenarioEvent(3, 'fault', 'a'),
             ScenarioEvent(6, 'recover', 'a')],
        )
        sim = Simulation(original, 'sta').run()
        self.assertIn('t', sim.completed)
        for frame in sim.history:
            a, b = frame['vehicles']
            self.assertNotEqual(a['pos'], b['pos'])
            self.assertEqual(b['pos'], [2, 1])
            if 3 <= frame['tick'] < 6:
                self.assertTrue(a['loaded'])

    def test_diff_has_separate_stationary_turn(self):
        original = scene([VehicleSpec('a', 'diff', (1, 1), Direction.N)],
                         [TaskSpec('t', (2, 1), (3, 1), 0, loading_seconds=1, unloading_seconds=1)])
        sim = Simulation(original, 'astar').run()
        self.assertEqual(sim.completed, {'t': 6})
        for tick in (0, 1, 2):
            self.assertEqual(sim.history[tick]['vehicles'][0]['pos'], [1, 1])

    def test_charge_follows_station_queue_and_occupancy(self):
        grid = Grid(7, 3, chargers=((3, 1),), charger_queues={(3, 1): ((2, 1), (1, 1))})
        original = Scenario('charge', grid,
                            (VehicleSpec('a', 'omni', (3, 1), soc=.199),
                             VehicleSpec('b', 'omni', (2, 1), soc=.199)),
                            (), 1450, (0, 1450), charging=True)
        sim = Simulation(original, 'sta').run(keep_trace=False)
        self.assertEqual(sum(e['kind'] == 'charge_end' for e in sim.events), 1)
        self.assertGreater(sim.vehicles['b'].soc, .199)

    def test_reject_duplicate_input(self):
        original = scene([VehicleSpec('a', 'omni', (0, 0))], [TaskSpec('t', (1, 1), (2, 1), 0)])
        with self.assertRaisesRegex(ValueError, '订单 ID 重复'):
            replace(original, tasks=original.tasks * 2)
