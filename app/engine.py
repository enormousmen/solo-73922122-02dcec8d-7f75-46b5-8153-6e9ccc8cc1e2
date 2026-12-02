"""库存行锁演练引擎。

这是一个线程安全的内存数据库行锁模型，用于在 Flask 页面上演练
“两笔事务各锁一行、互相等待”的经典死锁场景。它精确实现题目约定的语义：

1. 每行库存一把排他写锁（X lock），同一行同一时刻只有一个持锁事务；
2. 写锁持有到事务结束（提交 / 回滚）才释放；
3. 同一行的锁请求按请求顺序（FIFO）授锁；
4. 等待锁的事务只能回滚（它的修改请求挂在该行的等待队列里）；
5. 每个事务能看到自己的未提交改动；公共库存只展示已提交值；
6. 按“等待者 -> 持锁者”的关系构造等待图（wait-for graph）并找环；
7. 建议回滚环内“改动行数”最少的事务，行数相同选开启更晚（序号更大）的；
8. 确认建议时重新核对环内等待关系指纹；变化则拒绝执行并保留库存与锁；
9. 回滚撤销该事务全部改动、释放全部锁，再让等待者按原顺序接手。

引擎不依赖任何第三方库，Flask 路由与测试脚本都通过 :class:`LockDrill`
的方法操作它。
"""

from __future__ import annotations

import itertools
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Deque, Dict, List, Optional, Tuple

# ---------------------------------------------------------------------------
# 常量与初始数据
# ---------------------------------------------------------------------------

MAX_OPEN_TRANSACTIONS = 4

# 初始公共库存（已提交值）。行号稳定，便于页面与脚本引用。
SEED_ROWS: List[Dict[str, str]] = [
    {"row_id": "R1", "sku": "SKU-1001", "name": "无线鼠标", "stock": "100"},
    {"row_id": "R2", "sku": "SKU-1002", "name": "机械键盘", "stock": "80"},
    {"row_id": "R3", "sku": "SKU-1003", "name": "USB-C 数据线", "stock": "200"},
    {"row_id": "R4", "sku": "SKU-1004", "name": "笔记本支架", "stock": "50"},
    {"row_id": "R5", "sku": "SKU-1005", "name": "降噪耳机", "stock": "30"},
    {"row_id": "R6", "sku": "SKU-1006", "name": "4K 显示器", "stock": "20"},
]

STATUS_ACTIVE = "active"        # 进行中，未在等锁，可继续改 / 提交 / 回滚
STATUS_WAITING = "waiting"      # 修改请求在某行队列中等待，只能回滚
STATUS_COMMITTED = "committed"
STATUS_ROLLED_BACK = "rolled_back"

OPEN_STATUSES = (STATUS_ACTIVE, STATUS_WAITING)
CLOSED_STATUSES = (STATUS_COMMITTED, STATUS_ROLLED_BACK)


class EngineError(Exception):
    """业务规则错误；``code`` 会映射为 API 错误码。"""

    def __init__(self, code: str, message: str, http_status: int = 400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.http_status = http_status


# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------

@dataclass
class PendingRequest:
    """一行锁队列中的一个等待请求（对应一条被阻塞的 UPDATE）。"""

    req_id: int
    tx_id: str
    row_id: str
    delta: int
    enqueue_seq: int          # 全局入队序号，决定 FIFO 顺序
    enqueued_at: float


@dataclass
class RowLock:
    row_id: str
    owner: Optional[str] = None          # 持锁事务 id（排他写锁）
    queue: Deque[PendingRequest] = field(default_factory=deque)


@dataclass
class Transaction:
    tx_id: str
    seq: int                              # 开启序号，单调递增；同数比较“后开的”
    opened_wall: str                      # 展示用墙上时间
    opened_mono: float                    # 排序用单调时钟
    status: str = STATUS_ACTIVE
    holds: set = field(default_factory=set)          # 持有的行锁 row_id 集合
    delta_by_row: Dict[str, int] = field(default_factory=dict)  # 本行累计改动量
    touched_rows: set = field(default_factory=set)  # 已成功改动过的行（改动行数）
    change_steps: int = 0                           # 成功的修改步数
    pending: Optional[Dict[str, Any]] = None        # 当前等待请求摘要
    closed_wall: Optional[str] = None
    close_reason: Optional[str] = None


@dataclass
class Event:
    seq: int
    wall: str
    kind: str           # info / open / lock / wait / grant / commit / rollback / cycle / warn / ok
    text: str


@dataclass
class SnapshotCapture:
    """一次 ``/api/state`` 取数时点在锁内固化的视图。

    设计要点：

    - ``rows`` / ``live_records`` / ``edges`` / ``cycles`` / ``events`` 都是锁内
      新建的纯数据（dict/list），与引擎内部可变结构脱钩，锁外整理时不受并发
      操作影响；
    - ``inventory_view`` 是 6 行库存的整数副本，供锁外序列化已结束事务的
      「已提交值 / 本事务视图」时使用，保证与库存表同一时点；
    - ``closed_list`` 是本代（两次 reset 之间）追加式已结束事务列表的**对象
      引用**，``closed_count`` 是取数时长度。锁内只做 ``len()``（O(1)），
      不遍历历史；锁外只读取前 ``closed_count`` 个槽位——既有槽位引用的
      事务关闭后不再变更，而 reset 只会把引擎的 ``self._closed`` 换成新列表，
      旧捕获仍持有旧列表，因此重置后事务号复用也不会串代。
    """

    server_time: float
    open_count: int
    inventory_view: Dict[str, int]
    row_meta: Dict[str, Dict[str, str]]
    rows: List[Dict[str, Any]]
    live_records: List[Dict[str, Any]]
    closed_list: List["Transaction"]
    closed_count: int
    edges: List[Dict[str, Any]]
    cycles: List[Dict[str, Any]]
    events: List[Dict[str, Any]]


# ---------------------------------------------------------------------------
# 引擎
# ---------------------------------------------------------------------------

class LockDrill:
    def __init__(self) -> None:
        self._rl = threading.RLock()
        self._tx_seq = itertools.count(1)
        self._req_seq = itertools.count(1)
        self._event_seq = itertools.count(1)
        # 开放事务索引（active/waiting，至多 MAX_OPEN_TRANSACTIONS 笔）：
        # 状态轮询的锁内取数只遍历它，工作量与已结束事务数量无关。
        self._live: Dict[str, Transaction] = {}
        # 本代已结束事务的追加式列表（提交/回滚时追加，reset 时整体换新）。
        self._closed: List[Transaction] = []
        self.reset(initial=True)

    # -- 基础工具 -----------------------------------------------------------

    @staticmethod
    def _now_wall() -> str:
        return time.strftime("%H:%M:%S")

    def _log(self, kind: str, text: str) -> Event:
        ev = Event(seq=next(self._event_seq), wall=self._now_wall(), kind=kind, text=text)
        self.events.append(ev)
        if len(self.events) > 300:
            del self.events[: len(self.events) - 300]
        return ev

    def reset(self, initial: bool = False) -> None:
        """恢复初始库存并清空所有事务 / 锁 / 队列 / 日志。"""
        with self._rl:
            self.rows: List[Dict[str, str]] = [dict(r) for r in SEED_ROWS]
            self.row_meta: Dict[str, Dict[str, str]] = {r["row_id"]: r for r in self.rows}
            self.inventory: Dict[str, int] = {r["row_id"]: int(r["stock"]) for r in self.rows}
            self.locks: Dict[str, RowLock] = {r["row_id"]: RowLock(row_id=r["row_id"]) for r in self.rows}
            self.txs: Dict[str, Transaction] = {}
            # 整体替换历史索引：仍被在途慢查询捕获持有的旧列表不受影响，
            # 新查询从空的新一代开始（事务号也从 T1 重新计数）。
            self._live = {}
            self._closed = []
            self.events: List[Event] = []
            self._tx_seq = itertools.count(1)
            self._req_seq = itertools.count(1)
            self._event_seq = itertools.count(1)
            self._log("info", "演练环境已重置：6 行库存恢复初始已提交值，所有事务与锁已清空。")
            if not initial:
                self._log("info", "可以开启新事务（最多 4 笔），或一键载入经典互锁场景。")

    # -- 事务生命周期 -------------------------------------------------------

    def open_transaction(self) -> Transaction:
        with self._rl:
            open_count = len(self._live)
            if open_count >= MAX_OPEN_TRANSACTIONS:
                raise EngineError(
                    "max_transactions",
                    f"网页最多同时开启 {MAX_OPEN_TRANSACTIONS} 笔事务，请先提交或回滚已有事务。",
                    http_status=409,
                )
            seq = next(self._tx_seq)
            tx_id = f"T{seq}"
            tx = Transaction(
                tx_id=tx_id,
                seq=seq,
                opened_wall=self._now_wall(),
                opened_mono=time.monotonic(),
            )
            self.txs[tx_id] = tx
            self._live[tx_id] = tx
            self._log("open", f"事务 {tx_id} 已开启（第 {seq} 笔，当前进行中 {open_count + 1}/{MAX_OPEN_TRANSACTIONS}）。")
            return tx

    def _get_open_tx(self, tx_id: str) -> Transaction:
        tx = self.txs.get(tx_id)
        if tx is None:
            raise EngineError("tx_not_found", f"事务 {tx_id} 不存在（可能已随重置清空）。", 404)
        if tx.status in CLOSED_STATUSES:
            raise EngineError(
                "tx_closed",
                f"事务 {tx_id} 已{('提交' if tx.status == STATUS_COMMITTED else '回滚')}，不能再操作。",
                409,
            )
        return tx

    def modify(self, tx_id: str, row_id: str, delta: int) -> Dict[str, Any]:
        """对某行库存发起一步修改。

        行空闲或本事务已持该行锁 -> 立即授锁并把改动记入事务私有视图；
        行被他事务持有 -> 请求进入 FIFO 队列，事务转为 waiting。
        """
        with self._rl:
            if not isinstance(delta, int) or isinstance(delta, bool):
                raise EngineError("bad_delta", "调整量必须是整数（正数入库 / 负数出库）。", 400)
            if delta == 0:
                raise EngineError("bad_delta", "调整量不能为 0。", 400)
            if row_id not in self.locks:
                raise EngineError("row_not_found", f"库存行 {row_id} 不存在。", 404)
            tx = self._get_open_tx(tx_id)
            if tx.status == STATUS_WAITING:
                raise EngineError(
                    "tx_waiting",
                    f"事务 {tx_id} 正在等待 {tx.pending['row_id']} 的行锁，等锁期间只能回滚该事务。",
                    409,
                )

            lock = self.locks[row_id]
            meta = self.row_meta[row_id]
            before_private = self._private_value_locked(tx, row_id)

            if lock.owner == tx_id:
                # 同一事务重复改同一行：锁可重入，直接累加私有改动。
                self._apply_change_locked(tx, row_id, delta)
                after_private = self._private_value_locked(tx, row_id)
                self._log(
                    "lock",
                    f"{tx_id} 再次修改 {row_id}（{meta['name']}）：{delta:+d}，"
                    f"本事务视图 {before_private} → {after_private}（仍持有该行写锁）。",
                )
                return {"outcome": "granted", "reentrant": True, "tx_id": tx_id,
                        "row_id": row_id, "private_value": after_private}

            if lock.owner is None:
                lock.owner = tx_id
                tx.holds.add(row_id)
                self._apply_change_locked(tx, row_id, delta)
                after_private = self._private_value_locked(tx, row_id)
                self._log(
                    "lock",
                    f"{tx_id} 修改 {row_id}（{meta['name']}）{delta:+d}：立即获得排他写锁，"
                    f"本事务视图 {before_private} → {after_private}；公共已提交值仍为 {self.inventory[row_id]}。",
                )
                return {"outcome": "granted", "reentrant": False, "tx_id": tx_id,
                        "row_id": row_id, "private_value": after_private}

            # 行被其他事务持有：入队等待，严格 FIFO。请求号即入队顺序号。
            req_seq = next(self._req_seq)
            req = PendingRequest(
                req_id=req_seq,
                tx_id=tx_id,
                row_id=row_id,
                delta=delta,
                enqueue_seq=req_seq,
                enqueued_at=time.monotonic(),
            )
            lock.queue.append(req)
            position = len(lock.queue)
            tx.status = STATUS_WAITING
            tx.pending = {
                "req_id": req.req_id,
                "row_id": row_id,
                "delta": delta,
                "enqueue_seq": req.enqueue_seq,
                "position": position,
                "holder": lock.owner,
            }
            holder = lock.owner
            self._log(
                "wait",
                f"{tx_id} 请求修改 {row_id}（{meta['name']}）{delta:+d}：该行写锁由 {holder} 持有，"
                f"请求进入等待队列（第 {position} 位，FIFO）；{tx_id} 转为等待，仅可回滚。",
            )
            return {"outcome": "queued", "tx_id": tx_id, "row_id": row_id,
                    "holder": holder, "position": position, "req_id": req.req_id}

    def commit(self, tx_id: str) -> Dict[str, Any]:
        """提交：把私有改动写入公共库存，释放全部行锁并推动队列。"""
        with self._rl:
            tx = self._get_open_tx(tx_id)
            if tx.status == STATUS_WAITING:
                raise EngineError(
                    "tx_waiting",
                    f"事务 {tx_id} 仍在等锁，不能提交；请等待锁授予或回滚该事务。",
                    409,
                )
            summary = [
                {"row_id": r, "delta": d, "from": self.inventory[r], "to": self.inventory[r] + d}
                for r, d in sorted(tx.delta_by_row.items())
            ]
            for row_id, delta in tx.delta_by_row.items():
                self.inventory[row_id] += delta
            released = sorted(tx.holds)
            tx.status = STATUS_COMMITTED
            tx.closed_wall = self._now_wall()
            tx.close_reason = "commit"
            tx.holds.clear()
            tx.pending = None
            # 移入本代已结束历史（追加，O(1)）；此后该事务对象不再被修改。
            self._live.pop(tx_id, None)
            self._closed.append(tx)
            self._log(
                "commit",
                f"事务 {tx_id} 提交：{len(summary)} 行改动写入公共库存 "
                + "；".join(f"{s['row_id']} {s['from']}→{s['to']}({s['delta']:+d})" for s in summary)
                + f"；释放 {len(released)} 把行锁（{', '.join(released) if released else '无'}）。",
            )
            grants = self._release_and_pump_locked(tx_id, released)
            return {"outcome": "committed", "tx_id": tx_id, "changes": summary, "grants": grants}

    def rollback(self, tx_id: str, reason: str = "user") -> Dict[str, Any]:
        """回滚：撤销该事务全部改动、取消排队请求、释放全部锁并按原序推动队列。"""
        with self._rl:
            tx = self._get_open_tx(tx_id)
            was_waiting = tx.status == STATUS_WAITING
            discarded = sorted(tx.delta_by_row.items())
            released = sorted(tx.holds)
            cancelled_wait: Optional[Dict[str, Any]] = None

            if was_waiting and tx.pending is not None:
                p = tx.pending
                lock = self.locks[p["row_id"]]
                before = len(lock.queue)
                lock.queue = deque(q for q in lock.queue if q.req_id != p["req_id"])
                removed = before - len(lock.queue)
                cancelled_wait = {"row_id": p["row_id"], "req_id": p["req_id"], "removed": removed}
                self._log(
                    "rollback",
                    f"事务 {tx_id} 回滚：取消其在 {p['row_id']} 队列中的等待请求（req #{p['req_id']}）。",
                )

            # 丢弃全部私有改动（这些行的锁一直由本事务持有，公共库存从未被其改动）。
            tx.delta_by_row.clear()
            tx.touched_rows.clear()
            tx.change_steps = 0
            tx.status = STATUS_ROLLED_BACK
            tx.closed_wall = self._now_wall()
            tx.close_reason = reason
            tx.holds.clear()
            tx.pending = None
            # 移入本代已结束历史（追加，O(1)）；回滚后的事务明细即为页面
            # “已结束”列表所展示的形状（改动已撤销，changes 为空）。
            self._live.pop(tx_id, None)
            self._closed.append(tx)

            reason_text = "诊断建议确认" if reason == "cycle_confirm" else "用户手动"
            self._log(
                "rollback",
                f"事务 {tx_id} 已{reason_text}回滚：撤销全部 {len(discarded)} 行改动 "
                + ("（" + "，".join(f"{r} {d:+d}" for r, d in discarded) + "）" if discarded else "（无已落地改动）")
                + f"，释放 {len(released)} 把行锁（{', '.join(released) if released else '无'}）。",
            )

            grants = self._release_and_pump_locked(tx_id, released)
            if grants:
                for g in grants:
                    self._log(
                        "grant",
                        f"FIFO 接手：{g['tx_id']} 在 {g['row_id']} 上的排队请求按原顺序获得写锁，"
                        f"改动 {g['delta']:+d} 生效，现持有 {g['row_id']}。",
                    )
            return {
                "outcome": "rolled_back",
                "tx_id": tx_id,
                "reason": reason,
                "discarded_changes": [{"row_id": r, "delta": d} for r, d in discarded],
                "released_rows": released,
                "cancelled_wait": cancelled_wait,
                "grants": grants,
            }

    # -- 锁队列内部逻辑 -----------------------------------------------------

    def _apply_change_locked(self, tx: Transaction, row_id: str, delta: int) -> None:
        tx.delta_by_row[row_id] = tx.delta_by_row.get(row_id, 0) + delta
        tx.touched_rows.add(row_id)
        tx.change_steps += 1

    def _private_value_locked(self, tx: Transaction, row_id: str) -> int:
        return self.inventory[row_id] + tx.delta_by_row.get(row_id, 0)

    def _release_and_pump_locked(self, tx_id: str, row_ids: List[str]) -> List[Dict[str, Any]]:
        """释放指定行上属于 tx_id 的锁，然后逐行按 FIFO 授予队首请求。"""
        grants: List[Dict[str, Any]] = []
        for row_id in row_ids:
            lock = self.locks[row_id]
            if lock.owner == tx_id:
                lock.owner = None
            grants.extend(self._pump_locked(row_id))
        return grants

    def _pump_locked(self, row_id: str) -> List[Dict[str, Any]]:
        """把某行队列队首的有效请求授予锁；一次只授予一个（排他锁）。"""
        lock = self.locks[row_id]
        granted: List[Dict[str, Any]] = []
        while lock.owner is None and lock.queue:
            req = lock.queue[0]
            tx = self.txs.get(req.tx_id)
            # 防御性清理：请求所属事务已关闭或其等待状态已失效则丢弃。
            if (
                tx is None
                or tx.status in CLOSED_STATUSES
                or tx.pending is None
                or tx.pending.get("req_id") != req.req_id
            ):
                lock.queue.popleft()
                continue
            lock.queue.popleft()
            lock.owner = req.tx_id
            tx.holds.add(row_id)
            self._apply_change_locked(tx, row_id, req.delta)
            tx.pending = None
            tx.status = STATUS_ACTIVE
            granted.append({
                "row_id": row_id,
                "tx_id": req.tx_id,
                "req_id": req.req_id,
                "delta": req.delta,
                "private_value": self._private_value_locked(tx, row_id),
            })
            # 排他写锁已再次被持有，队列后续请求继续等待。
            break
        return granted

    # -- 等待图与环诊断 -----------------------------------------------------

    def wait_edges(self) -> List[Dict[str, Any]]:
        """返回当前所有等待边：等待者 -> 持锁者（含所争用的行）。"""
        with self._rl:
            return self._wait_edges_locked()

    def _wait_edges_locked(self) -> List[Dict[str, Any]]:
        edges: List[Dict[str, Any]] = []
        # 只扫描开放事务索引（至多 MAX_OPEN_TRANSACTIONS 笔）；已结束事务
        # 不可能持有有效等待请求，遍历全量 txs 会让轮询锁内工作量随历史增长。
        for tx in self._live.values():
            if tx.status != STATUS_WAITING or tx.pending is None:
                continue
            row_id = tx.pending["row_id"]
            holder = self.locks[row_id].owner
            if holder is None:
                # 理论上不会发生（释放必 pump），防御性跳过。
                continue
            edges.append({
                "waiter": tx.tx_id,
                "row": row_id,
                "holder": holder,
                "req_id": tx.pending["req_id"],
                "enqueue_seq": tx.pending["enqueue_seq"],
            })
        return edges

    def find_cycles(self) -> List[Dict[str, Any]]:
        with self._rl:
            return self._build_cycles_locked()

    def _build_cycles_locked(self) -> List[Dict[str, Any]]:
        edges = self._wait_edges_locked()
        # 每个等待事务至多一条出边（等待期间不能发起别的修改），故等待图是
        # 一张“每个节点出度 <= 1”的函数图，环两两不相交。
        adj: Dict[str, Tuple[str, Dict[str, Any]]] = {}
        for e in edges:
            adj[e["waiter"]] = (e["holder"], e)

        cycles: List[Dict[str, Any]] = []
        seen_cycle_keys: set = set()
        for start in adj:
            path: List[str] = []
            edge_path: List[Dict[str, Any]] = []
            cur: Optional[str] = start
            local_index: Dict[str, int] = {}
            while cur is not None and cur in adj and cur not in local_index:
                local_index[cur] = len(path)
                path.append(cur)
                holder, edge = adj[cur]
                edge_path.append(edge)
                cur = holder
            if cur is not None and cur in local_index:
                cyc_nodes = path[local_index[cur]:]
                cyc_edges = edge_path[local_index[cur]:]
                # 以环内开启序号最小（最早开启）的事务为遍历起点，保证指纹稳定。
                start_node = min(cyc_nodes, key=lambda tid: self.txs[tid].seq)
                k = cyc_nodes.index(start_node)
                ordered_nodes = cyc_nodes[k:] + cyc_nodes[:k]
                ordered_edges = cyc_edges[k:] + cyc_edges[:k]
                fp = [(e["waiter"], e["row"], e["holder"]) for e in ordered_edges]
                key = tuple(sorted(fp))
                if key in seen_cycle_keys:
                    continue
                seen_cycle_keys.add(key)
                recommendation, reason = self._recommend_locked(ordered_nodes)
                cycles.append({
                    "id": "cycle-" + "-".join(ordered_nodes),
                    "nodes": ordered_nodes,
                    "edges": [dict(e) for e in ordered_edges],
                    "fingerprint": fp,
                    "members": [self._tx_public_locked(self.txs[t]) for t in ordered_nodes],
                    "recommended": recommendation,
                    "recommend_reason": reason,
                })
        # 多个环时按最早开启序号排序，稳定展示。
        cycles.sort(key=lambda c: min(self.txs[t].seq for t in c["nodes"]))
        return cycles

    def _recommend_locked(self, cycle_nodes: List[str]) -> Tuple[str, str]:
        scored = []
        for tid in cycle_nodes:
            tx = self.txs[tid]
            scored.append({
                "tx_id": tid,
                "changed_rows": len(tx.touched_rows),
                "change_steps": tx.change_steps,
                "seq": tx.seq,
                "opened_wall": tx.opened_wall,
            })
        # 最少改动行数；并列时序号最大（后开）者胜出。
        victim = min(scored, key=lambda m: (m["changed_rows"], -m["seq"]))
        min_rows = victim["changed_rows"]
        tied = [m for m in scored if m["changed_rows"] == min_rows]
        if len(tied) > 1:
            tied_desc = "、".join(f"{m['tx_id']}({m['changed_rows']} 行, 第 {m['seq']} 笔)" for m in sorted(tied, key=lambda m: m["seq"]))
            reason = (
                f"环内 {len(scored)} 笔事务中，{tied_desc} 均改动 {min_rows} 行（并列最少）；"
                f"按规则同数选后开的，建议回滚 {victim['tx_id']}（第 {victim['seq']} 笔开启）。"
            )
        else:
            others = "、".join(f"{m['tx_id']}({m['changed_rows']} 行)" for m in scored if m["tx_id"] != victim["tx_id"])
            reason = (
                f"环内 {len(scored)} 笔事务中，{victim['tx_id']} 仅改动 {min_rows} 行"
                f"（最少；其余：{others}），建议回滚 {victim['tx_id']}。"
            )
        return victim["tx_id"], reason

    # -- 确认建议（带过期复核） ---------------------------------------------

    def confirm_recommendation(
        self,
        fingerprint: List[List[str]],
        recommended: Optional[str] = None,
        *,
        actor: str = "page",
    ) -> Dict[str, Any]:
        """确认某条诊断建议。

        用诊断时的环内等待关系指纹与当前图比对：
        - 完全一致：环内关系未变，回滚建议事务（以服务端重新计算的建议为准）；
        - 不一致：环内等待关系已变化，拒绝执行，库存与锁原样保留，要求重新诊断。
        环外事务 / 环外行的变动不出现在指纹中，因此不影响确认。
        """
        with self._rl:
            fp_set = {tuple(item) for item in fingerprint}  # type: ignore[arg-type]
            cycles = self._build_cycles_locked()
            match = None
            for c in cycles:
                if {tuple(e) for e in c["fingerprint"]} == fp_set:
                    match = c
                    break

            if match is None:
                self._log(
                    "warn",
                    f"确认被拒绝（来源 {actor}）：诊断时的环内等待关系已不存在或发生变化，"
                    "未执行任何回滚，库存与锁保持原样，请重新诊断。",
                )
                return {
                    "ok": False,
                    "code": "cycle_changed",
                    "message": "环内等待关系已变化（环已解除或边已改变），请重新诊断；本次确认未改动库存与锁。",
                    "cycles": cycles,
                }

            victim = match["recommended"]
            if recommended and recommended in match["nodes"] and recommended != victim:
                # 指纹一致时统计必然不变，服务端建议与诊断一致；若客户端指定了
                # 环内另一成员，仍以服务端规则计算结果为准（规则不可被前端篡改）。
                self._log("warn", f"确认请求指定 {recommended}，与服务端按规则计算的建议 {victim} 不一致，采用服务端建议。")
            result = self.rollback(victim, reason="cycle_confirm")
            self._log(
                "ok",
                f"已按诊断建议确认回滚 {victim}：环内等待关系指纹复核一致，死锁环解除，等待者按 FIFO 接手。",
            )
            result.update({"ok": True, "code": "resolved", "cycle_id": match["id"],
                           "rolled_back": victim, "cycles_after": self._build_cycles_locked()})
            return result

    # -- 预置演练场景 -------------------------------------------------------

    def load_classic_scenario(self) -> Dict[str, Any]:
        """经典两事务互锁：T1 锁 R1 等 R2，T2 锁 R2 等 R1。"""
        with self._rl:
            self.reset()
            t1 = self.open_transaction()
            t2 = self.open_transaction()
            self.modify(t1.tx_id, "R1", 10)    # T1 持有 R1，私有 110
            self.modify(t2.tx_id, "R2", 5)     # T2 持有 R2，私有 85
            self.modify(t1.tx_id, "R2", -2)    # T1 排队等 R2（T2 持有）
            self.modify(t2.tx_id, "R1", -3)    # T2 排队等 R1（T1 持有）
            self._log("cycle", "经典互锁场景已就位：T1→(R2)→T2→(R1)→T1，形成等待环。")
            return self.snapshot()

    def load_fifo_scenario(self) -> Dict[str, Any]:
        """FIFO 排队场景：T1 持 R3，T2/T3/T4 依次排队（恰好 4 笔事务）。"""
        with self._rl:
            self.reset()
            t1 = self.open_transaction()
            t2 = self.open_transaction()
            t3 = self.open_transaction()
            t4 = self.open_transaction()
            self.modify(t1.tx_id, "R3", 1)
            self.modify(t2.tx_id, "R3", 1)
            self.modify(t3.tx_id, "R3", 1)
            self.modify(t4.tx_id, "R3", 1)
            self._log("info", "FIFO 排队场景已就位：T1 持有 R3，T2→T3→T4 按请求顺序排队。")
            return self.snapshot()

    # -- 快照序列化 ---------------------------------------------------------

    def _tx_public_locked(self, tx: Transaction) -> Dict[str, Any]:
        changes = []
        for row_id, delta in sorted(tx.delta_by_row.items()):
            changes.append({
                "row_id": row_id,
                "name": self.row_meta[row_id]["name"],
                "sku": self.row_meta[row_id]["sku"],
                "delta": delta,
                "committed_value": self.inventory[row_id],
                "private_value": self._private_value_locked(tx, row_id),
            })
        pending = None
        if tx.pending is not None:
            p = tx.pending
            lock = self.locks[p["row_id"]]
            position = next(
                (i + 1 for i, q in enumerate(lock.queue) if q.req_id == p["req_id"]),
                p.get("position", 0),
            )
            pending = {
                "req_id": p["req_id"],
                "row_id": p["row_id"],
                "name": self.row_meta[p["row_id"]]["name"],
                "delta": p["delta"],
                "holder": p["holder"],
                "position": position,
                "queue_length": len(lock.queue),
            }
        return {
            "id": tx.tx_id,
            "seq": tx.seq,
            "opened_wall": tx.opened_wall,
            "status": tx.status,
            "holds": sorted(tx.holds),
            "changes": changes,
            "changed_rows": len(tx.touched_rows),
            "change_steps": tx.change_steps,
            "pending": pending,
            "closed_wall": tx.closed_wall,
            "close_reason": tx.close_reason,
        }

    def snapshot(self) -> Dict[str, Any]:
        """构造一次取数时点的完整状态快照（响应字段与历史版本完全一致）。

        分为两个阶段：

        1. :meth:`_capture_snapshot` 在引擎锁内完成全部**有界**取数：6 行
           库存/锁/队列、至多 4 笔开放事务的完整公开记录、等待边、等待环、
           最近 120 条事件，以及已结束历史列表的 O(1) 句柄与长度。锁内
           工作量与已结束事务数量无关；
        2. :meth:`_assemble_snapshot` 在锁外遍历全部已结束事务、整理历史
           明细并拼装响应。此期间其他网页的修改/提交/回滚/重置可正常获取
           引擎锁。所有锁外读取都来自锁内固化的视图或关闭后不再变更的
           事务对象，因此即便整理期间发生锁交接或重置后事务号复用，返回的
           仍是捕获时点的同一份一致数据。
        """
        capture = self._capture_snapshot()
        return self._assemble_snapshot(capture)

    def _capture_snapshot(self) -> SnapshotCapture:
        """锁内取数阶段：临界区只做 O(行数 + 开放事务 + 队列/事件上限) 的工作。"""
        with self._rl:
            return self._build_capture_locked()

    def _build_capture_locked(self) -> SnapshotCapture:
        rows = []
        for r in self.rows:
            lock = self.locks[r["row_id"]]
            rows.append({
                "row_id": r["row_id"],
                "sku": r["sku"],
                "name": r["name"],
                "committed": self.inventory[r["row_id"]],
                "lock_owner": lock.owner,
                "queue": [
                    {"req_id": q.req_id, "tx_id": q.tx_id, "delta": q.delta,
                     "enqueue_seq": q.enqueue_seq}
                    for q in lock.queue
                ],
            })

        # 开放事务至多 MAX_OPEN_TRANSACTIONS 笔；其公开记录（含等待队列
        # 位置）必须在锁内按当前队列计算并固化为纯 dict。
        live_txs = sorted(self._live.values(), key=lambda t: t.seq)
        live_records = [self._tx_public_locked(t) for t in live_txs]

        events = [
            {"seq": e.seq, "wall": e.wall, "kind": e.kind, "text": e.text}
            for e in self.events[-120:]
        ]

        return SnapshotCapture(
            server_time=time.time(),
            open_count=len(self._live),
            inventory_view=dict(self.inventory),
            row_meta=self.row_meta,
            rows=rows,
            live_records=live_records,
            # 只取句柄与长度：不在锁内遍历 N 条已结束事务。
            closed_list=self._closed,
            closed_count=len(self._closed),
            edges=self._wait_edges_locked(),
            cycles=self._build_cycles_locked(),
            events=events,
        )

    @staticmethod
    def _closed_tx_public(
        tx: Transaction,
        inventory_view: Dict[str, int],
        row_meta: Dict[str, Dict[str, str]],
    ) -> Dict[str, Any]:
        """在锁外序列化一笔已结束事务。

        事务关闭（提交/回滚）后其字段不再被任何路径修改；库存与行元数据
        使用捕获时点的固化视图，语义与旧版在同一把锁内调用
        :meth:`_tx_public_locked` 完全一致（旧版读到的也是该取数时点的
        库存）。已结束事务的 ``pending`` 必为 ``None``、``holds`` 已清空。
        """
        changes = []
        for row_id, delta in sorted(tx.delta_by_row.items()):
            meta = row_meta[row_id]
            committed_value = inventory_view[row_id]
            changes.append({
                "row_id": row_id,
                "name": meta["name"],
                "sku": meta["sku"],
                "delta": delta,
                "committed_value": committed_value,
                "private_value": committed_value + delta,
            })
        return {
            "id": tx.tx_id,
            "seq": tx.seq,
            "opened_wall": tx.opened_wall,
            "status": tx.status,
            "holds": sorted(tx.holds),
            "changes": changes,
            "changed_rows": len(tx.touched_rows),
            "change_steps": tx.change_steps,
            "pending": None,
            "closed_wall": tx.closed_wall,
            "close_reason": tx.close_reason,
        }

    def _assemble_snapshot(self, cap: SnapshotCapture) -> Dict[str, Any]:
        """锁外整理阶段：O(已结束事务数) 的历史明细序列化在此完成。"""
        transactions: List[Dict[str, Any]] = list(cap.live_records)

        # 仅读取捕获时点之前的列表前缀。并发关闭只会在列表尾部追加
        # （既有槽位不变），重置则已把引擎属性换成新列表，都不会污染本捕获。
        for tx in cap.closed_list[: cap.closed_count]:
            transactions.append(self._closed_tx_public(tx, cap.inventory_view, cap.row_meta))

        # 与旧版一致：transactions 为全部事务按开启序号升序（开放与已结束混排）。
        transactions.sort(key=lambda t: t["seq"])

        return {
            "server_time": cap.server_time,
            "max_transactions": MAX_OPEN_TRANSACTIONS,
            "open_count": cap.open_count,
            "rows": cap.rows,
            "inventory": dict(cap.inventory_view),
            "transactions": transactions,
            "edges": cap.edges,
            "cycles": cap.cycles,
            "events": cap.events,
        }
