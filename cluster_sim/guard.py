"""云盘删除安全闸门（两种正式策略共用）。

判定一个盘能否进入 ``CLEAN_DELETE``（真正调用删除接口）的充要条件：

1. 云盘服务当前列表视图中没有任何附着实例（``attached_instance`` 为空）；
2. 所有已核对节点的库存附着映射中也没有它；
3. 不存在“该盘属于某个仍在运行实例”的证据。

晚到的删除回执（``disk_delete_ack``）只用于把 ``DELETE_PENDING`` 记录关闭为
已删除（``CLOSE_RECORD``）；回执本身**不是删除命令**，不会因为收到回执就去删
任何仍被附着的盘。存储侧 :meth:`World.request_disk_delete` 还有第二层强制校验。
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from .model import BackupDiskRecord, DiskView


class DiskVerdict(str, Enum):
    KEEP_IN_USE = "KEEP_IN_USE"        # 仍在使用：禁止任何清理
    WAIT_DELETING = "WAIT_DELETING"    # 已在删除中，等待存储完成/回执
    CLEAN_DELETE = "CLEAN_DELETE"      # 无人附着且盘仍存在：可调用删除接口
    CLOSE_RECORD = "CLOSE_RECORD"      # 盘已不存在或回执确认：关闭 CP 记录


@dataclass
class DiskEvidence:
    disk_id: str
    backup: BackupDiskRecord | None
    view: DiskView | None
    node_attachments: list[tuple[str, str]]   # (node_id, instance_uuid) 来自节点库存
    ack_received: bool


class DiskSafetyGate:
    """无状态判定器；策略负责收集证据并执行结论。"""

    def evaluate(self, ev: DiskEvidence) -> DiskVerdict:
        # 1) 任何附着证据 -> 保留
        if ev.view is not None and ev.view.attached_instance:
            return DiskVerdict.KEEP_IN_USE
        if ev.node_attachments:
            return DiskVerdict.KEEP_IN_USE

        state = ev.view.state if ev.view is not None else None

        # 2) 存储侧仍在删除流程中 -> 等待，不重复发删除
        if state == "DELETING":
            return DiskVerdict.WAIT_DELETING

        # 3) 盘在列表中且无附着、状态可用 -> 明确的清理对象
        if state == "AVAILABLE":
            return DiskVerdict.CLEAN_DELETE
        if state == "ATTACHED":
            # 视图说 ATTACHED 但 attached_instance 为空属异常，保守保留
            return DiskVerdict.KEEP_IN_USE

        # 4) 列表中已消失（GONE 不返回）或回执已到 -> 关闭记录
        if state is None or ev.ack_received:
            return DiskVerdict.CLOSE_RECORD

        # 5) 视图缺失但备份显示 DELETE_PENDING：删除早已发出，按关闭处理
        if ev.backup is not None and ev.backup.status.value == "DELETE_PENDING":
            return DiskVerdict.CLOSE_RECORD

        # 证据不足时保守等待（绝不猜删）
        return DiskVerdict.WAIT_DELETING

    @staticmethod
    def attachment_map_from_views(views: list[DiskView]) -> dict[str, list[str]]:
        """从云盘列表视图提取 disk_id -> [attached_instance]。"""
        out: dict[str, list[str]] = {}
        for v in views:
            if v.attached_instance:
                out.setdefault(v.disk_id, []).append(v.attached_instance)
        return out
