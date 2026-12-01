#!/usr/bin/env python3
"""集群控制面恢复模拟器 —— 实验入口。

用法：
    python3 run_experiment.py                 # 运行完整对比并输出报告到 output/
    python3 run_experiment.py --no-html      # 不生成 HTML 时间线
    python3 -m unittest discover -s tests -v # 运行测试
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from cluster_sim.experiment import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
