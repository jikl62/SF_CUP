"""运行、保存及独立回验可复现实验。"""

import argparse
import csv
import gzip
import hashlib
import json
import platform
import sys
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory

from .analytics import grouped_statistics, matrix_recommendations, summarize
from .engine import Simulation
from .scenario_io import load_scenario
from .scenarios import benchmark, with_fleet
from .validation import validate_trace

ROOT = Path(__file__).resolve().parents[2]
ALGORITHMS = ('astar', 'sta', 'whca', 'cdtr')
ABLATIONS = ('base', 'congestion', 'urgency', 'rolling', 'station', 'full')
METRICS = ('completed', 'on_time_rate', 'window_completed', 'distance_m', 'wait_vehicle_seconds',
           'decision_p95_ms', 'wall_seconds')


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + '.tmp')
    with temporary.open('w', encoding='utf-8') as stream:
        json.dump(data, stream, ensure_ascii=False, indent=2)
        stream.write('\n')
    temporary.replace(path)


def write_csv(path, rows):
    if rows:
        with path.open('w', encoding='utf-8', newline='') as stream:
            writer = csv.DictWriter(stream, fieldnames=rows[0].keys(), lineterminator="\n")
            writer.writeheader()
            writer.writerows(rows)


def replay_header(scene, summary):
    return {
        'schema': 'sf-agv-nexus/2',
        'scenario': scene.name, 'source': scene.source, 'duration': scene.duration,
        'map': {
            'width': scene.grid.width, 'height': scene.grid.height,
            'blocked': sorted(scene.grid.blocked), 'pickups': scene.grid.pickups,
            'dropoffs': scene.grid.dropoffs, 'chargers': scene.grid.chargers,
            'charger_queues': {f'{x},{y}': queue for (x, y), queue in scene.grid.charger_queues.items()},
            'card_for_drop': scene.grid.card_for_drop,
        },
        'tasks': [{**asdict(task), 'deadline': task.deadline} for task in scene.tasks],
        'metrics': summary,
    }


def iter_frames(path):
    with gzip.open(path, 'rt', encoding='utf-8') as stream:
        for line in stream:
            yield json.loads(line)


def save_replay(path, scene, summary, trace):
    temporary = path.with_name(path.name + '.tmp')
    with temporary.open('w', encoding='utf-8') as stream:
        header = json.dumps(replay_header(scene, summary), ensure_ascii=False)
        stream.write(header[:-1] + ',"frames":[\n')
        separator = ''
        for frame in iter_frames(trace):
            stream.write(separator + json.dumps(frame, ensure_ascii=False, separators=(',', ':')))
            separator = ',\n'
        stream.write('\n]}\n')
    temporary.replace(path)


def run_experiment(scene, algorithm, output, *, ablation='full', horizon=24, replay=False,
                   save_trace=True, seed=None, diagnostics=False, coordination=True):
    output.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output) as staging:
        trace = Path(staging) / 'trajectory.jsonl.gz'
        sim = Simulation(scene, algorithm, ablation=ablation, horizon=horizon, include_reservations=replay,
                         diagnostics=diagnostics, coordination=coordination)
        with gzip.open(trace, 'wt', encoding='utf-8', compresslevel=1) as stream:
            def log(frame):
                stream.write(json.dumps(frame, ensure_ascii=False, separators=(',', ':')) + '\n')
            sim.run(log, keep_trace=False)
        report = validate_trace(scene, iter_frames(trace))
        summary = summarize(sim, report)
        summary['seed'] = seed
        if replay:
            save_replay(output / 'replay.json', scene, summary, trace)
        if save_trace:
            trace.replace(output / trace.name)

    write_json(output / 'metrics.json', summary)
    write_json(output / 'validation.json', report.to_dict())
    run = {
        'schema': 'sf-agv-nexus/2', 'horizon': horizon, 'seed': seed, 'python': sys.version.split()[0],
        'platform': platform.platform(), 'map_sha256': _digest(replay_header(scene, {})['map']),
        'tasks_sha256': _digest([asdict(t) for t in scene.tasks]),
        'vehicles_sha256': _digest([asdict(v) for v in scene.vehicles]),
        'events_sha256': _digest([asdict(event) for event in scene.events]),
        'source': scene.source, 'scene': scene.name, 'algorithm': algorithm,
        'ablation': ablation, 'verify_state': True, 'charging': scene.charging,
        'diagnostics': diagnostics, 'station_coordination': coordination,
    }
    if scene.source == 'synthetic' and seed is not None and scene.name.startswith('benchmark-'):
        kind, stress = scene.name.rsplit('-', 2)[-2:]
        run['synthetic_input'] = {
            'seed': seed, 'width': scene.grid.width, 'height': scene.grid.height,
            'fleet': len(scene.vehicles), 'tasks': len(scene.tasks), 'duration': scene.duration,
            'kind': kind, 'stress': stress,
        }
    write_json(output / 'run.json', run)
    write_csv(output / 'decision_timings.csv', [
        {'tick': tick, 'decision_ms': elapsed, 'wall_seconds': sim.elapsed_by_tick[tick]}
        for tick, elapsed in enumerate(sim.decision_ms)
    ] + [{'tick': scene.duration, 'decision_ms': '', 'wall_seconds': sim.elapsed_by_tick[-1]}])
    write_csv(output / 'schedule.csv', [{
        'task': task.id, 'vehicle': sim.orders[task.id].owner, 'release': task.release,
        'deadline': task.deadline, 'completed': sim.completed.get(task.id),
        'status': sim.orders[task.id].phase.value,
        'on_time': (sim.completed[task.id] <= task.deadline) if task.id in sim.completed else False,
    } for task in scene.tasks])
    write_csv(output / 'cost.csv', [{key: summary[key] for key in (
        'fleet', 'omni', 'diff', 'energy_kwh', 'purchase_yuan', 'depreciation_yuan',
        'electricity_yuan', 'operating_yuan', 'cost_period_seconds',
    )}])
    return summary


def _digest(value):
    canonical = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':'))
    return hashlib.sha256(canonical.encode('utf-8')).hexdigest()


def matrix(args):
    rows = []
    if not args.scenario and args.fleets is None:
        args.fleets = [8, 12]
    configs = [load_scenario(path) for path in args.scenario] if args.scenario else [None]
    for scene_index, configured in enumerate(configs):
        fleets = args.fleets or ([100, 200, 300, 400, 500] if configured else [args.fleet])
        for fleet in fleets:
            for kind in args.kinds:
                for seed in ([None] if configured else args.seeds):
                    for stress in (['none'] if configured else args.stresses):
                        scene = with_fleet(configured, fleet, kind) if configured else benchmark(
                            seed=seed, fleet=fleet, kind=kind, tasks=args.tasks, duration=args.duration,
                            width=args.width, height=args.height, stress=stress,
                        )
                        for algorithm in args.algorithms:
                            variations = args.ablations if algorithm == 'cdtr' else ['full']
                            for variation in variations:
                                label = f's{scene_index}-{fleet}-{kind}-{seed}-{stress}-{algorithm}-{variation}'
                                print(f'运行 {label}', flush=True)
                                row = run_experiment(
                                    scene, algorithm, args.output / label, seed=seed, ablation=variation,
                                    horizon=args.horizon, save_trace=args.keep_traces,
                                    diagnostics=args.diagnostics, coordination=not args.no_station_coordination,
                                )
                                row.update({'scenario_config': scene_index, 'kind_mix': kind, 'stress': stress})
                                rows.append(row)
    write_json(args.output / 'comparison.json', rows)
    write_csv(args.output / 'comparison.csv', rows)
    write_json(args.output / 'statistics.json', grouped_statistics(
        rows, ('scenario_config', 'fleet', 'kind_mix', 'stress', 'algorithm', 'ablation'), METRICS,
    ))
    write_json(args.output / 'recommendations.json', {
        str(index): matrix_recommendations([r for r in rows if r['scenario_config'] == index])
        for index in range(len(configs))
    })
    return 0 if all(r['independent_validation'] for r in rows) else 1


def build_parser():
    parser = argparse.ArgumentParser(description='SF-AGV Nexus V2.0 批量仿真与轨迹验收')
    sub = parser.add_subparsers(dest='command')
    for command in ('run', 'matrix'):
        child = sub.add_parser(command)
        child.add_argument('--seed', type=int, default=42)
        child.add_argument('--width', type=int, default=28)
        child.add_argument('--height', type=int, default=18)
        child.add_argument('--fleet', type=int, default=10)
        child.add_argument('--tasks', type=int, default=36)
        child.add_argument('--duration', type=int, default=180)
        child.add_argument('--horizon', type=int, default=24)
        child.add_argument('--output', type=Path, default=ROOT / 'data' / 'results' / command)
        child.add_argument('--diagnostics', action='store_true', help='记录逐次规划及拒绝原因')
        child.add_argument('--no-station-coordination', action='store_true', help='工位策略消融')
        if command == 'run':
            child.add_argument('--scenario', type=Path)
            child.add_argument('--algorithm', choices=ALGORITHMS)
            child.add_argument('--ablation', choices=ABLATIONS, default='full')
            child.add_argument('--kind', choices=('omni', 'diff', 'mixed'), default='omni')
            child.add_argument('--stress', choices=('none', 'burst', 'fault', 'closure', 'slow', 'combined'), default='none')
            child.add_argument('--replay', action='store_true')
        else:
            child.add_argument('--scenario', type=Path, action='append')
            child.add_argument('--algorithms', choices=ALGORITHMS, nargs='+', default=list(ALGORITHMS))
            child.add_argument('--ablations', choices=ABLATIONS, nargs='+', default=['full'])
            child.add_argument('--seeds', type=int, nargs='+', default=[42, 43, 44])
            child.add_argument('--fleets', type=int, nargs='+')
            child.add_argument('--kinds', choices=('configured', 'omni', 'diff', 'mixed'), nargs='+', default=['omni'])
            child.add_argument('--stresses', choices=('none', 'burst', 'fault', 'closure', 'slow', 'combined'),
                               nargs='+', default=['none'])
            child.add_argument('--keep-traces', action='store_true')
    return parser


def main(argv=None):
    values = list(sys.argv[1:] if argv is None else argv)
    args = build_parser().parse_args(values or ['run', '--replay'])
    if args.command == 'matrix':
        if not args.scenario and 'configured' in args.kinds:
            raise SystemExit('configured 车型需要指定 --scenario')
        try:
            return matrix(args)
        except (OSError, ValueError) as error:
            print(f'批量实验输入或输出错误。{error}', file=sys.stderr)
            return 2
    seed = None
    if args.scenario:
        try:
            scene = load_scenario(args.scenario)
        except ValueError as error:
            print(f'场景导入失败。{error}', file=sys.stderr)
            return 2
    else:
        seed = args.seed
        scene = benchmark(seed=seed, width=args.width, height=args.height, fleet=args.fleet,
                          tasks=args.tasks, duration=args.duration, kind=args.kind, stress=args.stress)
    result = run_experiment(scene, args.algorithm or 'cdtr', args.output, ablation=args.ablation,
                            horizon=args.horizon, seed=seed, replay=args.replay,
                            diagnostics=args.diagnostics, coordination=not args.no_station_coordination)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result['independent_validation'] else 1
