"""全局预留池测试：朴素整池锁定的反模式 vs 最大最小公平分配。"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from cluster_sim.reservation import ReservationError, ReservationPool, max_min_fair


class MaxMinFairTest(unittest.TestCase):
    def test_sufficient_pool_satisfies_all_demands(self):
        demands = {"node-a": 6, "node-b": 12, "node-c": 2, "node-d": 14}
        alloc = max_min_fair(demands, total=40)
        self.assertEqual(alloc, demands)  # 总需求 34 <= 40，全部满足
        self.assertEqual(sum(alloc.values()), 34)
        for n, d in demands.items():
            self.assertLessEqual(alloc[n], d)

    def test_over_subscription_water_fills_without_starving(self):
        demands = {"node-a": 10, "node-b": 10, "node-c": 10}
        alloc = max_min_fair(demands, total=10)
        self.assertEqual(sum(alloc.values()), 10)  # 池被分完
        self.assertEqual(set(alloc.values()), {3, 4})  # 最大最小：4/3/3
        self.assertEqual(alloc, {"node-a": 4, "node-b": 3, "node-c": 3})  # 排序 tiebreak
        for n, d in demands.items():
            self.assertLessEqual(alloc[n], d)
        self.assertGreaterEqual(min(alloc.values()), 1)  # 没有节点被饿死

    def test_single_demand_capped_by_demand(self):
        self.assertEqual(max_min_fair({"node-a": 3}, total=40), {"node-a": 3})
        self.assertEqual(max_min_fair({"node-a": 100}, total=40), {"node-a": 40})

    def test_empty_demands(self):
        self.assertEqual(max_min_fair({}, total=40), {})


class ReservationPoolTest(unittest.TestCase):
    def test_greedy_lock_all_remaining_lets_first_node_exhaust_pool(self):
        pool = ReservationPool(total=40)
        locked = pool.lock_all_remaining("node-a", now=254)
        self.assertEqual(locked, 40)
        self.assertEqual(pool.free_unallocated(), 0)
        self.assertAlmostEqual(pool.peak_share("node-a"), 1.0)
        # 后续节点无额度可提交
        pool.log_blocked("node-b", demand=8, uuid="u-b1", name="db", now=309)
        self.assertFalse(pool.can_commit("node-b", 8))
        with self.assertRaises(ReservationError):
            pool.commit("node-b", 8, now=310)
        # 台账记录了锁定与阻塞事件
        etypes = [e.etype for e in pool.events]
        self.assertIn("lock_all_remaining", etypes)
        self.assertIn("blocked", etypes)

    def test_fair_allocation_then_commit(self):
        pool = ReservationPool(total=40)
        demands = {"node-a": 6, "node-b": 12, "node-c": 2, "node-d": 14}
        alloc = pool.allocate_fair(demands, now=292)
        self.assertEqual(alloc, demands)
        self.assertAlmostEqual(pool.peak_share("node-a"), 6 / 40)  # 15%
        for n, vcpu in demands.items():
            pool.commit(n, vcpu, now=300)
            self.assertEqual(pool.used[n], vcpu)
        self.assertEqual(pool.free_unallocated(), 40 - 34)
        self.assertEqual([e.etype for e in pool.events], ["allocate_fair"] + ["commit"] * 4)

    def test_commit_beyond_allocation_raises(self):
        pool = ReservationPool(total=40)
        pool.allocate_fair({"node-a": 2}, now=1)
        pool.commit("node-a", 2, now=2)
        with self.assertRaises(ReservationError):
            pool.commit("node-a", 1, now=3)

    def test_rebalance_releases_excess_and_keeps_used(self):
        pool = ReservationPool(total=40)
        pool.lock_all_remaining("node-a", now=254)   # a 独占 40
        pool.commit("node-a", 6, now=260)            # 已领养 6 vCPU
        pool.rebalance_to_demands(
            {"node-a": 6, "node-b": 12, "node-c": 2, "node-d": 14}, now=350)
        ledger = pool.snapshot_ledger()
        self.assertEqual(ledger["node-a"]["allocated"], 6)
        self.assertEqual(ledger["node-a"]["used"], 6)
        self.assertEqual(ledger["node-b"]["allocated"], 12)
        self.assertEqual(pool.free_unallocated(), 40 - 34)
        self.assertTrue(pool.can_commit("node-b", 12))


if __name__ == "__main__":
    unittest.main(verbosity=2)
