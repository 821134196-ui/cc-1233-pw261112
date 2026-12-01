"""同一份确定性事件回放脚本。

时间线（虚拟时间单位 = tick，约等于 ms）
=========================================

* t=100  旧备份 B 落盘（控制面在 t=195 崩溃，恢复时只能回到 B）。
* 100~195 控制面仍在运行并产生了**备份里没有**的变更：
  - node-b 上新建实例 ``web``（UUID b2），与备份中 node-a 的 ``web``（UUID a1）同名不同身份；
  - node-c 上新建 ``cache``（UUID c2），与备份中的 ``cache``（UUID c1）同名；
  - node-d 新建 ``worker``（d2）、node-a 新建 ``log``（a2）、node-b 新建 ``api``（b3）；
  - t=170 删除备份中的 cache(c1)，t=172 为其盘 vol-c1-data 发起删除（回执晚到 t=330）。
* t=92  备份前就发起删除的孤儿盘 vol-temp-x，存储侧 t=240 才删完，回执 t=300 才投递到恢复后的 CP。
* t=195 控制面崩溃；t=200 开始从旧备份恢复（恢复耗时 30）。
* 恢复后各节点 agent 重新可查询时刻：a=238, b=252, c=266, e=276, d=292。
* node-e 是备份中就存在的旧节点，其 agent 缓存损坏，库存里除了合法的 canary(e1)
  还夹带一条与 node-a 的 web(a1) **相同 UUID** 的陈旧报告 → 身份冲突，应隔离 node-e。
* vol-orphan-o 是备份中就 AVAILABLE 的无人附着盘，是明确的清理对象。

两次策略运行都调用 ``build_trace()`` 得到**同一个 Trace 对象**，再各自
``trace.fresh_replay()`` 重建独立世界；事件脚本本身完全一致。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .model import (
    BackupDiskStatus,
    DiskSpec,
    InstanceSpec,
    NodeSpec,
    TraceEvent,
)

# ---------------------------------------------------------------------------
# 时间常量
# ---------------------------------------------------------------------------

T_BACKUP = 100
T_CP_CRASH = 195
T_RECOVERY_START = 200
RESTORE_COST = 30          # 加载旧备份、重建 CP 状态的耗时
CP_READY_AT = T_RECOVERY_START + RESTORE_COST   # 230

# 全局恢复预留池（vCPU 当量单位）。所有应领养实例的需求总和为 34 <= 40。
RESERVATION_POOL = 40

# 节点恢复后可被查询的时刻（决定逐节点策略的到达顺序）
NODE_READY_AT = {
    "node-a": 238,
    "node-b": 252,
    "node-c": 266,
    "node-e": 276,
    "node-d": 292,
}
NODE_ORDER_BY_READINESS = ["node-a", "node-b", "node-c", "node-e", "node-d"]

# ---------------------------------------------------------------------------
# 实体 ID（UUID 是身份；name 仅为标签）
# ---------------------------------------------------------------------------

U_A1 = "00000000-0000-4000-8000-0000000000a1"   # 备份中的 web，node-a
U_A2 = "00000000-0000-4000-8000-0000000000a2"   # 备份后新建 log，node-a
U_B1 = "00000000-0000-4000-8000-0000000000b1"   # 备份中的 db，node-b
U_B2 = "00000000-0000-4000-8000-0000000000b2"   # 备份后新建 web（同名！），node-b
U_B3 = "00000000-0000-4000-8000-0000000000b3"   # 备份后新建 api，node-b
U_C1 = "00000000-0000-4000-8000-0000000000c1"   # 备份中的 cache，node-c（t=170 被删）
U_C2 = "00000000-0000-4000-8000-0000000000c2"   # 备份后新建 cache（同名！），node-c
U_D1 = "00000000-0000-4000-8000-0000000000d1"   # 备份中的 batch，node-d
U_D2 = "00000000-0000-4000-8000-0000000000d2"   # 备份后新建 worker，node-d
U_E1 = "00000000-0000-4000-8000-0000000000e1"   # 备份中的 canary，node-e

D_A1_BOOT = "vol-a1-boot"
D_A1_DATA = "vol-a1-data"
D_A2_LOG = "vol-a2-log"
D_B1_DATA = "vol-b1-data"
D_B2_BOOT = "vol-b2-boot"
D_B2_DATA = "vol-b2-data"
D_B3_API = "vol-b3-api"
D_C1_DATA = "vol-c1-data"
D_C2_DATA = "vol-c2-data"
D_D1_DATA = "vol-d1-data"
D_D2_DATA = "vol-d2-data"
D_E1_DATA = "vol-e1-data"
D_ORPHAN = "vol-orphan-o"     # 备份中即 AVAILABLE 的孤儿盘 -> 清理
D_TEMP = "vol-temp-x"         # t=92 请求删除，回执晚到

# ---------------------------------------------------------------------------
# 节点 / 备份时刻实体（t=100 的世界与 CP 备份一致）
# ---------------------------------------------------------------------------

NODES: list[NodeSpec] = [
    NodeSpec("node-a", "计算节点 A（最先恢复）", 16, 65536, True, NODE_READY_AT["node-a"]),
    NodeSpec("node-b", "计算节点 B", 16, 65536, True, NODE_READY_AT["node-b"]),
    NodeSpec("node-c", "计算节点 C", 8, 32768, True, NODE_READY_AT["node-c"]),
    NodeSpec("node-e", "旧计算节点 E（agent 缓存损坏）", 8, 32768, True, NODE_READY_AT["node-e"]),
    NodeSpec("node-d", "计算节点 D（最后恢复）", 16, 65536, True, NODE_READY_AT["node-d"]),
]

# t=100 备份中的实例（CP 与世界一致）
BACKUP_INSTANCES: list[InstanceSpec] = [
    InstanceSpec(U_A1, "web", "node-a", 4, 8192, created_at=40),
    InstanceSpec(U_B1, "db", "node-b", 8, 16384, created_at=30),
    InstanceSpec(U_C1, "cache", "node-c", 4, 8192, created_at=25),
    InstanceSpec(U_D1, "batch", "node-d", 8, 16384, created_at=20),
    InstanceSpec(U_E1, "canary", "node-e", 2, 4096, created_at=50),
]

# t=100 备份中的盘
BACKUP_DISKS: list[DiskSpec] = [
    DiskSpec(D_A1_BOOT, "web-a1-boot", 40, "boot", created_at=40, attached_instance=U_A1),
    DiskSpec(D_A1_DATA, "web-a1-data", 100, "data", created_at=41, attached_instance=U_A1),
    DiskSpec(D_B1_DATA, "db-b1-data", 200, "data", created_at=30, attached_instance=U_B1),
    DiskSpec(D_C1_DATA, "cache-c1-data", 50, "data", created_at=25, attached_instance=U_C1),
    DiskSpec(D_D1_DATA, "batch-d1-data", 100, "data", created_at=20, attached_instance=U_D1),
    DiskSpec(D_E1_DATA, "canary-e1-data", 40, "data", created_at=50, attached_instance=U_E1),
    DiskSpec(D_ORPHAN, "orphan-o", 80, "data", created_at=10,
             attached_instance=None, backup_status=BackupDiskStatus.AVAILABLE),
    DiskSpec(D_TEMP, "temp-x", 60, "data", created_at=15,
             attached_instance=None, backup_status=BackupDiskStatus.DELETE_PENDING,
             delete_requested_at=92),
]


def build_events() -> list[TraceEvent]:
    """构造 t=100 之后的完整回放事件序列（确定性，无随机数）。"""
    ev: list[TraceEvent] = []
    seq = 0

    def add(t: int, etype: str, rkind: str = "world", **payload) -> None:
        nonlocal seq
        seq += 1
        ev.append(TraceEvent(seq=seq, t=t, kind=rkind, etype=etype, payload=payload))

    # ---- 备份之后、CP 崩溃之前：CP 仍在工作，产生备份外的变更 --------------
    add(128, "disk_created", disk_id=D_B2_BOOT, name="web-b2-boot", size_gb=40, kind="boot")
    add(130, "instance_created", uuid=U_B2, name="web", node_id="node-b",
        vcpu=2, mem_mb=4096, created_at=130)
    add(130, "disk_attached", disk_id=D_B2_BOOT, instance_uuid=U_B2, node_id="node-b")
    add(131, "disk_created", disk_id=D_B2_DATA, name="web-b2-data", size_gb=100, kind="data")
    add(132, "disk_attached", disk_id=D_B2_DATA, instance_uuid=U_B2, node_id="node-b")

    add(140, "disk_created", disk_id=D_C2_DATA, name="cache-c2-data", size_gb=50, kind="data")
    add(141, "instance_created", uuid=U_C2, name="cache", node_id="node-c",
        vcpu=2, mem_mb=4096, created_at=141)
    add(141, "disk_attached", disk_id=D_C2_DATA, instance_uuid=U_C2, node_id="node-c")

    add(150, "disk_created", disk_id=D_D2_DATA, name="worker-d2-data", size_gb=120, kind="data")
    add(151, "instance_created", uuid=U_D2, name="worker", node_id="node-d",
        vcpu=6, mem_mb=12288, created_at=151)
    add(151, "disk_attached", disk_id=D_D2_DATA, instance_uuid=U_D2, node_id="node-d")

    add(160, "disk_created", disk_id=D_A2_LOG, name="log-a2", size_gb=60, kind="data")
    add(161, "instance_created", uuid=U_A2, name="log", node_id="node-a",
        vcpu=2, mem_mb=4096, created_at=161)
    add(161, "disk_attached", disk_id=D_A2_LOG, instance_uuid=U_A2, node_id="node-a")

    # 备份中的 cache(c1) 在备份后被删除（其盘删除回执晚到）
    add(170, "instance_deleted", uuid=U_C1, node_id="node-c")
    add(170, "disk_detached", disk_id=D_C1_DATA, instance_uuid=U_C1, node_id="node-c")
    add(172, "disk_delete_requested", disk_id=D_C1_DATA, requested_by="cp-pre-crash")

    add(180, "disk_created", disk_id=D_B3_API, name="api-b3", size_gb=30, kind="data")
    add(181, "instance_created", uuid=U_B3, name="api", node_id="node-b",
        vcpu=2, mem_mb=4096, created_at=181)
    add(181, "disk_attached", disk_id=D_B3_API, instance_uuid=U_B3, node_id="node-b")

    # node-e 的 agent 缓存损坏：恢复后库存会夹带一条重复 UUID 陈旧报告
    add(210, "node_agent_fault", node_id="node-e", fault="stale_uuid_report",
        duplicate_uuid=U_A1, note="agent 本地缓存残留 node-a/web 的旧条目")

    # ---- 存储侧异步完成删除（回执更晚才到 CP） -----------------------------
    add(240, "disk_delete_completed", disk_id=D_TEMP)
    add(285, "disk_delete_completed", disk_id=D_C1_DATA)

    # ---- 恢复阶段：节点 agent 重新可查询 ----------------------------------
    for nid, ready in NODE_READY_AT.items():
        add(ready, "node_ready", node_id=nid)

    # ---- 晚到的云盘删除回执（投递到恢复后的 CP 收件箱） --------------------
    add(300, "disk_delete_ack", rkind="inbox", disk_id=D_TEMP,
        detail="删除回执在通知积压中延迟送达（存储侧 240 已完成）")
    add(330, "disk_delete_ack", rkind="inbox", disk_id=D_C1_DATA,
        detail="删除回执在通知积压中延迟送达（存储侧 285 已完成）")

    return ev


@dataclass(frozen=True)
class Trace:
    """不可变的回放脚本；两次策略运行共享同一实例，各自 fresh_replay。"""

    name: str
    seed: int
    events: list[TraceEvent] = field(default_factory=list)
    nodes: list[NodeSpec] = field(default_factory=list)
    backup_instances: list[InstanceSpec] = field(default_factory=list)
    backup_disks: list[DiskSpec] = field(default_factory=list)
    backup_time: int = T_BACKUP
    recovery_start: int = T_RECOVERY_START
    restore_cost: int = RESTORE_COST
    reservation_pool: int = RESERVATION_POOL

    def fresh_replay(self) -> "Replay":  # noqa: F821 - 延迟导入避免循环
        """从同一份脚本重建一个全新的地面真值世界 + CP 收件箱。"""
        from .world import Replay

        return Replay(self)

    def expected_live_uuids_at(self, t: int) -> set[str]:
        """地面真值：时刻 t 仍在节点上运行的真实实例 UUID（不含 node-e 陈旧报告）。"""
        alive = {s.uuid for s in self.backup_instances if s.created_at <= t}
        deleted: set[str] = set()
        for ev in self.events:
            if ev.t > t:
                break
            if ev.etype == "instance_created":
                alive.add(ev.payload["uuid"])
            elif ev.etype == "instance_deleted":
                deleted.add(ev.payload["uuid"])
        return alive - deleted

    def collision_name_pairs(self) -> dict[str, list[str]]:
        """回放中出现的「同名不同 UUID」身份碰撞（名称 -> 所有 UUID）。"""
        names: dict[str, set[str]] = {}
        for spec in self.backup_instances:
            names.setdefault(spec.name, set()).add(spec.uuid)
        for ev in self.events:
            if ev.etype == "instance_created":
                names.setdefault(ev.payload["name"], set()).add(ev.payload["uuid"])
        return {name: sorted(uuids) for name, uuids in names.items() if len(uuids) > 1}


def build_trace(seed: int = 20261202) -> Trace:
    """构建规范场景。seed 仅用于记录复现标识；本场景为确定性脚本。"""
    events = sorted(build_events(), key=lambda e: (e.t, e.seq))
    return Trace(
        name="restore-old-backup-with-late-receipts",
        seed=seed,
        events=events,
        nodes=list(NODES),
        backup_instances=list(BACKUP_INSTANCES),
        backup_disks=list(BACKUP_DISKS),
    )
