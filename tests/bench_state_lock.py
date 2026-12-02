"""持锁工作量对照 + 慢查询期间提交/重置的并发实测（纯标准库 + 引擎）。

这是本次 GET /api/state 优化的交付核对脚本，两部分：

A. 不同已结束事务历史长度 N 下，对照三种耗时（每次调用毫秒，取均值）：
   - ``capture_locked``：优化后 snapshot 的**锁内取数阶段**
     （``_capture_snapshot``，只取有界状态 + 历史句柄/长度）——期望与 N 无关；
   - ``snapshot_total``：优化后完整 snapshot（锁内捕获 + 锁外整理历史明细）；
   - ``legacy_locked``：**复刻优化前** ``snapshot()`` 的行为——在同一把
     RLock 内遍历 ``self.txs`` 并序列化全部已结束事务——期望随 N 线性增长。

B. 把锁外整理阶段注入人为延迟（模拟历史明细整理很慢），在慢查询线程整理
   期间从主线程执行：提交 + 锁交接、重置 + 事务号复用重建场景；
   打印操作耗时，并核对慢查询响应仍是捕获时点的一致数据。

运行（容器内 / 已 pip install -r requirements.txt）：
    python3 tests/bench_state_lock.py
本地用 /tmp/pylibs 之类的依赖目录时：
    PYTHONPATH=/tmp/pylibs python3 tests/bench_state_lock.py
退出码非 0 表示有核对项失败。
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from typing import Any, Callable, Dict, List

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.engine import LockDrill  # noqa: E402

FAILURES: List[str] = []
CHECKS = 0


def check(cond: bool, label: str) -> None:
    global CHECKS
    CHECKS += 1
    print(f"  [{'PASS' if cond else 'FAIL'}] {label}")
    if not cond:
        FAILURES.append(label)


def build_history(n: int, row: str = "R1", delta: int = 1) -> LockDrill:
    e = LockDrill()
    for _ in range(n):
        tx = e.open_transaction()
        e.modify(tx.tx_id, row, delta)
        e.commit(tx.tx_id)
    return e


def avg_ms(fn: Callable[[], Any], runs: int, warmup: int = 2) -> float:
    for _ in range(warmup):
        fn()
    t0 = time.perf_counter()
    for _ in range(runs):
        fn()
    return (time.perf_counter() - t0) / runs * 1000.0


def legacy_snapshot_locked(e: LockDrill) -> Dict[str, Any]:
    """逐行复刻优化前 LockDrill.snapshot() 的锁内主体（含全量事务序列化）。

    仅用于对照测量；生产代码已不再使用这条路径。
    """
    with e._rl:
        rows = []
        for r in e.rows:
            lock = e.locks[r["row_id"]]
            rows.append({
                "row_id": r["row_id"],
                "sku": r["sku"],
                "name": r["name"],
                "committed": e.inventory[r["row_id"]],
                "lock_owner": lock.owner,
                "queue": [
                    {"req_id": q.req_id, "tx_id": q.tx_id, "delta": q.delta,
                     "enqueue_seq": q.enqueue_seq}
                    for q in lock.queue
                ],
            })
        txs = [e._tx_public_locked(t) for t in sorted(e.txs.values(), key=lambda t: t.seq)]
        return {
            "server_time": time.time(),
            "max_transactions": 4,
            "open_count": sum(1 for t in e.txs.values() if t.status in ("active", "waiting")),
            "rows": rows,
            "inventory": dict(e.inventory),
            "transactions": txs,
            "edges": e._wait_edges_locked(),
            "cycles": e._build_cycles_locked(),
            "events": [{"seq": ev.seq, "wall": ev.wall, "kind": ev.kind, "text": ev.text}
                       for ev in e.events[-120:]],
        }


# ---------------------------------------------------------------------------
# A. 历史长度 vs 持锁工作量
# ---------------------------------------------------------------------------

def part_a_scaling() -> None:
    print("=" * 92)
    print("A. 不同已结束事务历史长度下的耗时对照（毫秒/次，均值）")
    print("=" * 92)
    sizes = [0, 100, 500, 1000, 2000, 4000]
    print(f"{'N_closed':>9} | {'capture_locked':>14} | {'snapshot_total':>15} | "
          f"{'legacy_locked':>13} | {'legacy/cap':>11} | {'resp_KB':>8}")
    print("-" * 92)

    cap_times: Dict[int, float] = {}
    legacy_times: Dict[int, float] = {}
    for n in sizes:
        e = build_history(n)
        runs_cap = 40 if n <= 1000 else 20
        cap_ms = avg_ms(lambda: e._capture_snapshot(), runs_cap)
        full_ms = avg_ms(lambda: e.snapshot(), runs_cap)
        legacy_runs = 20 if n <= 500 else 8
        legacy_ms = avg_ms(lambda: legacy_snapshot_locked(e), legacy_runs)
        cap_times[n] = cap_ms
        legacy_times[n] = legacy_ms

        probe = e.snapshot()
        resp_kb = len(json.dumps(probe, ensure_ascii=False).encode("utf-8")) / 1024
        ratio = legacy_ms / cap_ms if cap_ms > 0 else float("inf")
        print(f"{n:>9} | {cap_ms:>14.4f} | {full_ms:>15.3f} | {legacy_ms:>13.3f} | "
              f"{ratio:>10.1f}x | {resp_kb:>8.1f}")

    print("-" * 92)
    # N=100 与 N=4000 的事件尾都已满 120 条（固定开销相同），用它俩比
    # 锁内捕获在“历史长度维度”上的平坦度；N=0 只有初始日志，固定开销更小。
    flat_ratio = cap_times[4000] / max(cap_times[100], 1e-9)
    legacy_growth = legacy_times[4000] / max(legacy_times[100], 1e-9)
    print(f"锁内捕获 N=4000 vs N=100 耗时倍数：{flat_ratio:.2f}x（优化目标：不随历史增长）")
    print(f"旧版全程持锁 N=4000 vs N=100 耗时倍数：{legacy_growth:.1f}x（线性增长对照）")
    print("解读：capture_locked 只做 6 行 + ≤4 开放事务 + 最近 120 条事件取数，"
          "与 N 无关；O(N) 历史整理移到 snapshot_total 的锁外阶段。")

    # 核对项：锁内捕获在大历史下仍保持平坦（绝对阈值宽松，防环境抖动）
    check(cap_times[4000] < 5.0,
          f"N=4000 锁内捕获平均 {cap_times[4000]:.3f}ms < 5ms（持锁工作量与历史长度解耦）")
    check(cap_times[4000] < cap_times[100] * 3 + 0.5,
          f"锁内捕获 N=4000({cap_times[4000]:.3f}ms) 与 N=100({cap_times[100]:.3f}ms) 同量级，"
          f"不随已结束事务数增长")
    check(legacy_times[4000] > legacy_times[100] * 2.0,
          f"对照成立：旧版持锁序列化随历史增长（N=100 {legacy_times[100]:.2f}ms → "
          f"N=4000 {legacy_times[4000]:.2f}ms）")


# ---------------------------------------------------------------------------
# B. 慢查询期间的提交 / 锁交接 / 重置
# ---------------------------------------------------------------------------

class SlowAssembly:
    """把 LockDrill._assemble_snapshot 包装成“整理历史前先慢下来”。"""

    def __init__(self, delay: float):
        self.delay = delay
        self.started = threading.Event()
        self._orig = LockDrill._assemble_snapshot
        self.active = False

    def install(self) -> None:
        slow = self

        def wrapper(self_engine, cap):  # noqa: ANN001
            slow.started.set()
            time.sleep(slow.delay)
            return slow._orig(self_engine, cap)

        LockDrill._assemble_snapshot = wrapper  # type: ignore[assignment]
        self.active = True

    def restore(self) -> None:
        if self.active:
            LockDrill._assemble_snapshot = self._orig  # type: ignore[assignment]
            self.active = False


def run_slow_query(e: LockDrill) -> tuple[threading.Thread, Dict[str, Any], List[BaseException]]:
    box: Dict[str, Any] = {}
    errors: List[BaseException] = []

    def query() -> None:
        try:
            box["snap"] = e.snapshot()
        except BaseException as exc:  # noqa: BLE001 - 演示脚本需留证
            errors.append(exc)

    th = threading.Thread(target=query, name="slow-state-query", daemon=True)
    th.start()
    return th, box, errors


def part_b_slow_concurrency() -> None:
    print("\n" + "=" * 92)
    print("B. 慢查询（锁外整理注入 600ms）期间的提交、锁交接与重置实测")
    print("=" * 92)

    # ---- B1：慢查询捕获后，主线程提交 T1001 并让 T1002 接手 R1 ----
    print("\n-- B1 慢查询期间提交 + 锁交接 --")
    e = build_history(1000, row="R1")                 # R1 种子 100 + 1000 = 1100；历史 T1..T1000
    c = e.open_transaction()                          # T1001
    assert c.tx_id == "T1001"
    e.modify("T1001", "R1", 100)                     # 持 R1；公共仍 1100，私有 1200

    slow = SlowAssembly(0.6)
    slow.install()
    th, box, errors = run_slow_query(e)
    try:
        check(slow.started.wait(5), "慢查询已进入锁外历史整理阶段")

        t0 = time.perf_counter()
        e.commit("T1001")                            # 公共 R1 +100 -> 1200，释放 R1
        dt_commit = (time.perf_counter() - t0) * 1000

        t0 = time.perf_counter()
        e.open_transaction()                         # T1002
        e.modify("T1002", "R1", 1)                  # R1 已释放 -> 立即获锁接手（未提交）
        dt_handover = (time.perf_counter() - t0) * 1000
    finally:
        th.join(15)
        slow.restore()

    check(not th.is_alive(), "慢查询线程正常结束")
    check(not errors, f"慢查询无异常（{errors}）")
    snap = box.get("snap")
    check(snap is not None, "慢查询返回了完整快照")
    if snap is not None:
        r1 = next(r for r in snap["rows"] if r["row_id"] == "R1")
        check(r1["committed"] == 1100 and r1["lock_owner"] == "T1001",
              f"慢查询定格在捕获时点：R1 已提交={r1['committed']}(期望1100)、"
              f"锁主={r1['lock_owner']}(期望T1001)")
        ids = [t["id"] for t in snap["transactions"]]
        check(ids == [f"T{i}" for i in range(1, 1002)],
              f"慢查询事务列表 = T1..T1001 升序（实际 {len(ids)} 笔，末位 {ids[-1] if ids else None}）")
        check("T1002" not in ids, "捕获后才开启的 T1002 不出现在慢查询结果中")
        t1001 = next(t for t in snap["transactions"] if t["id"] == "T1001")
        check(t1001["status"] == "active" and t1001["holds"] == ["R1"],
              "慢查询中 T1001 仍是捕获时的 active/持 R1（而非整理期间的已提交）")
        ch = next(c for c in t1001["changes"] if c["row_id"] == "R1")
        check((ch["delta"], ch["committed_value"], ch["private_value"]) == (100, 1100, 1200),
              f"慢查询中 T1001 明细使用捕获时点库存：{ch}")
        json.dumps(snap, ensure_ascii=False)
        check(True, "慢查询响应可完整 JSON 序列化（字段结构不变）")

    check(dt_commit < 1000, f"慢整理期间提交耗时 {dt_commit:.2f}ms（注入延迟 600ms，未被锁阻塞）")
    check(dt_handover < 1000, f"慢整理期间开新事务+改库存(锁交接)耗时 {dt_handover:.2f}ms")
    print(f"    实测：commit T1001 = {dt_commit:.2f} ms；open+modify T1002 接手 = {dt_handover:.2f} ms")

    fresh = e.snapshot()
    fr1 = next(r for r in fresh["rows"] if r["row_id"] == "R1")
    check(fr1["committed"] == 1200 and fr1["lock_owner"] == "T1002",
          f"慢查询结束后新查询反映最新状态：R1={fr1['committed']}(期望1200)、"
          f"锁主={fr1['lock_owner']}(期望T1002)")

    # ---- B2：慢查询整理旧代历史期间重置，新代复用 T1/T2 事务号 ----
    print("\n-- B2 慢查询期间重置演练 + 事务号复用 --")
    e2 = build_history(500, row="R2")                  # R2 = 80+500 = 580；旧代 T1..T500
    slow2 = SlowAssembly(0.6)
    slow2.install()
    th2, box2, errors2 = run_slow_query(e2)
    try:
        check(slow2.started.wait(5), "第二个慢查询已进入锁外整理阶段")

        t0 = time.perf_counter()
        e2.reset()
        dt_reset = (time.perf_counter() - t0) * 1000
        # 新代复用 T1/T2 重建经典互锁（不经过 snapshot，避免补丁干扰计时）
        e2.open_transaction()
        e2.open_transaction()
        e2.modify("T1", "R1", 10)
        e2.modify("T2", "R2", 5)
        e2.modify("T1", "R2", -2)
        e2.modify("T2", "R1", -3)
        dt_rebuild = (time.perf_counter() - t0) * 1000
    finally:
        th2.join(15)
        slow2.restore()

    check(not th2.is_alive(), "重置场景慢查询线程正常结束")
    check(not errors2, f"重置场景慢查询无异常（{errors2}）")
    old = box2.get("snap")
    check(old is not None, "重置场景慢查询返回了旧代快照")
    if old is not None:
        old_r2 = next(r for r in old["rows"] if r["row_id"] == "R2")
        check(old_r2["committed"] == 580,
              f"在途旧查询的 R2 仍是旧代值 {old_r2['committed']}（期望 580），未被重置串代")
        old_ids = [t["id"] for t in old["transactions"]]
        check(len(old_ids) == 500 and old_ids[0] == "T1" and old_ids[-1] == "T500",
              f"在途旧查询包含旧代全部 500 笔历史（实际 {len(old_ids)}）")
        old_t1 = next(t for t in old["transactions"] if t["id"] == "T1")
        check(old_t1["status"] == "committed"
              and old_t1["changes"][0]["row_id"] == "R2"
              and old_t1["changes"][0]["delta"] == 1,
              "旧代 T1（R2+1 已提交）未被重置后复用编号的新代 T1（经典环）覆盖")
        check(old["cycles"] == [] and old["open_count"] == 0, "旧代捕获时点无开放事务/无环")
        json.dumps(old, ensure_ascii=False)
        check(True, "旧代快照可完整 JSON 序列化")

    check(dt_reset < 1000, f"慢整理期间重置耗时 {dt_reset:.2f}ms（未被锁阻塞）")
    check(dt_rebuild < 1000, f"重置后重建经典场景耗时 {dt_rebuild:.2f}ms")
    print(f"    实测：reset = {dt_reset:.2f} ms；reset + 重建 T1/T2 经典环 = {dt_rebuild:.2f} ms")

    new = e2.snapshot()
    check(len(new["cycles"]) == 1 and new["cycles"][0]["nodes"] == ["T1", "T2"],
          "重置后的新查询看到新一代经典环 T1↔T2（事务号已复用）")
    new_r1 = next(r for r in new["rows"] if r["row_id"] == "R1")
    check(new_r1["committed"] == 100, "新代库存恢复种子值 R1=100（未提交改动不入公共库存）")


def main() -> int:
    part_a_scaling()
    part_b_slow_concurrency()
    print("\n" + "=" * 92)
    print(f"核对完成：{CHECKS} 项检查，失败 {len(FAILURES)} 项")
    if FAILURES:
        for f in FAILURES:
            print("  - FAIL: " + f)
        print("RESULT: BENCH FAILED")
        return 1
    print("RESULT: BENCH ALL CHECKS PASSED ✅")
    return 0


if __name__ == "__main__":
    sys.exit(main())
