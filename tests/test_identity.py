"""身份解析不变量测试：UUID 唯一身份、同名不合并、重复 UUID 判冲突。"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from cluster_sim.identity import IdentityRegistry
from cluster_sim.model import InstanceView

U_A1 = "00000000-0000-4000-8000-0000000000a1"
U_B2 = "00000000-0000-4000-8000-0000000000b2"
U_C1 = "00000000-0000-4000-8000-0000000000c1"
U_C2 = "00000000-0000-4000-8000-0000000000c2"


def inst(uuid, name, node, vcpu=2, stale=False):
    return InstanceView(uuid=uuid, name=name, node_id=node, vcpu=vcpu,
                       mem_mb=4096, created_at=100, stale_report=stale)


class IdentityTest(unittest.TestCase):
    def test_same_name_different_uuids_stay_separate(self):
        reg = IdentityRegistry()
        obs_a = reg.observe_node("node-a", [inst(U_A1, "web", "node-a", vcpu=4)], 240)
        obs_b = reg.observe_node("node-b", [inst(U_B2, "web", "node-b", vcpu=2)], 254)

        # 先观测 node-a 时，注册表还没见过同名的 B2，故 node-a 自身无碰撞提示；
        # 观测 node-b 后，累积名称索引发现 web -> {A1,B2}，碰撞提示挂在后观测者上
        self.assertEqual(obs_a.name_collisions, [])
        self.assertTrue(obs_b.name_collisions)
        coll = [c for c in obs_b.name_collisions if c["name"] == "web"
                and c["uuid"] == U_B2][0]
        self.assertEqual(coll["other_uuids"], [U_A1])
        # 两个节点报告的是不同 UUID，不构成 UUID 冲突
        self.assertFalse(obs_a.conflict)
        self.assertFalse(obs_b.conflict)

        pairs = reg.collision_pairs()
        self.assertEqual(pairs["web"], sorted([U_A1, U_B2]))

        # 领养台账以 UUID 为键：两条独立记录，名称相同也绝不合并
        rec_a = reg.register_adoption(U_A1, "web", "node-a")
        rec_b = reg.register_adoption(U_B2, "web", "node-b")
        self.assertIsNotNone(rec_a)
        self.assertIsNotNone(rec_b)
        self.assertEqual(set(reg.records), {U_A1, U_B2})
        self.assertEqual(len(reg.records), 2)
        self.assertEqual(reg.records[U_A1].merged_uuids, [])
        self.assertEqual(reg.records[U_B2].merged_uuids, [])
        self.assertEqual(reg.adopted_uuids, {U_A1, U_B2})

    def test_same_name_cache_pair_on_same_node(self):
        reg = IdentityRegistry()
        obs = reg.observe_node("node-c", [
            inst(U_C1, "cache", "node-c", vcpu=4),
            inst(U_C2, "cache", "node-c", vcpu=2),
        ], 266)
        self.assertEqual(reg.collision_pairs()["cache"], sorted([U_C1, U_C2]))
        self.assertFalse(obs.conflict)
        # 同节点同名的两个不同 UUID 也是两个独立身份
        reg.register_adoption(U_C1, "cache", "node-c")
        reg.register_adoption(U_C2, "cache", "node-c")
        self.assertEqual(len(reg.records), 2)

    def test_duplicate_uuid_stale_report_is_conflict(self):
        reg = IdentityRegistry()
        reg.observe_node("node-a", [inst(U_A1, "web", "node-a", vcpu=4)], 238)
        # node-e 的 agent 缓存陈旧条目夹带 U_A1，磁盘证据指向 node-a
        obs_e = reg.observe_node(
            "node-e", [inst(U_A1, "web", "node-e", stale=True)], 276,
            disk_corroboration={U_A1: "node-a"})
        self.assertTrue(obs_e.conflict)
        self.assertTrue(any("DUPLICATE_UUID_REPORT" in r for r in obs_e.conflict_reasons))
        self.assertEqual(len(obs_e.duplicate_claims), 1)
        self.assertEqual(obs_e.duplicate_claims[0]["other_nodes"], ["node-a"])
        self.assertTrue(obs_e.duplicate_claims[0]["stale_report"])

    def test_duplicate_uuid_with_disk_evidence_against_node_conflicts(self):
        # 两条都不是 stale 标记，但磁盘附着证据支持 node-a -> node-b 的声称不可信
        reg = IdentityRegistry()
        reg.observe_node("node-a", [inst(U_A1, "web", "node-a")], 238)
        obs_b = reg.observe_node(
            "node-b", [inst(U_A1, "web", "node-b")], 252,
            disk_corroboration={U_A1: "node-a"})
        self.assertTrue(obs_b.conflict)
        self.assertIn("DUPLICATE_UUID_REPORT", obs_b.conflict_reasons[0])

    def test_duplicate_registration_same_node_is_idempotent(self):
        reg = IdentityRegistry()
        r1 = reg.register_adoption(U_A1, "web", "node-a")
        r2 = reg.register_adoption(U_A1, "web", "node-a")
        self.assertIs(r1, r2)
        self.assertEqual(len(reg.records), 1)

    def test_cross_node_reuse_of_uuid_raises(self):
        reg = IdentityRegistry()
        reg.register_adoption(U_A1, "web", "node-a")
        with self.assertRaises(ValueError):
            reg.register_adoption(U_A1, "web", "node-e")


if __name__ == "__main__":
    unittest.main(verbosity=2)
