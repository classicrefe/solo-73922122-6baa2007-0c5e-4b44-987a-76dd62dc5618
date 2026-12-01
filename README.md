# 匿名审稿换审服务（FastAPI + SQLite）

评审人被作者认出后，编辑登记回避：该评阅人与该稿的派单立即作废（含已交回、
且不再计数），系统异步求解补派。每稿固定两人评阅，同一稿不重复派给同一人，
补派受评阅人在本批的评阅限额与禁配关系约束。

本次新增：**终审不记名表决**。主持人按稿号从本批评阅人中选定投票人并发放投票码，
投票人凭码投同意/反对，开票前可改投（每次投票发新回执）；开票时以落库那一刻的
回避名单为准剔除回避者及其票，同意票严格超过未回避名单半数才建议录用；开票后
投票人可凭回执核对自己的票有没有计入。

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
- **表决（新增）**
  - `ballots` 每稿一场表决：`open`（收票中）/ `tallied`（已开票）
  - `ballot_voters` 投票人名单：评阅人 ↔ 投票码（只记"谁领了码"，永不含选项）
  - `votes` 当前有效票（一人一行，改投即覆盖）；**开票时整表删除**
  - `receipts` 回执台账：每次投票（含改投）发一张；开票时统一结算
    `counted`（1 计入 / 0 未计入）并清空 `voter_id`、`choice`
  - `tally_results` 开票结果（同意/反对/未回避人数/计入票数/结论），与清票同事务落库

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

### 终审不记名表决（新增）
1. **发码**：`POST /api/ballots` 按稿号开立表决，从本批评阅人中选定投票人，
   每人签发一个随机投票码（`VC-xxxxxxxx`）；已登记对该稿回避的人不能入选，
   同稿只能开立一场。
2. **投票/改投**：凭码投 `agree`/`disagree`；开票前可改投，**每次投票都发
   新回执**（`RCPT-…`，旧回执留痕待结算）；已登记回避者投票被拒（409）。
3. **进度**：`GET …/progress` 只报两个数字——有效已投人数（未回避者的当前票）
   与未回避人数，不暴露任何选项信息。
4. **开票（`POST …/tally`，单事务一次生效）**：
   - 以**开票落库时**的回避名单为准，剔除回避者及其票；被改投替换的旧票不计；
   - 同意票**严格超过未回避名单半数**（`agree * 2 > eligible`）才建议录用；
   - 同事务内：写入 `tally_results`、回执结算（计入 1 / 未计入 0）、
     **删除 `votes` 并清空 `receipts` 的 `voter_id`/`choice`**——库中不再存在
     任何把投票人或投票码与选项或回执相连的记录；
   - 事务失败整体回滚：原票保留，仍可改投，故障恢复后可重试；
   - 已开票再调开票接口**返回首次落库的原结果**（幂等），且停收票（投票 409）。
5. **核对回执**：`GET …/receipts/{receipt}` 只回答"是否计入"
   （计入 / 未计入：被替换或投票人回避），不泄露选项与投票人；
   结果与回执结算持久化在 SQLite，**重启后仍可查结果、核对回执**。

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
| POST | `/api/ballots` | 开立表决：按稿号选定投票人并发放投票码（201） |
| POST | `/api/ballots/{mid}/votes` | 凭投票码投同意/反对；开票前可改投，每次发新回执 |
| GET | `/api/ballots/{mid}/progress` | 收票进度：仅有效已投人数与未回避人数 |
| POST | `/api/ballots/{mid}/tally` | 开票：剔除回避者及其票，公布票数与结论（幂等） |
| GET | `/api/ballots/{mid}` | 表决状态 / 开票结果 |
| GET | `/api/ballots/{mid}/receipts/{receipt}` | 凭回执核对：只查该票是否计入 |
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

## 四、/docs 试终审表决（改投、开票前回避、核对回执）

以下每步对应 `/docs` 里一个接口的 "Try it out"（以 M3 为例）：

1. **开立表决发码**：`POST /api/ballots`，body：
   `{"manuscript_id": "M3", "reviewer_ids": ["R1", "R2", "R3", "R4"]}`
   → 201 返回四个投票码（`VC-…`），记下 R2、R4 的码。
2. **投票**：`POST /api/ballots/M3/votes`，用四个码分别投
   `agree / disagree / agree / disagree`（body：`{"code": "VC-…", "choice": "agree"}`），
   每次返回一张回执（`RCPT-…`），都记下来。
3. **改投**：用 R4 的码再投一次 `agree` → 返回 `changed: true` 和**新回执**，
   旧回执作废。
4. **进度**：`GET /api/ballots/M3/progress` → `{"cast": 4, "eligible": 4}`，
   只有人数，没有选项。
5. **开票前回避**：`POST /api/recusals`，body：
   `{"reviewer_id": "R2", "manuscript_id": "M3", "reason": "利益冲突"}`
   → 再用 R2 的码投票返回 409；进度变为 `{"cast": 3, "eligible": 3}`。
6. **开票**：`POST /api/ballots/M3/tally` →
   `agree=3, disagree=0, eligible=3, conclusion=recommend_accept`
   （R2 的反对票被剔除；3 > 3/2 建议录用）。再调一次返回**完全相同**的结果；
   此时再投票返回 409。
7. **核对回执**：`GET /api/ballots/M3/receipts/{receipt}` 逐个核对——
   R1/R3/R4 新回执 `counted: true`；R4 第一张（被替换）与 R2（回避者）
   `counted: false`。
8. **严格过半**：另开 `M5` 一场，4 名投票人投 2 同意 1 反对 1 弃权，
   开票得 `conclusion: recommend_reject`（同意恰为半数 2/4，未超过）。
9. **重启后核对**：`docker compose restart`（或本地重启进程）后，
   `GET /api/ballots/M3` 与回执核对结果不变。

## 五、测试与实测结果

- 求解器单测（纯函数，8 个用例）：
  `python -I tests/test_solver.py` —— **8/8 通过**，覆盖禁配不配对、
  同人不重派、限额约束、逐稿缺评、未领原单保留、双稿缺评同时补齐、作废单忽略。
- 表决服务级单测（临时库，16 个用例）：
  `python -I tests/test_ballot.py` —— **16/16 通过**，覆盖：
  发码一人一码/重复开立 409/未知稿件与评阅人 404/回避者不能入选/名单去重；
  改投发新回执且一人一票/无效码与非法选项/回避者不能投票/进度只报两个数；
  开票剔除回避者与被替换票/严格过半（2/4 不录用）/原子清库（votes 清空、
  receipts 无 voter_id 与 choice）/重试幂等/开票后停收票/
  **注入故障后开票回滚、原票保留可改投、恢复后重试成功**/重启后结果与回执可查。
- 端到端场景（需先起服务）：
  `python -I tests/e2e_scenarios.py` —— **46/46 项检查通过**，五个场景：
  - A 回避即时作废（含已交回不计数）+ 成功补派 + 新旧单号规则（13 项）
  - B 1.5s 求解窗口内领取 `ORD-005`、交回 `ORD-003`，作业完成后两单保留、
    状态不变、全批零缺评（7 项）
  - C 全员禁配导致 M1 缺 1：报告逐稿缺评、不产生新单，手工派单仍被
    禁配/重复规则拦截（5 项）
  - D 限额拦截、重复领取 409、未知单号/评阅人 404（5 项）
  - E 终审表决：发码、改投发新回执、开票前回避剔除、开票结论、
    回执核对（计入/被替换/回避者）、重试幂等、停收票、严格过半（16 项）
- 重启持久化实测：开票后关停进程重起（同一 SQLite 文件），
  `GET /api/ballots/M3` 仍返回 `agree=3, disagree=0, eligible=3,
  recommend_accept`，计入/未计入回执核对结果不变，投票仍返回 409。
- 开票后库内实测：`votes` 表 0 行；`receipts` 表 `voter_id`、`choice`
  全为 NULL，只剩回执与 `counted` 标志。

## 六、余项与边界说明

- 单批次模型：库内只维护一个活动批次，换批次用 `/api/admin/reseed` 重置；
  多批次并行可在表上加 `batch_id` 扩展。
- 同一时刻只允许一个 `running` 换审作业（重复启动返回 409），避免两份补派方案竞争。
- 表决每稿一场、投票人名单开立时确定，不支持中途增删投票人
  （回避会自动剔除，属于"减员"）；如需增补可另开新稿或扩展接口。
- 投票码与回执为随机串，无鉴权；定位是编辑后台内部接口，上生产需加
  鉴权、HTTPS 与审计日志，投票码分发渠道（邮件/线下）不在本服务范围内。
- 开票失败场景通过单测注入故障验证（事务回滚、原票保留）；
  线上真实故障（如磁盘写满）同样依赖单事务语义，恢复后重试即可。
- 求解器为内存最大流（Edmonds–Karp），面向单批几十到几百稿规模；更大规模可
  换 OR-Tools 最小费用流，接口与目标函数不变。
