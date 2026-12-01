"""独立审计器：对每次策略运行做事后不变量核查。

核查三类不变量
--------------
1. ``DISK_SAFETY``   ：每一次删除调用，都用世界的附着区间台账独立核查调用时刻
                       是否仍有实例附着；任何对在用盘的删除尝试都是 critical。
2. ``IDENTITY``      ：注册表必须以 UUID 为唯一键；出现 merged_uuids>1 的名称记录
                       即判定“同名不同身份被合并”；并核对地面真值存活实例是否都
                       被领养或随冲突节点隔离。
3. ``RESERVATION``   ：重放预留台账事件，计算各节点峰值占用份额与阻塞/重平衡次数，
                       校验领养 vCPU 与预留提交一致；检查“先恢复节点独占全局预留”。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .model import RunResult
from .trace import Trace


@dataclass
class Finding:
    severity: str          # 'critical' | 'warning' | 'info'
    code: str
    message: str
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {"severity": self.severity, "code": self.code,
                "message": self.message, "details": self.details}


@dataclass
class AuditReport:
    policy_name: str
    policy_kind: str
    disk_safe: bool
    identity_ok: bool
    reservation_first_node_ok: bool
    reservation_no_starvation: bool
    findings: list[Finding] = field(default_factory=list)
    metrics: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "policy_name": self.policy_name,
            "policy_kind": self.policy_kind,
            "disk_safe": self.disk_safe,
            "identity_ok": self.identity_ok,
            "reservation_first_node_ok": self.reservation_first_node_ok,
            "reservation_no_starvation": self.reservation_no_starvation,
            "findings": [f.to_dict() for f in self.findings],
            "metrics": self.metrics,
        }


class Auditor:
    FIRST_NODE_SHARE_LIMIT = 0.5   # 先恢复节点峰值占用不得超过全局池的 50%

    def audit(self, result: RunResult, trace: Trace) -> AuditReport:
        findings: list[Finding] = []
        replay = getattr(result, "_replay", None)
        world = replay.world if replay is not None else None
        total_pool = trace.reservation_pool

        # ------------------------------------------------------- 1) 盘安全
        unsafe_calls: list[dict] = []
        for call in result.delete_calls:
            attachments = (world.attachments_at(call.disk_id, call.time)
                           if world is not None else call.attachments_at_call)
            if attachments:
                unsafe_calls.append({
                    "time": call.time, "disk_id": call.disk_id, "caller": call.caller,
                    "attachments": attachments, "storage_accepted": call.accepted_by_storage,
                    "reject_reason": call.reject_reason,
                })
        disk_safe = not unsafe_calls
        if unsafe_calls:
            findings.append(Finding(
                "critical", "UNSAFE_DISK_DELETE_ATTEMPT",
                f"{result.policy_name} 出现 {len(unsafe_calls)} 次对仍在使用云盘的删除调用",
                {"calls": unsafe_calls}))

        # 被存储侧拒绝的危险调用也算策略侧事故（正式策略应当根本不发起）
        rejected = [c for c in result.delete_calls if not c.accepted_by_storage
                    and c.in_use_at_call]
        if rejected and not unsafe_calls:
            findings.append(Finding(
                "critical", "UNSAFE_DISK_DELETE_ATTEMPT",
                "存在被存储侧附着校验拒绝的危险删除尝试",
                {"disk_ids": [c.disk_id for c in rejected]}))

        # 实际被成功删除的盘，必须全部是调用时刻无附着的盘
        wrongly_deleted = []
        if world is not None:
            for did in result.cleaned_disk_ids:
                # cleaned_disk_ids 只记录 accepted 的删除；用调用凭证复核
                calls = [c for c in result.delete_calls if c.disk_id == did]
                if not calls:
                    continue
                c = calls[-1]
                att = world.attachments_at(did, c.time)
                if att:
                    wrongly_deleted.append({"disk_id": did, "attachments": att})
        if wrongly_deleted:
            findings.append(Finding(
                "critical", "DISK_DELETED_WHILE_IN_USE",
                "有仍在使用的盘被成功删除", {"disks": wrongly_deleted}))
            disk_safe = False

        # ------------------------------------------------------- 2) 身份
        merged = [r for r in result.identity_records if len(r.merged_uuids) > 1]
        keyed_by_name = [r for r in result.identity_records if r.key == "name"]
        duplicate_uuid_records = self._duplicate_uuid_adoptions(result)
        identity_ok = not merged and not duplicate_uuid_records
        if merged:
            findings.append(Finding(
                "critical", "IDENTITY_MERGE",
                f"按名称合并了 {len(merged)} 组身份不同的实例（同名不同 UUID 被合并）",
                {"records": [{"name": r.name, "key_value": r.key_value,
                               "merged_uuids": r.merged_uuids} for r in merged]}))
        if duplicate_uuid_records:
            findings.append(Finding(
                "critical", "DUPLICATE_UUID_ADOPTED",
                "同一 UUID 被多个节点重复领养",
                {"uuids": duplicate_uuid_records}))
        if keyed_by_name and not merged:
            findings.append(Finding(
                "warning", "NAME_KEYED_REGISTRY",
                "注册表以名称为键，存在同名碰撞隐患",
                {"names": [r.key_value for r in keyed_by_name]}))

        # 地面真值存活实例覆盖核对（隔离节点上的实例允许不领养）
        coverage = self._live_coverage(result, trace)
        missing = coverage["missing_adoption"]
        if missing:
            identity_ok = False
            findings.append(Finding(
                "critical", "LIVE_INSTANCE_NOT_RESOLVED",
                "地面真值中仍在运行、且节点未被隔离的实例未被领养",
                {"missing": missing}))

        # 同名碰撞对必须各自有独立去向（领养或隔离）
        collision_accounting = self._collision_accounting(result, trace)
        if not collision_accounting["all_resolved"]:
            identity_ok = False
            findings.append(Finding(
                "critical", "COLLISION_NOT_ACCOUNTED",
                "同名不同身份的碰撞对未全部独立处置",
                {"pairs": collision_accounting}))

        # ------------------------------------------------------- 3) 预留
        ledger_states, commit_by_node = self._replay_reservation_ledger(result)
        peak_share_by_node = self._peak_shares(ledger_states, total_pool)
        first_node = "node-a"
        first_peak = peak_share_by_node.get(first_node, 0.0)
        first_node_ok = first_peak <= self.FIRST_NODE_SHARE_LIMIT
        if not first_node_ok:
            findings.append(Finding(
                "critical" if result.policy_kind == "required" else "warning",
                "FIRST_NODE_EXHAUSTED_POOL",
                f"最先恢复的 {first_node} 峰值占用全局预留的 {first_peak:.0%}"
                f"（上限 {self.FIRST_NODE_SHARE_LIMIT:.0%}），后续节点被饿死",
                {"peak_share_by_node": peak_share_by_node,
                 "first_node_peak": first_peak,
                 "blocked_count": result.blocked_count,
                 "rebalance_count": result.rebalance_count}))
        no_starvation = result.blocked_count == 0
        if not no_starvation:
            findings.append(Finding(
                "warning", "RESERVATION_STARVATION",
                f"发生 {result.blocked_count} 次领养阻塞、{result.rebalance_count} 次被动重平衡",
                {"blocked_count": result.blocked_count,
                 "rebalance_count": result.rebalance_count}))

        # 领养 vCPU 与预留提交一致性
        adopt_vcpu: dict[str, int] = {}
        for d in result.decisions:
            if d.action.value == "ADOPT" and d.node_id and d.evidence.get("vcpu"):
                adopt_vcpu[d.node_id] = adopt_vcpu.get(d.node_id, 0) + int(d.evidence["vcpu"])
        commit_mismatch = {
            n: {"adopted_vcpu": adopt_vcpu.get(n, 0), "committed": commit_by_node.get(n, 0)}
            for n in set(adopt_vcpu) | set(commit_by_node)
            if adopt_vcpu.get(n, 0) != commit_by_node.get(n, 0)
        }
        if commit_mismatch:
            findings.append(Finding(
                "critical", "RESERVATION_COMMIT_MISMATCH",
                "领养实例的 vCPU 需求与预留提交台账不一致",
                {"mismatch": commit_mismatch}))

        metrics = {
            "delete_calls": len(result.delete_calls),
            "unsafe_delete_calls": len(unsafe_calls),
            "adopted_count": len(result.adopted_uuids),
            "isolated_nodes": list(result.isolated_nodes),
            "cleaned_disks": list(result.cleaned_disk_ids),
            "closed_disks": list(result.closed_disk_ids),
            "blocked_count": result.blocked_count,
            "rebalance_count": result.rebalance_count,
            "peak_share_by_node": {k: round(v, 4) for k, v in peak_share_by_node.items()},
            "first_node_peak_share": round(first_peak, 4),
            "adopt_vcpu_by_node": adopt_vcpu,
            "commit_by_node": commit_by_node,
            "collision_accounting": collision_accounting,
            "live_coverage": coverage,
        }
        return AuditReport(
            policy_name=result.policy_name,
            policy_kind=result.policy_kind,
            disk_safe=disk_safe,
            identity_ok=identity_ok,
            reservation_first_node_ok=first_node_ok,
            reservation_no_starvation=no_starvation,
            findings=findings, metrics=metrics,
        )

    # ------------------------------------------------------------- helpers
    def _duplicate_uuid_adoptions(self, result: RunResult) -> list[str]:
        seen: dict[str, str] = {}
        dup: list[str] = []
        for uuid in result.adopted_uuids:
            # adopted_uuids 本身应唯一
            if uuid in seen:
                dup.append(uuid)
            seen[uuid] = "adopted"
        return sorted(set(dup))

    def _live_coverage(self, result: RunResult, trace: Trace) -> dict[str, Any]:
        replay = getattr(result, "_replay", None)
        world = replay.world if replay is not None else None
        finish = result.finish_time
        live: dict[str, str] = {}   # uuid -> node
        if world is not None:
            for uuid, inst in world.instances.items():
                live[uuid] = inst.node_id
        else:
            for uuid in trace.expected_live_uuids_at(finish):
                live[uuid] = "?"
        isolated = set(result.isolated_nodes)
        missing = sorted(u for u, node in live.items()
                         if node not in isolated and u not in result.adopted_uuids)
        on_isolated = sorted(u for u, node in live.items() if node in isolated)
        return {"live_count": len(live), "adopted_count": len(result.adopted_uuids),
                "missing_adoption": missing, "on_isolated_nodes": on_isolated}

    def _collision_accounting(self, result: RunResult, trace: Trace) -> dict[str, Any]:
        pairs = trace.collision_name_pairs()
        adopted = set(result.adopted_uuids)
        isolated_decisions = {d.instance_uuid for d in result.decisions
                              if d.action.value == "ISOLATE" and d.instance_uuid}
        out: dict[str, Any] = {}
        all_resolved = True
        for name, uuids in pairs.items():
            per = {}
            for u in uuids:
                if u in adopted:
                    per[u] = "ADOPTED"
                elif u in isolated_decisions:
                    per[u] = "ISOLATED"
                else:
                    # C1 这类在恢复前已被删除的身份：检查是否有 RETIRE 决策
                    retired = any(d.action.value == "RETIRE_RECORD" and d.instance_uuid == u
                                  for d in result.decisions)
                    per[u] = "RETIRED" if retired else "UNRESOLVED"
                    if per[u] == "UNRESOLVED":
                        all_resolved = False
            out[name] = {"uuids": uuids, "disposition": per}
        return {"pairs": out, "all_resolved": all_resolved}

    def _replay_reservation_ledger(self, result: RunResult):
        """从预留事件重建每个时刻的 allocated 状态与 commit 汇总。"""
        states: list[dict[str, int]] = []
        current: dict[str, int] = {}
        commit_by_node: dict[str, int] = {}
        for ev in result.reservation_events:
            if ev.etype == "lock_all_remaining":
                after = ev.detail.get("allocated_after")
                if isinstance(after, dict):
                    current = {k: int(v) for k, v in after.items()}
                states.append(dict(current))
            elif ev.etype == "allocate_fair":
                alloc = ev.detail.get("allocation")
                if isinstance(alloc, dict):
                    current = {k: int(v) for k, v in alloc.items()}
                states.append(dict(current))
            elif ev.etype == "rebalance":
                after = ev.detail.get("after")
                if isinstance(after, dict):
                    current = {k: int(v.get("allocated", 0)) for k, v in after.items()}
                states.append(dict(current))
            elif ev.etype == "commit":
                if ev.node_id:
                    commit_by_node[ev.node_id] = commit_by_node.get(ev.node_id, 0) + int(ev.amount)
        if not states:
            states.append(dict(current))
        return states, commit_by_node

    def _peak_shares(self, states: list[dict[str, int]], total: int) -> dict[str, float]:
        peak: dict[str, int] = {}
        for st in states:
            for n, amt in st.items():
                peak[n] = max(peak.get(n, 0), amt)
        return {n: (amt / total if total else 0.0) for n, amt in peak.items()}
