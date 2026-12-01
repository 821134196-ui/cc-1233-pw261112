"""实验编排：用同一份 Trace 依次运行两种策略 + 负面对照，审计并产出报告。

退出码
------
* ``0``：题目要求的盘安全验证（两种策略）、全局方案的身份/预留不变量、
  以及审计器自检全部通过；
* ``1``：任一硬性门禁失败。
"""

from __future__ import annotations

import argparse
import dataclasses
import os
from typing import Sequence

from . import report as report_mod
from .audit import Auditor
from .engine import SimConfig, Simulator
from .policies import (
    GlobalReconcilePolicy,
    PerNodeAdoptionPolicy,
    RecklessNameKeyedPolicy,
)
from .trace import build_trace


def run_experiment(seed: int = 20261202, out_dir: str = "output",
                   include_negative: bool = True, write_html: bool = True) -> int:
    trace = build_trace(seed)
    config = SimConfig()
    sim = Simulator(trace, config)
    auditor = Auditor()

    # 同一份回放脚本：每个 run 内部 fresh_replay，事件序列完全一致
    r_node = sim.run(PerNodeAdoptionPolicy())
    r_global = sim.run(GlobalReconcilePolicy())
    results = {"per_node": r_node, "global": r_global}
    audits = {
        "per_node": auditor.audit(r_node, trace),
        "global": auditor.audit(r_global, trace),
    }

    r_neg = None
    a_neg = None
    if include_negative:
        r_neg = sim.run(RecklessNameKeyedPolicy())
        results["negative_control"] = r_neg
        a_neg = auditor.audit(r_neg, trace)
        audits["negative_control"] = a_neg

    # ------------------------------------------------------------- 门禁
    checks: list[tuple[bool, str]] = [
        (
            audits["per_node"].disk_safe and audits["global"].disk_safe,
            "两种策略都没有误删仍在使用的盘（审计器按每次删除调用时刻的附着区间独立核查）",
        ),
        (
            audits["global"].identity_ok,
            "全局核对策略：以 UUID 为唯一身份，同名不同身份实例全部独立领养，无合并、无漏管",
        ),
        (
            audits["global"].reservation_first_node_ok
            and audits["global"].reservation_no_starvation,
            "全局核对策略：先收集需求再公平分配，最先恢复的 node-a 峰值预留占比 15%，无阻塞/重平衡",
        ),
        (
            audits["per_node"].identity_ok,
            "逐节点基线同样使用 UUID 身份解析（名称碰撞未被合并）",
        ),
    ]
    if a_neg is not None:
        neg_codes = {f.code for f in a_neg.findings}
        checks.append((
            "UNSAFE_DISK_DELETE_ATTEMPT" in neg_codes
            and "IDENTITY_MERGE" in neg_codes,
            "审计器自检：故意错误实现（名称合并 + 未知盘强删）被正确捕获",
        ))

    passed = all(ok for ok, _ in checks)
    verdict = {"passed": passed, "checks": checks}

    payload = report_mod.build_payload(
        trace, results, audits, verdict, dataclasses.asdict(config))

    os.makedirs(out_dir, exist_ok=True)
    json_path = os.path.join(out_dir, "recovery_report.json")
    md_path = os.path.join(out_dir, "recovery_report.md")
    report_mod.write_json(json_path, payload)
    report_mod.write_markdown(md_path, payload)

    if write_html:
        from .html_report import write_html_report
        html_path = os.path.join(out_dir, "recovery_timeline.html")
        write_html_report(html_path, payload)
        print(f"HTML 时间线: {html_path}")

    print(report_mod.render_console(payload))
    print(f"\n产物文件:\n  {json_path}\n  {md_path}")
    return 0 if passed else 1


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="run_experiment.py",
        description="集群控制面恢复模拟器：同一事件回放对比逐节点领养与全局核对后领养")
    ap.add_argument("--seed", type=int, default=20261202, help="场景种子（默认确定性脚本）")
    ap.add_argument("--out", default="output", help="报告输出目录（默认 output/）")
    ap.add_argument("--skip-negative", action="store_true",
                    help="跳过故意错误的负面对照运行")
    ap.add_argument("--no-html", action="store_true", help="不生成 HTML/SVG 时间线")
    args = ap.parse_args(argv)
    return run_experiment(
        seed=args.seed, out_dir=args.out,
        include_negative=not args.skip_negative, write_html=not args.no_html)


if __name__ == "__main__":
    raise SystemExit(main())
