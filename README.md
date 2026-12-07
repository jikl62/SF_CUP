# SF-AGV Nexus

多 AGV 物流调度仿真与轨迹回放。支持任务派发、工位准入、空闲车让行、带预约的路径规划，以及逐车、逐单和逐格诊断。仓库随附的回放和实验结果使用合成场景，车辆运行与成本参数为合成演示默认值。

## 快速运行

需要 Python 3.10 及以上，仿真使用标准库。

```bash
python3 -m unittest discover -s tests -v
./scripts/run.sh run --algorithm cdtr --replay --diagnostics --output data/results/check
python3 -m src.agv_nexus.validation data/results/check/trajectory.jsonl.gz \
  --synthetic-run data/results/check/run.json
python3 scripts/diagnose_run.py data/results/check
```

打开网页后可导入本地的 `replay.json`。使用本地服务器时，页面会加载随仓库提供的示例回放。

```bash
python3 -m http.server 8000 --bind 127.0.0.1
```

访问 <http://127.0.0.1:8000/> 查看播放、车辆定位、订单事件、拥堵图与算法对照。

## 算法与输入

`astar`、`sta`、`whca`、`cdtr` 可通过 `--algorithm` 选择。批量对照使用 `./scripts/run.sh matrix --help`，按统一地图、任务与车辆初态运行算法。

自定义场景可用 `--scenario`，JSON 配置引用地图 JSON、任务 CSV 和车辆 CSV。单次运行保存 `metrics.json`、`validation.json`、`schedule.csv`、`cost.csv` 与压缩轨迹。诊断命令读取轨迹，再生成等待分析和逐车辆明细。 [场景输入样例](configs/example/scene.json)
