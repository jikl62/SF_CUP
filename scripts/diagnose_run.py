#!/usr/bin/env python3
"""独立检查逐秒轨迹并输出车辆、订单及路口诊断。"""

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.agv_nexus.diagnostics import diagnose
from src.agv_nexus.experiments import iter_frames, write_csv, write_json
from src.agv_nexus.scenario_io import load_scenario
from src.agv_nexus.scenarios import benchmark, with_fleet


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('run', type=Path, help='包含 trajectory.jsonl.gz 和 run.json 的实验目录')
    parser.add_argument('--output', type=Path, help='诊断目录，默认为 RUN/diagnostics')
    parser.add_argument('--fleet', type=int, help='以配置前 N 辆车复核批量实验')
    parser.add_argument('--kind', choices=('configured', 'omni', 'diff', 'mixed'), default='configured',
                        help='批量实验的车型设置，默认为保留原配置')
    parser.add_argument('--scenario', type=Path, help='规范化场景配置')
    args = parser.parse_args()
    if (args.fleet is not None or args.kind != 'configured') and args.scenario is None:
        parser.error('--fleet/--kind 仅与 --scenario 一起使用')
    output = args.output or args.run / 'diagnostics'
    try:
        if args.scenario:
            scene = load_scenario(args.scenario)
            if args.fleet is not None or args.kind != 'configured':
                fleet = len(scene.vehicles) if args.fleet is None else args.fleet
                scene = with_fleet(scene, fleet, args.kind)
        else:
            metadata = json.loads((args.run / 'run.json').read_text(encoding='utf-8'))
            scene = benchmark(**metadata['synthetic_input'])
        report = diagnose(scene, iter_frames(args.run / 'trajectory.jsonl.gz'))
        write_json(output / 'summary.json', report['summary'])
        for name in ('vehicles', 'orders', 'cells', 'dependencies'):
            artifact = output / f'{name}.csv'
            if name == 'dependencies' and not report[name]:
                artifact.write_text('vehicle,observed_blocker,attributed_vehicle_seconds\n', encoding='utf-8')
            else:
                write_csv(artifact, report[name])
        print(json.dumps(report['summary'], ensure_ascii=False, indent=2))
    except (OSError, ValueError, KeyError) as error:
        parser.exit(2, f'诊断输入错误。{error}\n')
    return 0 if report['summary']['validation']['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
