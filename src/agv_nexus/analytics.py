"""统一的完成时刻、计量窗、车队选型及对照统计口径。"""

from collections import defaultdict
from math import ceil
from statistics import mean, stdev


def percentile(values, fraction):
    if not values:
        return 0.0
    ordered = sorted(values)
    return ordered[max(0, ceil(len(ordered) * fraction) - 1)]


def summarize(sim, validation):
    scene = sim.scenario
    start, end = scene.window
    completed = sim.completed
    on_time = sum(completed.get(t.id, float('inf')) <= t.deadline for t in scene.tasks)
    count = sum(start < tick <= end for tick in completed.values())
    costs = sum(v.purchase_price for v in scene.vehicles)
    electricity = sim.totals['energy_vehicle_seconds'] / 3600 * 0.6
    depreciation = costs * (scene.duration / 3600) / 10_000
    empty = sim.totals['empty_distance']
    loaded = sim.totals['loaded_distance']
    observations = max(1, scene.duration * len(scene.vehicles))
    collisions = validation.collision_count
    match = completed == validation.completed
    decision_max = max(sim.decision_ms, default=0)
    hard_constraints = (
        validation.ok and match and collisions == 0 and sim.totals['deadlocks'] == 0
        and on_time == len(scene.tasks)
    )
    return {
        'scenario': scene.name, 'source': scene.source, 'algorithm': sim.algorithm,
        'ablation': sim.ablation if sim.algorithm == 'cdtr' else None,
        'fleet': len(scene.vehicles),
        'omni': sum(v.kind == 'omni' for v in scene.vehicles),
        'diff': sum(v.kind == 'diff' for v in scene.vehicles),
        'total_tasks': len(scene.tasks), 'completed': len(completed), 'on_time': on_time,
        'late': len(completed) - on_time, 'unfinished': len(scene.tasks) - len(completed),
        'on_time_rate': round(on_time / max(1, len(scene.tasks)), 6),
        'makespan_seconds': max(completed.values(), default=None),
        'all_tasks_makespan_seconds': max(completed.values(), default=None) if len(completed) == len(scene.tasks) else None,
        'window_start': start, 'window_end': end,
        'window_released': sum(start < t.release <= end for t in scene.tasks),
        'window_completed': count,
        'warmup_completed': sum(tick <= start for tick in completed.values()),
        'tail_completed': sum(tick > end for tick in completed.values()),
        'window_open_backlog': sum(t.release <= start < completed.get(t.id, float('inf')) for t in scene.tasks),
        'window_close_backlog': sum(t.release <= end < completed.get(t.id, float('inf')) for t in scene.tasks),
        'final_backlog': sum(t.release <= scene.duration < completed.get(t.id, float('inf')) for t in scene.tasks),
        'longest_completed_task_seconds': max(
            (completed[t.id] - t.release for t in scene.tasks if t.id in completed), default=None,
        ),
        'window_throughput_per_hour': round(count * 3600 / (end - start), 4),
        'mean_throughput_per_hour': round(len(completed) * 3600 / scene.duration, 4),
        'target_window_completed': scene.target,
        'distance_m': empty + loaded, 'empty_distance_m': empty,
        'empty_ratio': round(empty / max(1, empty + loaded), 6),
        'utilization': round(sim.totals['working_vehicle_seconds'] / observations, 6),
        'wait_vehicle_seconds': sim.totals['wait_vehicle_seconds'],
        'peak_vehicle_wait_seconds': sim.peak_wait,
        'rejected_moves': sim.totals['rejected_moves'], 'collisions': collisions,
        'deadlocks': sim.totals['deadlocks'], 'oscillations': sim.totals['oscillations'],
        'plans': sim.totals['plans'],
        'empty_plans': sim.totals['empty_plans'],
        'deferred_plans': sim.totals['deferred_plans'],
        'idle_reliefs': sim.totals['idle_reliefs'],
        'energy_kwh': round(sim.totals['energy_vehicle_seconds'] / 3600, 6),
        'purchase_yuan': costs, 'depreciation_yuan': round(depreciation, 6),
        'electricity_yuan': round(electricity, 6),
        'operating_yuan': round(depreciation + electricity, 6),
        'cost_period_seconds': scene.duration,
        'decision_p95_ms': round(percentile(sim.decision_ms, 0.95), 4),
        'decision_max_ms': round(decision_max, 4),
        'planner_expansions_max': max(sim.planner_expansions.values(), default=0),
        'wall_seconds': round(sim.wall_seconds, 4),
        'independent_validation': bool(validation.ok and match),
        'hard_constraints_met': hard_constraints,
        'target_met': (hard_constraints and count >= scene.target) if scene.target is not None else None,
    }


def fleet_recommendation(rows):
    feasible = [row for row in rows if row['target_met'] is True]
    if not feasible:
        return {'status': 'NO_VERIFIED_FEASIBLE_CONFIGURATION', 'minimum_fleet': None, 'minimum_cost': None}
    return {
        'status': 'VERIFIED_WITHIN_TESTED_CONFIGURATION',
        'minimum_fleet': min(feasible, key=lambda row: (row['fleet'], -row['window_completed'], row['distance_m'])),
        'minimum_cost': min(feasible, key=lambda row: (row['operating_yuan'], row['fleet'], row['distance_m'])),
    }


def matrix_recommendations(rows):
    by_stress = defaultdict(lambda: defaultdict(list))
    for row in rows:
        config = (row['fleet'], row['kind_mix'], row['algorithm'], row['ablation'])
        by_stress[row['stress']][config].append(row)
    recommendations = {}
    for stress, configurations in by_stress.items():
        candidates = []
        for (fleet, kind_mix, algorithm, ablation), samples in configurations.items():
            candidates.append({
                'fleet': fleet, 'kind_mix': kind_mix, 'algorithm': algorithm, 'ablation': ablation,
                'samples': len(samples), 'seeds': [r['seed'] for r in samples],
                'target_met': all(r['target_met'] is True for r in samples),
                'window_completed': min(r['window_completed'] for r in samples),
                'operating_yuan': round(mean(r['operating_yuan'] for r in samples), 6),
                'distance_m': round(mean(r['distance_m'] for r in samples), 2),
            })
        recommendations[stress] = fleet_recommendation(candidates)
    return recommendations


def grouped_statistics(rows, group_keys, metrics):
    groups = defaultdict(list)
    for row in rows:
        groups[tuple(row[key] for key in group_keys)].append(row)
    summary = []
    for group, samples in groups.items():
        result = dict(zip(group_keys, group))
        result['samples'] = len(samples)
        for metric in metrics:
            values = [row[metric] for row in samples]
            result[metric] = {
                'mean': round(mean(values), 6),
                'stdev': round(stdev(values), 6) if len(values) > 1 else None,
                'p50': percentile(values, 0.50), 'p95': percentile(values, 0.95),
            }
            if len(values) >= 2:
                # 小样本采用 Student t 的双侧临界值，记录区间所依据的独立种子数。
                t95 = (12.706, 4.303, 3.182, 2.776, 2.571, 2.447, 2.365, 2.306, 2.262,
                       2.228, 2.201, 2.179, 2.160, 2.145, 2.131, 2.120, 2.110, 2.101, 2.093, 2.086)
                critical = t95[min(len(values) - 2, len(t95) - 1)]
                radius = critical * stdev(values) / len(values) ** 0.5
                result[metric]['mean_ci95'] = [round(mean(values) - radius, 6), round(mean(values) + radius, 6)]
        summary.append(result)
    return summary
