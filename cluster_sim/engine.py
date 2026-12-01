"""轻量离散时间仿真引擎。

策略是一段 imperative 脚本，通过 :class:`Context` 推进虚拟时钟：
每次 IO/阶段都有确定耗时并落一条 :class:`Span`；时钟推进时回放脚本中到期的
世界事件与 CP 收件箱消息。这样两份策略跑的是**同一份 Trace、同一套延迟参数**，
时间线可逐阶段对比，且结果完全确定。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable

from .model import BackupState, RunResult, Span
from .trace import T_RECOVERY_START, Trace
from .world import Replay


@dataclass(frozen=True)
class SimConfig:
    restore_cost: int = 30
    inventory_rpc_ms: int = 10      # 单节点库存查询 RTT
    disk_list_rpc_ms: int = 14      # 云盘列表查询 RTT
    node_reconcile_ms: int = 4       # 单节点本地核对 CPU
    global_reconcile_ms: int = 14   # 全局身份/盘交叉核对 CPU
    reserve_tx_ms: int = 2          # 一次预留分配事务
    fair_allocate_ms: int = 6       # 全局公平分配
    adopt_ms: int = 5               # 单个实例领养登记
    isolate_ms: int = 6             # 节点隔离处置
    disk_gate_ms: int = 3           # 盘安全判定
    disk_delete_ms: int = 8         # 云盘删除接口调用
    disk_close_ms: int = 4           # 关闭删除记录
    ack_process_ms: int = 2         # 处理一条晚到回执
    starvation_detect_ms: int = 25  # 看门狗发现饥饿的轮询延迟
    rebalance_ms: int = 35          # 预留重平衡代价
    finalize_ms: int = 4


class Context:
    """策略与仿真引擎之间的唯一接口。"""

    def __init__(self, trace: Trace, replay: Replay, cp: BackupState,
                 result: RunResult, config: SimConfig) -> None:
        self.trace = trace
        self.replay = replay
        self.cp = cp
        self.result = result
        self.cfg = config
        self.now = trace.recovery_start

    # ------------------------------------------------------------- clocking
    def advance(self, dt: int) -> None:
        if dt < 0:
            raise ValueError("dt must be non-negative")
        self.now += dt
        self.replay.advance_to(self.now)

    def span(self, duration: int, phase: str, label: str, kind: str = "work",
             node_id: str | None = None, **meta: Any) -> Span:
        start = self.now
        self.advance(duration)
        sp = Span(start=start, end=self.now, phase=phase, label=label,
                  kind=kind, node_id=node_id, meta=meta)
        self.result.spans.append(sp)
        if phase == "adopt_instance" and self.result.first_adopt_end is None:
            self.result.first_adopt_end = self.now
        return sp

    def wait_until(self, t: int, label: str = "等待外部就绪", phase: str = "wait_ready",
                   node_id: str | None = None) -> Span | None:
        if t <= self.now:
            return None
        return self.span(t - self.now, phase=phase, label=label, kind="wait", node_id=node_id)

    def rpc(self, duration: int, phase: str, label: str, fn: Callable[[], Any],
            kind: str = "rpc", node_id: str | None = None, **meta: Any) -> Any:
        self.span(duration, phase, label, kind=kind, node_id=node_id, **meta)
        return fn()

    def parallel_rpc(self, phase: str, label: str,
                     calls: list[tuple[int, str, Callable[[], Any]]],
                     **meta: Any) -> list[Any]:
        """并行发起若干 RPC：墙钟耗时取最大值，返回各调用结果。"""
        duration = max(d for d, _, _ in calls)
        self.span(duration, phase, label, kind="rpc",
                  calls=[{"label": lbl, "duration": d} for d, lbl, _ in calls], **meta)
        return [fn() for _, _, fn in calls]

    # ------------------------------------------------------------- helpers
    def drain_inbox(self):
        msgs = self.replay.drain_inbox()
        for m in msgs:
            self.span(self.cfg.ack_process_ms, "inbox_ack",
                      f"处理投递消息 {m.etype}:{m.payload.get('disk_id', '')}",
                      kind="overhead", message=m.payload)
        return msgs

    def delete_disk(self, disk_id: str, caller: str,
                    label: str | None = None) -> Any:
        """经过计时的云盘删除调用；调用凭证自动记入运行结果供审计。"""
        call = self.rpc(
            self.cfg.disk_delete_ms, "disk_delete",
            label or f"调用云盘删除接口 {disk_id}",
            lambda: self.replay.request_disk_delete(disk_id, caller),
            kind="action", disk_id=disk_id, caller=caller,
        )
        self.result.delete_calls.append(call)
        return call


class Simulator:
    """用同一份 Trace 运行不同策略。"""

    def __init__(self, trace: Trace, config: SimConfig | None = None) -> None:
        self.trace = trace
        self.config = config or SimConfig()

    def run(self, policy) -> RunResult:
        replay = self.trace.fresh_replay()
        cp = replay.backup.clone()
        result = RunResult(
            policy_name=policy.name,
            policy_kind=getattr(policy, "kind", "required"),
            start_time=self.trace.recovery_start,
        )
        ctx = Context(self.trace, replay, cp, result, self.config)
        # 共同前缀：从旧备份恢复控制面（两份策略完全相同）
        ctx.span(self.config.restore_cost, "restore_backup",
                 "从 t=100 旧备份恢复控制面状态", kind="overhead")
        policy.run(ctx)
        result.finish_time = ctx.now
        # 把回放会话挂到结果上，供审计器按历史区间独立核查
        result._replay = replay  # type: ignore[attr-defined]
        return result
