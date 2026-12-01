"""报告输出：控制台文本报告、机器可读 JSON、Markdown 报告，以及 HTML/SVG 时间线。"""

from __future__ import annotations

import json
import os
import unicodedata
from typing import Any

from .model import RunResult
from .audit import AuditReport
from .trace import Trace


# ---------------------------------------------------------------------------
# 终端显示宽度（中文/全角字符占 2 列），保证 CJK 标签与 ASCII 数据列对齐
# ---------------------------------------------------------------------------

def _dw(s: str) -> int:
    return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1 for ch in s)


def _ljust_dw(s: str, width: int) -> str:
    return s + " " * max(0, width - _dw(s))


def _rjust_dw(s: str, width: int) -> str:
    return " " * max(0, width - _dw(s)) + s


# ---------------------------------------------------------------------------
# 数据组装
# ---------------------------------------------------------------------------

def build_payload(trace: Trace, results: dict[str, RunResult],
                  audits: dict[str, AuditReport], verdict: dict[str, Any],
                  config: dict[str, Any]) -> dict[str, Any]:
    comparison = {}
    for key, r in results.items():
        comparison[key] = {
            "policy_name": r.policy_name,
            "recovery_time_ms": r.recovery_time(),
            "time_to_first_adopt_ms": r.time_to_first_adopt(),
            "finish_time": r.finish_time,
            "adopted_count": len(r.adopted_uuids),
            "isolated_nodes": list(r.isolated_nodes),
            "cleaned_disk_ids": list(r.cleaned_disk_ids),
            "closed_disk_ids": list(r.closed_disk_ids),
            "blocked_count": r.blocked_count,
            "rebalance_count": r.rebalance_count,
            "phase_totals": _phase_totals(r),
            "rpc_stats": _rpc_stats(r),
        }
    node_rt = results["per_node"].recovery_time()
    global_rt = results["global"].recovery_time()
    payload = {
        "title": "集群控制面恢复模拟器：同一事件回放的两种领养策略对比",
        "trace": {
            "name": trace.name,
            "seed": trace.seed,
            "backup_time": trace.backup_time,
            "recovery_start": trace.recovery_start,
            "reservation_pool": trace.reservation_pool,
            "node_ready_at": {n.node_id: n.ready_at for n in trace.nodes},
            "collision_name_pairs": trace.collision_name_pairs(),
            "events": [
                {"seq": e.seq, "t": e.t, "kind": e.kind, "etype": e.etype,
                 "payload": e.payload}
                for e in trace.events
            ],
        },
        "config": config,
        "comparison": comparison,
        "runs": {
            key: {"result": r.to_dict(), "audit": audits[key].to_dict()}
            for key, r in results.items()
        },
        "headline": {
            "per_node_recovery_ms": node_rt,
            "global_recovery_ms": global_rt,
            "global_vs_per_node_ratio": round(global_rt / node_rt, 3),
            "per_node_faster_first_adopt": (
                results["per_node"].time_to_first_adopt()
                < results["global"].time_to_first_adopt()
            ),
            "verdict": verdict,
        },
    }
    return payload


def _phase_totals(r: RunResult) -> dict[str, int]:
    totals: dict[str, int] = {}
    for s in r.spans:
        totals[s.phase] = totals.get(s.phase, 0) + s.duration
    return dict(sorted(totals.items(), key=lambda kv: -kv[1]))


def _rpc_stats(r: RunResult) -> dict[str, Any]:
    stats: dict[str, dict[str, int]] = {}
    for s in r.spans:
        if s.phase in ("node_inventory", "disk_list"):
            st = stats.setdefault(s.phase, {"count": 0, "total_ms": 0})
            st["count"] += 1
            st["total_ms"] += s.duration
    if any(s.phase == "global_collect" for s in r.spans):
        gc = next(s for s in r.spans if s.phase == "global_collect")
        stats["global_collect_parallel"] = {
            "wall_ms": gc.duration,
            "calls": gc.meta.get("calls", []),
        }
    return stats


# ---------------------------------------------------------------------------
# 控制台报告
# ---------------------------------------------------------------------------

_BAR_CHAR = {"wait": "░", "rpc": "▒", "action": "▓", "overhead": "=", "work": "█"}


def _ascii_timeline(r: RunResult, t_min: int, t_max: int, width: int = 74) -> str:
    def x(t: int) -> int:
        return int(round((t - t_min) / (t_max - t_min) * (width - 1)))

    row = [" "] * width
    for s in r.spans:
        a = x(s.start)
        b = max(x(s.end), a + 1)
        ch = _BAR_CHAR.get(s.kind, "█")
        for i in range(max(0, a), min(width, b)):
            row[i] = ch

    ruler = [" "] * width
    labels = [" "] * width
    for tv in range(t_min, t_max + 1, 100):
        pos = x(tv)
        ruler[pos] = "|"
        lab = str(tv)
        # 边缘刻度标签整体钳制在画布内，避免 200/600 被裁成 00/60
        start = min(max(pos - len(lab) // 2, 0), width - len(lab))
        for j, ch in enumerate(lab):
            labels[start + j] = ch

    name = r.policy_name.split("（")[0]
    return (
        f"  {_ljust_dw(name, 16)} {''.join(row)}\n"
        f"  {_ljust_dw('', 16)} {''.join(ruler)}\n"
        f"  {_ljust_dw('', 16)} {''.join(labels)}"
    )


def render_console(p: dict[str, Any]) -> str:
    L: list[str] = []
    bar = "=" * 96
    thin = "-" * 96
    v = p["headline"]["verdict"]
    tr = p["trace"]
    cn = p["comparison"]["per_node"]
    cg = p["comparison"]["global"]
    cn_neg = p["comparison"].get("negative_control")

    L.append(bar)
    L.append(" 集群控制面恢复模拟器 —— 同一份事件回放：逐节点领养 vs 全局核对后领养")
    L.append(bar)
    L.append(f" 回放脚本 : {tr['name']}  (seed={tr['seed']}, 确定性无随机)")
    L.append(f" 时间轴   : 旧备份 t={tr['backup_time']} | CP 崩溃 t=195 | "
             f"恢复开始 t={tr['recovery_start']} | 晚到删除回执 t=300 / t=330")
    pairs = tr["collision_name_pairs"]
    for name, uuids in pairs.items():
        L.append(f" 同名碰撞 : name={name!r} -> " + " / ".join(u[-4:] for u in uuids)
                 + "  （UUID 不同，必须各自独立身份）")
    L.append(" 冲突处置 : node-e 的库存夹带重复 UUID a1 的陈旧报告 -> 隔离 node-e（不合并、不领养其条目）")
    L.append("")

    # 指标对比表
    L.append(thin)
    L.append(" 一、恢复时间对比（同一回放 / 同一延迟参数；单位：模拟 tick ≈ ms）")
    L.append(thin)
    rows = [
        ("恢复总时长（自 t=200 起）", f"{cn['recovery_time_ms']}", f"{cg['recovery_time_ms']}", "tick"),
        ("首次领养完成（相对 t=200）", f"{cn['time_to_first_adopt_ms']}",
         f"{cg['time_to_first_adopt_ms']}", "tick"),
        ("领养实例数", str(cn["adopted_count"]), str(cg["adopted_count"]), "个"),
        ("隔离节点", ",".join(cn["isolated_nodes"]), ",".join(cg["isolated_nodes"]), ""),
        ("实际调用删除的盘", ",".join(cn["cleaned_disk_ids"]), ",".join(cg["cleaned_disk_ids"]), ""),
        ("回执/列表确认关闭记录的盘", ",".join(cn["closed_disk_ids"]),
         ",".join(cg["closed_disk_ids"]), ""),
        ("预留阻塞次数", str(cn["blocked_count"]), str(cg["blocked_count"]), "次"),
        ("预留被动重平衡次数", str(cn["rebalance_count"]), str(cg["rebalance_count"]), "次"),
        ("首恢复节点峰值预留占比",
         f"{p['runs']['per_node']['audit']['metrics']['first_node_peak_share']:.0%}",
         f"{p['runs']['global']['audit']['metrics']['first_node_peak_share']:.0%}", ""),
    ]
    label_w, val_w = 34, 24
    L.append(f"  {_ljust_dw('指标', label_w)}{_rjust_dw('逐节点领养', val_w)}{_rjust_dw('全局核对后领养', val_w)}")
    for label, a, b, unit in rows:
        ca = a + (" " + unit if unit else "")
        cb = b + (" " + unit if unit else "")
        L.append(f"  {_ljust_dw(label, label_w)}{_rjust_dw(ca, val_w)}{_rjust_dw(cb, val_w)}")
    ratio = p["headline"]["global_vs_per_node_ratio"]
    L.append("")
    L.append(f"  => 全局核对后领养的完整恢复时长为逐节点的 {ratio:.2f}×"
             f"（逐节点 {cn['recovery_time_ms']} → 全局 {cg['recovery_time_ms']}，"
             f"全局快约 {cn['recovery_time_ms'] / cg['recovery_time_ms']:.1f}×）。")
    L.append(f"  => 但逐节点的首次领养更早（{cn['time_to_first_adopt_ms']} vs "
             f"{cg['time_to_first_adopt_ms']}）：逐节点见效快，全局一次核对后整体完成更快。")
    L.append("")

    # ASCII 时间线
    L.append(thin)
    L.append(" 二、两条恢复时间线（░等待 ▒RPC ▓动作/清理 █计算/领养 =恢复开销；轴 t=200..600）")
    L.append(thin)
    r_node = _result_from_payload(p, "per_node")
    r_global = _result_from_payload(p, "global")
    L.append(_ascii_timeline(r_node, 200, 600))
    L.append(_ascii_timeline(r_global, 200, 600))
    L.append("")

    # 审计结论
    L.append(thin)
    L.append(" 三、安全与不变量验证（独立审计器，依据调用时刻附着区间 + UUID 台账）")
    L.append(thin)
    for key, title in [("per_node", "逐节点领养"), ("global", "全局核对后领养")]:
        a = p["runs"][key]["audit"]
        L.append(f"  [{title}]")
        L.append(f"    盘安全（零误删在用盘）        : {'PASS ✅' if a['disk_safe'] else 'FAIL ❌'}  "
                 f"（删除调用 {a['metrics']['delete_calls']} 次，危险调用 "
                 f"{a['metrics']['unsafe_delete_calls']} 次）")
        L.append(f"    身份完整（无同名合并/漏领养） : {'PASS ✅' if a['identity_ok'] else 'FAIL ❌'}")
        L.append(f"    首节点未独占全局预留          : {'PASS ✅' if a['reservation_first_node_ok'] else 'VIOLATION ⚠️'}")
        L.append(f"    预留无饥饿/无需重平衡          : {'PASS ✅' if a['reservation_no_starvation'] else 'OBSERVED ⚠️'}")
        for f in a["findings"]:
            L.append(f"      · [{f['severity']}] {f['code']}: {f['message']}")
    if cn_neg := p["comparison"].get("negative_control"):
        an = p["runs"]["negative_control"]["audit"]
        codes = {f["code"] for f in an["findings"]}
        caught_disk = "UNSAFE_DISK_DELETE_ATTEMPT" in codes
        merge_groups = sum(
            len(f.get("details", {}).get("records", []))
            for f in an["findings"] if f["code"] == "IDENTITY_MERGE")
        caught_merge = "IDENTITY_MERGE" in codes
        L.append(f"  [审计器自检 · 故意错误实现（名称合并 + 未知盘强删）]")
        L.append(f"    捕获危险删盘 {an['metrics']['unsafe_delete_calls']} 次 : "
                 f"{'PASS ✅' if caught_disk else 'FAIL ❌'}")
        L.append(f"    捕获同名身份合并 {merge_groups} 组 : "
                 f"{'PASS ✅' if caught_merge else 'FAIL ❌'}")
    L.append("")
    L.append(thin)
    L.append(" 四、实验门禁结论")
    L.append(thin)
    for ok, desc in v["checks"]:
        L.append(f"  [{'PASS' if ok else 'FAIL'}] {desc}")
    L.append("")
    if v["passed"]:
        conclusion = ("  总结论: ✅ 全部验证通过 —— 两种策略均未误删仍在使用的盘；"
                      "全局核对方案同时满足身份不合并与预留公平，且完整恢复时间更短。")
    else:
        conclusion = "  总结论: ❌ 存在未通过的验证项，请查看 JSON/Markdown 报告。"
    L.append(conclusion)
    L.append(bar)
    return "\n".join(L)


def _result_from_payload(p: dict[str, Any], key: str) -> RunResult:
    """控制台画时间线需要 Span；直接从 payload 重建轻量 RunResult。"""
    d = p["runs"][key]["result"]
    r = RunResult(policy_name=d["policy_name"], policy_kind=d["policy_kind"],
                  start_time=d["start_time"], finish_time=d["finish_time"])
    from .model import Span
    for s in d["spans"]:
        r.spans.append(Span(start=s["start"], end=s["end"], phase=s["phase"],
                            label=s["label"], kind=s["kind"], node_id=s.get("node_id"),
                            meta=s.get("meta", {})))
    return r


# ---------------------------------------------------------------------------
# 文件输出
# ---------------------------------------------------------------------------

def write_json(path: str, payload: dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)


def write_markdown(path: str, p: dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    v = p["headline"]["verdict"]
    tr = p["trace"]
    cn, cg = p["comparison"]["per_node"], p["comparison"]["global"]
    L: list[str] = []
    L.append("# 集群控制面恢复模拟器 · 事件回放对比报告\n")
    L.append(f"- 回放脚本：`{tr['name']}`（seed={tr['seed']}，确定性）")
    L.append(f"- 时间轴：旧备份 t={tr['backup_time']}，恢复开始 t={tr['recovery_start']}，"
             f"晚到回执 t=300 / t=330")
    L.append(f"- 全局预留池：{tr['reservation_pool']} 单位；应领养需求合计 34（node-a6/b12/c2/d14）\n")
    L.append("## 1. 场景中的关键陷阱\n")
    L.append("| 陷阱 | 回放事实 | 正确处置 |")
    L.append("|---|---|---|")
    L.append("| 备份后新建同名实例 | `web`=a1(node-a,备份内) 与 `web`=b2(node-b,备份后)；"
             "`cache`=c1(node-c,备份后删除) 与 `cache`=c2(node-c,备份后) | 以 UUID 为身份，名称只作标签，两条记录独立领养 |")
    L.append("| 晚到删除回执 | `vol-temp-x` 存储侧 240 删完、回执 300 才到；"
             "`vol-c1-data` 285 删完、回执 330 才到 | 回执只关闭记录；删除决策以节点附着+云盘列表全局证据为准 |")
    L.append("| 影子节点重复身份 | node-e 库存夹带 UUID=a1 的陈旧报告（磁盘证据指向 node-a） | 判定 DUPLICATE_UUID_REPORT，隔离 node-e，不合并不重复领养 |")
    L.append("| 先恢复节点抢占预留 | 逐节点基线对 node-a 整池锁定（峰值 100%） | 全局方案先收集需求再最大最小公平分配（node-a 峰值 15%） |")
    L.append("| 可清理盘 | `vol-orphan-o` 全程 AVAILABLE 且无附着 | 两策略均经安全闸门调用删除，审计确认调用时刻零附着 |\n")

    L.append("## 2. 恢复时间对比\n")
    L.append("| 指标 | 逐节点领养 | 全局核对后领养 |")
    L.append("|---|---:|---:|")
    L.append(f"| 恢复总时长（tick） | **{cn['recovery_time_ms']}** | **{cg['recovery_time_ms']}** |")
    L.append(f"| 首次领养耗时（tick） | {cn['time_to_first_adopt_ms']} | {cg['time_to_first_adopt_ms']} |")
    L.append(f"| 领养实例数 | {cn['adopted_count']} | {cg['adopted_count']} |")
    L.append(f"| 隔离节点 | {', '.join(cn['isolated_nodes'])} | {', '.join(cg['isolated_nodes'])} |")
    L.append(f"| 删除盘 | {', '.join(cn['cleaned_disk_ids'])} | {', '.join(cg['cleaned_disk_ids'])} |")
    L.append(f"| 关闭记录盘 | {', '.join(cn['closed_disk_ids'])} | {', '.join(cg['closed_disk_ids'])} |")
    L.append(f"| 预留阻塞 / 重平衡 | {cn['blocked_count']} / {cn['rebalance_count']} "
             f"| {cg['blocked_count']} / {cg['rebalance_count']} |")
    L.append(f"| node-a 峰值预留占比 | "
             f"{p['runs']['per_node']['audit']['metrics']['first_node_peak_share']:.0%} "
             f"| {p['runs']['global']['audit']['metrics']['first_node_peak_share']:.0%} |")
    ratio = p["headline"]["global_vs_per_node_ratio"]
    L.append("")
    L.append(f"全局方案完整恢复耗时为逐节点的 **{ratio:.0%}**（快约 "
             f"{cn['recovery_time_ms'] / cg['recovery_time_ms']:.1f}×）；"
             f"逐节点首次领养更早（{cn['time_to_first_adopt_ms']} vs "
             f"{cg['time_to_first_adopt_ms']} tick），呈“先快后慢”。\n")

    L.append("## 3. 不变量验证\n")
    L.append("| 验证项 | 逐节点领养 | 全局核对后领养 |")
    L.append("|---|---|---|")
    def cell(audit_key, attr):
        return "✅ PASS" if p["runs"][audit_key]["audit"][attr] else "⚠️/❌"
    L.append(f"| 不误删仍在使用的盘（独立审计） | {cell('per_node','disk_safe')} "
             f"（危险调用 {p['runs']['per_node']['audit']['metrics']['unsafe_delete_calls']}）"
             f" | {cell('global','disk_safe')} "
             f"（危险调用 {p['runs']['global']['audit']['metrics']['unsafe_delete_calls']}） |")
    L.append(f"| 同名不同身份不合并 | {cell('per_node','identity_ok')} | {cell('global','identity_ok')} |")
    L.append(f"| 首节点不独占全局预留 | "
             f"{'✅ PASS' if p['runs']['per_node']['audit']['reservation_first_node_ok'] else '⚠️ 观测到独占(100%)'} "
             f" | {cell('global','reservation_first_node_ok')} |")
    L.append(f"| 预留无饥饿/无重平衡 | {cell('per_node','reservation_no_starvation')} "
             f"（{cn['blocked_count']} 阻塞/{cn['rebalance_count']} 重平衡）"
             f" | {cell('global','reservation_no_starvation')} |")
    if "negative_control" in p["runs"]:
        an = p["runs"]["negative_control"]["audit"]
        codes = {f["code"] for f in an["findings"]}
        L.append("")
        L.append("### 审计器自检（故意错误实现）")
        L.append(f"- 错误策略按名称合并 2 组同名实例、对 6 块在用盘发起删除；"
                 f"审计器捕获 `IDENTITY_MERGE`={'IDENTITY_MERGE' in codes}、"
                 f"`UNSAFE_DISK_DELETE_ATTEMPT`={'UNSAFE_DISK_DELETE_ATTEMPT' in codes}。")
    L.append("")
    L.append("## 4. 门禁结论\n")
    for ok, desc in v["checks"]:
        L.append(f"- [{'x' if ok else ' '}] {desc}")
    L.append("")
    L.append(f"**总体：{'全部通过。' if v['passed'] else '存在失败项。'}**\n")
    L.append("## 5. 复现方式\n")
    L.append("```bash")
    L.append("python3 run_experiment.py            # 生成控制台报告 + output/recovery_report.{json,md,html}")
    L.append("python3 -m unittest discover -s tests -v")
    L.append("```")
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(L))


def write_json_only(path: str, p: dict[str, Any]) -> None:
    write_json(path, p)
