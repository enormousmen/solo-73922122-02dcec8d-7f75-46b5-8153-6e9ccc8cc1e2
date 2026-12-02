"""对运行中的演练服务做“长历史 + 轮询/变更/重置并发”的真实 HTTP 实测。

与 tests/bench_state_lock.py（进程内、可注入慢整理）互补：本脚本走真实
gunicorn/Flask 链路（与 Dockerfile CMD 相同的 1 worker + gthread 16 线程），
用标准库 urllib 完成：

  1. 构造 N 笔已结束事务的长历史（顺序 开事务->改 R1->提交）；
  2. 测量 N 历史下 GET /api/state 的延迟分布与响应体大小；
  3. 并发阶段：4 个轮询线程持续 GET /api/state（校验快照内部不变量），
     1 个变更线程循环 开事务->改 R4->提交，记录各请求延迟；
  4. 重置阶段：4 个轮询持续压测时 POST /api/reset，记录重置延迟，
     并确认重置后所有轮询响应仍合法、最终状态回到种子。

用法：
    python3 tests/bench_http_history.py [BASE_URL] [HISTORY_N]
默认 BASE_URL=http://127.0.0.1:8000，HISTORY_N=400。
仅依赖 Python 标准库；任一核对失败退出码为 1。
"""

from __future__ import annotations

import json
import statistics
import sys
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"
HISTORY_N = int(sys.argv[2]) if len(sys.argv) > 2 else 400

FAILURES: List[str] = []
CHECKS = 0
LOCK = threading.Lock()


def check(cond: bool, label: str) -> None:
    global CHECKS
    CHECKS += 1
    print(f"  [{'PASS' if cond else 'FAIL'}] {label}")
    if not cond:
        FAILURES.append(label)


def req(method: str, path: str, body: Optional[dict] = None,
        timeout: float = 30.0) -> Tuple[int, Any, float, int]:
    url = BASE + path
    data = None
    headers = {}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    t0 = time.perf_counter()
    try:
        with urllib.request.urlopen(request, timeout=timeout) as resp:
            raw = resp.read()
            elapsed = (time.perf_counter() - t0) * 1000.0
            try:
                payload = json.loads(raw.decode("utf-8"))
            except Exception:
                payload = None
            return resp.status, payload, elapsed, len(raw)
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        elapsed = (time.perf_counter() - t0) * 1000.0
        try:
            payload = json.loads(raw.decode("utf-8"))
        except Exception:
            payload = None
        return exc.code, payload, elapsed, len(raw)


def latency_summary(samples: List[float]) -> str:
    if not samples:
        return "无样本"
    s = sorted(samples)
    med = statistics.median(s)
    p95 = s[min(len(s) - 1, int(round(len(s) * 0.95)))]
    return f"n={len(s)} median={med:.2f}ms p95={p95:.2f}ms max={s[-1]:.2f}ms"


def validate_state(state: dict, where: str, errors: List[str]) -> None:
    required = {"server_time", "max_transactions", "open_count", "rows", "inventory",
                "transactions", "edges", "cycles", "events"}
    if not required.issubset(state.keys()):
        errors.append(f"{where}: state 缺字段 {required - state.keys()}")
        return
    for r in state["rows"]:
        qids = [q["tx_id"] for q in r["queue"]]
        if len(qids) != len(set(qids)):
            errors.append(f"{where}: {r['row_id']} 队列 tx 重复 {qids}")
        if r["lock_owner"] and r["lock_owner"] in qids:
            errors.append(f"{where}: {r['row_id']} 持锁者同时在队列 {r['lock_owner']}")
    for t in state["transactions"]:
        if set(t.keys()) != {
            "id", "seq", "opened_wall", "status", "holds", "changes", "changed_rows",
            "change_steps", "pending", "closed_wall", "close_reason"}:
            errors.append(f"{where}: 事务 {t.get('id')} 字段集合变化")


# ---------------------------------------------------------------------------
print(f"# HTTP 长历史并发实测  BASE={BASE}  HISTORY_N={HISTORY_N}")

code, health, _, _ = req("GET", "/api/health")
check(code == 200 and health and health.get("ok") is True, f"健康检查 {code}")

# 从干净的种子状态开始（避免其他冒烟脚本遗留的开放事务占用 4 个槽位/行锁）
code, reset_out, reset_ms, _ = req("POST", "/api/reset", {})
check(code == 200 and reset_out and reset_out.get("ok") is True,
      f"起始 POST /api/reset 200 ok（{reset_ms:.1f}ms）")

# 1) 构造长历史（每笔 3 个请求；动作响应也携带全量 state，属既有 API 契约）
print(f"\n== 1. 构造 {HISTORY_N} 笔已结束历史（R1 每笔 +1 提交） ==")
t0 = time.perf_counter()
build_lat: List[float] = []
for i in range(HISTORY_N):
    code, out, ms, _ = req("POST", "/api/transactions", {})
    build_lat.append(ms)
    if code != 200 or not out.get("ok"):
        check(False, f"第 {i + 1} 笔开事务失败 HTTP {code}")
        break
    tx_id = out["tx_id"]
    code, out, ms, _ = req("POST", f"/api/transactions/{tx_id}/modify",
                           {"row_id": "R1", "delta": 1})
    build_lat.append(ms)
    if code != 200 or not out.get("ok"):
        check(False, f"{tx_id} 修改失败 HTTP {code} {out}")
        break
    code, out, ms, _ = req("POST", f"/api/transactions/{tx_id}/commit", {})
    build_lat.append(ms)
    if code != 200 or not out.get("ok"):
        check(False, f"{tx_id} 提交失败 HTTP {code} {out}")
        break
build_secs = time.perf_counter() - t0
print(f"    历史构造完成：{HISTORY_N} 笔 / {build_secs:.1f}s；单请求延迟 {latency_summary(build_lat)}")
check(build_secs < 300, f"长历史构造在 300s 内完成（实际 {build_secs:.1f}s）")

# 2) 长历史下 GET /api/state 延迟与体积
print("\n== 2. 长历史下 GET /api/state 延迟（20 次） ==")
get_lat: List[float] = []
sizes: List[int] = []
state = None
for _ in range(20):
    code, data, ms, raw = req("GET", "/api/state")
    get_lat.append(ms)
    sizes.append(raw)
    if code == 200 and data and data.get("ok"):
        state = data["state"]
check(state is not None, "GET /api/state 200 且 ok=true")
if state is not None:
    check(len(state["transactions"]) == HISTORY_N,
          f"state 含全部 {HISTORY_N} 笔事务（实际 {len(state['transactions'])}）")
    r1 = next(r for r in state["rows"] if r["row_id"] == "R1")
    check(r1["committed"] == 100 + HISTORY_N,
          f"R1 已提交值={r1['committed']}（期望 {100 + HISTORY_N}，种子 100 + 每笔 +1）")
    validate_state(state, "bench-state", FAILURES)
print(f"    GET /api/state: {latency_summary(get_lat)}")
print(f"    响应体: 中位 {statistics.median(sizes) / 1024:.1f} KB / 最大 {max(sizes) / 1024:.1f} KB")
print("    说明：GET 延迟主要是锁外 O(N) 整理 + JSON 编码/传输；引擎锁内取数仅约 0.06ms（见进程内对照）。")

# 3) 并发轮询 + 变更
print("\n== 3. 8s 并发：4 轮询线程持续 GET /api/state + 1 变更线程循环提交 ==")
stop = threading.Event()
poll_lat: List[float] = []
poll_counts = [0] * 4
phase_errors: List[str] = []
mut_lat: List[float] = []
mut_rounds = [0]

def poller(idx: int) -> None:
    while not stop.is_set():
        code, data, ms, _ = req("GET", "/api/state", timeout=30)
        with LOCK:
            poll_lat.append(ms)
            poll_counts[idx] += 1
        if code != 200 or not data or not data.get("ok"):
            phase_errors.append(f"poll-{idx} HTTP {code}")
            continue
        validate_state(data["state"], f"poll-{idx}", phase_errors)

def mutator() -> None:
    for r in range(25):
        code, out, ms_open, _ = req("POST", "/api/transactions", {})
        if code != 200 or not out.get("ok"):
            phase_errors.append(f"mutator open HTTP {code}")
            return
        tx_id = out["tx_id"]
        code, out, ms_mod, _ = req("POST", f"/api/transactions/{tx_id}/modify",
                                   {"row_id": "R4", "delta": 1})
        if code != 200 or not out.get("ok"):
            phase_errors.append(f"mutator modify {tx_id} HTTP {code}")
            return
        code, out, ms_commit, _ = req("POST", f"/api/transactions/{tx_id}/commit", {})
        with LOCK:
            mut_lat.extend([ms_open, ms_mod, ms_commit])
            mut_rounds[0] += 1
        if code != 200 or not out.get("ok"):
            phase_errors.append(f"mutator commit {tx_id} HTTP {code}")
            return

pollers = [threading.Thread(target=poller, args=(i,), name=f"poll-{i}", daemon=True)
           for i in range(4)]
mut = threading.Thread(target=mutator, name="mutator", daemon=True)
t_phase = time.perf_counter()
for th in pollers:
    th.start()
mut.start()
time.sleep(8.0)
stop.set()
mut.join(20)
for th in pollers:
    th.join(20)
phase_secs = time.perf_counter() - t_phase
print(f"    阶段耗时 {phase_secs:.1f}s；轮询请求总数 {sum(poll_counts)}（各线程 {poll_counts}）；"
      f"变更轮次 {mut_rounds[0]}")
print(f"    轮询 GET 延迟：{latency_summary(poll_lat)}")
print(f"    变更请求延迟（开/改/提交合计样本）：{latency_summary(mut_lat)}")
check(not phase_errors, f"并发阶段无响应/不变量错误（{len(phase_errors)} 个：{phase_errors[:3]}）")
check(mut_rounds[0] >= 15, f"8s 内变更线程完成至少 15 轮提交（实际 {mut_rounds[0]}）")
check(sum(poll_counts) >= 20, f"轮询线程完成至少 20 次 GET（实际 {sum(poll_counts)}）")

# 4) 轮询压测期间重置
print("\n== 4. 4 轮询持续压测期间 POST /api/reset ==")
stop2 = threading.Event()
reset_poll_lat: List[float] = []
reset_poll_counts = [0] * 4
reset_errors: List[str] = []

def reset_poller(idx: int) -> None:
    while not stop2.is_set():
        code, data, ms, _ = req("GET", "/api/state", timeout=30)
        with LOCK:
            reset_poll_lat.append(ms)
            reset_poll_counts[idx] += 1
        if code != 200 or not data or not data.get("ok"):
            reset_errors.append(f"reset-poll-{idx} HTTP {code}")
        else:
            validate_state(data["state"], f"reset-poll-{idx}", reset_errors)

rpollers = [threading.Thread(target=reset_poller, args=(i,), daemon=True) for i in range(4)]
for th in rpollers:
    th.start()
time.sleep(1.5)
code, reset_out, reset_ms, _ = req("POST", "/api/reset", {})
print(f"    POST /api/reset HTTP {code} 耗时 {reset_ms:.2f}ms")
check(code == 200 and reset_out and reset_out.get("ok"), "压测期间重置请求 200 ok")
check(reset_ms < 2000, f"重置在轮询压测下 {reset_ms:.1f}ms 完成（<2000ms）")
time.sleep(3.0)
stop2.set()
for th in rpollers:
    th.join(20)
print(f"    重置阶段轮询总数 {sum(reset_poll_counts)}；轮询延迟：{latency_summary(reset_poll_lat)}")
check(not reset_errors, f"重置前后所有轮询响应合法且满足不变量（错误 {len(reset_errors)}：{reset_errors[:3]}）")

code, data, _, _ = req("GET", "/api/state")
final = data["state"]
check(final["open_count"] == 0 and len(final["transactions"]) == 0,
      f"重置后状态干净：open_count={final['open_count']} txs={len(final['transactions'])}")
r1 = next(r for r in final["rows"] if r["row_id"] == "R1")
check(r1["committed"] == 100 and r1["lock_owner"] is None, "重置后 R1 恢复种子 100 且无锁")

print("\n" + "=" * 80)
print(f"HTTP 实测完成：{CHECKS} 项检查，失败 {len(FAILURES)} 项")
if FAILURES:
    for f in FAILURES:
        print("  - FAIL: " + f)
    print("RESULT: HTTP BENCH FAILED")
    sys.exit(1)
print("RESULT: HTTP BENCH ALL CHECKS PASSED ✅")
