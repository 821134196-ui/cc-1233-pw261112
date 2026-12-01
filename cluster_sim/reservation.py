"""全局恢复预留池。

预留池代表恢复窗口内控制面可用于重新登记/领养实例的全局预算（vCPU 当量）。
题目要求：**不能让先恢复的节点耗完全局预留**。本模块提供两种分配语义：

* :meth:`ReservationPool.lock_all_remaining` —— 朴素逐节点做法：节点一到就把
  池中剩余额度整批锁到自己名下（常见的“先占住再说”）。第一个节点会拿到 100%
  池份额，后续节点领养时无额度可用，只能阻塞、等待看门狗被动重平衡。
* :meth:`ReservationPool.allocate_fair` —— 全局核对后做法：先收集所有节点的真实
  需求，再按最大最小公平（water-filling）一次性分配，任何节点都不会超过自身需求，
  也不会有人被饿死。

台账同时记录 ``allocated``（预留）与 ``used``（领养提交），便于审计“峰值占用份额”。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .model import ReservationEvent


@dataclass
class ReservationPool:
    total: int
    allocated: dict[str, int] = field(default_factory=dict)  # node -> 预留额度
    used: dict[str, int] = field(default_factory=dict)       # node -> 已提交额度
    events: list[ReservationEvent] = field(default_factory=list)
    now: int = 0

    def _log(self, etype: str, node_id: str | None, amount: int, **detail) -> None:
        self.events.append(ReservationEvent(
            time=self.now, etype=etype, node_id=node_id, amount=amount, detail=detail,
        ))

    # ------------------------------------------------------------- snapshots
    def free_unallocated(self) -> int:
        return self.total - sum(self.allocated.values())

    def available_for_commit(self, node_id: str) -> int:
        """该节点当前可用于领养提交的额度（其预留中尚未使用的部分）。"""
        return self.allocated.get(node_id, 0) - self.used.get(node_id, 0)

    def peak_share(self, node_id: str) -> float:
        return self.allocated.get(node_id, 0) / self.total if self.total else 0.0

    def snapshot_ledger(self) -> dict[str, dict[str, int]]:
        return {
            n: {"allocated": self.allocated.get(n, 0), "used": self.used.get(n, 0)}
            for n in set(self.allocated) | set(self.used)
        }

    # ------------------------------------------------------------ naive mode
    def lock_all_remaining(self, node_id: str, now: int) -> int:
        """把当前所有未分配额度整批锁定给 ``node_id``（反模式，仅基线使用）。"""
        self.now = now
        amount = self.free_unallocated()
        self.allocated[node_id] = self.allocated.get(node_id, 0) + amount
        self._log("lock_all_remaining", node_id, amount,
                  allocated_after=dict(self.allocated))
        return amount

    def can_commit(self, node_id: str, demand: int) -> bool:
        return self.available_for_commit(node_id) >= demand

    def log_blocked(self, node_id: str, demand: int, uuid: str, name: str, now: int) -> None:
        self.now = now
        self._log("blocked", node_id, demand, uuid=uuid, name=name,
                  available=self.available_for_commit(node_id))

    def commit(self, node_id: str, demand: int, now: int) -> None:
        self.now = now
        if not self.can_commit(node_id, demand):
            raise ReservationError(
                f"节点 {node_id} 预留不足：需要 {demand}，可用 "
                f"{self.available_for_commit(node_id)}（台账 {self.snapshot_ledger()}）"
            )
        self.used[node_id] = self.used.get(node_id, 0) + demand
        self._log("commit", node_id, demand, used=self.used.get(node_id, 0))

    def rebalance_to_demands(self, demands: dict[str, int], now: int) -> None:
        """看门狗被动重平衡：按已知节点需求重排预留（释放超额锁定）。"""
        self.now = now
        before = self.snapshot_ledger()
        new_alloc: dict[str, int] = {}
        for node, demand in demands.items():
            new_alloc[node] = min(demand, self.total)
        # 保留已提交用量不超过新预留
        for node, used in self.used.items():
            new_alloc.setdefault(node, min(used, self.total))
            if new_alloc[node] < used:
                raise ReservationError("重平衡后额度不足以覆盖已提交领养")
        self.allocated = new_alloc
        self._log("rebalance", None, 0, before=before, after=self.snapshot_ledger(),
                  known_demands=dict(demands))

    # ------------------------------------------------------------- fair mode
    def allocate_fair(self, demands: dict[str, int], now: int) -> dict[str, int]:
        """最大最小公平分配：每节点不超过需求；总额足够时全部满足。

        超额订阅时按 water-filling 把池分完，保证最小需求节点先拿到、
        且没有节点被无条件饿死（整数额度 + 最大余数法）。
        """
        self.now = now
        alloc = max_min_fair(demands, self.total)
        self.allocated = dict(alloc)
        self.used = {n: 0 for n in alloc}
        self._log("allocate_fair", None, self.total, demands=dict(demands),
                  allocation=dict(alloc))
        return dict(alloc)


class ReservationError(RuntimeError):
    pass


def max_min_fair(demands: dict[str, int], total: int) -> dict[str, int]:
    """整数最大最小公平分配。

    算法：反复把“仍有未满足需求且当前分配最低”的节点加 1，直到池耗尽或全部满足；
    等价于 water-filling，且严格满足 ``alloc[n] <= demand[n]``。
    """
    alloc = {n: 0 for n in demands}
    remaining = total
    # 每轮给当前分配最少、且需求未满足的节点各加 1（轮转），实现 max-min
    while remaining > 0:
        candidates = [n for n, d in demands.items() if alloc[n] < d]
        if not candidates:
            break
        min_alloc = min(alloc[n] for n in candidates)
        tied = [n for n in candidates if alloc[n] == min_alloc]
        # 确定性轮转：按节点名排序后取第一个
        n = sorted(tied)[0]
        alloc[n] += 1
        remaining -= 1
    return alloc
