"""身份解析：UUID 是唯一身份，``name`` 只是可重复标签。

两条铁律
--------
1. **同名不同身份不得合并**：``web``(a1) 与 ``web``(b2) 是两条独立记录，
   即使名称完全相同。注册表以 UUID 为键，``name -> set[uuid]`` 仅用于碰撞提示。
2. **同一 UUID 出现在两个节点是冲突**：例如 node-e 的陈旧报告夹带了 node-a
   已被磁盘附着证据 corroborate 的 a1 UUID。此时不能二选一默默领养，
   应把不可信节点隔离并上报 ``DUPLICATE_UUID_REPORT``。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .model import IdentityRecord, InstanceView


@dataclass
class Claim:
    uuid: str
    name: str
    node_id: str
    stale_report: bool
    observed_at: int


@dataclass
class NodeObservation:
    node_id: str
    instances: list[InstanceView]
    name_collisions: list[dict] = field(default_factory=list)
    duplicate_claims: list[dict] = field(default_factory=list)
    conflict: bool = False
    conflict_reasons: list[str] = field(default_factory=list)


class IdentityRegistry:
    """累积各节点库存观测，给出以 UUID 为准的身份结论。"""

    def __init__(self) -> None:
        self.records: dict[str, IdentityRecord] = {}   # uuid -> 规范记录
        self.name_index: dict[str, set[str]] = {}     # name -> {uuid}
        self.claims: dict[str, list[Claim]] = {}     # uuid -> 各节点声称
        self.adopted_uuids: set[str] = set()

    # ----------------------------------------------------------- ingestion
    def observe_node(self, node_id: str, instances: list[InstanceView], now: int,
                     disk_corroboration: dict[str, str] | None = None) -> NodeObservation:
        """录入一个节点的库存观测并做本地/全局一致性检查。

        ``disk_corroboration``: uuid -> 磁盘服务显示的附着节点（可选证据），
        用于在重复 UUID 声称中判断哪一条与盘证据一致。
        """
        obs = NodeObservation(node_id=node_id, instances=list(instances))
        disk_corroboration = disk_corroboration or {}

        for inst in instances:
            self.name_index.setdefault(inst.name, set()).add(inst.uuid)
            self.claims.setdefault(inst.uuid, []).append(Claim(
                uuid=inst.uuid, name=inst.name, node_id=node_id,
                stale_report=inst.stale_report, observed_at=now,
            ))

        # 名称碰撞：同一名称对应多个 UUID —— 不是错误，但必须保留为独立身份
        for inst in instances:
            others = self.name_index.get(inst.name, set()) - {inst.uuid}
            if others:
                obs.name_collisions.append({
                    "name": inst.name, "uuid": inst.uuid, "node_id": node_id,
                    "other_uuids": sorted(others),
                })

        # 同一 UUID 被多个节点声称 -> 身份冲突
        for inst in instances:
            claims = self.claims.get(inst.uuid, [])
            other_nodes = {c.node_id for c in claims if c.node_id != node_id}
            if other_nodes:
                # 磁盘证据是否支持本节点？
                corr_node = disk_corroboration.get(inst.uuid)
                this_corroborated = corr_node == node_id
                other_corroborated = corr_node in other_nodes
                obs.duplicate_claims.append({
                    "uuid": inst.uuid, "name": inst.name,
                    "node_id": node_id, "other_nodes": sorted(other_nodes),
                    "stale_report": inst.stale_report,
                    "disk_corroborates_node": corr_node,
                    "this_node_corroborated": this_corroborated,
                })
                # 本节点的报告是陈旧条目，或磁盘证据支持另一方 -> 本节点冲突
                if inst.stale_report or (other_corroborated and not this_corroborated):
                    obs.conflict = True
                    obs.conflict_reasons.append(
                        f"DUPLICATE_UUID_REPORT: uuid={inst.uuid}({inst.name}) "
                        f"同时被节点 {sorted(other_nodes)} 报告；"
                        f"node={node_id} 的条目 stale={inst.stale_report}，"
                        f"磁盘证据指向 {corr_node}"
                    )
        return obs

    # ------------------------------------------------------------- decisions
    def register_adoption(self, uuid: str, name: str, node_id: str) -> IdentityRecord:
        """登记一条 UUID 键的规范领养记录（重复登记同一 UUID 是幂等的）。"""
        if uuid in self.records:
            rec = self.records[uuid]
            if rec.node_id != node_id:
                raise ValueError(f"UUID {uuid} 已被节点 {rec.node_id} 登记，不能再由 {node_id} 领养")
            return rec
        rec = IdentityRecord(key="uuid", key_value=uuid, name=name, uuid=uuid, node_id=node_id)
        self.records[uuid] = rec
        self.adopted_uuids.add(uuid)
        return rec

    def collision_pairs(self) -> dict[str, list[str]]:
        return {name: sorted(uuids) for name, uuids in self.name_index.items() if len(uuids) > 1}
