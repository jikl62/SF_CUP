import unittest

from src.agv_nexus.models import Direction, Grid, TimedAction, VehicleSpec
from src.agv_nexus.planning import Planner, ReservationTable


def route(actions):
    return [(action.kind, action.start, action.end, action.destination) for action in actions]


class ReservationTests(unittest.TestCase):
    def test_vertices_use_absolute_seconds_and_ignore_own_reservation(self):
        table = ReservationTable()
        table.reserve_position((1, 0), 51, 53, owner='other')
        table.reserve_position((0, 0), 50, 51, owner='current')
        grid = Grid(3, 1)
        vehicle = VehicleSpec('current', 'omni', (0, 0))
        actions = Planner(grid, 'sta').plan(vehicle.position, vehicle.heading, (2, 0), 50, vehicle, table)
        self.assertEqual(route(actions), [
            ('wait', 50, 51, (0, 0)), ('wait', 51, 52, (0, 0)), ('wait', 52, 53, (0, 0)),
            ('move', 53, 54, (1, 0)), ('move', 54, 55, (2, 0)),
        ])

    def test_reservation_rejects_reverse_edge_and_accepts_departure_chain(self):
        table = ReservationTable()
        table.reserve_plan([TimedAction('move', 6, 7, (1, 0), (0, 0), Direction.W)], owner='other')
        swap = TimedAction('move', 6, 7, (0, 0), (1, 0), Direction.E)
        follow = TimedAction('move', 6, 7, (1, 1), (1, 0), Direction.N)
        self.assertFalse(table.allows(swap, 'current'))
        self.assertTrue(table.allows(follow, 'current'))

    def test_goal_hold_delays_early_arrival(self):
        table = ReservationTable()
        table.reserve_position((1, 0), 8, 9, owner='other')
        grid = Grid(2, 1)
        vehicle = VehicleSpec('current', 'omni', (0, 0))
        actions = Planner(grid, 'sta').plan((0, 0), Direction.E, (1, 0), 6, vehicle, table, hold=2)
        self.assertEqual(actions[-1].end, 10)
        self.assertTrue(all(action.destination != (1, 0) for action in actions[:-1]))


class PlanningTests(unittest.TestCase):
    def test_rolling_window_can_follow_reverse_field_away_from_goal(self):
        grid = Grid(7, 8, frozenset({(3, y) for y in range(6)}))
        spec = VehicleSpec('a', 'omni', (2, 0))
        planner = Planner(grid, 'whca', horizon=4, topology_heuristic=True)
        goal = (4, 0)
        position, tick = spec.position, 0
        while position != goal and tick < 14:
            route = planner.plan(position, spec.heading, goal, tick, spec, ReservationTable())
            self.assertTrue(route)
            position, tick = route[-1].destination, route[-1].end
        self.assertEqual((position, tick), (goal, 14))

    def test_diff_turn_holds_cell_for_two_seconds_and_omni_can_strafe(self):
        grid = Grid(2, 2)
        table = ReservationTable()
        differential = VehicleSpec('diff', 'diff', (0, 0))
        omnidirectional = VehicleSpec('omni', 'omni', (0, 0))
        plan = Planner(grid, 'astar')
        actions = plan.plan((0, 0), Direction.E, (0, 1), 3, differential, table)
        self.assertEqual(route(actions), [('turn', 3, 5, (0, 0)), ('move', 5, 6, (0, 1))])
        actions = plan.plan((0, 0), Direction.E, (0, 1), 3, omnidirectional, table)
        self.assertEqual(route(actions), [('move', 3, 4, (0, 1))])
        self.assertEqual(actions[0].heading, Direction.E)

    def test_diff_must_wait_or_replan_if_turn_would_use_reserved_cell(self):
        grid = Grid(2, 2)
        table = ReservationTable()
        table.reserve_position((0, 0), 21, 21, owner='other')
        vehicle = VehicleSpec('diff', 'diff', (0, 0))
        actions = Planner(grid, 'sta').plan((0, 0), Direction.E, (0, 1), 20, vehicle, table)
        self.assertEqual(actions[0], TimedAction('move', 20, 21, (0, 0), (1, 0), Direction.E))
        self.assertEqual(actions[-1].destination, (0, 1))

    def test_whca_returns_only_the_current_window_prefix(self):
        grid = Grid(9, 1)
        table = ReservationTable()
        vehicle = VehicleSpec('current', 'omni', (0, 0))
        rolling = Planner(grid, 'whca', horizon=3).plan((0, 0), Direction.E, (8, 0), 42, vehicle, table)
        entire = Planner(grid, 'sta', horizon=3).plan((0, 0), Direction.E, (8, 0), 42, vehicle, table)
        self.assertEqual((rolling[-1].destination, rolling[-1].end), ((3, 0), 45))
        self.assertEqual((entire[-1].destination, entire[-1].end), ((8, 0), 50))

    def test_congestion_cost_changes_chosen_route(self):
        grid = Grid(5, 2)
        table = ReservationTable()
        vehicle = VehicleSpec('current', 'omni', (0, 0))
        plan = Planner(grid, 'sta')
        direct = plan.plan((0, 0), Direction.E, (4, 0), 0, vehicle, table)
        detour = plan.plan((0, 0), Direction.E, (4, 0), 0, vehicle, table,
                           congestion={(1, 0): 6, (2, 0): 6, (3, 0): 6})
        self.assertEqual(direct[-1].end, 4)
        self.assertEqual(detour[-1].end, 6)
        self.assertTrue(all(action.destination not in {(1, 0), (2, 0), (3, 0)} for action in detour))

    def test_static_search_does_not_apply_temporal_horizon_to_detour(self):
        grid = Grid(3, 15, frozenset((1, y) for y in range(14)))
        table = ReservationTable()
        vehicle = VehicleSpec('current', 'omni', (0, 0))
        actions = Planner(grid, 'astar', horizon=5).plan((0, 0), Direction.E, (2, 0), 0, vehicle, table)
        self.assertEqual(len(actions), 30)


if __name__ == '__main__':
    unittest.main()
