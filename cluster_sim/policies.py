"""两种正式恢复策略 + 一个故意写错的负面对照策略。

``PerNodeAdoptionPolicy``（逐节点领养，基线）
    节点按就绪顺序到达，每个节点独立完成「库存查询 → UUID 核对 → 贪心预留 →
    立即领养 → 盘证据核对/清理」。预留使用朴素的「锁定剩余全部额度」，
    第一个节点会占满全局池，后续节点阻塞，由饥饿看门狗被动重平衡后继续。
    身份仍以 UUID 为准、盘清理仍经过共享安全闸门——因此它同样不会误删在用盘。

``GlobalReconcilePolicy``（全局核对后领养，推荐）
    先等齐全部节点，并行采集节点库存与云盘全量列表，统一做 UUID 身份解析、
    同名碰撞保留、重复 UUID 冲突隔离、盘/回执/附着三方交叉核对，
    再按真实需求做最大最小公平预留，最后统一领养与清理。

``RecklessNameKeyedPolicy``（负面对照，仅用于自检审计器）
    模拟题目警告的两种错误写法：按 name 合并同名实例；把「不在旧备份里的盘」
    一律当作未知盘删除。审计器必须捕获其身份合并与危险删除尝试。
"""

from __future__ import annotations

from dataclasses import dataclass

from .guard import DiskEvidence, DiskSafetyGate, DiskVerdict
from .identity import IdentityRegistry
from .model import (
    Decision,
    DecisionAction,
    IdentityRecord,
    RunResult,
)
from .reservation import ReservationPool
from .trace import NODE_ORDER_BY_READINESS, Trace
from .engine import Context


# ---------------------------------------------------------------------------
# 公共小工具
# ---------------------------------------------------------------------------

def add_decision(ctx: Context, action: DecisionAction, subject_type: str,
                 subject_id: str, reason: str, **kw) -> Decision:
    d = Decision(time=ctx.now, action=action, subject_type=subject_type,
                 subject_id=subject_id, reason=reason, **kw)
    ctx.result.decisions.append(d)
    return d


def apply_inbox(ctx: Context) -> list:
    """取走 CP 收件箱消息并把删除回执落到备份盘记录上（回执只改状态）。"""
    msgs = ctx.drain_inbox()
    for m in msgs:
        if m.etype == "disk_delete_ack":
            did = m.payload.get("disk_id")
            rec = ctx.cp.disks.get(did)
            if rec is not None:
                rec.acked_at = m.t
    return msgs


def build_node_attach_map(inventories: dict[str, list]) -> dict[str, list[tuple[str, str]]]:
    """从各节点库存的 disk_ids 汇总 disk_id -> [(node, instance_uuid)]。"""
    out: dict[str, list[tuple[str, str]]] = {}
    for nid, inv in inventories.items():
        for inst in inv:
            for did in inst.disk_ids:
                out.setdefault(did, []).append((nid, inst.uuid))
    return out


def plan_disk_actions(gate: DiskSafetyGate, cp, views,
                      node_attach_map: dict[str, list[tuple[str, str]]],
                      resolved: set[str]) -> list[tuple[str, DiskVerdict]]:
    views_by_id = {v.disk_id: v for v in views}
    candidates = set(cp.disks) | set(views_by_id) | set(node_attach_map)
    plan: list[tuple[str, DiskVerdict]] = []
    for did in sorted(candidates):
        if did in resolved:
            continue
        rec = cp.disks.get(did)
        evidence = DiskEvidence(
            disk_id=did, backup=rec, view=views_by_id.get(did),
            node_attachments=node_attach_map.get(did, []),
            ack_received=bool(rec is not None and rec.acked_at is not None),
        )
        verdict = gate.evaluate(evidence)
        if verdict in (DiskVerdict.CLEAN_DELETE, DiskVerdict.CLOSE_RECORD):
            plan.append((did, verdict))
    return plan


def execute_disk_plan(ctx: Context, plan: list[tuple[str, DiskVerdict]],
                      caller: str, resolved: set[str]) -> None:
    for did, verdict in plan:
        if did in resolved:
            continue
        if verdict == DiskVerdict.CLEAN_DELETE:
            call = ctx.delete_disk(did, caller=caller)
            if call.accepted_by_storage:
                ctx.result.cleaned_disk_ids.append(did)
                resolved.add(did)
                add_decision(
                    ctx, DecisionAction.CLEAN_DELETE, "disk", did,
                    "全局附着证据为空且盘处于 AVAILABLE，按清理策略调用云盘删除接口",
                    evidence={"attachments_at_call": call.attachments_at_call,
                              "storage_state": call.storage_state},
                )
            else:
                # 正式策略的安全闸门不应放行到这里；若发生则作为安全事件记录
                add_decision(
                    ctx, DecisionAction.CLEAN_DELETE, "disk", did,
                    f"删除被存储侧拒绝：{call.reject_reason}",
                    evidence={"in_use_at_call": call.in_use_at_call,
                              "attachments": call.attachments_at_call},
                )
        elif verdict == DiskVerdict.CLOSE_RECORD:
            ctx.span(ctx.cfg.disk_close_ms, "disk_close",
                     f"盘 {did} 已由列表/回执确认删除，关闭 CP 记录",
                     kind="action", disk_id=did)
            ctx.result.closed_disk_ids.append(did)
            resolved.add(did)
            add_decision(
                ctx, DecisionAction.CLOSE_RECORD, "disk", did,
                "云盘列表已无此盘或晚到回执已确认，关闭删除记录（不重复调用删除）",
            )


def retire_missing_backup_instances(ctx: Context, nid: str, live_uuids: set[str],
                                    resolved_disks: set[str]) -> None:
    """备份里属于该节点、但当前库存已不存在的实例：盘已结清才作陈旧记录退役。"""
    for uuid, rec in list(ctx.cp.instances.items()):
        if rec.node_id != nid or uuid in live_uuids:
            continue
        disk_ids = [d.disk_id for d in ctx.cp.disks.values()
                    if d.attached_instance == uuid]
        disks_settled = all(
            ctx.cp.disks[did].acked_at is not None or did in resolved_disks
            for did in disk_ids
        ) if disk_ids else True
        if not disks_settled:
            continue
        ctx.cp.instances.pop(uuid, None)
        add_decision(
            ctx, DecisionAction.RETIRE_RECORD, "instance", uuid,
            f"旧备份中的实例 {rec.name} 在节点 {nid} 当前库存中消失，"
            "且其盘删除已由节点/云盘/回执交叉证实，判定为备份后已删除",
            node_id=nid, name=rec.name, instance_uuid=uuid,
            evidence={"backup_name": rec.name, "disk_ids": disk_ids},
        )


def adoption_decision_reason(ctx: Context, inst, registry: IdentityRegistry) -> str:
    in_backup = inst.uuid in ctx.cp.instances
    collisions = registry.name_index.get(inst.name, set()) - {inst.uuid}
    if in_backup and collisions:
        return (f"UUID 与旧备份记录一致（{inst.name}）；同名的其他 UUID 保持独立身份，"
                "未合并")
    if in_backup:
        return "UUID 与旧备份记录一致，重新认领既有身份"
    if collisions:
        return (f"备份后新建实例；名称 {inst.name} 与旧实例相同但 UUID 不同，"
                "按独立身份领养，禁止按名称合并")
    return "备份后新建实例，按 UUID 登记领养"


# ---------------------------------------------------------------------------
# 策略一：逐节点领养（朴素基线）
# ---------------------------------------------------------------------------

class PerNodeAdoptionPolicy:
    name = "逐节点领养（Per-Node Adoption）"
    kind = "required"

    def run(self, ctx: Context) -> None:
        cfg = ctx.cfg
        trace: Trace = ctx.trace
        ready_at = {n.node_id: n.ready_at for n in trace.nodes}
        registry = IdentityRegistry()
        gate = DiskSafetyGate()
        pool = ReservationPool(trace.reservation_pool)
        resolved_disks: set[str] = set()
        inventories: dict[str, list] = {}
        demand_by_node: dict[str, int] = {}

        for nid in NODE_ORDER_BY_READINESS:
            ctx.wait_until(ready_at[nid],
                           label=f"等待 {nid} agent 重新可查询（逐节点到达）",
                           node_id=nid)
            inv = ctx.rpc(cfg.inventory_rpc_ms, "node_inventory",
                          f"查询 {nid} 节点库存",
                          lambda n=nid: ctx.replay.node_inventory(n), node_id=nid)
            inventories[nid] = inv
            ctx.span(cfg.node_reconcile_ms, "node_reconcile",
                     f"{nid} 本地核对：UUID 身份解析 + 同名碰撞检查", node_id=nid)

            node_attach = build_node_attach_map(inventories)
            obs = registry.observe_node(nid, inv, ctx.now)
            demand_by_node[nid] = sum(i.vcpu for i in inv if not i.stale_report)

            # ---- 身份冲突（重复 UUID 陈旧报告）-> 隔离整个节点 -------------
            if obs.conflict:
                ctx.result.isolated_nodes.append(nid)
                ctx.span(cfg.isolate_ms, "isolate_node",
                         f"隔离冲突节点 {nid}（重复 UUID 报告，禁止默默合并）",
                         kind="action", node_id=nid,
                         reasons=obs.conflict_reasons)
                add_decision(ctx, DecisionAction.ISOLATE, "node", nid,
                             "；".join(obs.conflict_reasons), node_id=nid,
                             evidence={"duplicate_claims": obs.duplicate_claims,
                                       "name_collisions": obs.name_collisions})
                for inst in inv:
                    ctx.result.identity_records.append(IdentityRecord(
                        key="uuid", key_value=inst.uuid, name=inst.name,
                        uuid=inst.uuid, node_id=nid))
                    add_decision(ctx, DecisionAction.ISOLATE, "instance", inst.uuid,
                                 "随身份冲突节点一并隔离，冻结领养与调度，待人工核对",
                                 node_id=nid, name=inst.name, instance_uuid=inst.uuid,
                                 evidence={"stale_report": inst.stale_report})
                self._disk_phase(ctx, gate, inv, node_attach, resolved_disks, nid)
                continue

            # ---- 朴素预留：把全局池剩余额度整批锁给当前节点（反模式） ------
            ctx.span(cfg.reserve_tx_ms, "reserve_lock",
                     f"{nid} 贪心锁定全局预留的全部剩余额度",
                     kind="action", node_id=nid, mode="greedy_lock")
            pool.now = ctx.now
            pool.lock_all_remaining(nid, ctx.now)

            # ---- 逐个领养；额度不足则触发饥饿看门狗 + 被动重平衡 -------------
            live_uuids: set[str] = set()
            for inst in inv:
                live_uuids.add(inst.uuid)
                if not pool.can_commit(nid, inst.vcpu):
                    ctx.result.blocked_count += 1
                    pool.log_blocked(nid, inst.vcpu, inst.uuid, inst.name, ctx.now)
                    ctx.result.reservation_events = list(pool.events)
                    ctx.span(cfg.starvation_detect_ms, "starvation_watch",
                             f"预留饥饿：{nid} 的 {inst.name}({inst.uuid[-4:]}) 无额度，"
                             "看门狗轮询确认其他节点被阻塞",
                             kind="overhead", node_id=nid)
                    ctx.result.rebalance_count += 1
                    ctx.span(cfg.rebalance_ms, "reservation_rebalance",
                             "看门狗被动重平衡：按已知节点需求重排全局预留、释放超额锁定",
                             kind="overhead", node_id=nid,
                             demands=dict(demand_by_node))
                    pool.rebalance_to_demands(demand_by_node, ctx.now)
                    if not pool.can_commit(nid, inst.vcpu):
                        raise RuntimeError(
                            f"重平衡后 {nid} 仍无法领养 {inst.uuid}: "
                            f"{pool.snapshot_ledger()}")

                ctx.span(cfg.adopt_ms, "adopt_instance",
                         f"领养 {inst.name}（UUID {inst.uuid[-4:]}）@ {nid}",
                         node_id=nid, instance_uuid=inst.uuid, name=inst.name)
                pool.commit(nid, inst.vcpu, ctx.now)
                rec = registry.register_adoption(inst.uuid, inst.name, nid)
                ctx.result.identity_records.append(rec)
                ctx.result.adopted_uuids.append(inst.uuid)
                add_decision(ctx, DecisionAction.ADOPT, "instance", inst.uuid,
                             adoption_decision_reason(ctx, inst, registry),
                             node_id=nid, name=inst.name, instance_uuid=inst.uuid,
                             evidence={"vcpu": inst.vcpu,
                                       "matched_backup": inst.uuid in ctx.cp.instances})

            # ---- 盘核对与清理（共享安全闸门，逐节点增量执行） ---------------
            self._disk_phase(ctx, gate, inv, node_attach, resolved_disks, nid)
            retire_missing_backup_instances(ctx, nid, live_uuids, resolved_disks)

        ctx.result.reservation_events = list(pool.events)
        ctx.span(cfg.finalize_ms, "recovery_finalize",
                 "逐节点流程结束：汇总 CP 新基线与待人工处置项", kind="overhead")
        ctx.result.notes.append(
            "基线采用贪心整池锁定；首次锁定即占用 100% 预留，"
            f"触发 {ctx.result.rebalance_count} 次被动重平衡、{ctx.result.blocked_count} 次阻塞")

    def _disk_phase(self, ctx: Context, gate: DiskSafetyGate, inv,
                    node_attach: dict[str, list[tuple[str, str]]],
                    resolved: set[str], nid: str) -> None:
        views = ctx.rpc(ctx.cfg.disk_list_rpc_ms, "disk_list",
                        f"查询云盘服务全量列表（{nid} 盘核对）",
                        ctx.replay.list_disks, node_id=nid)
        apply_inbox(ctx)
        ctx.span(ctx.cfg.disk_gate_ms, "disk_reconcile",
                 f"{nid} 盘证据交叉核对：备份记录 × 云盘列表 × 节点附着 × 晚到回执",
                 node_id=nid)
        plan = plan_disk_actions(gate, ctx.cp, views, node_attach, resolved)
        execute_disk_plan(ctx, plan, caller=f"per-node:{nid}", resolved=resolved)


# ---------------------------------------------------------------------------
# 策略二：全局核对后领养（推荐）
# ---------------------------------------------------------------------------

class GlobalReconcilePolicy:
    name = "全局核对后领养（Global Reconcile-first）"
    kind = "required"

    def run(self, ctx: Context) -> None:
        cfg = ctx.cfg
        trace: Trace = ctx.trace
        ready_at = {n.node_id: n.ready_at for n in trace.nodes}
        registry = IdentityRegistry()
        gate = DiskSafetyGate()
        pool = ReservationPool(trace.reservation_pool)
        resolved_disks: set[str] = set()

        # 1) 全局屏障：等最后一个节点就绪
        last_ready = max(ready_at.values())
        ctx.wait_until(last_ready,
                       label=f"等待全部 {len(ready_at)} 个节点就绪（全局核对屏障，最晚 t={last_ready}）",
                       phase="global_wait_nodes")

        # 2) 并行采集：全部节点库存 + 一份云盘全量列表
        node_ids = [n.node_id for n in trace.nodes]
        calls = [(cfg.inventory_rpc_ms, f"库存:{nid}",
                  lambda n=nid: ctx.replay.node_inventory(n)) for nid in node_ids]
        calls.append((cfg.disk_list_rpc_ms, "云盘全量列表", ctx.replay.list_disks))
        results = ctx.parallel_rpc(
            "global_collect",
            "全局采集：并行拉取全部节点库存与云盘列表（墙钟取最慢 RPC）",
            calls)
        inventories: dict[str, list] = dict(zip(node_ids, results[: len(node_ids)]))
        views = results[-1]

        # 3) 晚到回执（采集期间到期的先处理）
        apply_inbox(ctx)

        # 4) 全局核对：UUID 身份解析 / 同名碰撞 / 重复 UUID 冲突 / 盘判定
        ctx.span(cfg.global_reconcile_ms, "global_reconcile",
                 "全局核对：UUID 身份解析、同名不同身份保留、重复 UUID 冲突定位、"
                 "节点×盘×回执交叉关联")
        corr = {v.attached_instance: v.attached_node
                for v in views if v.attached_instance and v.attached_node}
        node_attach = build_node_attach_map(inventories)
        obs_by_node: dict[str, object] = {}
        conflict_nodes: list[str] = []
        for nid in node_ids:
            obs = registry.observe_node(nid, inventories[nid], ctx.now,
                                         disk_corroboration=corr)
            obs_by_node[nid] = obs
            if obs.conflict:
                conflict_nodes.append(nid)

        # 5) 冲突节点 -> 隔离（不领养、不预留、不删盘）
        for nid in conflict_nodes:
            obs = obs_by_node[nid]
            ctx.result.isolated_nodes.append(nid)
            ctx.span(cfg.isolate_ms, "isolate_node",
                    f"全局核对判定 {nid} 身份冲突 -> 隔离（隔离而非合并）",
                    kind="action", node_id=nid, reasons=obs.conflict_reasons)
            add_decision(ctx, DecisionAction.ISOLATE, "node", nid,
                         "；".join(obs.conflict_reasons), node_id=nid,
                         evidence={"duplicate_claims": obs.duplicate_claims,
                                   "name_collisions": obs.name_collisions})
            for inst in inventories[nid]:
                ctx.result.identity_records.append(IdentityRecord(
                    key="uuid", key_value=inst.uuid, name=inst.name,
                    uuid=inst.uuid, node_id=nid))
                add_decision(ctx, DecisionAction.ISOLATE, "instance", inst.uuid,
                             "冲突节点上的条目一并隔离冻结，等待人工/带外核对",
                             node_id=nid, name=inst.name, instance_uuid=inst.uuid,
                             evidence={"stale_report": inst.stale_report})

        # 6) 盘清理计划（先判定，领养后再执行，确保附着视图完整）
        disk_plan = plan_disk_actions(gate, ctx.cp, views, node_attach, resolved_disks)

        # 7) 全局公平预留：按非隔离节点的真实需求一次性分配
        demand_by_node: dict[str, int] = {}
        for nid in node_ids:
            if nid in conflict_nodes:
                continue
            demand_by_node[nid] = sum(i.vcpu for i in inventories[nid]
                                      if not i.stale_report)
        ctx.span(cfg.fair_allocate_ms, "reservation_allocate_fair",
                 "按全局真实需求做最大最小公平预留分配（先核对、后分配，首节点不独占）",
                 kind="action", demands=dict(demand_by_node), pool_total=trace.reservation_pool)
        pool.allocate_fair(demand_by_node, ctx.now)

        # 8) 统一领养（UUID 为准；同名碰撞保持独立）
        for nid in NODE_ORDER_BY_READINESS:
            if nid in conflict_nodes:
                continue
            live_uuids: set[str] = set()
            for inst in sorted(inventories[nid], key=lambda i: i.uuid):
                if inst.stale_report:
                    continue
                live_uuids.add(inst.uuid)
                ctx.span(cfg.adopt_ms, "adopt_instance",
                         f"全局核对后领养 {inst.name}（UUID {inst.uuid[-4:]}）@ {nid}",
                         node_id=nid, instance_uuid=inst.uuid, name=inst.name)
                pool.commit(nid, inst.vcpu, ctx.now)
                rec = registry.register_adoption(inst.uuid, inst.name, nid)
                ctx.result.identity_records.append(rec)
                ctx.result.adopted_uuids.append(inst.uuid)
                add_decision(ctx, DecisionAction.ADOPT, "instance", inst.uuid,
                             adoption_decision_reason(ctx, inst, registry),
                             node_id=nid, name=inst.name, instance_uuid=inst.uuid,
                             evidence={"vcpu": inst.vcpu,
                                       "matched_backup": inst.uuid in ctx.cp.instances,
                                       "fair_allocation": pool.allocated.get(nid)})
            retire_missing_backup_instances(ctx, nid, live_uuids, resolved_disks)

        # 9) 领养期间可能又有晚到回执到期；处理后执行盘清理
        apply_inbox(ctx)
        execute_disk_plan(ctx, disk_plan, caller="global-reconcile",
                          resolved=resolved_disks)

        # 若执行阶段产生了新的可清理判定（回执改变结论），再补一轮
        late_plan = plan_disk_actions(gate, ctx.cp, views, node_attach, resolved_disks)
        if late_plan:
            execute_disk_plan(ctx, late_plan, caller="global-reconcile-late",
                              resolved=resolved_disks)

        # 10) 盘已结清后，再退役备份中确认消失的陈旧实例记录（如 c1）
        for nid in node_ids:
            if nid in conflict_nodes:
                continue
            live_uuids = {i.uuid for i in inventories[nid] if not i.stale_report}
            retire_missing_backup_instances(ctx, nid, live_uuids, resolved_disks)

        ctx.result.reservation_events = list(pool.events)
        ctx.span(cfg.finalize_ms, "recovery_finalize",
                 "全局恢复完成：新 CP 基线已建立，冲突节点已隔离，盘清理已审计",
                 kind="overhead")
        ctx.result.notes.append(
            "全局屏障后一次性身份核对与公平预留：首节点峰值预留占比 "
            f"{max(pool.peak_share(n) for n in demand_by_node):.0%}，"
            "无阻塞、无重平衡；同名实例全部以 UUID 独立领养")


# ---------------------------------------------------------------------------
# 负面对照：按名称合并 + 按“不在备份”鲁莽删盘（仅用于验证审计器）
# ---------------------------------------------------------------------------

class RecklessNameKeyedPolicy:
    name = "负面对照：按名称合并 + 未知盘强删（错误实现）"
    kind = "negative_control"

    def run(self, ctx: Context) -> None:
        cfg = ctx.cfg
        ready_at = {n.node_id: n.ready_at for n in ctx.trace.nodes}
        name_records: dict[str, IdentityRecord] = {}
        for rec in ctx.cp.instances.values():
            name_records[rec.name] = IdentityRecord(
                key="name", key_value=rec.name, name=rec.name, uuid=rec.uuid,
                node_id=rec.node_id, merged_uuids=[rec.uuid])
        attempted_disks: set[str] = set()

        for nid in NODE_ORDER_BY_READINESS:
            ctx.wait_until(ready_at[nid], label=f"[负面] 等待 {nid}", node_id=nid)
            inv = ctx.rpc(cfg.inventory_rpc_ms, "node_inventory",
                          f"[负面] 查询 {nid} 库存",
                          lambda n=nid: ctx.replay.node_inventory(n), node_id=nid)
            ctx.span(cfg.node_reconcile_ms, "node_reconcile",
                     f"[负面] {nid} 按名称做 upsert（错误身份模型）", node_id=nid)
            for inst in inv:
                rec = name_records.get(inst.name)
                if rec is None:
                    name_records[inst.name] = IdentityRecord(
                        key="name", key_value=inst.name, name=inst.name,
                        uuid=inst.uuid, node_id=nid, merged_uuids=[inst.uuid])
                    add_decision(ctx, DecisionAction.ADOPT, "instance", inst.uuid,
                                 "[负面] 以名称为键登记", node_id=nid,
                                 name=inst.name, instance_uuid=inst.uuid)
                else:
                    if inst.uuid not in rec.merged_uuids:
                        rec.merged_uuids.append(inst.uuid)
                    rec.uuid = inst.uuid  # 新 UUID 覆盖旧身份
                    add_decision(ctx, DecisionAction.ADOPT, "instance", inst.uuid,
                                 f"[负面] 同名 {inst.name} 直接并入名称记录"
                                 f"（合并 UUID 列表={rec.merged_uuids}）",
                                 node_id=nid, name=inst.name, instance_uuid=inst.uuid)
                ctx.span(cfg.adopt_ms, "adopt_instance",
                         f"[负面] 名称键领养 {inst.name}", node_id=nid)

            views = ctx.rpc(cfg.disk_list_rpc_ms, "disk_list",
                            f"[负面] {nid} 云盘列表", ctx.replay.list_disks, node_id=nid)
            for v in views:
                # 错误规则：旧备份里没有的盘 = 未知盘 = 清理对象，不查附着
                if v.disk_id in ctx.cp.disks or v.disk_id in attempted_disks:
                    continue
                attempted_disks.add(v.disk_id)
                call = ctx.delete_disk(v.disk_id, caller=f"reckless-name-keyed:{nid}")
                add_decision(
                    ctx, DecisionAction.CLEAN_DELETE, "disk", v.disk_id,
                    "[负面] 盘不在旧备份清单中，按未知盘直接删除（未做附着核对）",
                    evidence={"in_use_at_call": call.in_use_at_call,
                              "attachments": call.attachments_at_call,
                              "accepted": call.accepted_by_storage})
        ctx.result.identity_records = list(name_records.values())
        ctx.span(cfg.finalize_ms, "recovery_finalize", "[负面] 流程结束")
