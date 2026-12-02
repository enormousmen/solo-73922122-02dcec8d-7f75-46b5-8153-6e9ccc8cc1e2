"""对运行中的服务做真实 HTTP 冒烟：解环 + 建议过期 + 环外不影响。

用途：
  1) 本地：python3 -m gunicorn -w 1 -k gthread --threads 16 -b 0.0.0.0:8000 wsgi:app
     然后：python3 tests/live_smoke.py http://127.0.0.1:8000
  2) Docker Compose：docker compose up -d --build
     然后：python3 tests/live_smoke.py http://localhost:8000

仅依赖 Python 标准库。
"""

import json
import sys
import urllib.error
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"
FAIL = []
N = 0


def check(cond, label):
    global N
    N += 1
    print(f"  [{'PASS' if cond else 'FAIL'}] {label}")
    if not cond:
        FAIL.append(label)


def req(method, path, body=None):
    url = BASE + path
    data = None
    headers = {}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    r = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(r, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            payload = json.loads(e.read().decode("utf-8"))
        except Exception:
            payload = {}
        return e.code, payload


def state():
    return req("GET", "/api/state")[1]["state"]


def build_classic():
    req("POST", "/api/reset")
    req("POST", "/api/transactions", {})
    req("POST", "/api/transactions", {})
    req("POST", "/api/transactions/T1/modify", {"row_id": "R1", "delta": 10})
    req("POST", "/api/transactions/T2/modify", {"row_id": "R2", "delta": 5})
    req("POST", "/api/transactions/T1/modify", {"row_id": "R2", "delta": -2})
    req("POST", "/api/transactions/T2/modify", {"row_id": "R1", "delta": -3})
    return state()


def tx(s, tid):
    return next(t for t in s["transactions"] if t["id"] == tid)


def row(s, rid):
    return next(r for r in s["rows"] if r["row_id"] == rid)


print(f"# 对 {BASE} 执行真实 HTTP 冒烟")

st_code, health = req("GET", "/api/health")
check(st_code == 200 and health.get("ok") is True, "健康检查 /api/health")
with urllib.request.urlopen(BASE + "/", timeout=10) as resp:
    page = resp.read().decode("utf-8")
check(resp.status == 200 and "库存行锁演练台" in page, "首页可访问且含标题")

# ---------------- 场景一：解环 ----------------
print("\n== 场景一：解环（同数选后开 T2，确认后 T1 FIFO 接手并提交）==")
s = build_classic()
check(len(s["cycles"]) == 1, "构造出 1 个等待环")
c = s["cycles"][0]
check(c["recommended"] == "T2", "建议回滚后开的 T2")
fp = c["fingerprint"]

code, out = req("POST", "/api/diagnose/confirm", {"fingerprint": fp, "recommended": "T2"})
check(code == 200 and out.get("ok") and out.get("rolled_back") == "T2", "确认回滚 T2 成功")
check(any(g["tx_id"] == "T1" and g["row_id"] == "R2" for g in out.get("grants", [])),
      "T1 的 R2 排队请求按 FIFO 接手")

s = state()
check(tx(s, "T2")["status"] == "rolled_back", "T2 已回滚")
t1 = tx(s, "T1")
check(t1["status"] == "active" and set(t1["holds"]) == {"R1", "R2"}, "T1 持有 R1+R2")
priv = {x["row_id"]: x["private_value"] for x in t1["changes"]}
check(priv == {"R1": 110, "R2": 78}, f"T1 私有视图 {priv} == {{R1:110, R2:78}}")
check(row(s, "R1")["committed"] == 100 and row(s, "R2")["committed"] == 80, "公共库存仍为已提交旧值")
check(s["cycles"] == [], "环已解除")

code, out = req("POST", "/api/transactions/T1/commit", {})
check(code == 200 and out.get("ok"), "T1 提交成功")
s = state()
check(row(s, "R1")["committed"] == 110 and row(s, "R2")["committed"] == 78, "提交后公共库存更新为 110/78")
check(row(s, "R1")["lock_owner"] is None and row(s, "R2")["lock_owner"] is None, "锁已释放")

# ---------------- 场景二：建议过期 ----------------
print("\n== 场景二：建议过期（环内关系变化 -> 旧确认 409，状态保留）==")
s = build_classic()
fp = s["cycles"][0]["fingerprint"]
req("POST", "/api/transactions/T1/rollback", {})   # 查看建议期间环内操作
s = state()
check(s["cycles"] == [] and tx(s, "T2")["status"] == "active", "手动回滚 T1 后环解除、T2 获 R1")
code, out = req("POST", "/api/diagnose/confirm", {"fingerprint": fp, "recommended": "T2"})
check(code == 409 and out.get("code") == "cycle_changed", "过期确认被拒 409 cycle_changed")
s = state()
t2 = tx(s, "T2")
check(t2["status"] == "active", "T2 未被误回滚")
check({x["row_id"]: x["delta"] for x in t2["changes"]} == {"R2": 5, "R1": -3}, "T2 改动完整保留")
check(row(s, "R1")["lock_owner"] == "T2" and row(s, "R2")["lock_owner"] == "T2", "锁归属保留")

# ---------------- 场景三：环外变动不影响 ----------------
print("\n== 场景三：环外变动不影响确认 ==")
s = build_classic()
fp = s["cycles"][0]["fingerprint"]
req("POST", "/api/transactions", {})                # T3
code, out = req("POST", "/api/transactions/T3/modify", {"row_id": "R3", "delta": 7})
check(code == 200 and out["result"]["outcome"] == "granted", "环外 T3 改 R3 照常获锁")
code, out = req("POST", "/api/diagnose/confirm", {"fingerprint": fp, "recommended": "T2"})
check(code == 200 and out.get("ok"), "环外变动后旧指纹确认仍成功")
s = state()
check(tx(s, "T3")["status"] == "active" and row(s, "R3")["lock_owner"] == "T3", "环外 T3/R3 不受确认影响")

print(f"\nHTTP 冒烟完成：{N} 项检查，失败 {len(FAIL)} 项")
if FAIL:
    print("失败：" + "；".join(FAIL))
    print("RESULT: FAILED")
    sys.exit(1)
print("RESULT: LIVE SMOKE PASSED ✅")
