"""充电派单静态可达性及差速朝向约束。"""

import unittest

from src.agv_nexus.charging import ChargingEnergy
from src.agv_nexus.engine import Simulation
from src.agv_nexus.models import Direction, Grid, Scenario, TaskSpec, VehicleSpec
from src.agv_nexus.validation import validate_trace


class ChargingEnergyTest(unittest.TestCase):
    def test_wall_detour_is_included_in_required_work_seconds(self):
        wall = frozenset((2, y) for y in range(4))
        reserve = ChargingEnergy(Grid(6, 5, wall, chargers=((5, 0),)))
        vehicle = VehicleSpec('A', 'omni', (0, 0))
        args = (vehicle.position, Direction.E, vehicle, (0, 0), (3, 0), 26)
        self.assertFalse(reserve.can_accept(*args, 38))
        self.assertTrue(reserve.can_accept(*args, 39))

    def test_diff_turns_and_preserves_orientation_across_services(self):
        vehicle = VehicleSpec('a', 'diff', (3, 0), Direction.E)
        reserve = ChargingEnergy(Grid(4, 1, chargers=((3, 0),)))
        args = (vehicle.position, vehicle.heading, vehicle, (1, 0), (0, 0), 24)
        self.assertFalse(reserve.can_accept(*args, 37))
        self.assertTrue(reserve.can_accept(*args, 38))

    def test_charger_choice_filters_disconnected_and_out_of_range(self):
        grid = Grid(7, 3, frozenset((2, y) for y in range(3)),
                    chargers=((0, 0), (5, 1), (6, 2)))
        vehicle = VehicleSpec('d', 'diff', (3, 1), Direction.E)
        reserve = ChargingEnergy(grid)
        self.assertEqual(reserve.nearest_charger(vehicle.position, vehicle, vehicle.heading, 2), ((5, 1), 2))
        self.assertIsNone(reserve.nearest_charger(vehicle.position, vehicle, vehicle.heading, 1))
        self.assertFalse(reserve.can_accept(vehicle.position, vehicle.heading, vehicle, (3, 1), (0, 0), 24, 100))

    def test_closed_charging_bay_is_unavailable(self):
        grid = Grid(5, 3, chargers=((1, 1),))
        vehicle = VehicleSpec('o', 'omni', (0, 0))
        reserve = ChargingEnergy(grid, closed={(1, 1)})
        self.assertFalse(reserve.can_accept(vehicle.position, vehicle.heading, vehicle, (0, 0), (0, 1), 26, 100))
        self.assertIsNone(reserve.nearest_charger(vehicle.position, vehicle, vehicle.heading, 100))

    def test_nearby_omni_bay_uses_exact_distance_without_building_full_field(self):
        wall = frozenset((1, y) for y in range(3))
        grid = Grid(20, 4, wall, chargers=((2, 0), (19, 3)))
        vehicle = VehicleSpec('o', 'omni', (0, 0))
        reserve = ChargingEnergy(grid)
        args = vehicle.position, vehicle, vehicle.heading
        self.assertIsNone(reserve.nearest_charger(*args, 7))
        self.assertEqual(reserve.nearest_charger(*args, 8), ((2, 0), 8))
        self.assertFalse(reserve._charger_cache)

    def test_unreachable_bay_is_bypassed_in_simulation(self):
        grid = Grid(8, 5, frozenset((2, y) for y in range(5)),
                    chargers=((1, 2), (7, 2)), charger_queues={(7, 2): ((6, 2),)})
        vehicle = VehicleSpec('A', 'omni', (3, 2), soc=0.199)
        scene = Scenario('充电绕障', grid, (vehicle,), (), 10, (0, 10), charging=True)
        sim = Simulation(scene, 'sta').run()
        self.assertEqual(sim.vehicles['A'].charge_goal, (7, 2))
        self.assertGreater(sim.vehicles['A'].soc, vehicle.soc)
        self.assertTrue(validate_trace(scene, sim.history).ok)

    def test_validator_rejects_disconnected_task_assignment(self):
        from dataclasses import replace

        grid = Grid(5, 2, frozenset({(2, 0), (2, 1)}), chargers=((0, 1),))
        vehicle = VehicleSpec('A', 'omni', (0, 0))
        task = TaskSpec('T', vehicle.position, (4, 0), 0)
        scene = Scenario('缺少通路', grid, (vehicle,), (task,), 2, (0, 2), charging=True)
        sim = Simulation(scene, 'sta').run()
        self.assertTrue(validate_trace(scene, sim.history).ok)
        self.assertEqual(sim.completed, {})
        without_charging = Simulation(replace(scene, charging=False), 'sta').run()
        report = validate_trace(scene, without_charging.history)
        self.assertFalse(report.ok)
        self.assertTrue(any('派单时的电量不足' in error for error in report.errors))

    def test_queue_head_wins_initial_tie_and_both_vehicles_exit_legally(self):
        bay = (2, 1)
        grid = Grid(5, 4, chargers=(bay,), charger_queues={bay: ((2, 2), (2, 3))},
                    charger_exits={bay: ((2, 0), (1, 1))})
        vehicles = (VehicleSpec('A', 'omni', (2, 3), soc=.19),
                    VehicleSpec('B', 'diff', (2, 2), Direction.N, .19))
        scene = Scenario('队首、队尾及差速退出', grid, vehicles, (), 3000, (0, 3000), charging=True)
        sim = Simulation(scene, 'whca').run()
        self.assertEqual([e['vehicle'] for e in sim.events if e['kind'] == 'charge_end'], ['B', 'A'])
        report = validate_trace(scene, sim.history)
        self.assertTrue(report.ok, report.errors)
        for frame in sim.history:
            for row in frame['vehicles']:
                if row['motion'] == 'charge':
                    self.assertLess(row['soc'], 1)
        departure = next(i for i, (past, now) in enumerate(zip(sim.history, sim.history[1:]), 1)
                         if past['vehicles'][1]['pos'] == list(bay) and now['vehicles'][1]['pos'] != list(bay))
        sim.history[departure]['vehicles'][1]['pos'] = [3, 1]
        report = validate_trace(scene, sim.history)
        self.assertTrue(any('退出格' in error for error in report.errors))

    def test_validator_rejects_queue_bypass(self):
        bay = (2, 1)
        grid = Grid(5, 4, chargers=(bay,), charger_queues={bay: ((2, 2), (2, 3))},
                    charger_exits={bay: ((2, 0),)})
        vehicles = (VehicleSpec('first', 'omni', (2, 2), soc=.19),
                    VehicleSpec('late', 'omni', (3, 1), soc=.19))
        scene = Scenario('排队校验', grid, vehicles, (), 1, (0, 1), charging=True)
        rows = [dict(id=v.id, pos=list(v.position), heading=int(v.heading), kind=v.kind,
                     soc=v.soc, task=None, loaded=False, motion='waiting') for v in vehicles]
        frames = [dict(tick=0, vehicles=rows),
                  dict(tick=1, vehicles=[rows[0], dict(rows[1], pos=list(bay), soc=.189931, motion='charge')])]
        report = validate_trace(scene, frames)
        self.assertTrue(any('先到先充' in error for error in report.errors))
