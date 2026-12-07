#!/usr/bin/env python3
"""SF-AGV Nexus 仿真入口，支持直接运行和 python -m src.batch_experiment。"""

if __package__:
    from .agv_nexus.experiments import main
else:
    from agv_nexus.experiments import main


if __name__ == '__main__':
    raise SystemExit(main())
