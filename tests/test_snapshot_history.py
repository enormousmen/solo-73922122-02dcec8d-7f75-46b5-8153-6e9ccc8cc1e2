"""GET /api/state 快照优化的回归与时点一致性测试（标准库 unittest）。

背景：演练长时间运行后 ``self.txs`` 中会积累越来越多已结束事务；旧版
``snapshot()`` 全程持有引擎 RLock 并在锁内序列化全部事务，导致 1.2s 轮询
的持锁工作量随历史长度线性增长，阻塞其他网页的修改 / 提交 / 回滚 / 重置。

优化后 snapshot 分为：
  1. 锁内 ``_capture_snapshot()``：只取有界状态（6 行、≤4 笔开放事务、
     有界队列/事件尾、等待环）以及已结束历史列表的 O(1) 句柄与长度；
  2. 锁外 ``_assemble_snapshot()``：遍历全部已结束事务整理历史明细。

本文件验证：
- 响应字段集合与旧版完全一致（顶层 / 事务 / 行 / 队列项 / 边 / 环 / 事件）；
- 已结束事务全量返回且 ``transactions`` 仍按开启序号升序（含乱序关闭）；
- 锁内捕获不遍历历史（结构保证 + 规模冒烟）；
- 慢整理期间并发提交 + 锁交接：慢查询返回捕获时点的数据，不含之后的状态；
- 慢整理期间重置 + 事务号复用：在途旧查询仍返回旧代一致数据，新查询返回新代；
- 轮询与变更并发时快照内部不变量始终成立。

运行：``python3 tests/test_snapshot_history.py``
"""

import json
import os
import sys
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.engine import EngineError, LockDrill  # noqa: E402


TOP_KEYS = {
    "server_time", "max_transactions", "open_count", "rows", "inventory",
    "transactions", "edges", "cycles", "events",
}
TX_KEYS = {
    "id", "seq", "opened_wall", "status", "holds", "changes", "changed_rows",
    "change_steps", "pending", "closed_wall", "close_reason",
}
ROW_KEYS = {"row_id", "sku", "name", "committed", "lock_owner", "queue"}
QUEUE_KEYS = {"req_id", "tx_id", "delta", "enqueue_seq"}
EDGE_KEYS = {"waiter", "row", "holder", "req_id", "enqueue_seq"}
CYCLE_KEYS = {"id", "nodes", "edges", "fingerprint", "members",
              "recommended", "recommend_reason"}
EVENT_KEYS = {"seq", "wall", "kind", "text"}


def build_history(engine: LockDrill, n: int, row: str = "R1", delta: int = 1) -> None:
    """顺序开事务 -> 改同一行 -> 提交，制造 n 笔已结束历史。"""
    for _ in range(n):
        tx = engine.open_transaction()
        engine.modify(tx.tx_id, row, delta)
        engine.commit(tx.tx_id)


class SnapshotContractTest(unittest.TestCase):
    def setUp(self):
        self.e = LockDrill()

    def test_response_fields_unchanged_for_classic_scene(self):
        self.e.load_classic_scenario()
        snap = self.e.snapshot()

        self.assertEqual(set(snap.keys()), TOP_KEYS)
        self.assertEqual(snap["max_transactions"], 4)
        self.assertIsInstance(snap["server_time"], float)

        self.assertEqual(len(snap["rows"]), 6)
        for row in snap["rows"]:
            self.assertEqual(set(row.keys()), ROW_KEYS)
            for q in row["queue"]:
                self.assertEqual(set(q.keys()), QUEUE_KEYS)

        self.assertEqual(len(snap["transactions"]), 2)
        for tx in snap["transactions"]:
            self.assertEqual(set(tx.keys()), TX_KEYS)

        self.assertEqual(len(snap["edges"]), 2)
        for edge in snap["edges"]:
            self.assertEqual(set(edge.keys()), EDGE_KEYS)

        self.assertEqual(len(snap["cycles"]), 1)
        cycle = snap["cycles"][0]
        self.assertEqual(set(cycle.keys()), CYCLE_KEYS)
        self.assertEqual(len(cycle["fingerprint"]), 2)
        for member in cycle["members"]:
            self.assertEqual(set(member.keys()), TX_KEYS)

        self.assertTrue(snap["events"])
        for ev in snap["events"]:
            self.assertEqual(set(ev.keys()), EVENT_KEYS)

        # 经典开场的关键展示值不变
        r1 = next(r for r in snap["rows"] if r["row_id"] == "R1")
        r2 = next(r for r in snap["rows"] if r["row_id"] == "R2")
        self.assertEqual(r1["committed"], 100)
        self.assertEqual(r1["lock_owner"], "T1")
        self.assertEqual([q["tx_id"] for q in r1["queue"]], ["T2"])
        self.assertEqual(r2["committed"], 80)
        self.assertEqual(r2["lock_owner"], "T2")
        self.assertEqual([q["tx_id"] for q in r2["queue"]], ["T1"])

    def test_closed_history_returned_in_seq_order_even_when_closed_out_of_order(self):
        self.e.reset()
        self.e.open_transaction()  # T1
        self.e.open_transaction()  # T2
        self.e.open_transaction()  # T3
        # 关闭顺序与开启顺序不同：T2 先回滚，T1 再提交，T3 最后回滚
        self.e.rollback("T2")
        self.e.commit("T1")
        self.e.rollback("T3")

        snap = self.e.snapshot()
        self.assertEqual([t["id"] for t in snap["transactions"]], ["T1", "T2", "T3"])
        by_id = {t["id"]: t for t in snap["transactions"]}
        self.assertEqual(by_id["T1"]["status"], "committed")
        self.assertEqual(by_id["T2"]["status"], "rolled_back")
        self.assertEqual(by_id["T3"]["status"], "rolled_back")
        # 已结束事务的展示字段完整（前端“已结束”列表依赖 closed_wall/changes）；
        # 这三笔都未做过修改，changes 应为空、changed_rows 为 0
        self.assertIsNotNone(by_id["T1"]["closed_wall"])
        self.assertEqual(by_id["T1"]["changes"], [])
        self.assertEqual(by_id["T1"]["changed_rows"], 0)
        self.assertIsNotNone(by_id["T2"]["closed_wall"])

        # 大批量顺序历史：数量与升序都保持
        self.e.reset()
        n = 120
        build_history(self.e, n)
        snap = self.e.snapshot()
        self.assertEqual(len(snap["transactions"]), n)
        self.assertEqual([t["seq"] for t in snap["transactions"]], list(range(1, n + 1)))
        self.assertEqual([t["id"] for t in snap["transactions"]], [f"T{i}" for i in range(1, n + 1)])
        self.assertEqual(snap["open_count"], 0)

    def test_locked_capture_only_holds_history_handle(self):
        build_history(self.e, 1000)
        cap = self.e._capture_snapshot()
        # 锁内阶段只拿到列表句柄 + 长度，不产生历史明细副本
        self.assertEqual(cap.closed_count, 1000)
        self.assertIs(cap.closed_list, self.e._closed)
        self.assertEqual(cap.live_records, [])
        self.assertFalse(hasattr(cap, "closed_records"))

        # 规模冒烟：N=2000 时锁内捕获仍是亚毫秒~毫秒级（宽松上界，防 O(N) 回退）
        big = LockDrill()
        build_history(big, 2000)
        big._capture_snapshot()  # warmup
        samples = []
        for _ in range(30):
            t0 = time.perf_counter()
            big._capture_snapshot()
            samples.append((time.perf_counter() - t0) * 1000)
        median = sorted(samples)[len(samples) // 2]
        self.assertLess(median, 20.0, f"锁内捕获中位耗时 {median:.3f}ms 异常，疑似重新遍历历史")


class SlowQueryConcurrencyTest(unittest.TestCase):
    """把锁外整理阶段人为放慢，验证“慢查询期间其他操作照常且快照时点一致”。"""

    def _patch_slow_assembly(self, delay: float, started: threading.Event):
        orig = LockDrill._assemble_snapshot

        def slow_assemble(self, cap):  # noqa: ANN001
            started.set()
            time.sleep(delay)
            return orig(self, cap)

        LockDrill._assemble_snapshot = slow_assemble
        return orig

    def test_commit_and_lock_handover_during_slow_history_assembly(self):
        e = LockDrill()
        build_history(e, 300, row="R1")          # R1 已提交 100 + 300 = 400
        c = e.open_transaction()                 # T301
        self.assertEqual(c.tx_id, "T301")
        e.modify("T301", "R1", 100)             # T301 持 R1；公共仍 400，私有 500

        started = threading.Event()
        orig = self._patch_slow_assembly(0.4, started)
        box: dict = {}
        errors: list = []

        def query():
            try:
                box["snap"] = e.snapshot()
            except Exception as exc:  # pragma: no cover - 失败路径留证
                errors.append(exc)

        th = threading.Thread(target=query, name="slow-state-query")
        th.start()
        try:
            self.assertTrue(started.wait(5), "慢查询未进入锁外整理阶段")

            # 整理历史期间：别的网页提交 T301（库存 +100、放锁）
            t0 = time.perf_counter()
            e.commit("T301")
            dt_commit = (time.perf_counter() - t0) * 1000

            # 随后新事务 T302 接手 R1（锁交接发生在慢查询捕获之后）
            t0 = time.perf_counter()
            e.open_transaction()
            e.modify("T302", "R1", 1)
            dt_handover = (time.perf_counter() - t0) * 1000
        finally:
            th.join(10)
            LockDrill._assemble_snapshot = orig

        self.assertFalse(th.is_alive(), "慢查询线程未结束")
        self.assertEqual(errors, [], f"慢查询抛错：{errors}")
        snap = box["snap"]

        # —— 慢查询返回的必须是捕获时点（T301 持锁、R1=400）的数据 ——
        r1 = next(r for r in snap["rows"] if r["row_id"] == "R1")
        self.assertEqual(r1["committed"], 400)
        self.assertEqual(r1["lock_owner"], "T301")
        self.assertEqual(snap["inventory"]["R1"], 400)

        ids = [t["id"] for t in snap["transactions"]]
        self.assertEqual(ids, [f"T{i}" for i in range(1, 302)])  # T1..T300 历史 + T301
        self.assertNotIn("T302", ids)                            # 捕获后才开启

        t301 = next(t for t in snap["transactions"] if t["id"] == "T301")
        self.assertEqual(t301["status"], "active")               # 捕获时它尚未提交
        self.assertEqual(t301["holds"], ["R1"])
        ch = next(c for c in t301["changes"] if c["row_id"] == "R1")
        self.assertEqual((ch["delta"], ch["committed_value"], ch["private_value"]),
                         (100, 400, 500))

        # 整份响应仍是合法 JSON（锁外拼装出的纯数据）
        json.dumps(snap, ensure_ascii=False)

        # 关键性能语义：锁外整理不占引擎锁，并发操作应毫秒级完成
        self.assertLess(dt_commit, 1000, f"提交被慢查询阻塞 {dt_commit:.1f}ms")
        self.assertLess(dt_handover, 1000, f"锁交接被慢查询阻塞 {dt_handover:.1f}ms")
        print(f"\n[slow-commit] commit={dt_commit:.1f}ms handover(open+modify)={dt_handover:.1f}ms "
              f"(慢整理注入 400ms)")

        # —— 慢查询结束后的新查询反映提交 + 交接后的最新状态 ——
        fresh = e.snapshot()
        fr1 = next(r for r in fresh["rows"] if r["row_id"] == "R1")
        self.assertEqual(fr1["committed"], 500)
        self.assertEqual(fr1["lock_owner"], "T302")
        status_by_id = {t["id"]: t["status"] for t in fresh["transactions"]}
        self.assertEqual(status_by_id["T301"], "committed")
        self.assertEqual(status_by_id["T302"], "active")

    def test_reset_and_tx_id_reuse_during_slow_assembly_keeps_old_generation_coherent(self):
        e = LockDrill()
        build_history(e, 200, row="R2", delta=1)          # R2: 80 + 200 = 280

        started = threading.Event()
        orig = self._patch_slow_assembly(0.4, started)
        box: dict = {}
        errors: list = []

        def query():
            try:
                box["snap"] = e.snapshot()
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

        th = threading.Thread(target=query, name="slow-state-query-reset")
        th.start()
        try:
            self.assertTrue(started.wait(5))

            # 慢查询整理旧代历史期间，另一个网页重置演练
            t0 = time.perf_counter()
            e.reset()
            dt_reset = (time.perf_counter() - t0) * 1000

            # 重置后事务号从 T1 重新计数：直接走生命周期方法重建经典互锁
            # （这些方法本身不触发 snapshot，避免把注入延迟算进操作耗时）
            e.open_transaction()  # 新代 T1
            e.open_transaction()  # 新代 T2
            e.modify("T1", "R1", 10)
            e.modify("T2", "R2", 5)
            e.modify("T1", "R2", -2)
            e.modify("T2", "R1", -3)
            dt_rebuild = (time.perf_counter() - t0) * 1000
        finally:
            th.join(10)
            LockDrill._assemble_snapshot = orig

        self.assertFalse(th.is_alive(), "慢查询线程未结束")
        self.assertEqual(errors, [], f"慢查询抛错：{errors}")
        old = box["snap"]

        # —— 在途旧查询必须完整返回旧代（重置前）时点的数据 ——
        old_r2 = next(r for r in old["rows"] if r["row_id"] == "R2")
        self.assertEqual(old_r2["committed"], 280)
        self.assertEqual(old["open_count"], 0)
        self.assertEqual(old["cycles"], [])

        old_ids = [t["id"] for t in old["transactions"]]
        self.assertEqual(len(old_ids), 200)
        self.assertEqual(old_ids[:3], ["T1", "T2", "T3"])
        self.assertEqual(old_ids[-1], "T200")
        # 旧代 T1 是一笔已提交的 R2 +1 历史；绝不能被新代经典场景的 T1 覆盖
        old_t1 = next(t for t in old["transactions"] if t["id"] == "T1")
        self.assertEqual(old_t1["status"], "committed")
        self.assertEqual(old_t1["changes"][0]["row_id"], "R2")
        self.assertEqual(old_t1["changes"][0]["delta"], 1)
        self.assertTrue(any(ev["kind"] == "commit" for ev in old["events"]))
        json.dumps(old, ensure_ascii=False)

        self.assertLess(dt_reset, 1000, f"重置被慢查询阻塞 {dt_reset:.1f}ms")
        self.assertLess(dt_rebuild, 1000, f"重置后重建场景被阻塞 {dt_rebuild:.1f}ms")
        print(f"\n[slow-reset] reset={dt_reset:.1f}ms reset+rebuild-classic={dt_rebuild:.1f}ms "
              f"(慢整理注入 400ms)")

        # —— 之后的新查询看到新代：种子库存 + 复用 T1/T2 的经典环 ——
        new = e.snapshot()
        self.assertEqual(len(new["cycles"]), 1)
        self.assertEqual(new["cycles"][0]["nodes"], ["T1", "T2"])
        new_r1 = next(r for r in new["rows"] if r["row_id"] == "R1")
        self.assertEqual(new_r1["committed"], 100)
        new_t1 = next(t for t in new["transactions"] if t["id"] == "T1")
        self.assertEqual(new_t1["status"], "waiting")  # 经典结局：T1 等 R2
        self.assertEqual(set(new_t1["holds"]), {"R1"})
        self.assertEqual(new_t1["pending"]["row_id"], "R2")
        self.assertTrue(any("演练环境已重置" in ev["text"] for ev in new["events"]))


class ConcurrentPollTest(unittest.TestCase):
    def test_polls_while_mutations_keep_snapshot_invariants(self):
        e = LockDrill()
        e.reset()
        for _ in range(4):
            e.open_transaction()  # T1..T4

        errors: list = []
        stop = threading.Event()

        def poller():
            try:
                while not stop.is_set():
                    s = e.snapshot()
                    for r in s["rows"]:
                        qids = [q["tx_id"] for q in r["queue"]]
                        if len(qids) != len(set(qids)):
                            errors.append(f"队列请求 tx 重复: {r['row_id']} {qids}")
                        if r["lock_owner"] and r["lock_owner"] in qids:
                            errors.append(f"持锁者同时在队列: {r['row_id']} {r['lock_owner']}")
                    open_ids = {t["id"] for t in s["transactions"]
                                if t["status"] in ("active", "waiting")}
                    self_claim = {t["id"] for t in s["transactions"]}
                    if not open_ids <= self_claim:
                        errors.append("开放事务不在 transactions 中")
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

        def worker(tx_id: str, row_id: str):
            for _ in range(40):
                try:
                    e.modify(tx_id, row_id, 1)
                except EngineError:
                    pass

        pollers = [threading.Thread(target=poller, name=f"poll-{i}") for i in range(3)]
        workers = [
            threading.Thread(target=worker, args=("T1", "R1")),
            threading.Thread(target=worker, args=("T2", "R2")),
            threading.Thread(target=worker, args=("T3", "R3")),
            threading.Thread(target=worker, args=("T4", "R4")),
        ]
        for th in pollers + workers:
            th.start()
        time.sleep(1.5)
        stop.set()
        for th in pollers + workers:
            th.join(10)

        self.assertEqual(errors, [], f"并发快照不变量被破坏：{errors[:5]}")
        snap = e.snapshot()
        for r in snap["rows"]:
            owners = {q["tx_id"] for q in r["queue"]}
            self.assertEqual(len(owners), len(r["queue"]))
            if r["lock_owner"]:
                self.assertNotIn(r["lock_owner"], owners)


if __name__ == "__main__":
    unittest.main(verbosity=2)
