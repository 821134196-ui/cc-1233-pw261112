"""事件回放脚本测试：确定性、时间序、碰撞对、新鲜回放隔离。"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from cluster_sim.trace import (
    T_RECOVERY_START, U_B2, U_C1, U_C2, U_E1, build_trace,
)


class TraceTest(unittest.TestCase):
    def test_build_is_deterministic(self):
        t1 = build_trace(20261202)
        t2 = build_trace(20261202)
        self.assertEqual(t1.events, t2.events)
        self.assertEqual([(e.t, e.seq, e.etype) for e in t1.events],
                         [(e.t, e.seq, e.etype) for e in t2.events])
        self.assertEqual(t1.collision_name_pairs(), t2.collision_name_pairs())

    def test_seed_is_recorded_but_script_is_fixed(self):
        a = build_trace(1)
        b = build_trace(999)
        self.assertEqual(a.seed, 1)
        self.assertEqual(b.seed, 999)
        self.assertEqual(a.events, b.events)  # 场景为确定性脚本，seed 仅标识

    def test_events_sorted_by_time_and_seq(self):
        tr = build_trace()
        keys = [(e.t, e.seq) for e in tr.events]
        self.assertEqual(keys, sorted(keys))
        # 同一时刻 seq 唯一
        self.assertEqual(len(keys), len(set(keys)))

    def test_collision_pairs_are_the_two_required_name_clashes(self):
        pairs = build_trace().collision_name_pairs()
        self.assertEqual(set(pairs), {"web", "cache"})
        self.assertIn(U_B2, pairs["web"])
        self.assertIn("00000000-0000-4000-8000-0000000000a1", pairs["web"])
        self.assertEqual(set(pairs["cache"]), {U_C1, U_C2})

    def test_expected_live_uuids_reflect_post_backup_and_deletion(self):
        tr = build_trace()
        at_200 = tr.expected_live_uuids_at(T_RECOVERY_START)
        # 备份后新建的 B2/C2 仍在运行；备份中的 C1 已于 t=170 删除
        self.assertIn(U_B2, at_200)
        self.assertIn(U_C2, at_200)
        self.assertIn(U_E1, at_200)  # node-e 的 E1 真实存在（应随节点隔离）
        self.assertNotIn(U_C1, at_200)
        # 删除发生前 C1 还活着
        self.assertIn(U_C1, tr.expected_live_uuids_at(169))

    def test_fresh_replays_are_independent_worlds(self):
        tr = build_trace()
        r1 = tr.fresh_replay()
        r2 = tr.fresh_replay()
        r1.advance_to(250)
        r2.advance_to(250)
        # 在 r1 上执行一次删除，不应影响 r2 的世界
        call = r1.request_disk_delete("vol-orphan-o", "mutator")
        self.assertTrue(call.accepted_by_storage)
        self.assertNotIn("vol-orphan-o", {d.disk_id for d in r1.list_disks()})
        self.assertIn("vol-orphan-o", {d.disk_id for d in r2.list_disks()})
        # 两个回放的事件游标互不影响
        self.assertEqual(r1._cursor, r2._cursor)  # 都推进到 250
        r1.advance_to(400)
        self.assertGreater(r1._cursor, r2._cursor)

    def test_trace_contains_late_receipt_inbox_events(self):
        tr = build_trace()
        acks = [e for e in tr.events if e.etype == "disk_delete_ack"]
        self.assertEqual(len(acks), 2)
        self.assertTrue(all(e.kind == "inbox" for e in acks))
        self.assertEqual(sorted(e.t for e in acks), [300, 330])


if __name__ == "__main__":
    unittest.main(verbosity=2)
