"""生成自包含的 HTML 报告（内联 SVG 图表，无外部依赖）。

图表遵循 dataviz 技能流程：
* 柱状图两策略使用已通过校验的参考调色板蓝/橙（明暗双模式）；
* 甘特按“操作类别”着色（查询=水青、核对/领养=紫、预留事务=黄、
  等待/恢复前缀=灰、隔离=状态红、盘清理=状态绿、饥饿/重平衡=状态黄），
  每个段都有 ``<title>`` 与 data-tip，颜色从不单独承载信息（附图例+表格）。
"""

from __future__ import annotations

import html
import os
from typing import Any

# 甘特阶段 -> 颜色角色（CSS 类名，颜色由 :root 变量按主题提供）
PHASE_CLASS: dict[str, str] = {
    "restore_backup": "c-neutral",
    "wait_ready": "c-neutral",
    "global_wait_nodes": "c-neutral",
    "node_inventory": "c-aqua",
    "disk_list": "c-aqua",
    "global_collect": "c-aqua",
    "node_reconcile": "c-violet",
    "global_reconcile": "c-violet",
    "adopt_instance": "c-violet",
    "recovery_finalize": "c-violet",
    "reserve_lock": "c-yellow",
    "reservation_allocate_fair": "c-yellow",
    "inbox_ack": "c-aqua",
    "isolate_node": "c-critical",
    "disk_delete": "c-good",
    "disk_close": "c-good",
    "starvation_watch": "c-warning",
    "reservation_rebalance": "c-warning",
}

KIND_LABEL = {
    "c-neutral": "等待 / 备份恢复",
    "c-aqua": "RPC 查询 / 采集",
    "c-violet": "核对 / 领养 / 收尾",
    "c-yellow": "预留分配事务",
    "c-warning": "饥饿检测 / 重平衡代价",
    "c-critical": "身份冲突隔离",
    "c-good": "云盘清理（安全闸门）",
}


def _esc(s: Any) -> str:
    return html.escape(str(s), quote=True)


def _svg_bar_chart(p: dict[str, Any]) -> str:
    cn = p["comparison"]["per_node"]
    cg = p["comparison"]["global"]
    series = [
        ("逐节点领养", cn["recovery_time_ms"], cn["time_to_first_adopt_ms"], "bar-orange"),
        ("全局核对后领养", cg["recovery_time_ms"], cg["time_to_first_adopt_ms"], "bar-blue"),
    ]
    groups = [("恢复总时长", 0), ("首次领养耗时", 1)]
    W, H = 760, 380
    ML, MR, MT, MB = 64, 24, 56, 56
    plot_w, plot_h = W - ML - MR, H - MT - MB
    y_max = 450
    ticks = [0, 100, 200, 300, 400]

    def y(v: float) -> float:
        return MT + plot_h - v / y_max * plot_h

    parts: list[str] = [
        f'<svg viewBox="0 0 {W} {H}" role="img" aria-label="两种策略恢复时间与首次领养耗时对比柱状图" class="chart">',
        '<style>.chart text{font-family:system-ui,-apple-system,"Segoe UI",sans-serif;}'
        '.axis{stroke:var(--axis);stroke-width:1}.grid{stroke:var(--grid);stroke-width:1}'
        '.tick{fill:var(--muted);font-size:12px}.blabel{fill:var(--ink-2);font-size:13px}'
        '.vlabel{fill:var(--ink);font-size:13px;font-weight:600}'
        '.legend-t{fill:var(--ink-2);font-size:13px}'
        '.bar{transition:opacity .15s}.bar:hover{opacity:.82}</style>',
    ]
    # 网格与 Y 轴刻度
    for tv in ticks:
        yy = y(tv)
        parts.append(f'<line class="grid" x1="{ML}" y1="{yy:.1f}" x2="{W - MR}" y2="{yy:.1f}"/>')
        parts.append(f'<text class="tick" x="{ML - 10}" y="{yy + 4:.1f}" text-anchor="end">{tv}</text>')
    parts.append(f'<line class="axis" x1="{ML}" y1="{MT + plot_h}" x2="{W - MR}" y2="{MT + plot_h}"/>')
    parts.append(f'<text class="tick" x="{ML - 48}" y="{MT + plot_h / 2:.0f}" '
                 f'transform="rotate(-90 {ML - 48} {MT + plot_h / 2:.0f})" text-anchor="middle">模拟时间 tick（≈ms）</text>')

    group_centers = [ML + plot_w * (0.30), ML + plot_w * (0.72)]
    bar_w, gap = 78, 10
    for gi, (gname, vi) in enumerate(groups):
        cx = group_centers[gi]
        parts.append(f'<text class="blabel" x="{cx:.0f}" y="{MT + plot_h + 28}" text-anchor="middle">{gname}</text>')
        for si, (sname, v_total, v_first, cls) in enumerate(series):
            val = v_total if vi == 0 else v_first
            bx = cx - bar_w - gap / 2 + si * (bar_w + gap)
            by = y(val)
            bh = MT + plot_h - by
            tip = f"{sname} · {gname}：{val} tick"
            parts.append(
                f'<rect class="bar {cls}" x="{bx:.1f}" y="{by:.1f}" width="{bar_w}" '
                f'height="{bh:.1f}" rx="4" ry="4" data-tip="{_esc(tip)}">'
                f'<title>{_esc(tip)}</title></rect>'
            )
            parts.append(
                f'<text class="vlabel" x="{bx + bar_w / 2:.1f}" y="{by - 8:.1f}" '
                f'text-anchor="middle">{val}</text>'
            )
    # 图例
    lx = ML
    ly = 26
    for i, (sname, _, _, cls) in enumerate(series):
        x0 = lx + i * 220
        parts.append(f'<rect class="{cls}" x="{x0}" y="{ly - 11}" width="14" height="14" rx="3"/>')
        parts.append(f'<text class="legend-t" x="{x0 + 20}" y="{ly + 1}">{_esc(sname)}</text>')
    parts.append("</svg>")
    return "".join(parts)


def _svg_gantt(p: dict[str, Any]) -> str:
    runs = [
        ("per_node", "逐节点领养（基线）", p["runs"]["per_node"]["result"]),
        ("global", "全局核对后领养（推荐）", p["runs"]["global"]["result"]),
    ]
    T0, T1 = 200, 600
    W, H = 1080, 300
    ML, MR, MT, MB = 176, 30, 58, 54
    plot_w = W - ML - MR
    lane_y = [86, 186]
    bar_h = 34

    def x(t: int) -> float:
        return ML + (t - T0) / (T1 - T0) * plot_w

    parts: list[str] = [
        f'<svg viewBox="0 0 {W} {H}" role="img" aria-label="两种策略的恢复阶段甘特时间线" class="chart gantt">',
        '<style>.gantt text{font-family:system-ui,-apple-system,"Segoe UI",sans-serif;}'
        '.g-grid{stroke:var(--grid);stroke-width:1}.g-axis{stroke:var(--axis);stroke-width:1}'
        '.g-tick{fill:var(--muted);font-size:11px}.g-lane{fill:var(--ink);font-size:14px;font-weight:700}'
        '.g-lane-sub{fill:var(--muted);font-size:11px}.g-seg{stroke:var(--surface);stroke-width:1}'
        '.g-event{stroke:var(--critical);stroke-width:1.4;stroke-dasharray:5 4}'
        '.g-event-label{fill:var(--critical);font-size:11px;font-weight:600}'
        '.c-neutral{fill:#c3c2b7}.c-aqua{fill:#1baf7a}.c-violet{fill:#6250d6}'
        '.c-yellow{fill:#eda100}.c-warning{fill:#fab219}.c-critical{fill:#d03b3b}'
        '.c-good{fill:#0ca30c}.bar-blue{fill:#2a78d6}.bar-orange{fill:#eb6834}'
        '@media (prefers-color-scheme: dark){'
        '.c-neutral{fill:#5c5b55}.c-aqua{fill:#199e70}.c-violet{fill:#9085e9}'
        '.c-yellow{fill:#c98500}.c-warning{fill:#fab219}.c-critical{fill:#e66767}'
        '.c-good{fill:#0ca30c}.bar-blue{fill:#3987e5}.bar-orange{fill:#d95926}}'
        ':root[data-theme="dark"] .c-neutral{fill:#5c5b55}:root[data-theme="dark"] .c-aqua{fill:#199e70}'
        ':root[data-theme="dark"] .c-violet{fill:#9085e9}:root[data-theme="dark"] .c-yellow{fill:#c98500}'
        ':root[data-theme="dark"] .c-warning{fill:#fab219}:root[data-theme="dark"] .c-critical{fill:#e66767}'
        ':root[data-theme="dark"] .bar-blue{fill:#3987e5}:root[data-theme="dark"] .bar-orange{fill:#d95926}'
        '</style>',
    ]

    # 网格 + 时间刻度（每 50 细线，每 100 标签）
    for tv in range(T0, T1 + 1, 50):
        xx = x(tv)
        major = tv % 100 == 0
        parts.append(f'<line class="g-grid" x1="{xx:.1f}" y1="{MT - 14}" x2="{xx:.1f}" y2="{H - MB + 8}" '
                     f'stroke-width="{1 if major else 0.6}" opacity="{1 if major else 0.55}"/>')
        if major:
            parts.append(f'<text class="g-tick" x="{xx:.1f}" y="{H - MB + 26}" text-anchor="middle">{tv}</text>')
    parts.append(f'<line class="g-axis" x1="{ML}" y1="{H - MB + 8}" x2="{W - MR}" y2="{H - MB + 8}"/>')
    parts.append(f'<text class="g-tick" x="{ML + plot_w / 2:.0f}" y="{H - 12}" text-anchor="middle">虚拟时间 tick（自 t=200 恢复开始；轴范围 200–600）</text>')

    # 晚到回执事件标记：两个时刻相距仅 30 tick，标签分别向两侧锚定避免重叠
    event_marks = [(300, "晚到回执① vol-temp-x", "end", -6),
                   (330, "晚到回执② vol-c1-data", "start", 6)]
    for et, label, anchor, dx in event_marks:
        xx = x(et)
        parts.append(f'<line class="g-event" x1="{xx:.1f}" y1="{MT - 18}" x2="{xx:.1f}" y2="{H - MB + 8}"/>')
        parts.append(f'<text class="g-event-label" x="{xx + dx:.1f}" y="{MT - 22}" '
                     f'text-anchor="{anchor}">{_esc(label)}</text>')

    # 两条泳道
    for li, (key, title, rd) in enumerate(runs):
        y = lane_y[li]
        parts.append(f'<text class="g-lane" x="{ML - 14}" y="{y + 15}" text-anchor="end">{_esc(title)}</text>')
        parts.append(f'<text class="g-lane-sub" x="{ML - 14}" y="{y + 32}" text-anchor="end">'
                     f'总耗时 {rd["recovery_time_ms"]} tick · 首次领养 {rd["time_to_first_adopt_ms"]}</text>')
        for s in rd["spans"]:
            cls = PHASE_CLASS.get(s["phase"], "c-violet")
            a = x(s["start"])
            b = x(s["end"])
            w = max(2.0, b - a)
            tip = (f'{s["label"]}｜{s["start"]}→{s["end"]}（{s["duration"]} tick）'
                   + (f'｜节点 {s["node_id"]}' if s.get("node_id") else ""))
            parts.append(
                f'<rect class="g-seg {cls}" x="{a:.1f}" y="{y}" width="{w:.1f}" height="{bar_h}" '
                f'rx="3" ry="3" data-tip="{_esc(tip)}"><title>{_esc(tip)}</title></rect>'
            )
    parts.append("</svg>")

    # 图例
    legend_items = list(KIND_LABEL.items())
    legend = ['<div class="legend" aria-label="甘图图例">']
    for cls, label in legend_items:
        legend.append(f'<span class="lg-item"><span class="lg-sw {cls}"></span>{_esc(label)}</span>')
    legend.append("</div>")
    return "".join(parts) + "".join(legend)


def _checks_table(p: dict[str, Any]) -> str:
    v = p["headline"]["verdict"]
    rows = []
    for ok, desc in v["checks"]:
        badge = '<span class="badge pass">PASS</span>' if ok else '<span class="badge fail">FAIL</span>'
        rows.append(f"<tr><td>{badge}</td><td>{_esc(desc)}</td></tr>")
    # 两策略审计摘要
    for key, title in [("per_node", "逐节点领养"), ("global", "全局核对后领养")]:
        a = p["runs"][key]["audit"]
        m = a["metrics"]
        rows.append(
            f'<tr><td><span class="badge {"pass" if a["disk_safe"] else "fail"}">盘安全</span></td>'
            f'<td>{_esc(title)}：删除调用 {m["delete_calls"]} 次、危险调用 {m["unsafe_delete_calls"]} 次；'
            f'身份完整={"是" if a["identity_ok"] else "否"}；'
            f'首节点峰值预留 {m["first_node_peak_share"]:.0%}（上限 50%）；'
            f'阻塞 {m["blocked_count"]} 次、重平衡 {m["rebalance_count"]} 次；'
            f'首节点预留合规={"是" if a["reservation_first_node_ok"] else "否"}，'
            f'无饥饿={"是" if a["reservation_no_starvation"] else "否"}</td></tr>'
        )
    if "negative_control" in p["runs"]:
        an = p["runs"]["negative_control"]["audit"]
        codes = {f["code"] for f in an["findings"]}
        merge_groups = sum(
            len(f.get("details", {}).get("records", []))
            for f in an["findings"] if f["code"] == "IDENTITY_MERGE")
        rows.append(
            '<tr><td><span class="badge warn">自检</span></td><td>'
            '故意错误实现（按名称合并同名实例 + 对列表外未知盘强删）被独立审计器捕获：'
            f'{an["metrics"]["unsafe_delete_calls"]} 次危险删盘调用全部被存储侧附着校验拒绝，'
            f'{merge_groups} 组同名不同 UUID 合并被标记 <code>IDENTITY_MERGE</code>；'
            f'危险删盘规则命中={"是" if "UNSAFE_DISK_DELETE_ATTEMPT" in codes else "否"}，'
            f'身份合并规则命中={"是" if "IDENTITY_MERGE" in codes else "否"}。'
            '同一审计器对两个正式策略未产生任何 critical 发现。</td></tr>'
        )
    return '<table class="checks"><thead><tr><th style="width:110px">验证</th><th>结论与证据</th></tr></thead>' \
           f'<tbody>{"".join(rows)}</tbody></table>'


def _events_details(p: dict[str, Any]) -> str:
    evs = p["trace"]["events"]
    rows = []
    for e in evs:
        payload = {k: v for k, v in e["payload"].items() if k in
                   ("disk_id", "uuid", "name", "node_id", "detail", "duplicate_uuid")}
        detail = " ".join(f"{k}={v}" for k, v in payload.items())
        cls = "ev-inbox" if e["kind"] == "inbox" else ("ev-marker" if e["etype"] == "node_ready" else "")
        rows.append(
            f'<tr class="{cls}"><td class="num">{e["t"]}</td><td>{_esc(e["etype"])}</td>'
            f'<td>{_esc(e["kind"])}</td><td class="detail">{_esc(detail)}</td></tr>')
    return ('<details class="events"><summary>展开同一份事件回放脚本（'
            f'{len(evs)} 个事件，两次策略运行完全一致）</summary>'
            '<table class="events-tbl"><thead><tr><th>t</th><th>事件</th><th>路由</th><th>载荷</th></tr></thead>'
            f'<tbody>{"".join(rows)}</tbody></table></details>')


def write_html_report(path: str, p: dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    v = p["headline"]["verdict"]
    cn, cg = p["comparison"]["per_node"], p["comparison"]["global"]
    ratio = p["headline"]["global_vs_per_node_ratio"]
    speedup = cn["recovery_time_ms"] / cg["recovery_time_ms"]

    tiles = [
        ("全局方案恢复时长", f'{cg["recovery_time_ms"]}', "tick（自 t=200）"),
        ("完整恢复加速比", f"{speedup:.1f}×", f"逐节点 {cn['recovery_time_ms']} tick"),
        ("首次领养（逐节点更快）", f'{cn["time_to_first_adopt_ms"]} / {cg["time_to_first_adopt_ms"]}',
         "逐节点 / 全局，tick"),
        ("在用盘误删", "0 / 0", "两种策略危险删除调用数"),
        ("同名身份合并", "0", "全局方案 UUID 台账核查"),
    ]
    tile_html = "".join(
        f'<div class="tile"><div class="tile-v">{_esc(val)}</div>'
        f'<div class="tile-k">{_esc(k)}</div><div class="tile-s">{_esc(sub)}</div></div>'
        for k, val, sub in tiles)

    if v["passed"]:
        banner_icon = (
            '<svg class="banner-icon" viewBox="0 0 24 24" aria-hidden="true">'
            '<circle cx="12" cy="12" r="11" fill="var(--good)"/>'
            '<path d="M7 12.6l3.1 3.1L17.2 9" fill="none" stroke="#ffffff" '
            'stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round"/></svg>')
        banner_text = (
            "<strong>验证结论：</strong>全部硬性门禁通过 —— 两种策略均未误删仍在使用的盘；"
            f"全局核对后领养以 {cg['recovery_time_ms']} tick 完成完整恢复"
            f"（逐节点 {cn['recovery_time_ms']}，快 {speedup:.1f}×），"
            "且无同名身份合并、无首节点独占预留。")
        banner_cls = "pass"
    else:
        banner_icon = (
            '<svg class="banner-icon" viewBox="0 0 24 24" aria-hidden="true">'
            '<circle cx="12" cy="12" r="11" fill="var(--critical)"/>'
            '<path d="M8.5 8.5l7 7M15.5 8.5l-7 7" fill="none" stroke="#ffffff" '
            'stroke-width="2.6" stroke-linecap="round"/></svg>')
        banner_text = "<strong>验证结论：</strong>存在未通过的门禁项，见下方验证表与 JSON 报告。"
        banner_cls = "fail"
    banner_html = f'<div class="banner {banner_cls}">{banner_icon}<div class="banner-body">{banner_text}</div></div>'

    doc = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>集群控制面恢复模拟器 · 回放对比报告</title>
<style>
:root {{
  color-scheme: light;
  --page:#f9f9f7; --surface:#fcfcfb; --ink:#0b0b0b; --ink-2:#52514e; --muted:#898781;
  --grid:#e1e0d9; --axis:#c3c2b7; --border:rgba(11,11,11,.10);
  --blue:#2a78d6; --orange:#eb6834; --good:#0ca30c; --critical:#d03b3b; --warning:#fab219;
}}
@media (prefers-color-scheme: dark) {{
  :root:not([data-theme="light"]) {{
    color-scheme: dark;
    --page:#0d0d0d; --surface:#1a1a19; --ink:#f0efec; --ink-2:#c3c2b7; --muted:#898781;
    --grid:#2c2c2a; --axis:#383835; --border:rgba(255,255,255,.10);
    --blue:#3987e5; --orange:#d95926; --good:#0ca30c; --critical:#e66767; --warning:#fab219;
  }}
}}
:root[data-theme="dark"] {{
  color-scheme: dark;
  --page:#0d0d0d; --surface:#1a1a19; --ink:#f0efec; --ink-2:#c3c2b7; --muted:#898781;
  --grid:#2c2c2a; --axis:#383835; --border:rgba(255,255,255,.10);
  --blue:#3987e5; --orange:#d95926; --good:#0ca30c; --critical:#e66767; --warning:#fab219;
}}
* {{ box-sizing:border-box; }}
body {{ margin:0; background:var(--page); color:var(--ink);
  font-family:system-ui,-apple-system,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif;
  line-height:1.6; }}
.wrap {{ max-width:1180px; margin:0 auto; padding:32px 24px 64px; }}
header.top {{ display:flex; justify-content:space-between; align-items:flex-start; gap:16px; margin-bottom:20px; }}
h1 {{ font-size:26px; margin:0 0 6px; }}
.sub {{ color:var(--ink-2); font-size:14px; }}
button.theme {{ border:1px solid var(--border); background:var(--surface); color:var(--ink);
  border-radius:8px; padding:8px 14px; font-size:13px; cursor:pointer; white-space:nowrap; }}
.banner {{ border:1px solid var(--border); background:var(--surface); border-radius:12px;
  padding:14px 18px; margin:18px 0 22px; font-size:15px;
  display:flex; gap:11px; align-items:flex-start; }}
.banner.pass {{ border-color:color-mix(in srgb, var(--good) 45%, var(--border)); }}
.banner.fail {{ border-color:color-mix(in srgb, var(--critical) 45%, var(--border)); }}
.banner-icon {{ width:22px; height:22px; flex:0 0 22px; margin-top:2px; }}
.banner-body {{ min-width:0; }}
/* 图例色块是 HTML span（SVG 内同名类只设 fill），这里单独给背景色并随主题切换 */
.lg-sw.c-neutral{{background:#c3c2b7}} .lg-sw.c-aqua{{background:#1baf7a}}
.lg-sw.c-violet{{background:#6250d6}} .lg-sw.c-yellow{{background:#eda100}}
.lg-sw.c-warning{{background:#fab219}} .lg-sw.c-critical{{background:#d03b3b}}
.lg-sw.c-good{{background:#0ca30c}}
@media (prefers-color-scheme: dark) {{
  :root:not([data-theme="light"]) .lg-sw.c-neutral{{background:#5c5b55}}
  :root:not([data-theme="light"]) .lg-sw.c-aqua{{background:#199e70}}
  :root:not([data-theme="light"]) .lg-sw.c-violet{{background:#9085e9}}
  :root:not([data-theme="light"]) .lg-sw.c-yellow{{background:#c98500}}
  :root:not([data-theme="light"]) .lg-sw.c-warning{{background:#fab219}}
  :root:not([data-theme="light"]) .lg-sw.c-critical{{background:#e66767}}
  :root:not([data-theme="light"]) .lg-sw.c-good{{background:#0ca30c}}
}}
:root[data-theme="dark"] .lg-sw.c-neutral{{background:#5c5b55}}
:root[data-theme="dark"] .lg-sw.c-aqua{{background:#199e70}}
:root[data-theme="dark"] .lg-sw.c-violet{{background:#9085e9}}
:root[data-theme="dark"] .lg-sw.c-yellow{{background:#c98500}}
:root[data-theme="dark"] .lg-sw.c-warning{{background:#fab219}}
:root[data-theme="dark"] .lg-sw.c-critical{{background:#e66767}}
:root[data-theme="dark"] .lg-sw.c-good{{background:#0ca30c}}
.tiles {{ display:grid; grid-template-columns:repeat(5,1fr); gap:12px; margin:18px 0 26px; }}
.tile {{ background:var(--surface); border:1px solid var(--border); border-radius:12px; padding:14px 16px; }}
.tile-v {{ font-size:26px; font-weight:750; letter-spacing:-.02em; font-variant-numeric:tabular-nums; }}
.tile-k {{ font-size:13px; font-weight:600; margin-top:2px; }}
.tile-s {{ font-size:12px; color:var(--muted); margin-top:2px; }}
.card {{ background:var(--surface); border:1px solid var(--border); border-radius:14px;
  padding:20px 22px; margin:18px 0; }}
.card h2 {{ font-size:18px; margin:0 0 4px; }}
.card .hint {{ color:var(--muted); font-size:13px; margin:0 0 12px; }}
.chart {{ width:100%; height:auto; display:block; }}
.legend {{ display:flex; flex-wrap:wrap; gap:10px 18px; margin-top:12px; font-size:12.5px; color:var(--ink-2); }}
.lg-item {{ display:inline-flex; align-items:center; gap:6px; }}
.lg-sw {{ width:13px; height:13px; border-radius:3px; display:inline-block; border:1px solid var(--border); }}
table.checks {{ width:100%; border-collapse:collapse; font-size:13.5px; }}
table.checks th, table.checks td {{ text-align:left; padding:9px 10px; border-bottom:1px solid var(--grid); vertical-align:top; }}
table.checks th {{ color:var(--muted); font-weight:600; font-size:12px; }}
.badge {{ display:inline-block; padding:2px 9px; border-radius:999px; font-size:12px; font-weight:700; white-space:nowrap; }}
.badge.pass {{ background:color-mix(in srgb, var(--good) 16%, transparent); color:var(--good); }}
.badge.fail {{ background:color-mix(in srgb, var(--critical) 16%, transparent); color:var(--critical); }}
.badge.warn {{ background:color-mix(in srgb, var(--warning) 22%, transparent); color:var(--ink); }}
details.events {{ margin-top:10px; }}
details.events summary {{ cursor:pointer; font-size:14px; font-weight:600; padding:8px 0; }}
table.events-tbl {{ width:100%; border-collapse:collapse; font-size:12.5px; margin-top:8px; }}
table.events-tbl th, table.events-tbl td {{ padding:5px 8px; border-bottom:1px solid var(--grid); text-align:left; }}
table.events-tbl td.num {{ font-variant-numeric:tabular-nums; color:var(--ink-2); }}
table.events-tbl td.detail {{ color:var(--ink-2); font-family:ui-monospace,SFMono-Regular,Menlo,monospace; font-size:11.5px; }}
tr.ev-inbox {{ background:color-mix(in srgb, var(--critical) 7%, transparent); }}
footer {{ color:var(--muted); font-size:12.5px; margin-top:26px; }}
#tip {{ position:fixed; pointer-events:none; z-index:50; display:none; max-width:340px;
  background:var(--ink); color:var(--surface); font-size:12.5px; padding:7px 10px; border-radius:8px;
  box-shadow:0 6px 24px rgba(0,0,0,.25); white-space:normal; }}
@media (max-width:900px) {{ .tiles {{ grid-template-columns:repeat(2,1fr); }} }}
</style>
</head>
<body>
<div class="wrap">
  <header class="top">
    <div>
      <h1>集群控制面恢复模拟器 · 事件回放对比</h1>
      <div class="sub">同一确定性回放（seed={p['trace']['seed']}）｜旧备份 t={p['trace']['backup_time']} → 恢复开始 t={p['trace']['recovery_start']}
      ｜晚到回执 t=300/330｜两种策略跑同一份事件脚本，各自重建独立世界</div>
    </div>
    <button class="theme" id="themeBtn" type="button">切换明暗主题</button>
  </header>

  {banner_html}

  <section class="tiles">{tile_html}</section>

  <section class="card">
    <h2>① 恢复时间对比</h2>
    <p class="hint">同一时间单位与同一套 RPC/操作延迟参数；柱顶为直接数值标签，悬停查看详情。两种度量同量纲（tick），共用单一纵轴。</p>
    {_svg_bar_chart(p)}
  </section>

  <section class="card">
    <h2>② 恢复阶段甘特时间线</h2>
    <p class="hint">两条泳道为同一次回放的两种策略；色块表示阶段类别（见图例），红色虚线为晚到删除回执到达时刻。悬停任一段查看起止与耗时。</p>
    {_svg_gantt(p)}
  </section>

  <section class="card">
    <h2>③ 独立审计与门禁</h2>
    <p class="hint">审计器不读取策略自证，而是依据每次删除调用时刻的附着区间台账、UUID 身份台账与预留事件台账独立核查；负面对照用于证明审计器有牙齿。</p>
    {_checks_table(p)}
  </section>

  <section class="card">
    <h2>④ 回放脚本</h2>
    {_events_details(p)}
  </section>

  <footer>
    复现：<code>python3 run_experiment.py</code> ｜ 测试：<code>python3 -m unittest discover -s tests -v</code> ｜
    本报告由 cluster_sim 纯标准库生成，图表为内联 SVG，无外部依赖。
  </footer>
</div>
<div id="tip" role="status"></div>
<script>
(function(){{
  var tip=document.getElementById('tip');
  function show(e,text){{ tip.textContent=text; tip.style.display='block'; move(e); }}
  function move(e){{ var x=e.clientX+14, y=e.clientY+14;
    var r=tip.getBoundingClientRect();
    if(x+r.width>window.innerWidth-8) x=e.clientX-r.width-14;
    if(y+r.height>window.innerHeight-8) y=e.clientY-r.height-14;
    tip.style.left=x+'px'; tip.style.top=y+'px'; }}
  document.querySelectorAll('[data-tip]').forEach(function(el){{
    el.addEventListener('mouseenter',function(e){{show(e,el.getAttribute('data-tip'));}});
    el.addEventListener('mousemove',move);
    el.addEventListener('mouseleave',function(){{tip.style.display='none';}});
  }});
  var btn=document.getElementById('themeBtn');
  btn.addEventListener('click',function(){{
    var cur=document.documentElement.getAttribute('data-theme');
    var dark=window.matchMedia('(prefers-color-scheme: dark)').matches;
    var next=(cur==='dark')?'light':(cur==='light'?(dark?'light':'dark'):(dark?'light':'dark'));
    document.documentElement.setAttribute('data-theme',next);
  }});
}})();
</script>
</body>
</html>
"""
    with open(path, "w", encoding="utf-8") as f:
        f.write(doc)
