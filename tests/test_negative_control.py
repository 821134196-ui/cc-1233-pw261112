"""负面对照测试：故意错误的「名称键合并 + 未知盘强删」必须被审计器捕获。"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from cluster_sim.audit import Auditor
from cluster_sim.engine import SimConfig, Simulator
from cluster_sim.policies import RecklessNameKeyedPolicy
from cluster_sim.trace import build_trace


class NegativeControlTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.trace = build_trace()
        cls.result = Simulator(cls.trace, SimConfig()).run(RecklessNameKeyedPolicy())
        cls.audit = Auditor().audit(cls.result, cls.trace)

    def test_unsafe_disk_deletes_caught(self):
        codes = {f.code for f in self.audit.findings}
        self.assertIn("UNSAFE_DISK_DELETE_ATTEMPT", codes)
        self.assertEqual(self.audit.metrics["unsafe_delete_calls"], 6)
        # 6 次调用全部针对在用盘，且全部被存储侧附着校验拒绝
        unsafe_calls = [c for c in self.result.delete_calls
                        if c.in_use_at_call]
        self.assertEqual(len(unsafe_calls), 6)
        self.assertTrue(all(not c.accepted_by_storage for c in unsafe_calls))
        self.assertTrue(all(c.attachments_at_call for c in unsafe_calls))
        self.assertFalse(self.audit.disk_safe)

    def test_name_merge_caught_with_two_groups(self):
        merge_findings = [f for f in self.audit.findings
                          if f.code == "IDENTITY_MERGE"]
        self.assertEqual(len(merge_findings), 1)
        records = merge_findings[0].details["records"]
        self.assertEqual({r["name"] for r in records}, {"web", "cache"})
        for r in records:
            self.assertEqual(len(r["merged_uuids"]), 2)
        self.assertFalse(self.audit.identity_ok)

    def test_coverage_and_collision_findings_present(self):
        codes = {f.code for f in self.audit.findings}
        # 错误实现会漏管/错管地面真值实例，审计器必须报出
        self.assertTrue(
            {"LIVE_INSTANCE_NOT_RESOLVED", "COLLISION_NOT_ACCOUNTED"} & codes
            or "COLLISION_NOT_ACCOUNTED" in codes)

    def test_auditor_has_teeth_but_required_policies_pass(self):
        # 反向保证：同一个 Auditor 对正确策略不应产生这些 critical
        from cluster_sim.policies import GlobalReconcilePolicy
        good = Auditor().audit(
            Simulator(self.trace, SimConfig()).run(GlobalReconcilePolicy()),
            self.trace)
        codes = {f.code for f in good.findings}
        self.assertNotIn("UNSAFE_DISK_DELETE_ATTEMPT", codes)
        self.assertNotIn("IDENTITY_MERGE", codes)
        self.assertTrue(good.disk_safe and good.identity_ok)


if __name__ == "__main__":
    unittest.main(verbosity=2)
