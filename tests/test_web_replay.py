import base64
import json
from pathlib import Path
from struct import unpack
from tempfile import TemporaryDirectory
import unittest

from src.agv_nexus.web_replay import replay_frames, save_compact_replay


class CompactReplayTests(unittest.TestCase):
    def test_vehicle_samples_preserve_executed_state_and_events(self):
        header = {'duration': 1, 'tasks': [{'id': 'order-one'}], 'metrics': {'completed': 1}}
        vehicle = {'id': 'first', 'kind': 'diff', 'pos': [299, 199], 'heading': 2, 'loaded': False,
                   'phase': 'TO_PICKUP', 'motion': 'move', 'task': 'order-one', 'soc': 0.982638}
        frames = [
            {'tick': 0, 'vehicles': [vehicle], 'events': [], 'metrics': {'backlog': 1}},
            {'tick': 1, 'vehicles': [{**vehicle, 'pos': [298, 199], 'loaded': True, 'phase': 'TO_DROPOFF'}],
             'events': [{'tick': 1, 'kind': 'load_end', 'vehicle': 'first', 'task': 'order-one'}],
             'metrics': {'backlog': 1}, 'traffic': {'wait_for': {}}},
        ]
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'replay.json'
            save_compact_replay(path, header, iter(frames))
            replay = json.loads(path.read_text())
        self.assertEqual(list(replay_frames(replay)), frames)
        self.assertEqual(replay['vehicle_encoding'], 'packed-vehicles/le-v1')
        self.assertEqual(replay['fleet'], [{'id': 'first', 'kind': 'diff'}])
        for expected, record in zip(frames, replay['frames'], strict=True):
            sample = expected['vehicles'][0]
            x, y, flags, task, soc = unpack('<HHHHI', base64.b64decode(record['vehicles']))
            self.assertEqual((x, y), tuple(sample['pos']))
            self.assertEqual(flags & 3, sample['heading'])
            self.assertEqual(bool(flags & 4), sample['loaded'])
            self.assertEqual(replay['vehicle_phases'][(flags >> 3) & 15], sample['phase'])
            self.assertEqual(replay['vehicle_motions'][(flags >> 7) & 15], sample['motion'])
            self.assertEqual(replay['tasks'][task - 1]['id'], sample['task'])
            self.assertEqual(soc / 1_000_000, sample['soc'])
            self.assertEqual({key: value for key, value in record.items() if key != 'vehicles'},
                             {key: value for key, value in expected.items() if key != 'vehicles'})

    def test_rejects_incomplete_trace_without_overwriting_previous_output(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'replay.json'
            path.write_text('existing replay')
            with self.assertRaisesRegex(ValueError, '预期运行至第 1 秒'):
                save_compact_replay(path, {'duration': 1, 'tasks': []}, [{'tick': 0, 'vehicles': []}])
            self.assertEqual(path.read_text(), 'existing replay')
            self.assertFalse(path.with_name('replay.json.tmp').exists())
