# 匿名审稿换审服务（FastAPI + SQLite）

评审人被作者认出后，编辑登记回避：该评阅人与该稿的派单立即作废（含已交回、
且不再计数），系统异步求解补派。每稿固定两人评阅，同一稿不重复派给同一人，
补派受评阅人在本批的评阅限额与禁配关系约束。

## 一、做成的功能

### 数据模型（SQLite，WAL 模式）
- `manuscripts` 稿件（每稿 `reviews_needed = 2`）
- `reviewers` 评阅人（`quota` = 本批有效派单上限）
- `forbidden_pairs` 禁配关系（回避登记后写入，永久不再配对）
- `assignments` 带单号的派单：
  - 状态 `pending`（未领）/ `claimed`（已领）/ `submitted`（已交回）/ `void`（作废）
  - 类别 `original`（原派单）/ `replacement`（补派单）
  - 部分唯一索引保证同一稿对同一人至多一张有效单
- `order_numbers` 单号台账：`in_use` / `returned`（旧号退回、不再发用）
- `recusals` 回避登记及本次作废的单号
- `reassignment_jobs` 换审作业及求解报告

### 业务规则落地
1. **回避即时生效**：登记 `(评阅人, 稿件)` 禁配，该对所有有效派单立即置
   `void`，单号退回；已交回的那份同步作废、不再计入该稿评阅份数。
2. **其余单保留**：已领/已交/未领的其他派单一律不动。
3. **补派目标（字典序）**：
   - 先使全批缺评总份数最少（最大流最大化有效派单）；
   - 再尽量保留未领的原派单——保留一张未领原单至多占用一个限额单位，
     弃用它至多换回一个补位，不可能提高总填充量，因此"全部保留 + 最大流补余"
     对两个目标同时最优（见 `app/solver.py` 顶部说明）。
4. **单号规则**：未改派的单沿用原号；换人补派发新号（`ORD-001` 起的单调
   高水位号），被作废的旧号标记 `returned` 永不复用。
5. **补不齐**：作业报告逐稿给出缺几份（`shortages`），回避照常生效；
   手工派单接口同样会被禁配/重复/限额拦截。
6. **求解与业务并行**：换审是异步作业（后台线程）。求解期间领取/交回接口
   正常服务；最终方案在应用事务内基于**当前**数据库状态重新计算，
   生效前新领的单必然保留。SQLite 全部写操作走 `BEGIN IMMEDIATE`，
   配合 WAL，领取/交回与作业应用串行化且不阻塞读。

### 接口（启动后见 `/docs` 交互式试用）
| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/health` | 健康检查 |
| GET | `/api/batch` | 整批状态：逐稿有效单/缺评、各人限额占用、单号台账 |
| POST | `/api/recusals` | 登记回避并立即作废相关派单 |
| POST | `/api/reassignments` | 启动换审作业（`delay_ms` 可模拟求解耗时），202 返回作业号 |
| GET | `/api/reassignments/{id}` | 轮询作业：保留单号、新单、退回号、逐稿缺评 |
| POST | `/api/orders/claim` | 领取未领单（校验状态、限额） |
| POST | `/api/orders/submit` | 交回已领单 |
| POST | `/api/orders` | 手工加一条原派单（校验禁配/重复/限额） |
| PUT | `/api/reviewers/quota` | 调整评阅人本批限额（构造场景用） |
| POST | `/api/admin/reseed` | 清空并重新灌入示例批次 |
| POST | `/api/admin/shutdown` | 关停本进程（无鉴权的内部/测试环境用） |

## 二、启动方式

### Docker Compose（要求方式）
```bash
docker compose up --build
# 打开 http://localhost:8000/docs 试用
```
SQLite 数据存放在命名卷 `review-data`（容器内 `/data/reviews.db`）。

### 本地直跑（本环境无 Docker 时的等价方式）
```bash
python3 -m venv --without-pip .venv   # 再装入 pip 后
.venv/bin/pip install -r requirements.txt
REVIEW_DB_PATH=./data/reviews.db .venv/bin/python -m uvicorn app.main:app --port 8000
```

## 三、/docs 试换审脚本（示例批次 B1）

种子数据：5 稿 × 2 单共 10 张；`ORD-001`（R1→M1）已交回、`ORD-002`/`ORD-003`
已领，其余未领；R1 与 M2 已有一条历史禁配。

1. `POST /api/recusals`，body：`{"reviewer_id": "R1", "manuscript_id": "M1", "reason": "身份暴露"}`
   → 返回 `voided_order_nos: ["ORD-001"]`；`GET /api/batch` 可见 M1 缺 1、旧号 returned。
2. `POST /api/reassignments`，body：`{"delay_ms": 0}` → 拿 `job_id`。
3. `GET /api/reassignments/{job_id}` → `new_orders` 为一张发往 M1 的新单
   （新号 `ORD-011`，评阅人不是 R1），`shortages` 为空，其余 9 个原号在
   `kept_order_nos` 中沿用。
4. 求解期间领单演示：换审时传 `{"delay_ms": 3000}`，作业运行期间调
   `/api/orders/claim` 与 `/api/orders/submit`，完成后确认这些单出现在
   `kept_order_nos` 且状态不变。
5. 补不齐演示：先 `PUT /api/reviewers/quota` 收紧限额，或对 M1 登记多条回避，
   再跑换审，报告里会出现 `"shortages": {"M1": 1}`。

## 四、测试与实测结果

- 求解器单测（纯函数，8 个用例）：
  `python -I tests/test_solver.py` —— **8/8 通过**，覆盖禁配不配对、
  同人不重派、限额约束、逐稿缺评、未领原单保留、双稿缺评同时补齐、作废单忽略。
- 端到端场景（需先起服务）：
  `python -I tests/e2e_scenarios.py` —— **30/30 项检查通过**，四个场景：
  - A 回避即时作废（含已交回不计数）+ 成功补派 + 新旧单号规则（13 项）
  - B 1.5s 求解窗口内领取 `ORD-005`、交回 `ORD-003`，作业完成后两单保留、
    状态不变、全批零缺评（7 项）
  - C 全员禁配导致 M1 缺 1：报告逐稿缺评、不产生新单，手工派单仍被
    禁配/重复规则拦截（5 项）
  - D 限额拦截、重复领取 409、未知单号/评阅人 404（5 项）

## 五、余项与边界说明

- 单批次模型：库内只维护一个活动批次，换批次用 `/api/admin/reseed` 重置；
  多批次并行可在表上加 `batch_id` 扩展。
- 同一时刻只允许一个 `running` 换审作业（重复启动返回 409），避免两份补派方案竞争。
- 未实现身份认证/多用户权限，定位为编辑后台内部接口；上生产需加鉴权与审计日志。
- 求解器为内存最大流（Edmonds–Karp），面向单批几十到几百稿规模；更大规模可
  换 OR-Tools 最小费用流，接口与目标函数不变。
