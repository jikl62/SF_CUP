import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from src.agv_nexus.models import Direction
from src.agv_nexus.scenario_io import load_grid, load_scenario


class ScenarioImportTest(unittest.TestCase):
    def setUp(self):
        tempdir = TemporaryDirectory()
        self.addCleanup(tempdir.cleanup)
        self.root = Path(tempdir.name)
        self.grid = {
            'width': 5, 'height': 4, 'blocked': [[3, 0]], 'pickups': {'U1': [0, 1]},
            'dropoffs': {'D1': [4, 3], 'D2': [3, 3]}, 'cards': {'C1': [3, 0]},
            'card_for_drop': {'D1': 'C1', 'D2': 'C1'}, 'chargers': [[3, 2]],
            'charger_queues': {'3,2': [[2, 2]]},
        }
        self.config = {
            'map': 'grid.json', 'tasks': 'tasks.csv', 'vehicles': 'vehicles.csv',
            'duration': 360, 'window': [30, 330], 'target': 200, 'charging': True,
        }
        self.write_grid()
        self.write_config()
        self.write_csv('vehicles.csv', 'id,kind,x,y,heading,soc\n9,omni,1,1,E,75%\n2,差速车,1,2,北,0.18\n')
        self.write_csv('tasks.csv', 'id,pickup,dropoff,release,departure,latest,departure_batch,card\n'
                       'A,U1,D1,60,310,240,F1,C1\nB,U1,D2,70,310,,F1,C1\n')

    def write_grid(self):
        (self.root / 'grid.json').write_text(json.dumps(self.grid), encoding='utf-8')

    def write_config(self):
        (self.root / 'scenario.json').write_text(json.dumps(self.config), encoding='utf-8')

    def write_csv(self, name, data):
        (self.root / name).write_text(data, encoding='utf-8-sig')

    def load(self, **kwargs):
        return load_scenario(self.root / 'scenario.json', **kwargs)

    def test_import_maps_stations_chargers_and_deadlines(self):
        scenario = self.load()
        self.assertEqual(scenario.window, (30, 330))
        self.assertEqual(scenario.target, 200)
        self.assertEqual(scenario.source, 'external')
        self.assertEqual(scenario.grid.blocked, {(3, 0)})
        self.assertEqual(scenario.grid.charger_queues, {(3, 2): ((2, 2),)})
        self.assertEqual(scenario.tasks[0].pickup, (0, 1))
        self.assertEqual(scenario.tasks[1].dropoff, (3, 3))
        self.assertEqual([task.deadline for task in scenario.tasks], [240, 310])
        self.assertEqual(scenario.vehicles[1].heading, Direction.N)
        self.assertEqual(scenario.vehicles[1].loading_seconds, 7)
        self.assertEqual(scenario.vehicles[0].soc, 0.75)

    def test_charger_names_and_exits(self):
        self.grid.update(charger_exits={'3,2': [[3, 1]]}, charger_ids={'3,2': 'bay-a'})
        self.write_grid()
        grid = self.load().grid
        self.assertEqual(grid.charger_exits, {(3, 2): ((3, 1),)})
        self.assertEqual(grid.charger_ids, {(3, 2): 'bay-a'})
        self.grid['charger_exits']['3,2'] = [[0, 0]]
        self.write_grid()
        with self.assertRaisesRegex(ValueError, '退出格必须是相邻'):
            self.load()

    def test_prefix_uses_file_order(self):
        self.assertEqual([vehicle.id for vehicle in self.load(fleet_size=1).vehicles], ['9'])
        with self.assertRaisesRegex(ValueError, '车数'):
            self.load(fleet_size=3)

    def test_header_mapping_columns_and_independent_rounds(self):
        self.config['task_round'] = 2
        self.config['task_columns'] = {
            'round': '回合', 'id': '任务编号', 'release': '释放时刻', 'pickup': '上料点', 'dropoff': '下料点',
        }
        self.write_config()
        self.write_csv('tasks.csv', '回合,任务编号,释放时刻,上料点,下料点\n'
                       '1,A,60,U1,D1\n2,A,120,U1,D2\n')
        task, = self.load().tasks
        self.assertEqual((task.id, task.release, task.dropoff), ('A', 120, (3, 3)))

    def test_bad_data_is_rejected_with_location(self):
        self.write_csv('tasks.csv', 'id,pickup,dropoff,release\nA,U1,UNKNOWN,60\n')
        with self.assertRaisesRegex(ValueError, r'tasks.csv.*第 2 行.*未知'):
            self.load()
        self.write_csv('tasks.csv', 'id,pickup,dropoff,release,card\nA,U1,D1,60,C2\n')
        with self.assertRaisesRegex(ValueError, '卡位与 D 点不匹配'):
            self.load()
        self.write_csv('tasks.csv', 'id,pickup,dropoff,release,departure,departure_batch\n'
                       'A,U1,D1,60,310,F1\nB,U1,D2,70,311,F1\n')
        with self.assertRaisesRegex(ValueError, '同批次 F1'):
            self.load()

    def test_invalid_map_and_vehicle_positions(self):
        self.grid['blocked'].append([5, 0])
        self.write_grid()
        with self.assertRaisesRegex(ValueError, '障碍格越界'):
            load_grid(self.root / 'grid.json')
        self.grid['blocked'].pop()
        self.write_grid()
        self.write_csv('vehicles.csv', 'id,kind,x,y\n1,omni,1,1\n2,diff,1,1\n')
        with self.assertRaisesRegex(ValueError, '初始位置重叠'):
            self.load()

    def test_task_coordinates_are_validated_against_stations(self):
        self.write_csv('tasks.csv', 'id,pickup_x,pickup_y,dropoff_x,dropoff_y,release\n'
                       'A,0,1,4,3,60\n')
        self.assertEqual(self.load().tasks[0].dropoff, (4, 3))
        self.write_csv('tasks.csv', 'id,pickup_x,pickup_y,dropoff_x,dropoff_y,release\n'
                       'A,0,0,4,3,60\n')
        with self.assertRaisesRegex(ValueError, '坐标不在地图工位'):
            self.load()


if __name__ == '__main__':
    unittest.main()
