# 研发状态

更新于 2026-12-08。公开版提供通用网格仿真、合成场景、手工配置样例与离线轨迹回放。最新更新增加充电先到先充和退出格校验、场景车辆前缀设置、紧凑轨迹格式、期末积压统计、地图缩放和车辆定位。旧版 JSON 回放仍可导入。

| 复验项目 | 状态 | 结果与证据 |
| --- | --- | --- |
| Python 自动化测试 | PASS | 54 项。按下方测试命令复现。 |
| 手工双工位样例 | PASS | 2 单全部按时完成，零碰撞。调度与独立验收可读取紧凑回放。 [输入配置](../configs/example/scene.json) |
| 合成批量对照 | PASS | 两档车队和四种算法共 8 组通过独立轨迹验收。 |
| 合成紧凑回放压力用例 | 轨迹 PASS，业务未达标 | 种子 43，24 台车、72 单、480 秒。完成 71 单，其中 70 单准时，零碰撞、零死锁。 |
| Firefox 回放 | PASS | 随附示例、批量对照、播放、预约和 350 车紧凑轨迹导入、放大定位。 |

轨迹通过表示记录符合运动、占格及订单规则。场景的业务达标另由完成量与截止时间确定。下一阶段使用更多开源或手工构造的布局，测量低负载及拥堵条件下的等待、服务及时率和长回放内存。

## 复现

```bash
python3 -m unittest discover -s tests -v
./scripts/run.sh run --scenario configs/example/scene.json --fleet-size 2 \
  --vehicle-mix mixed --compact-replay --output data/results/check/custom
python3 -m src.agv_nexus.validation data/results/check/custom/replay.json \
  --scenario configs/example/scene.json --fleet-size 2 --vehicle-mix mixed
./scripts/run.sh run --algorithm cdtr --width 44 --height 30 --fleet 24 --tasks 72 \
  --duration 480 --seed 43 --kind mixed --compact-replay --diagnostics --output data/results/check/stress
python3 -m src.agv_nexus.validation data/results/check/stress/trajectory.jsonl.gz \
  --synthetic-run data/results/check/stress/run.json
./scripts/run.sh matrix --fleets 8 12 --algorithms astar sta whca cdtr \
  --seeds 43 --tasks 12 --duration 160 --output data/results/check/matrix
python3 scripts/check_web_replay.py
```

最后一项需要 Firefox 和 geckodriver。浏览器通过本机环回地址加载测试资源。
