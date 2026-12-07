#!/usr/bin/env python3
"""分进程记录合成 240×144 场景的耗时、进程峰值内存和独立轨迹验收。"""

import argparse
import cProfile
import json
from pathlib import Path
import platform
import pstats
import resource
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.agv_nexus.experiments import run_experiment, write_csv, write_json
from src.agv_nexus.scenarios import benchmark


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--fleets', type=int, nargs='+', default=[80, 160, 240, 320, 480])
    parser.add_argument('--tasks', type=int, default=60)
    parser.add_argument('--algorithm', choices=('sta', 'whca', 'cdtr'), default='whca')
    parser.add_argument('--output', type=Path, default=ROOT / 'data/results/performance')
    parser.add_argument('--worker', type=int)
    parser.add_argument('--profile', action='store_true', help='生成额外的 cProfile 样本；单独记录性能')
    args = parser.parse_args()
    if args.worker is not None:
        scene = benchmark(
            fleet=args.worker, width=240, height=144, duration=600,
            tasks=args.tasks, seed=42, kind='mixed',
        )
        row = run_experiment(scene, args.algorithm, args.output, seed=42, save_trace=False)
        row['peak_rss_mib'] = round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / (1024 if sys.platform.startswith('linux') else 2 ** 20), 2)
        row['python'] = platform.python_version()
        row['platform'] = platform.platform()
        write_json(args.output / 'performance.json', row)
        print(f"{args.worker} 台车，{row['wall_seconds']:.2f} 秒，峰值单步 {row['decision_max_ms']:.2f} ms", flush=True)
        return
    args.output.mkdir(parents=True, exist_ok=True)
    rows = []
    for count in args.fleets:
        folder = args.output / f'{args.algorithm}-{count}'
        worker = [
            sys.executable, str(Path(__file__).resolve()), '--worker', str(count),
            '--tasks', str(args.tasks), '--algorithm', args.algorithm, '--output', str(folder),
        ]
        subprocess.run(worker, check=True)
        rows.append(json.loads((folder / 'performance.json').read_text(encoding='utf-8')))
    write_json(args.output / 'scaling.json', rows)
    write_csv(args.output / 'scaling.csv', rows)
    if args.profile:
        args.output.mkdir(parents=True, exist_ok=True)
        scene = benchmark(fleet=100, width=240, height=144, duration=140, tasks=16, kind='mixed')
        from src.agv_nexus.engine import Simulation

        profiler = cProfile.Profile()
        sim = Simulation(scene, args.algorithm)
        profiler.runcall(sim.run, keep_trace=False)
        with (args.output / 'hotspots.txt').open('w', encoding='utf-8') as stream:
            pstats.Stats(profiler, stream=stream).strip_dirs().sort_stats('cumulative').print_stats(25)


if __name__ == '__main__':
    main()
