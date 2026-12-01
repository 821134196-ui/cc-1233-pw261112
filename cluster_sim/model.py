"""领域模型：所有时间均为模拟虚拟时间（单位可理解为毫秒 tick）。

身份约定（本模拟器最重要的不变量）
----------------------------------
* 实例的**唯一身份是 UUID**（``instance_uuid``），``name`` 只是可重复的人类标签。
* 云盘的唯一身份是 ``disk_id``；盘与实例的附着关系是带时间区间的事实。
* 控制面旧备份只保存 ``T_BACKUP`` 时刻的 CP 视图；恢复后必须用节点与云盘的
  当前观测重新核对，不能把备份视图当作地面真值。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


# ---------------------------------------------------------------------------
# 枚举与常量
# ---------------------------------------------------------------------------

class DiskState(str, Enum):
    """云盘在存储侧的状态。"""

    AVAILABLE = "AVAILABLE"        # 存在、未附着
    ATTACHED = "ATTACHED"          # 存在、附着在某实例上
    DELETING = "DELETING"          # 删除请求已发出，存储侧尚未完成
    GONE = "GONE"                  # 存储侧已删除（DescribeDisks 不再返回）


class BackupDiskStatus(str, Enum):
    """旧备份中控制面记录的盘状态。"""

    IN_USE = "IN_USE"
    AVAILABLE = "AVAILABLE"
    DELETE_PENDING = "DELETE_PENDING"  # 删除接口已调用，回执尚未收到


class DecisionAction(str, Enum):
    ADOPT = "ADOPT"                    # 领养：重新纳入恢复后的控制面管理
    ISOLATE = "ISOLATE"                # 隔离：身份冲突/不可信节点，挂起待人工
    CLEAN_DELETE = "CLEAN_DELETE"      # 清理：调用云盘删除接口
    CLOSE_RECORD = "CLOSE_RECORD"      # 清理：依据列表/晚到回执关闭删除记录
    RETIRE_RECORD = "RETIRE_RECORD"    # 备份中的陈旧实例记录经核对确认已消失


class NodeDisposition(str, Enum):
    ADOPTED = "ADOPTED"
    ISOLATED = "ISOLATED"
    UNKNOWN = "UNKNOWN"


# ---------------------------------------------------------------------------
# 场景定义（trace 的初始实体）
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class NodeSpec:
    node_id: str
    label: str
    vcpu_capacity: int
    mem_mb: int
    in_backup: bool = True
    ready_at: int = 0          # 恢复后该节点 agent 可被 CP 查询的时刻


@dataclass(frozen=True)
class InstanceSpec:
    uuid: str
    name: str
    node_id: str
    vcpu: int
    mem_mb: int
    created_at: int


@dataclass(frozen=True)
class DiskSpec:
    disk_id: str
    name: str
    size_gb: int
    kind: str                   # 'boot' | 'data'
    created_at: int
    attached_instance: str | None = None   # t=T_BACKUP 时的附着实例 UUID
    backup_status: BackupDiskStatus = BackupDiskStatus.IN_USE
    delete_requested_at: int | None = None


@dataclass(frozen=True)
class TraceEvent:
    """回放脚本中的一个带时间戳事件。

    ``kind='world'``  改变地面真值世界（建/删实例、建/删盘、节点故障等）；
    ``kind='inbox'``  投递到恢复后 CP 的消息（典型：晚到的删除回执）；
    ``kind='marker'`` 仅用于时间线标注（如控制面崩溃）。
    """

    seq: int
    t: int
    kind: str
    etype: str
    payload: dict[str, Any] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# 运行时实体（地面真值）
# ---------------------------------------------------------------------------

@dataclass
class LiveInstance:
    uuid: str
    name: str
    node_id: str
    vcpu: int
    mem_mb: int
    created_at: int
    running: bool = True


@dataclass
class Disk:
    disk_id: str
    name: str
    size_gb: int
    kind: str
    created_at: int
    state: DiskState
    attached_instance: str | None = None
    attached_node: str | None = None
    delete_requested_at: int | None = None
    delete_completed_at: int | None = None

    def snapshot(self, now: int) -> "DiskView":
        return DiskView(
            disk_id=self.disk_id,
            name=self.name,
            size_gb=self.size_gb,
            kind=self.kind,
            state=self.state.value,
            attached_instance=self.attached_instance,
            attached_node=self.attached_node,
            delete_requested_at=self.delete_requested_at,
            delete_completed_at=self.delete_completed_at,
            observed_at=now,
        )


@dataclass(frozen=True)
class DiskView:
    """云盘查询接口在某时刻返回的观测快照（策略能看到的全部盘信息）。"""

    disk_id: str
    name: str
    size_gb: int
    kind: str
    state: str
    attached_instance: str | None
    attached_node: str | None
    delete_requested_at: int | None
    delete_completed_at: int | None
    observed_at: int


@dataclass(frozen=True)
class InstanceView:
    """节点库存接口返回的实例观测。``stale_report`` 表示 agent 缓存里的异常条目。"""

    uuid: str
    name: str
    node_id: str
    vcpu: int
    mem_mb: int
    created_at: int
    disk_ids: tuple[str, ...] = ()
    stale_report: bool = False
    stale_note: str | None = None


@dataclass
class AttachmentInterval:
    disk_id: str
    instance_uuid: str
    node_id: str
    attached_from: int
    attached_to: int | None = None


@dataclass
class InboxMessage:
    seq: int
    t: int                    # 事件发生/可投递时间
    etype: str
    payload: dict[str, Any]
    delivered_at: int | None = None


# ---------------------------------------------------------------------------
# 控制面旧备份（恢复后 CP 的初始状态）
# ---------------------------------------------------------------------------

@dataclass
class BackupInstanceRecord:
    uuid: str
    name: str
    node_id: str
    vcpu: int
    mem_mb: int
    created_at: int


@dataclass
class BackupDiskRecord:
    disk_id: str
    name: str
    size_gb: int
    kind: str
    status: BackupDiskStatus
    attached_instance: str | None
    delete_requested_at: int | None = None
    acked_at: int | None = None     # 恢复后是否收到删除回执


@dataclass
class BackupState:
    taken_at: int
    instances: dict[str, BackupInstanceRecord]
    disks: dict[str, BackupDiskRecord]
    nodes: dict[str, NodeSpec]

    def clone(self) -> "BackupState":
        """每次策略运行使用独立的备份副本，避免串扰。"""
        return BackupState(
            taken_at=self.taken_at,
            instances={k: BackupInstanceRecord(**vars(v)) for k, v in self.instances.items()},
            disks={
                k: BackupDiskRecord(
                    disk_id=v.disk_id,
                    name=v.name,
                    size_gb=v.size_gb,
                    kind=v.kind,
                    status=v.status,
                    attached_instance=v.attached_instance,
                    delete_requested_at=v.delete_requested_at,
                    acked_at=v.acked_at,
                )
                for k, v in self.disks.items()
            },
            nodes=dict(self.nodes),
        )


# ---------------------------------------------------------------------------
# 运行产物：决策、删除调用、预留事件、时间线 Span、运行结果
# ---------------------------------------------------------------------------

@dataclass
class Decision:
    time: int
    action: DecisionAction
    subject_type: str          # 'instance' | 'node' | 'disk'
    subject_id: str
    reason: str
    node_id: str | None = None
    name: str | None = None
    instance_uuid: str | None = None
    evidence: dict[str, Any] = field(default_factory=dict)


@dataclass
class DiskDeleteCall:
    """一次对云盘删除接口的调用（审计的核心证据）。"""

    time: int
    disk_id: str
    caller: str
    in_use_at_call: bool
    attachments_at_call: list[str]
    storage_state: str
    accepted_by_storage: bool
    reject_reason: str | None = None


@dataclass
class ReservationEvent:
    time: int
    etype: str                 # 'lock_all_remaining' | 'allocate_fair' | 'commit' | 'blocked' | 'rebalance'
    node_id: str | None
    amount: int
    detail: dict[str, Any] = field(default_factory=dict)


@dataclass
class Span:
    """时间线上的一个阶段（虚拟时间区间）。"""

    start: int
    end: int
    phase: str
    label: str
    kind: str = "work"         # work | wait | rpc | action | overhead
    node_id: str | None = None
    meta: dict[str, Any] = field(default_factory=dict)

    @property
    def duration(self) -> int:
        return self.end - self.start


@dataclass
class IdentityRecord:
    """CP 注册表中的一条身份记录。正确实现以 UUID 为键；负面对照以 name 为键。"""

    key: str                   # 'uuid' | 'name'
    key_value: str
    name: str
    uuid: str | None
    node_id: str | None
    merged_uuids: list[str] = field(default_factory=list)


@dataclass
class RunResult:
    policy_name: str
    policy_kind: str           # 'required' | 'negative_control'
    start_time: int
    finish_time: int = 0
    spans: list[Span] = field(default_factory=list)
    decisions: list[Decision] = field(default_factory=list)
    delete_calls: list[DiskDeleteCall] = field(default_factory=list)
    reservation_events: list[ReservationEvent] = field(default_factory=list)
    identity_records: list[IdentityRecord] = field(default_factory=list)
    adopted_uuids: list[str] = field(default_factory=list)
    isolated_nodes: list[str] = field(default_factory=list)
    cleaned_disk_ids: list[str] = field(default_factory=list)
    closed_disk_ids: list[str] = field(default_factory=list)
    blocked_count: int = 0
    rebalance_count: int = 0
    first_adopt_end: int | None = None
    notes: list[str] = field(default_factory=list)

    def recovery_time(self) -> int:
        return self.finish_time - self.start_time

    def time_to_first_adopt(self) -> int | None:
        if self.first_adopt_end is None:
            return None
        return self.first_adopt_end - self.start_time

    def to_dict(self) -> dict[str, Any]:
        return {
            "policy_name": self.policy_name,
            "policy_kind": self.policy_kind,
            "start_time": self.start_time,
            "finish_time": self.finish_time,
            "recovery_time_ms": self.recovery_time(),
            "time_to_first_adopt_ms": self.time_to_first_adopt(),
            "adopted_uuids": self.adopted_uuids,
            "isolated_nodes": self.isolated_nodes,
            "cleaned_disk_ids": self.cleaned_disk_ids,
            "closed_disk_ids": self.closed_disk_ids,
            "blocked_count": self.blocked_count,
            "rebalance_count": self.rebalance_count,
            "spans": [
                {
                    "start": s.start, "end": s.end, "duration": s.duration,
                    "phase": s.phase, "label": s.label, "kind": s.kind,
                    "node_id": s.node_id, "meta": s.meta,
                }
                for s in self.spans
            ],
            "decisions": [
                {
                    "time": d.time, "action": d.action.value, "subject_type": d.subject_type,
                    "subject_id": d.subject_id, "reason": d.reason, "node_id": d.node_id,
                    "name": d.name, "instance_uuid": d.instance_uuid, "evidence": d.evidence,
                }
                for d in self.decisions
            ],
            "delete_calls": [vars(c) for c in self.delete_calls],
            "reservation_events": [vars(e) for e in self.reservation_events],
            "identity_records": [vars(r) for r in self.identity_records],
            "notes": self.notes,
        }
