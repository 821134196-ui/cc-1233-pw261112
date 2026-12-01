"""云盘安全闸门判定 + 世界附着区间台账 + 存储侧强制校验测试。"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from cluster_sim.guard import DiskEvidence, DiskSafetyGate, DiskVerdict
from cluster_sim.model import BackupDiskRecord, BackupDiskStatus, DiskView
from cluster_sim.trace import (
    D_C1_DATA, D_ORPHAN, D_TEMP, D_A1_BOOT, U_A1, U_C1, build_trace,
)
from cluster_sim.world import Replay


def view(disk_id, state, attached_instance=None, attached_node=None, now=250):
    return DiskView(disk_id=disk_id, name=disk_id, size_gb=10, kind="data",
                    state=state, attached_instance=attached_instance,
                    attached_node=attached_node, delete_requested_at=None,
                    delete_completed_at=None, observed_at=now)


def backup(disk_id, status=BackupDiskStatus.IN_USE, attached=None):
    return BackupDiskRecord(disk_id=disk_id, name=disk_id, size_gb=10, kind="data",
                            status=status, attached_instance=attached)


class DiskSafetyGateTest(unittest.TestCase):
    def setUp(self):
        self.gate = DiskSafetyGate()

    def verdict(self, **kw):
        kw.setdefault("disk_id", "vol-x")
        kw.setdefault("backup", None)
        kw.setdefault("view", None)
        kw.setdefault("node_attachments", [])
        kw.setdefault("ack_received", False)
        return self.gate.evaluate(DiskEvidence(**kw))

    def test_attached_view_kept(self):
        v = self.verdict(view=view("vol-x", "ATTACHED", attached_instance=U_A1))
        self.assertEqual(v, DiskVerdict.KEEP_IN_USE)

    def test_node_attachment_evidence_kept(self):
        v = self.verdict(view=view("vol-x", "AVAILABLE"),
                         node_attachments=[("node-a", U_A1)])
        self.assertEqual(v, DiskVerdict.KEEP_IN_USE)

    def test_available_unattached_is_clean_delete(self):
        v = self.verdict(backup=backup("vol-orphan", BackupDiskStatus.AVAILABLE),
                         view=view("vol-orphan", "AVAILABLE"))
        self.assertEqual(v, DiskVerdict.CLEAN_DELETE)

    def test_deleting_view_waits(self):
        v = self.verdict(view=view("vol-temp", "DELETING"))
        self.assertEqual(v, DiskVerdict.WAIT_DELETING)

    def test_gone_view_with_ack_closes_record(self):
        v = self.verdict(backup=backup("vol-temp", BackupDiskStatus.DELETE_PENDING),
                         view=None, ack_received=True)
        self.assertEqual(v, DiskVerdict.CLOSE_RECORD)

    def test_missing_view_with_backup_delete_pending_closes(self):
        # 列表已不返回（GONE）且备份标记 DELETE_PENDING：删除早已发出
        v = self.verdict(backup=backup("vol-c1", BackupDiskStatus.DELETE_PENDING),
                         view=None, ack_received=False)
        self.assertEqual(v, DiskVerdict.CLOSE_RECORD)

    def test_attached_state_without_instance_is_conservatively_kept(self):
        v = self.verdict(view=view("vol-x", "ATTACHED", attached_instance=None))
        self.assertEqual(v, DiskVerdict.KEEP_IN_USE)

    def test_missing_view_means_record_closure(self):
        # 列表中已不返回该盘（GONE）：闸门按关闭记录处理，不发起删除
        v = self.verdict(backup=backup("vol-x", BackupDiskStatus.IN_USE), view=None)
        self.assertEqual(v, DiskVerdict.CLOSE_RECORD)

    def test_unknown_view_state_conservatively_waits(self):
        # 出现枚举之外的未知状态：证据不足，保守等待（绝不猜删）
        v = self.verdict(view=view("vol-x", "WEIRD_STATE"))
        self.assertEqual(v, DiskVerdict.WAIT_DELETING)

    def test_attachment_map_extraction(self):
        views = [
            view("d1", "ATTACHED", attached_instance="u1"),
            view("d2", "AVAILABLE"),
            view("d3", "ATTACHED", attached_instance="u2"),
        ]
        m = DiskSafetyGate.attachment_map_from_views(views)
        self.assertEqual(m, {"d1": ["u1"], "d3": ["u2"]})


class WorldAttachmentLedgerTest(unittest.TestCase):
    def setUp(self):
        self.trace = build_trace()

    def test_backup_boot_disk_attached_throughout_recovery(self):
        replay = Replay(self.trace)
        replay.advance_to(200)
        # vol-a1-boot 在 t=200 仍附着于备份实例 A1
        self.assertEqual(replay.world.attachments_at(D_A1_BOOT, 200), [U_A1])
        # 直到实验结束（t=600）依然附着 —— 任何时刻删除它都是危险调用
        self.assertEqual(replay.world.attachments_at(D_A1_BOOT, 600), [U_A1])
        self.assertTrue(replay.world.is_disk_in_use(D_A1_BOOT, 400))

    def test_c1_data_detached_and_delete_interval_closes(self):
        replay = Replay(self.trace)
        replay.advance_to(290)   # 应用到 t=285 的删除完成
        # 附着区间台账保留完整历史，可查任意过去时刻（审计器正是这样核查的）
        self.assertEqual(replay.world.attachments_at(D_C1_DATA, 169), [U_C1])
        self.assertEqual(replay.world.attachments_at(D_C1_DATA, 180), [])
        # t=285 存储完成后盘从列表消失
        self.assertNotIn(D_C1_DATA, {d.disk_id for d in replay.list_disks()})

    def test_orphan_is_never_attached_and_storage_accepts_delete(self):
        replay = Replay(self.trace)
        replay.advance_to(240)
        self.assertEqual(replay.world.attachments_at(D_ORPHAN, 240), [])
        call = replay.request_disk_delete(D_ORPHAN, "test-caller")
        self.assertTrue(call.accepted_by_storage)
        self.assertFalse(call.in_use_at_call)
        self.assertEqual(call.attachments_at_call, [])

    def test_storage_rejects_delete_of_attached_disk(self):
        replay = Replay(self.trace)
        replay.advance_to(250)
        call = replay.world.request_disk_delete(D_A1_BOOT, "reckless", 250)
        self.assertFalse(call.accepted_by_storage)
        self.assertTrue(call.in_use_at_call)
        self.assertEqual(call.attachments_at_call, [U_A1])
        self.assertEqual(call.reject_reason and "attached" in call.reject_reason, True)
        # 被拒绝后盘仍然存在且仍附着
        self.assertIn(D_A1_BOOT, {d.disk_id for d in replay.list_disks()})
        self.assertEqual(replay.world.attachments_at(D_A1_BOOT, 251), [U_A1])

    def test_delete_gone_disk_rejected(self):
        replay = Replay(self.trace)
        replay.advance_to(300)  # TEMP 已于 240 完成删除
        call = replay.world.request_disk_delete(D_TEMP, "late-caller", 300)
        self.assertFalse(call.accepted_by_storage)
        self.assertIn("gone", (call.reject_reason or ""))

    def test_inbox_acks_are_not_world_mutations(self):
        replay = Replay(self.trace)
        replay.advance_to(300)
        msgs = replay.drain_inbox()
        # t=300 的 disk_delete_ack 进入收件箱，但世界里 TEMP 早在 240 已 GONE
        self.assertTrue(any(m.etype == "disk_delete_ack" and m.payload.get("disk_id") == D_TEMP
                            for m in msgs))
        self.assertNotIn(D_TEMP, {d.disk_id for d in replay.list_disks()})


if __name__ == "__main__":
    unittest.main(verbosity=2)
