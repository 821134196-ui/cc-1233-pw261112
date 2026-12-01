"""地面真值世界 + 事件重放 + 策略可使用的受限观测接口。

策略只能通过 :class:`Replay` 的观测方法读取当前节点库存与云盘列表，
不能直接触碰 ``World`` 的内部台账——审计器则独立持有世界与附着区间做核查。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .model import (
    AttachmentInterval,
    BackupDiskRecord,
    BackupInstanceRecord,
    BackupState,
    Disk,
    DiskDeleteCall,
    DiskState,
    DiskView,
    InboxMessage,
    InstanceView,
    LiveInstance,
    NodeSpec,
    TraceEvent,
)


class NodeNotReady(RuntimeError):
    """节点 agent 在当前虚拟时刻尚不可查询。"""


class DiskAttachedRejected(RuntimeError):
    """存储侧拒绝删除仍附着的盘（最后一道防线；正常策略不应触发）。"""


@dataclass
class NodeState:
    spec: NodeSpec
    ready: bool = False
    stale_duplicate_uuid: str | None = None


class World:
    """集群的真实状态。事件按 (t, seq) 顺序回放来推进它。"""

    def __init__(self, trace) -> None:
        self.trace = trace
        self.nodes: dict[str, NodeState] = {
            n.node_id: NodeState(spec=n) for n in trace.nodes
        }
        self.instances: dict[str, LiveInstance] = {}
        self.disks: dict[str, Disk] = {}
        self.attachments: list[AttachmentInterval] = []
        self.deleted_instance_ids: set[str] = set()
        self._init_from_backup()

    # ------------------------------------------------------------------ init
    def _init_from_backup(self) -> None:
        for spec in self.trace.backup_instances:
            self.instances[spec.uuid] = LiveInstance(
                uuid=spec.uuid, name=spec.name, node_id=spec.node_id,
                vcpu=spec.vcpu, mem_mb=spec.mem_mb, created_at=spec.created_at,
            )
        for spec in self.trace.backup_disks:
            if spec.backup_status.value == "DELETE_PENDING":
                state = DiskState.DELETING
            elif spec.attached_instance is not None:
                state = DiskState.ATTACHED
            else:
                state = DiskState.AVAILABLE
            disk = Disk(
                disk_id=spec.disk_id, name=spec.name, size_gb=spec.size_gb,
                kind=spec.kind, created_at=spec.created_at, state=state,
                attached_instance=spec.attached_instance,
                attached_node=self.instances[spec.attached_instance].node_id
                if spec.attached_instance in self.instances else None,
                delete_requested_at=spec.delete_requested_at,
            )
            self.disks[spec.disk_id] = disk
            if spec.attached_instance is not None:
                inst = self.instances[spec.attached_instance]
                self.attachments.append(AttachmentInterval(
                    disk_id=spec.disk_id, instance_uuid=spec.attached_instance,
                    node_id=inst.node_id, attached_from=spec.created_at,
                ))

    # ------------------------------------------------------------- event apply
    def apply(self, ev: TraceEvent) -> None:
        p = ev.payload
        et = ev.etype
        if et == "disk_created":
            self.disks[p["disk_id"]] = Disk(
                disk_id=p["disk_id"], name=p["name"], size_gb=p["size_gb"],
                kind=p["kind"], created_at=p.get("created_at", ev.t),
                state=DiskState.AVAILABLE,
            )
        elif et == "instance_created":
            self.instances[p["uuid"]] = LiveInstance(
                uuid=p["uuid"], name=p["name"], node_id=p["node_id"],
                vcpu=p["vcpu"], mem_mb=p["mem_mb"], created_at=p["created_at"],
            )
        elif et == "instance_deleted":
            uuid = p["uuid"]
            self.instances.pop(uuid, None)
            self.deleted_instance_ids.add(uuid)
        elif et == "disk_attached":
            disk = self.disks[p["disk_id"]]
            disk.state = DiskState.ATTACHED
            disk.attached_instance = p["instance_uuid"]
            disk.attached_node = p["node_id"]
            self.attachments.append(AttachmentInterval(
                disk_id=disk.disk_id, instance_uuid=p["instance_uuid"],
                node_id=p["node_id"], attached_from=ev.t,
            ))
        elif et == "disk_detached":
            disk = self.disks[p["disk_id"]]
            disk.attached_instance = None
            disk.attached_node = None
            if disk.state == DiskState.ATTACHED:
                disk.state = DiskState.AVAILABLE
            self._close_interval(p["disk_id"], ev.t)
        elif et == "disk_delete_requested":
            disk = self.disks[p["disk_id"]]
            disk.state = DiskState.DELETING
            disk.delete_requested_at = ev.t
            self._close_interval(p["disk_id"], ev.t)
        elif et == "disk_delete_completed":
            disk = self.disks[p["disk_id"]]
            disk.state = DiskState.GONE
            disk.delete_completed_at = ev.t
            disk.attached_instance = None
            disk.attached_node = None
            self._close_interval(p["disk_id"], ev.t)
        elif et == "node_ready":
            self.nodes[p["node_id"]].ready = True
        elif et == "node_agent_fault":
            self.nodes[p["node_id"]].stale_duplicate_uuid = p["duplicate_uuid"]
        # inbox 类事件由 Replay 路由，不进入世界

    def _close_interval(self, disk_id: str, t: int) -> None:
        for iv in self.attachments:
            if iv.disk_id == disk_id and iv.attached_to is None:
                iv.attached_to = t

    # -------------------------------------------------------------- queries
    def attachments_at(self, disk_id: str, t: int) -> list[str]:
        """返回时刻 t 该盘被哪些实例附着（基于带区间的台账，审计用）。"""
        out: list[str] = []
        for iv in self.attachments:
            if iv.disk_id != disk_id:
                continue
            if iv.attached_from <= t and (iv.attached_to is None or t <= iv.attached_to):
                if iv.instance_uuid not in out:
                    out.append(iv.instance_uuid)
        return out

    def is_disk_in_use(self, disk_id: str, t: int) -> bool:
        return bool(self.attachments_at(disk_id, t))

    def node_inventory(self, node_id: str, now: int) -> list[InstanceView]:
        node = self.nodes[node_id]
        if now < node.spec.ready_at:
            raise NodeNotReady(f"{node_id} 尚未就绪（ready_at={node.spec.ready_at}, now={now}）")
        views: list[InstanceView] = []
        for inst in sorted(self.instances.values(), key=lambda i: i.uuid):
            if inst.node_id == node_id and inst.running:
                disk_ids = tuple(
                    d.disk_id for d in sorted(self.disks.values(), key=lambda d: d.disk_id)
                    if d.attached_instance == inst.uuid and d.state != DiskState.GONE
                )
                views.append(InstanceView(
                    uuid=inst.uuid, name=inst.name, node_id=inst.node_id,
                    vcpu=inst.vcpu, mem_mb=inst.mem_mb, created_at=inst.created_at,
                    disk_ids=disk_ids,
                ))
        # agent 缓存损坏：夹带一条重复 UUID 的陈旧报告（地面真值中并不存在于该节点）
        dup = node.stale_duplicate_uuid
        if dup is not None and dup in self.instances:
            real = self.instances[dup]
            if real.node_id != node_id:
                views.append(InstanceView(
                    uuid=dup, name=real.name, node_id=node_id,
                    vcpu=real.vcpu, mem_mb=real.mem_mb, created_at=real.created_at,
                    disk_ids=tuple(
                        d.disk_id for d in sorted(self.disks.values(), key=lambda d: d.disk_id)
                        if d.attached_instance == dup and d.state != DiskState.GONE
                    ),
                    stale_report=True,
                    stale_note="agent 本地缓存残留的陈旧条目，UUID 实际属于另一节点",
                ))
        return views

    def list_disks(self, now: int) -> list[DiskView]:
        return [
            d.snapshot(now)
            for d in sorted(self.disks.values(), key=lambda d: d.disk_id)
            if d.state != DiskState.GONE
        ]

    def request_disk_delete(self, disk_id: str, caller: str, now: int) -> DiskDeleteCall:
        """模拟云盘删除接口：存储侧做最后的附着强制校验。

        * 仍有附着 -> 拒绝（不改变世界），并记录一次危险调用；
        * 无附着 -> 接受并完成删除（模拟器把异步完成压缩在本次调用内）。
        """
        disk = self.disks.get(disk_id)
        attachments = self.attachments_at(disk_id, now)
        state = disk.state.value if disk else DiskState.GONE.value
        if disk is None or disk.state == DiskState.GONE:
            return DiskDeleteCall(
                time=now, disk_id=disk_id, caller=caller,
                in_use_at_call=bool(attachments), attachments_at_call=attachments,
                storage_state=state, accepted_by_storage=False,
                reject_reason="disk already gone or unknown",
            )
        if attachments:
            return DiskDeleteCall(
                time=now, disk_id=disk_id, caller=caller,
                in_use_at_call=True, attachments_at_call=attachments,
                storage_state=state, accepted_by_storage=False,
                reject_reason=f"disk attached to {attachments}",
            )
        # 安全删除：压缩异步过程
        disk.state = DiskState.GONE
        disk.delete_completed_at = now
        self._close_interval(disk_id, now)
        return DiskDeleteCall(
            time=now, disk_id=disk_id, caller=caller,
            in_use_at_call=False, attachments_at_call=[],
            storage_state=state, accepted_by_storage=True,
        )


def build_backup(trace) -> BackupState:
    instances = {
        s.uuid: BackupInstanceRecord(
            uuid=s.uuid, name=s.name, node_id=s.node_id,
            vcpu=s.vcpu, mem_mb=s.mem_mb, created_at=s.created_at,
        )
        for s in trace.backup_instances
    }
    disks = {
        s.disk_id: BackupDiskRecord(
            disk_id=s.disk_id, name=s.name, size_gb=s.size_gb, kind=s.kind,
            status=s.backup_status, attached_instance=s.attached_instance,
            delete_requested_at=s.delete_requested_at,
        )
        for s in trace.backup_disks
    }
    return BackupState(
        taken_at=trace.backup_time,
        instances=instances,
        disks=disks,
        nodes={n.node_id: n for n in trace.nodes},
    )


class Replay:
    """一次策略运行对应的回放会话：世界 + CP 收件箱 + 事件游标。"""

    def __init__(self, trace) -> None:
        self.trace = trace
        self.world = World(trace)
        self.backup = build_backup(trace)
        self.inbox: list[InboxMessage] = []
        self._cursor = 0
        self.now = trace.recovery_start

    def advance_to(self, t: int) -> None:
        """把虚拟时钟推进到 t，并按顺序应用所有到期事件。"""
        if t < self.now:
            raise ValueError(f"clock cannot go backwards: {self.now} -> {t}")
        self.now = t
        events = self.trace.events
        while self._cursor < len(events) and events[self._cursor].t <= t:
            ev = events[self._cursor]
            self._cursor += 1
            if ev.kind == "inbox":
                self.inbox.append(InboxMessage(
                    seq=ev.seq, t=ev.t, etype=ev.etype,
                    payload=dict(ev.payload), delivered_at=t,
                ))
            else:
                self.world.apply(ev)

    # -- 策略观测接口（不暴露 world 内部） ---------------------------------
    def node_inventory(self, node_id: str) -> list[InstanceView]:
        return self.world.node_inventory(node_id, self.now)

    def list_disks(self) -> list[DiskView]:
        return self.world.list_disks(self.now)

    def request_disk_delete(self, disk_id: str, caller: str) -> DiskDeleteCall:
        return self.world.request_disk_delete(disk_id, caller, self.now)

    def drain_inbox(self) -> list[InboxMessage]:
        msgs = list(self.inbox)
        self.inbox.clear()
        return msgs
