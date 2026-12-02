# 库存行锁演练台（Flask + Docker Compose）

一个用于演练**数据库行锁 / 死锁环**的 Flask 单页应用。开场即题目描述的经典局面：

- 事务 **T1** 修改并持有 `R1`（无线鼠标，已提交 100），随后请求修改 `R2`，被持有 `R2` 的 **T2** 阻塞；
- 事务 **T2** 修改并持有 `R2`（机械键盘，已提交 80），随后请求修改 `R1`，被持有 `R1` 的 **T1** 阻塞；
- 等待图形成环：`T1 ──等 R2──▶ T2 ──等 R1──▶ T1`。

页面可开最多 **4 笔事务**，逐步修改库存、提交或回滚；服务端按题目约定的锁规则与诊断规则运行，并提供「确认建议回滚」的过期复核。

---

## 1. 快速启动

### 方式一：Docker Compose（交付的启动方式）

```bash
docker compose up -d --build
# 等待健康检查通过后打开：
open http://localhost:8000        # Linux: xdg-open http://localhost:8000
curl http://localhost:8000/api/health
docker compose logs -f            # 查看日志
docker compose down                # 停止
```

- 服务：`row-lock-drill`，端口 `8000:8000`，带 healthcheck（`/api/health`）。
- 镜像内用 **gunicorn 单 worker + gthread 16 线程** 运行 `wsgi:app`。锁引擎是进程内状态，**必须单 worker**；并发请求由线程承载，引擎内部有 `RLock` 保证临界区原子。
- 首次打开页面时服务端已预载上面的经典互锁场景，右侧「等待环诊断」直接给出建议。

### 方式二：本地直接运行（无 Docker 时用于开发/自测）

```bash
python3 -m pip install -r requirements.txt   # 或 python3 -m pip install --user --break-system-packages -r requirements.txt
python3 run.py                                # http://127.0.0.1:8000 （Flask 内置服务器，threaded）
# 或与容器完全相同的 WSGI 命令：
python3 -m gunicorn -w 1 -k gthread --threads 16 -b 0.0.0.0:8000 wsgi:app
```

> 本交付沙箱内没有 Docker daemon（无 `docker` 二进制、无 `/var/run/docker.sock`、无 sudo），
> 因此未能实际 `docker compose up`；但已用与 Dockerfile CMD **完全相同的 gunicorn 命令**
> （`-w 1 -k gthread --threads 16`）在本机真实起服务，通过全部 HTTP / DOM / 长历史并发
> 验证（见第 5 节与 `tests/*_log.txt`），`docker-compose.yml` 也通过 YAML 解析校验。
> 本次快照优化的持锁工作量对照与慢查询并发实测见第 3.4、5 节。

---

## 2. 页面怎么用

| 区域 | 内容 |
| --- | --- |
| 顶栏 | 开启新事务（计数 `n/4`，满 4 禁用）、载入经典互锁、载入 FIFO 排队、重置演练 |
| 公共库存表 | 6 行库存的**已提交值**、每行写锁持有方、FIFO 等待队列（带位置） |
| 事务工作台 | 每笔事务一张卡：状态、持锁行、私有改动表（已提交值 vs 本事务视图）、修改表单、提交/回滚；空槽位可直接开事务 |
| 等待环诊断 | 环链路图、环内各事务「改动行数 / 步数 / 开启序号」、建议回滚对象与理由、确认按钮、快照有效性徽标 |
| 事件日志 | 开启 / 授锁 / 排队 / FIFO 接手 / 提交 / 回滚 / 成环 / 确认过期等带时间戳的事件流 |

推荐演练路径（也可用「载入经典互锁」一键到位）：

1. 「重置演练」→「＋ 开启新事务」两次得到 T1、T2；
2. T1 对 `R1` 输入 `+10` → 修改并申请行锁（立即获锁，私有视图 100→110，公共仍 100）；
3. T2 对 `R2` 输入 `+5` → 获锁（私有 80→85）；
4. T1 对 `R2` 输入 `-2` → 进入 `R2` 队列第 1 位，T1 变为「等待行锁」，此时该卡只剩**回滚**可用（修改/提交均被服务端 409 拒绝）；
5. T2 对 `R1` 输入 `-3` → 排队，环形成；
6. 右侧诊断给出建议：T1、T2 各改 1 行（并列最少），按「同数选后开」建议回滚 **T2**；
7. 保持建议面板打开，可继续操作其他事务（例如开 T3 改 `R3`）——不影响诊断；
8. 点「确认按建议回滚 T2」：服务端复核环内指纹一致 → 回滚 T2（撤销 `R2 +5`、释放 `R2`、取消它在 `R1` 的排队请求）→ `R2` 队列队首 **T1 按原顺序接手**（`-2` 生效，私有 `R2=78`）→ 环解除；
9. T1 现在持有 `R1、R2`，点「提交」→ 公共库存变为 `R1=110、R2=78`，锁全部释放。

**建议过期演练**：诊断出建议后，先在事务卡上手动回滚环内任一事务（例如 T1），环即解除、原等待者获锁；再点旧建议的确认，服务端返回 `409 cycle_changed` 并提示「请重新诊断」，**不执行任何回滚，库存与锁原样保留**。页面上的诊断卡会经轮询自动变为「环内关系已变化」并把确认按钮换成「请重新诊断」。

---

## 3. 实现内容与语义映射

### 3.1 架构

```
浏览器 (app/templates/index.html + static/app.js + styles.css，原生 JS 无构建)
   │  JSON /api/*（1.2s 轮询 + 操作后即时刷新；诊断为带指纹的快照）
Flask (app/web.py：路由、参数校验、错误码、HTML 页面)
   │  直接方法调用（进程内单例，RLock 保护）
锁引擎 (app/engine.py：LockDrill)
   ├── 库存已提交值 inventory[row]
   ├── 每行一把 RowLock：owner（排他写锁）+ FIFO deque 等待队列
   ├── Transaction：seq（开启顺序）、status、holds、delta_by_row、touched_rows、pending
   ├── 事件日志（环形保留最近 300 条）
   └── 等待图 / 环枚举 / 建议算法 / 指纹复核确认 / 预置场景
WSGI 入口：wsgi.py（gunicorn）、run.py（本地 flask run）
```

### 3.2 题目规则 → 实现位置

| 题目要求 | 实现 |
| --- | --- |
| Flask 行锁演练页，Compose 启动 | `app/web.py`、`templates/index.html`、`Dockerfile`、`docker-compose.yml` |
| 最多 4 笔事务 | `MAX_OPEN_TRANSACTIONS=4`；`open_transaction()` 计数 `active+waiting`，超限 `409 max_transactions`；前端按钮 `n/4` 与空槽位 |
| 逐步改库存 | 每笔事务卡的「行 + 整数调整量」表单，支持 ±1/±10 快捷量；每次修改是一个独立步骤，累计 delta 与步数 |
| 独占写锁持有到事务结束 | `RowLock.owner` 仅在 `commit/rollback` 路径经 `_release_and_pump_locked` 释放；修改成功即加锁，同事务重入同行走 `lock.owner == tx_id` 直接累加 |
| 同一行按请求顺序授锁 | 队列 `deque`，请求号即入队序号；释放时 `_pump_locked` 只授予队首有效请求，一次一把，后续继续排队 |
| 等锁的事务只能回滚 | 等待中 `status=waiting` 且 `pending` 指向队列请求；`modify/commit` 对 waiting 事务抛 `tx_waiting (409)`；UI 仅渲染回滚按钮 |
| 各事务看自己的改动 | 事务私有 `delta_by_row`；卡片展示 `inventory[row] + delta` 的私有视图； touched 行的锁始终在本事务手中，提交前公共值不会被他人改变 |
| 公共库存只看已提交值 | 库存表与 `/api/state.inventory` 只在 `commit()` 时写入；回滚/排队/未提交均不改动 |
| 按等锁者与持锁者关系找环 | `_wait_edges_locked` 生成 `waiter→holder(+row)` 边；`_build_cycles_locked` 沿出度 ≤1 的函数图枚举环，以最早开启者为起点规范化 |
| 建议回滚改动行数最少，同数选后开 | `_recommend_locked`：`min(key=(changed_rows, -seq))`，`seq` 单调递增即开启先后；理由文案列出并列明细 |
| 查看建议期间其他事务照常处理 | 诊断是前端快照（`diagnosisSnap`），轮询只刷新库存/事务/日志与快照新鲜度；所有事务操作走同一 API，互不阻塞 |
| 确认时环内等待关系变化则提示重新诊断，保留库存和锁 | `confirm_recommendation` 用诊断指纹三元组集合与当前环比对；不匹配返回 `409 cycle_changed` 与当前环，**不调用 rollback**；前端显示横幅/过期卡 |
| 环外变动不影响确认 | 指纹只含环内边 `[waiter,row,holder]`；环外事务/行的边不在集合内；单测与 HTTP 冒烟均验证 |
| 回滚撤全部改动，等锁者按原顺序接手 | `rollback()` 清空 `delta_by_row/touched`、移除本事务在各队列的请求、释放全部持锁行并逐行 `_pump_locked`；授权记录写入事件日志与响应 `grants` |
| 交付前核对、试跑解环与建议过期、说明结果与余项 | `tests/` 三套 Python 验证 + 两套 jsdom 验证，日志已留存；本 README 第 6、7 节 |

### 3.3 HTTP API

| 方法路径 | 说明 |
| --- | --- |
| `GET /` | 演练页 |
| `GET /api/health` | 健康检查 |
| `GET /api/state` | 全量快照：库存行（含锁主/队列）、事务、等待边、当前环、事件 |
| `POST /api/reset` | 清空并恢复 6 行初始库存 |
| `POST /api/scenario/classic` | 重置并载入 T1↔T2 经典互锁 |
| `POST /api/scenario/fifo` | 重置并载入 T1 持 R3、T2/T3/T4 排队 |
| `POST /api/transactions` | 开新事务（最多 4） |
| `POST /api/transactions/<id>/modify` | `{row_id, delta}`；返回 `granted` 或 `queued` |
| `POST /api/transactions/<id>/commit` | 提交并释放锁、推动队列 |
| `POST /api/transactions/<id>/rollback` | 回滚并释放锁、推动队列 |
| `POST /api/diagnose` | 返回当前环与建议 |
| `POST /api/diagnose/confirm` | `{fingerprint:[[waiter,row,holder],...], recommended}`；成功回滚建议事务；过期返回 `409 cycle_changed` |

错误统一为 `{ok:false, error:{code,message}}`，常见码：`max_transactions(409)`、`tx_waiting(409)`、`tx_closed(409)`、`tx_not_found(404)`、`bad_delta(400)`、`cycle_changed(409)`。

### 3.4 `GET /api/state` 长历史优化（本次改动）

演练跑久后 `txs` 中会积累大量**已结束事务**（序号单调不复用，页面「已结束」列表与 `/api/state.transactions` 都保留全量）。旧版 `snapshot()` 全程持有引擎 `RLock`，并在锁内 `sorted(self.txs.values())` 逐笔序列化全部事务、统计 `open_count`、构造等待边——1.2s 轮询的**持锁工作量随已结束事务数 N 线性增长**，会推迟其他网页的修改 / 提交 / 回滚 / 重置。

优化把一次快照拆成两个阶段（响应字段与展示规则完全不变）：

1. **锁内捕获** `_capture_snapshot() → _build_capture_locked()`：临界区只做与 N 无关的有界取数——
   - 6 行库存的已提交值、锁主、FIFO 队列摘要（队列总长 ≤ 开放事务数 ≤ 4）；
   - 仅遍历新增的开放事务索引 `self._live`（`active/waiting`，开事务时加入、提交/回滚时移出、reset 时清空）序列化至多 4 笔开放事务的完整卡片数据（含等待位置）；
   - 等待边 / 等待环 / 建议只扫 `_live`（环成员必为等待中的开放事务）；
   - 最近 120 条事件（日志本身环形保留 300 条）；
   - 对本代追加式已结束列表 `self._closed` 只取**对象引用 + 长度** `closed_count`（O(1)），并复制 6 行库存视图 `inventory_view`、固化 `row_meta` 引用。
2. **锁外整理** `_assemble_snapshot(cap)`：遍历 `cap.closed_list[:closed_count]`，用捕获时点的库存视图经纯函数 `_closed_tx_public()` 序列化全部已结束事务，再与开放记录合并、按 `seq` 升序排序（与旧版 `sorted(self.txs.values(), key=seq)` 同序），拼装出与旧版同构的响应字典；Flask 随后的 `jsonify` 也在锁外。

时点一致性由捕获方式保证：

- 捕获在同一临界区内完成，所有固化的 dict/list 都是新建纯数据；锁外不再读取引擎可变结构（除关闭后不再变更的事务对象本身）。
- 锁外只读取历史列表的前 `closed_count` 个槽位；并发关闭只会在列表尾部追加（既有槽位与事务对象不变），捕获结果不含捕获之后才结束的事务。
- `reset()` 整体替换 `self._closed` / `self._live` / `self.txs` 并重置序号；在途慢查询持有的是**旧列表引用与旧库存副本**，因此重置后事务号从 T1 复用时，旧查询仍完整返回旧代数据，新查询才看到新代。
- 整理期间引擎锁完全释放，其他网页的提交 / 回滚 / 修改 / 重置可立即进入临界区。

实测持锁工作量（本机 Python 3.11，`tests/bench_state_lock.py`，详见 `tests/state_optimization_log.txt`）：

| 已结束 N | 锁内捕获 ms（新） | 完整快照 ms（新，含锁外整理） | 旧版全程持锁序列化 ms（对照复刻） |
| --- | --- | --- | --- |
| 0 | 0.016 | 0.018 | 0.015 |
| 100 | 0.063 | 0.38 | 0.44 |
| 500 | 0.062 | 2.06 | 2.13 |
| 1000 | 0.063 | 4.20 | 4.32 |
| 2000 | 0.063 | 8.93 | 10.53 |
| 4000 | 0.063 | 18.86 | 20.50 |

锁内捕获在 N=100→4000 区间恒定 **≈0.063 ms（1.00x）**；旧版持锁工作量同期增长 **46.6x**（绝对值 0.44→20.5 ms，且这还只是序列化本身，未计 JSON 编码）。注入 600ms 锁外整理延迟的慢查询期间，并发 `commit` / 开新事务+改库存（锁交接）/ `reset` / 重建经典环均在 **0.2ms 内**完成，且慢查询响应逐字段核对为捕获时点数据。

---

## 4. 自动化验证

```bash
# 1) 引擎规则单测（15 项，纯标准库）
python3 tests/test_engine.py

# 1b) 快照长历史优化回归（6 项：字段契约/升序/锁内有界/慢查询并发提交与
#     锁交接/慢查询期间重置与事务号复用/并发轮询不变量）
python3 tests/test_snapshot_history.py

# 2) 端到端试跑（Flask test client，52 项断言）：解环全链路 + 建议过期 + 环外不影响 + FIFO + 上限
python3 tests/verify_drill.py          # 记录见 tests/verification_log.txt

# 2b) 持锁工作量对照 + 慢查询并发实测（29 项核对，输出量表与计时）
python3 tests/bench_state_lock.py      # 记录见 tests/state_optimization_log.txt

# 3) 真实 HTTP 冒烟（先按第 1 节方式起服务）
python3 tests/live_smoke.py http://127.0.0.1:8000   # 记录见 tests/live_smoke_log.txt

# 3b) 真实服务长历史 + 4 轮询/变更并发 + 压测中重置（14 项核对，标准库）
python3 tests/bench_http_history.py http://127.0.0.1:8000 400  # 记录见 tests/http_history_bench_log.txt

# 4) 可选：jsdom 驱动真实 app.js 的 DOM 交互验证（需 npm install jsdom）
NODE_PATH=<jsdom 的 node_modules> node tests/ui_jsdom_check.js http://127.0.0.1:8000
NODE_PATH=<jsdom 的 node_modules> node tests/ui_form_check.js  http://127.0.0.1:8000
```

> 本地非容器环境若用 `pip install --target` 把依赖装在自定义目录（如 `/tmp/pylibs`），
> 运行 Python 脚本时加 `PYTHONPATH=/tmp/pylibs`；容器内依赖已在镜像中，无需此变量。

---

## 5. 实测结果（本次交付前真实执行）

| 验证 | 命令/方式 | 结果 |
| --- | --- | --- |
| Python 编译 | `python3 -m py_compile app/*.py run.py wsgi.py tests/*.py` | 通过 |
| 引擎单元测试 | `tests/test_engine.py` | **15/15 OK**（含并列选后开、最少行数、三环、FIFO 顺序、等待约束、4 上限、可见性、回滚级联、过期拒绝、环外不影响、篡改指纹、4 线程并发不变量） |
| 端到端试跑 | `tests/verify_drill.py`（Flask test client 走完整路由） | **52/52 PASS，RESULT: ALL CHECKS PASSED**（`tests/verification_log.txt`） |
| 真实 HTTP | gunicorn 1 worker/gthread 16 线程（与 Dockerfile CMD 同款）+ `tests/live_smoke.py` | **22/22 PASS**（`tests/live_smoke_log.txt`）；`GET /` 200、静态资源 200、`/api/health` 200；首屏 `/api/state` 即经典环且建议 T2 |
| 前端 DOM 交互 | Node 22 + jsdom 加载服务端真实页面与 `app.js`，真实点击确认 | **17/17 PASS**（`tests/ui_dom_log.txt`） |
| 前端表单链路 | jsdom：开事务→R3+5 提交→私有视图 205→快捷量→提交→公共 205 | **9/9 PASS**（`tests/ui_form_log.txt`） |
| JS 语法 | `node --check app/static/app.js` | 通过 |
| Compose 配置 | PyYAML 解析 `docker-compose.yml` | 通过（服务/端口/健康检查/构建上下文正确） |
| 依赖可构建性 | PyPI 安装 `Flask==3.1.3`、`gunicorn==23.0.0`（本机 Python 3.11 实测可装可跑；镜像为 Python 3.12） | 确认 |
| 快照优化回归 | `tests/test_snapshot_history.py` | **6/6 PASS**（字段契约、乱序关闭升序、锁内有界、慢查询提交/交接、慢查询重置/号复用、并发不变量；日志并入 `tests/python_test_log.txt`） |
| 持锁工作量对照 | `tests/bench_state_lock.py` | **29/29 PASS**；锁内捕获 N=100→4000 恒定 ≈0.063ms（1.00x），旧版持锁序列化 0.44→20.5ms（46.6x）；600ms 慢整理期间提交/重置 <0.2ms（`tests/state_optimization_log.txt`） |
| 长历史真实 HTTP | gunicorn 同款 CMD + `tests/bench_http_history.py`（N=400） | **14/14 PASS**；构造 400 笔历史 8.6s；`GET /api/state` 中位 8.4ms/134.7KB；8s 内 762 次轮询 + 25 轮提交零不变量错误；4 线程压测中 `POST /api/reset` 18.8ms 成功且后续 3424 次轮询全部合法（`tests/http_history_bench_log.txt`） |
| 优化后全量回归 | `test_engine.py` + `verify_drill.py` + `live_smoke.py` + 两套 jsdom | **15/15、52/52、22/22、17/17、9/9 全部通过**；gunicorn 日志无 error/traceback |

本次优化的两个指定并发剧本实测结论：

- **慢查询期间提交与锁交接**：1000 笔历史 + T1001 持 R1（捕获时点 R1=1100、T1001 active）；把锁外历史整理注入 600ms 延迟后发起 `GET /api/state`；整理期间主线程提交 T1001（R1→1200、放锁）并开启 T1002 改 R1 +1 接手。慢查询响应仍定格为 `R1=1100 / 锁主 T1001 / T1001 active 持 R1 / 明细 committed=1100、private=1200`，事务列表恰为 T1..T1001 升序、不含捕获后才开的 T1002；并发提交实测 0.04ms、交接 0.03ms。
- **慢查询期间重置与事务号复用**：500 笔 R2 历史（R2=580）的慢查询整理期间执行 `reset()` 并用复用编号重建 T1/T2 经典环；在途旧查询完整返回旧代 500 笔事务、`R2=580`、旧代 T1 为已提交的 `R2+1`（未被新代等待中的 T1 覆盖）、无环；重置耗时 0.09ms。慢查询结束后的新查询正确看到新代经典环与种子库存。

试跑中发现并修复了 **1 个真实前端缺陷**：诊断卡「确认」按钮的 `data-cycle` 在按钮上，而 `confirmCycle` 误从 `.cycle-card` 读取 `dataset.cycle`（卡片上是 `data-cycle-card`），会导致点击确认静默返回；jsdom 点击测试首先暴露该问题，已改为从按钮读取并复跑全部 UI 检查通过。

两个指定剧本的实测结论（摘要）：

- **解环**：`T1(R1+10 持锁) / T2(R2+5 持锁) → T1 等 R2、T2 等 R1`；诊断建议 T2（各 1 行并列，选后开）；确认后 T2 回滚（`R2+5` 撤销、公共值不变），T1 在 R2 的排队请求以 FIFO 接手（私有 `R2=78`），T1 提交后公共 `R1=110、R2=78`、锁释放。
- **建议过期**：诊断指纹 `[[T1,R2,T2],[T2,R1,T1]]` 后手动回滚 T1 → T2 获 R1、环消失；用旧指纹确认得到 `409 cycle_changed`，T2 仍为 active、其 `R2+5/R1-3` 改动与 R1/R2 锁、公共库存全部原样；重新诊断返回无环；篡改指纹同样被拒。环外新增 T3 改 R3 后，旧指纹确认仍成功且 T3/R3 不受影响。

---

## 6. 文件清单

```
docker-compose.yml          # Compose 启动（web 服务 + 端口 + healthcheck）
Dockerfile                  # python:3.12-slim + gunicorn 单 worker/gthread
requirements.txt            # Flask 3.1.3 / gunicorn 23.0.0
.dockerignore .gitignore
run.py                      # 本地 python run.py 入口
wsgi.py                     # 容器 gunicorn 入口 wsgi:app（启动即预载经典场景）
app/
  __init__.py
  engine.py                 # 线程安全行锁引擎 + 等待图诊断 + 指纹复核（约 670 行）
  web.py                     # Flask 路由 / JSON API / 错误映射
  templates/index.html       # 演练页骨架
  static/styles.css         # 样式（响应式）
  static/app.js              # 轮询渲染、诊断快照、确认过期处理、事务操作
tests/
  test_engine.py            # 15 项引擎单测
  test_snapshot_history.py  # 6 项快照长历史优化回归（字段契约/时点一致性/慢查询并发）
  verify_drill.py           # 52 项端到端试跑（解环/过期/环外/FIFO/上限）
  live_smoke.py             # 对运行中服务的 22 项真实 HTTP 冒烟（stdlib）
  bench_state_lock.py       # 持锁工作量 vs 历史长度对照 + 慢查询提交/重置并发实测（29 项核对）
  bench_http_history.py     # 真实服务长历史 + 轮询/变更/重置并发 HTTP 实测（14 项核对）
  ui_jsdom_check.js         # jsdom 点击确认 + 过期卡 DOM 验证（17 项）
  ui_form_check.js          # jsdom 表单/提交链路验证（9 项）
  verification_log.txt      # verify_drill 实测输出
  python_test_log.txt       # 单测 + 快照回归 + 端到端回归输出
  state_optimization_log.txt# 持锁工作量对照表 + 慢查询并发实测输出
  http_history_bench_log.txt# 真实 gunicorn 长历史并发 HTTP 实测输出
  live_smoke_log.txt        # 真实 HTTP 冒烟输出
  ui_dom_log.txt / ui_form_log.txt  # DOM 验证输出
```

---

## 7. 余项与设计取舍（如实说明）

1. **锁模型是进程内仿真，不是直连真实 RDBMS。** 题目要求的「同行严格 FIFO 授锁」「按改动行数/开启顺序的建议算法」「确认时环内指纹复核」都是确定性教学语义；真实 PostgreSQL/MySQL 的行锁等待队列授锁顺序与死锁受害者选择由数据库内部策略决定，不提供这里所需的可审计 FIFO 与自定义建议。因此 `engine.py` 用 `RLock + 每行列锁 + FIFO 队列` 精确建模数据库行锁的关键概念（X 锁、锁持有到事务结束、等待队列、wait-for graph、死锁环、回滚级联），并在代码注释中给出对应关系。若后续要接真实 PostgreSQL，可把 `LockDrill` 的锁/队列层替换为「每事务一个连接 + `SELECT ... FOR UPDATE`/`UPDATE` 阻塞」，诊断与确认层可复用。
2. **状态在内存、单进程。** Compose 固定 gunicorn `1 worker`；重启容器或点「重置演练」即清空。没有引入数据库/Redis 持久化——对一次演练足够，也避免多 worker 状态分裂。
3. **本沙箱无法实际执行 Docker。** 本次交付环境仍无 `docker` / `docker compose` 二进制、无 `/var/run/docker.sock` 与 dockerd（非 root、无 sudo），因此未能在本机 `docker compose up --build`；`docker-compose.yml` 已通过 PyYAML 解析（服务/端口/健康检查/构建上下文正确），`requirements.txt` 的三个固定版本已从 PyPI 实际安装。替代验证与容器完全同构：用 Dockerfile CMD 的同款命令 `python3 -m gunicorn -w 1 -k gthread --threads 16 -b 0.0.0.0:8000 wsgi:app`（gunicorn 23.0.0 + Flask 3.1.3，Python 3.11）真实起服，通过 22 项 HTTP 冒烟、14 项长历史并发 HTTP 核对、17+9 项 jsdom 检查，以及全部 Python 回归。在装有 Docker 的机器上执行 `docker compose up -d --build` 即可复现（镜像基础为 Python 3.12）。
4. **未做真实浏览器截图/录屏**；改用 jsdom 执行真实 `app.js` 并对接真实后端完成点击链路验证（过程中确实抓到并修复了一个点击 bug）。
5. 库存调整只接受非零整数，未强制「库存不能为负」之类业务约束——本演练焦点是锁与环；如需可在 `modify` 中加可用量校验。
6. 最多 4 笔**同时开放**的事务；已提交/回滚的事务保留在页面「已结束」记录与事件日志中，开启新事务只受开放数限制，事务序号单调不复用（便于日志与指纹稳定）。若同时存在多个互不相交的等待环（4 笔事务可组成两个 2 环），诊断面板会为每个环各出一张建议卡，确认互不影响。
7. **本次优化只消除了 `/api/state` 持锁取数随历史增长的问题，没有裁剪响应体。** 按「沿用原响应字段和展示规则」的要求，`transactions` 仍全量返回所有已结束事务、前端「已结束」列表仍全量渲染；历史极长（数千笔）时单次轮询的锁外整理 + JSON 体积仍为 O(N)（实测 N=4000 约 1.3MB、锁外整理约 19ms，且不持引擎锁）。另外各写操作响应（开事务/修改/提交/回滚/场景）仍按原契约携带一份完整 `state`，其序列化同样在锁外、不增加锁内工作量；若未来历史达到数万笔，可进一步给已结束列表加分页/限量或把写操作响应中的冗余 `state` 去掉（前端操作后本就会重新轮询），但那会改变响应体积/展示规则，需另行评估。
8. 快照的一致性是**单进程内存语义下的时点一致**：锁内捕获与锁外整理之间允许并发提交/重置，靠固化视图 + 代际列表引用保证整份响应不串时点；它不提供跨进程或持久化快照（与第 2 条的单进程模型一致）。
