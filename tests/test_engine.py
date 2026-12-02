"""锁引擎规则单元测试（标准库 unittest，无第三方依赖）。

运行：python3 tests/test_engine.py
"""

import os
import sys
import threading
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.engine import (  # noqa: E402
    MAX_OPEN_TRANSACTIONS,
    EngineError,
    LockDrill,
    STATUS_ACTIVE,
    STATUS_WAITING,
    STATUS_COMMITTED,
    STATUS_ROLLED_BACK,
)


class EngineRulesTest(unittest.TestCase):
    def setUp(self):
        self.e = LockDrill()

    # -- 经典互锁与建议规则 -------------------------------------------------

    def test_classic_cycle_tie_picks_later_opened(self):
        self.e.load_classic_scenario()
        cycles = self.e.find_cycles()
        self.assertEqual(len(cycles), 1)
        c = cycles[0]
        self.assertEqual(c["nodes"], ["T1", "T2"])
        fp = {tuple(x) for x in c["fingerprint"]}
        self.assertEqual(fp, {("T1", "R2", "T2"), ("T2", "R1", "T1")})
        # 两笔都只改了 1 行 -> 同数选后开的 T2
        self.assertEqual(c["recommended"], "T2")
        self.assertIn("后开", c["recommend_reason"])

    def test_recommend_fewest_changed_rows(self):
        self.e.reset()
        t1 = self.e.open_transaction()
        t2 = self.e.open_transaction()
        # T1 改了两行（R1、R3），持有两把锁
        self.e.modify(t1.tx_id, "R1", 10)
        self.e.modify(t1.tx_id, "R3", 4)
        # T2 只改一行（R2）
        self.e.modify(t2.tx_id, "R2", 5)
        # 构造环：T1 等 R2（T2 持有），T2 等 R1（T1 持有）
        self.e.modify(t1.tx_id, "R2", -1)
        self.e.modify(t2.tx_id, "R1", -2)
        c = self.e.find_cycles()[0]
        self.assertEqual(c["recommended"], "T2")  # 1 行 < T1 的 2 行
        counts = {m["id"]: m["changed_rows"] for m in c["members"]}
        self.assertEqual(counts, {"T1": 2, "T2": 1})

    def test_three_cycle_recommendation(self):
        self.e.reset()
        ids = [self.e.open_transaction().tx_id for _ in range(3)]  # T1 T2 T3
        # 各自先锁一行并改动
        self.e.modify("T1", "R1", 1)
        self.e.modify("T2", "R2", 2)
        self.e.modify("T3", "R3", 3)
        # 环：T1 等 R2(T2)，T2 等 R3(T3)，T3 等 R1(T1)
        self.e.modify("T1", "R2", -1)
        self.e.modify("T2", "R3", -1)
        self.e.modify("T3", "R1", -1)
        cycles = self.e.find_cycles()
        self.assertEqual(len(cycles), 1)
        c = cycles[0]
        self.assertEqual(set(c["nodes"]), {"T1", "T2", "T3"})
        # 各改 1 行，并列 -> 最晚开启 T3
        self.assertEqual(c["recommended"], "T3")

    # -- FIFO ---------------------------------------------------------------

    def test_fifo_grant_order_after_holder_rollback(self):
        self.e.load_fifo_scenario()  # T1 持 R3；T2/T3/T4 依次排队
        snap = self.e.snapshot()
        r3 = next(r for r in snap["rows"] if r["row_id"] == "R3")
        self.assertEqual(r3["lock_owner"], "T1")
        self.assertEqual([q["tx_id"] for q in r3["queue"]], ["T2", "T3", "T4"])

        # T1 回滚 -> 队首 T2 按原顺序接手
        res = self.e.rollback("T1")
        self.assertEqual([g["tx_id"] for g in res["grants"]], ["T2"])
        snap = self.e.snapshot()
        r3 = next(r for r in snap["rows"] if r["row_id"] == "R3")
        self.assertEqual(r3["lock_owner"], "T2")
        self.assertEqual([q["tx_id"] for q in r3["queue"]], ["T3", "T4"])
        t2 = next(t for t in snap["transactions"] if t["id"] == "T2")
        self.assertEqual(t2["status"], STATUS_ACTIVE)
        self.assertEqual(t2["changes"][0]["private_value"], 201)  # 200 + 1

        # 再回滚 T2 -> T3 接手
        self.e.rollback("T2")
        r3 = next(r for r in self.e.snapshot()["rows"] if r["row_id"] == "R3")
        self.assertEqual(r3["lock_owner"], "T3")
        self.assertEqual([q["tx_id"] for q in r3["queue"]], ["T4"])

        # 再回滚 T3 -> T4 接手，队列清空
        self.e.rollback("T3")
        r3 = next(r for r in self.e.snapshot()["rows"] if r["row_id"] == "R3")
        self.assertEqual(r3["lock_owner"], "T4")
        self.assertEqual(r3["queue"], [])

    def test_fifo_multiple_waiters_same_row_holder_commit(self):
        self.e.reset()
        self.e.open_transaction()  # T1
        self.e.open_transaction()  # T2
        self.e.modify("T1", "R4", 10)
        self.e.modify("T2", "R4", 1)   # T2 排队
        self.e.open_transaction()      # T3
        self.e.modify("T3", "R4", 1)   # T3 排队
        self.e.commit("T1")            # 提交释放 -> T2 先接手
        r4 = next(r for r in self.e.snapshot()["rows"] if r["row_id"] == "R4")
        self.assertEqual(r4["lock_owner"], "T2")
        self.assertEqual([q["tx_id"] for q in r4["queue"]], ["T3"])
        # T1 的提交已把 +10 写入公共库存
        self.assertEqual(self.e.inventory["R4"], 60)  # 50 + 10

    # -- 等待事务约束 --------------------------------------------------------

    def test_waiting_tx_only_rollback(self):
        self.e.load_classic_scenario()
        with self.assertRaises(EngineError) as cm:
            self.e.modify("T1", "R3", 1)
        self.assertEqual(cm.exception.code, "tx_waiting")
        with self.assertRaises(EngineError) as cm:
            self.e.commit("T1")
        self.assertEqual(cm.exception.code, "tx_waiting")
        # 回滚是允许的
        res = self.e.rollback("T1")
        self.assertEqual(res["outcome"], "rolled_back")

    def test_max_four_open_transactions(self):
        self.e.reset()
        for _ in range(MAX_OPEN_TRANSACTIONS):
            self.e.open_transaction()
        with self.assertRaises(EngineError) as cm:
            self.e.open_transaction()
        self.assertEqual(cm.exception.code, "max_transactions")
        # 结束一笔后可以再开
        self.e.rollback("T1")
        t5 = self.e.open_transaction()
        self.assertEqual(t5.tx_id, "T5")  # 序号单调，不复用

    def test_closed_tx_cannot_operate(self):
        self.e.reset()
        self.e.open_transaction()
        self.e.modify("T1", "R1", 5)
        self.e.commit("T1")
        with self.assertRaises(EngineError):
            self.e.modify("T1", "R1", 1)
        with self.assertRaises(EngineError):
            self.e.rollback("T1")

    # -- 可见性与提交 / 回滚 -------------------------------------------------

    def test_private_changes_vs_committed_view(self):
        self.e.reset()
        self.e.open_transaction()
        self.e.modify("T1", "R1", 10)
        snap = self.e.snapshot()
        self.assertEqual(snap["inventory"]["R1"], 100)          # 公共仍是已提交值
        t1 = snap["transactions"][0]
        self.assertEqual(t1["changes"][0]["private_value"], 110)
        self.e.rollback("T1")
        self.assertEqual(self.e.inventory["R1"], 100)           # 回滚不动公共库存
        self.assertEqual(self.e.locks["R1"].owner, None)

    def test_commit_applies_all_rows_and_releases_locks(self):
        self.e.reset()
        self.e.open_transaction()
        self.e.modify("T1", "R1", 10)
        self.e.modify("T1", "R2", -5)
        self.e.commit("T1")
        self.assertEqual(self.e.inventory["R1"], 110)
        self.assertEqual(self.e.inventory["R2"], 75)
        self.assertIsNone(self.e.locks["R1"].owner)
        self.assertIsNone(self.e.locks["R2"].owner)
        self.assertEqual(self.e.txs["T1"].status, STATUS_COMMITTED)

    def test_rollback_undoes_all_changes_and_cancels_queue(self):
        self.e.load_classic_scenario()
        # T2 持有 R2 且有 +5 改动，同时在 R1 队列中等待；回滚 T2
        res = self.e.rollback("T2")
        self.assertEqual(res["discarded_changes"], [{"row_id": "R2", "delta": 5}])
        self.assertEqual(res["cancelled_wait"]["row_id"], "R1")
        # 公共库存不变
        self.assertEqual(self.e.inventory["R2"], 80)
        self.assertEqual(self.e.inventory["R1"], 100)
        # R2 释放后 T1 的请求接手
        self.assertEqual(self.e.locks["R2"].owner, "T1")
        # R1 队列中 T2 请求已移除；R1 仍由 T1 持有
        self.assertEqual(list(self.e.locks["R1"].queue), [])
        self.assertEqual(self.e.locks["R1"].owner, "T1")
        self.assertEqual(self.e.txs["T2"].status, STATUS_ROLLED_BACK)

    # -- 建议过期复核 --------------------------------------------------------

    def test_stale_confirm_rejected_and_state_preserved(self):
        self.e.load_classic_scenario()
        fp = self.e.find_cycles()[0]["fingerprint"]
        # 诊断之后、确认之前，环内 T1 被手动回滚 -> 环解除，T2 获得 R1 锁
        self.e.rollback("T1")
        t2_before = self.e.txs["T2"]
        self.assertEqual(t2_before.status, STATUS_ACTIVE)  # 排队的 R1 修改已授予
        changes_before = dict(t2_before.delta_by_row)     # R2 +5, R1 -3
        inv_before = dict(self.e.inventory)

        res = self.e.confirm_recommendation(fp, "T2")
        self.assertFalse(res["ok"])
        self.assertEqual(res["code"], "cycle_changed")
        # 关键：确认被拒不得回滚 T2，库存与锁保持
        self.assertEqual(self.e.txs["T2"].status, STATUS_ACTIVE)
        self.assertEqual(dict(self.e.txs["T2"].delta_by_row), changes_before)
        self.assertEqual(dict(self.e.inventory), inv_before)
        self.assertEqual(self.e.locks["R1"].owner, "T2")
        self.assertEqual(self.e.locks["R2"].owner, "T2")
        self.assertEqual(self.e.find_cycles(), [])

    def test_outside_cycle_change_does_not_invalidate_confirm(self):
        self.e.load_classic_scenario()
        fp = self.e.find_cycles()[0]["fingerprint"]
        # 环外新增 T3 并改 R3（自由行），不触碰环内边
        self.e.open_transaction()
        self.e.modify("T3", "R3", 7)
        self.assertEqual(len(self.e.find_cycles()), 1)  # 环仍在
        res = self.e.confirm_recommendation(fp, "T2")
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["rolled_back"], "T2")
        # T3 不受影响，仍持有 R3
        self.assertEqual(self.e.txs["T3"].status, STATUS_ACTIVE)
        self.assertEqual(self.e.locks["R3"].owner, "T3")

    def test_confirm_tampered_fingerprint_rejected(self):
        self.e.load_classic_scenario()
        fake = [["T1", "R1", "T2"], ["T2", "R2", "T1"]]  # 争用行被篡改
        res = self.e.confirm_recommendation(fake, "T2")
        self.assertFalse(res["ok"])
        self.assertEqual(res["code"], "cycle_changed")
        self.assertEqual(self.e.txs["T2"].status, STATUS_WAITING)  # 未执行回滚

    # -- 并发烟测 ------------------------------------------------------------

    def test_concurrent_modify_lock_integrity(self):
        self.e.reset()
        for _ in range(4):
            self.e.open_transaction()

        def worker(tx_id, row_id, delta):
            for _ in range(20):
                try:
                    self.e.modify(tx_id, row_id, delta)
                except EngineError:
                    pass

        threads = [
            threading.Thread(target=worker, args=("T1", "R1", 1)),
            threading.Thread(target=worker, args=("T2", "R1", 1)),
            threading.Thread(target=worker, args=("T3", "R2", -1)),
            threading.Thread(target=worker, args=("T4", "R2", -1)),
        ]
        for th in threads:
            th.start()
        for th in threads:
            th.join()
        snap = self.e.snapshot()
        # 不变量：每行锁要么空闲要么唯一持有；队列中请求不重复、不丢失归属
        for r in snap["rows"]:
            owners = {q["tx_id"] for q in r["queue"]}
            self.assertEqual(len(owners), len(r["queue"]))
            if r["lock_owner"]:
                self.assertNotIn(r["lock_owner"], owners)
        # 所有事务最终状态合法
        for t in snap["transactions"]:
            self.assertIn(t["status"], (STATUS_ACTIVE, STATUS_WAITING, STATUS_COMMITTED, STATUS_ROLLED_BACK))


if __name__ == "__main__":
    unittest.main(verbosity=2)
