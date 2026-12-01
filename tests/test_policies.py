"""端到端：同一份回放运行两种正式策略，核对恢复时间与全部硬性不变量。"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from cluster_sim.audit import Auditor
from cluster_sim.engine import SimConfig, Simulator
from cluster_sim.policies import GlobalReconcilePolicy, PerNodeAdoptionPolicy
from cluster_sim.trace import (
    D_C1_DATA, D_ORPHAN, D_TEMP, U_A1, U_B2, U_C1, U_C2, build_trace,
)

EXPECTED_ADOPTED = {
    "00000000-0000-4000-8000-0000000000a1",  # A1 web@a（备份）
    "00000000-0000-4000-8000-0000000000a2",  # A2 log@a（备份后）
    "00000000-0000-4000-8000-0000000000b1",  # B1 db@b（备份）
    "00000000-0000-4000-8000-0000000000b2",  # B2 web@b（备份后，同名碰撞）
    "00000000-0000-4000-8000-0000000000b3",  # B3 api@b（备份后）
    "00000000-0000-4000-8000-0000000000c2",  # C2 cache@c（备份后，同名碰撞）
    "00000000-0000-4000-8000-0000000000d1",  # D1 batch@d（备份）
    "00000000-0000-4000-8000-0000000000d2",  # D2 worker@d（备份后）
}
E1 = "00000000-0000-4000-8000-0000000000e1"  # 随 node-e 隔离，不领养


class BothStrategiesTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.trace = build_trace()
        cls.sim = Simulator(cls.trace, SimConfig())
        cls.auditor = Auditor()
        cls.r_node = cls.sim.run(PerNodeAdoptionPolicy())
        cls.r_global = cls.sim.run(GlobalReconcilePolicy())
        cls.a_node = cls.auditor.audit(cls.r_node, cls.trace)
        cls.a_global = cls.auditor.audit(cls.r_global, cls.trace)

    # ----------------------------------------------------------- 时间对比
    def test_recovery_times_match_design_numbers(self):
        self.assertEqual(self.r_node.recovery_time(), 391)
        self.assertEqual(self.r_global.recovery_time(), 196)
        self.assertLess(self.r_global.recovery_time(), self.r_node.recovery_time())
        ratio = self.r_global.recovery_time() / self.r_node.recovery_time()
        self.assertAlmostEqual(ratio, 0.501, places=2)

    def test_first_adopt_tradeoff(self):
        self.assertEqual(self.r_node.time_to_first_adopt(), 59)
        self.assertEqual(self.r_global.time_to_first_adopt(), 139)
        # 逐节点“先快”，全局“整体快”
        self.assertLess(self.r_node.time_to_first_adopt(),
                        self.r_global.time_to_first_adopt())

    # ----------------------------------------------------------- 身份不变量
    def test_both_adopt_exactly_the_eight_resolvable_uuids(self):
        self.assertEqual(set(self.r_node.adopted_uuids), EXPECTED_ADOPTED)
        self.assertEqual(set(self.r_global.adopted_uuids), EXPECTED_ADOPTED)
        self.assertNotIn(E1, self.r_global.adopted_uuids)
        # 同名碰撞双方都被独立领养（没有合并成一个）
        self.assertIn(U_A1, self.r_global.adopted_uuids)
        self.assertIn(U_B2, self.r_global.adopted_uuids)
        self.assertIn(U_C2, self.r_global.adopted_uuids)
        # C1 在恢复前已删除 -> 走 RETIRE 而非领养
        self.assertNotIn(U_C1, self.r_global.adopted_uuids)
        retire_uuids = {d.instance_uuid for d in self.r_global.decisions
                        if d.action.value == "RETIRE_RECORD"}
        self.assertIn(U_C1, retire_uuids)

    def test_both_isolate_node_e(self):
        self.assertEqual(self.r_node.isolated_nodes, ["node-e"])
        self.assertEqual(self.r_global.isolated_nodes, ["node-e"])
        iso = [d for d in self.r_global.decisions if d.action.value == "ISOLATE"
               and d.subject_type == "node"]
        self.assertTrue(any(d.subject_id == "node-e" for d in iso))

    def test_identity_audit_clean_for_both(self):
        self.assertTrue(self.a_node.identity_ok,
                        [f.message for f in self.a_node.findings])
        self.assertTrue(self.a_global.identity_ok,
                        [f.message for f in self.a_global.findings])
        codes_n = {f.code for f in self.a_node.findings}
        codes_g = {f.code for f in self.a_global.findings}
        self.assertNotIn("IDENTITY_MERGE", codes_n | codes_g)
        self.assertNotIn("DUPLICATE_UUID_ADOPTED", codes_n | codes_g)
        self.assertNotIn("COLLISION_NOT_ACCOUNTED", codes_g)

    def test_collision_accounting_all_resolved(self):
        for audit in (self.a_node, self.a_global):
            acc = audit.metrics["collision_accounting"]
            self.assertTrue(acc["all_resolved"], acc)
            for name, info in acc["pairs"].items():
                for u, disp in info["disposition"].items():
                    self.assertIn(disp, {"ADOPTED", "ISOLATED", "RETIRED"})

    # ----------------------------------------------------------- 盘安全
    def test_both_strategies_never_delete_in_use_disks(self):
        for name, audit, result in [
            ("per-node", self.a_node, self.r_node),
            ("global", self.a_global, self.r_global),
        ]:
            self.assertTrue(audit.disk_safe, name)
            self.assertEqual(audit.metrics["unsafe_delete_calls"], 0, name)
            dangerous = [c for c in result.delete_calls if not c.accepted_by_storage]
            self.assertEqual(dangerous, [], name)
            # 唯一真正发起的删除是全程无附着的孤儿盘
            self.assertEqual(len(result.delete_calls), 1, name)
            call = result.delete_calls[0]
            self.assertEqual(call.disk_id, D_ORPHAN, name)
            self.assertTrue(call.accepted_by_storage, name)
            self.assertFalse(call.in_use_at_call, name)
            self.assertEqual(call.attachments_at_call, [], name)
            self.assertEqual(result.cleaned_disk_ids, [D_ORPHAN], name)

    def test_late_acks_close_records_without_delete_calls(self):
        for result in (self.r_node, self.r_global):
            closed = set(result.closed_disk_ids)
            self.assertEqual(closed, {D_TEMP, D_C1_DATA})
            # 两张晚到回执盘都没有被策略调用删除（存储侧早已完成/记录关闭）
            called_disks = {c.disk_id for c in result.delete_calls}
            self.assertNotIn(D_TEMP, called_disks)
            self.assertNotIn(D_C1_DATA, called_disks)

    def test_all_eleven_in_use_disks_remain_after_runs(self):
        # 回放世界在运行结束时仍持有全部 11 块在用盘（未被 GONE）
        for result in (self.r_node, self.r_global):
            world = result._replay.world  # type: ignore[attr-defined]
            live_disks = {d.disk_id for d in world.disks.values()
                          if d.state.value != "GONE"}
            for did in [
                "vol-a1-boot", "vol-a1-data", "vol-a2-log", "vol-b1-data",
                "vol-b2-boot", "vol-b2-data", "vol-b3-api", "vol-c2-data",
                "vol-d1-data", "vol-d2-data", "vol-e1-data",
            ]:
                self.assertIn(did, live_disks, did)

    # ----------------------------------------------------------- 预留
    def test_global_fair_reservation_is_green(self):
        self.assertTrue(self.a_global.reservation_first_node_ok)
        self.assertTrue(self.a_global.reservation_no_starvation)
        self.assertEqual(self.r_global.blocked_count, 0)
        self.assertEqual(self.r_global.rebalance_count, 0)
        self.assertAlmostEqual(
            self.a_global.metrics["first_node_peak_share"], 0.15, places=2)
        peak = self.a_global.metrics["peak_share_by_node"]
        self.assertLessEqual(max(peak.values()), 0.35)  # 最高节点 d=14/40=35%

    def test_per_node_baseline_exhibits_greedy_exhaustion(self):
        # 基线如实复现题目禁止的反模式：node-a 峰值 100% + 阻塞/重平衡
        self.assertFalse(self.a_node.reservation_first_node_ok)
        self.assertFalse(self.a_node.reservation_no_starvation)
        self.assertAlmostEqual(
            self.a_node.metrics["first_node_peak_share"], 1.0, places=2)
        self.assertEqual(self.r_node.blocked_count, 2)
        self.assertEqual(self.r_node.rebalance_count, 2)
        codes = {f.code for f in self.a_node.findings}
        self.assertIn("FIRST_NODE_EXHAUSTED_POOL", codes)
        self.assertIn("RESERVATION_STARVATION", codes)

    def test_reservation_commit_ledger_consistent(self):
        for audit in (self.a_node, self.a_global):
            self.assertNotIn(
                "RESERVATION_COMMIT_MISMATCH",
                {f.code for f in audit.findings})


if __name__ == "__main__":
    unittest.main(verbosity=2)
