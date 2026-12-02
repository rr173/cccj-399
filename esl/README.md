# 电子价签（ESL）跨门店调拨后台

小店使用**可跨门店转借**的电子价签，同一块签在任一时刻只有一个实际挂牌点。
本服务实现总部后台的**换价**与**展签移交**，纯 Python 标准库实现（零依赖，Python ≥ 3.9）。

## 运行

```bash
cd esl
python3 run.py --db esl.db --port 8080
# 浏览器打开 http://127.0.0.1:8080/ 使用演示前端（确定性模拟终端 + 逻辑时钟）
```

```bash
python3 -m unittest discover -s tests   # 91 个测试（含 37 个检修许可测试）
python3 examples/scenario.py            # 示例场景（甲店10元 → 乙店8元 → 甲店凭据迟到）
python3 examples/scenario.py --decommission   # 门店清退示例（见下文）
python3 examples/maintenance_scenario.py       # 检修许可全流程（含离线/撤销竞态/重启/清退续办）
```

## 需求到设计的映射

| 需求 | 实现 |
| --- | --- |
| 同一时刻只有一个挂牌点 | 每块标签最多一个未关闭的 `Assignment`；挂牌前必须退回/调拨 |
| 门店当天离线改本店价格 | 改价单携带门店本地 Lamport 逻辑时间，事后同步；落在本店租用窗口内即补录 |
| 写入确认可晚于退回/调拨消息 | `WriteConfirmed` 按改价单归属的**旧租用**补入历史（补票），不污染新门店当前价 |
| 查询当前在架价 + 已核对历史区间 | `GET /current`（confirmed 与 pending 分列）、`GET /history`（仅由确认产生） |
| 总部纠正特定历史展示批 | `POST /corrections` 标记区间 `corrected`，历史不篡改、只退出理赔依据 |
| 只有实际展示的价格可理赔 | 理赔依据 = 已确认且未纠正的显示区间；只下发未确认的价格不算 |
| 新标签不承接旧价责任 | 理赔依据按 `(物理签, 门店)` 隔离，换签（礼券/货架更换）天然隔离 |
| 不能拿当前价格倒算旧显示 | 事件溯源：历史只来自事件日志重放；调拨后新门店 `confirmed=null` 直到自己确认 |
| 允许旧写入事实补票 | 迟到的确认可接受；确认还能携带改价单信息一并补录 |
| 禁止旧门店生成新上架价 | 退回/调拨后，旧门店逻辑时间**晚于**租用结束的开价一律 `REJECTED` 并留痕 |
| 确定的模拟终端与逻辑时钟 | `esl_service/simulator.py`（后端/测试）+ 前端 `app.js` 同款实现 |
| 终态与待发送同价必须可区分 | 改价单状态机 `PENDING/CONFIRMED/REJECTED`，查询分列展示 |
| 重启后跟踪消费者凭据 | 全部事实落 SQLite 事件日志，启动时重放恢复 |

## 核心概念

- **逻辑时钟**：总部、门店、手持终端各持 Lamport 时钟；消息携带 `{counter, node}`，
  接收方 `observe` 合并。退回/调拨消息可带 `reported_ltime`（门店上报的本地时钟），
  使离线窗口判断有因果依据。
- **改价单**：`PENDING → CONFIRMED / REJECTED`。门店只能为当前挂在本店的标签开价；
  例外是退回前离线开的单（逻辑时间落在已关闭租用的 `[start, end]` 窗口内），允许补录。
- **写入确认（补票）**：必须引用已知改价单，或携带改价单完整信息（`change_id +
  change_ltime + price`）以便补录——即"已验证的旧写入事实"。价格不符、改价单已被拒、
  重复确认都会被拒并留痕。
- **显示区间（历史展示批）**：只由已接受的确认产生，按写入逻辑时间排序，随下一段
  写入或租用结束而封闭；迟到的确认会按时间**插入**旧租用的正确位置。
- **消费者凭据（理赔）**：`POST /claims` 登记时判定 `VALID/INVALID` 并持久化；
  可附 `seen_ltime` 限定展示窗口。纠正不回溯已登记的凭据，但查询会标注
  `basis_currently_corrected`。

## 门店清退（退出电子价签服务）

门店退出后，总部需要清除它在电子价签服务里的业务资料，同时让其他门店继续使用
原来的数据库与价签，并保证**已经批准且尚待付款的理赔仍能结清**。

### 流程与语义

1. **清退前登记待付款项**：用现有有效理赔凭据 `POST /api/payments` 登记，
   请求给出付款编号与金额（元或分）。一个有效理赔只能对应一笔付款；重复登记
   （同凭据换编号）被拒；用同一付款编号重放是幂等。`POST /api/payments/{id}/settle`
   登记结清（只改状态，不对接真实支付渠道）。
2. **受理清退** `POST /api/decommissions {store_id}`：受理即**冻结**该店，随后在
   同一请求内完成清理并返回 `COMPLETED`。冻结后：
   - 旧终端的改价、写入确认、历史更正、理赔登记一律拒绝，且不会把该店资料
     重新写回数据库；
   - 原门店编号不能再注册（再次 `POST /api/stores` 返回 409）；
   - 该店仍挂牌的标签被退回/释放，可立即被其他门店正常挂牌；
     早先已转到别店的标签不受影响。
3. **只保留冻结时尚待付的付款单**，字段仅：付款编号、门店编号、金额、付款状态。
   冻结前已结清的付款单、原票、展示价、原凭据关联都不保留。清退完成后仍可凭
   付款编号 `GET /api/payments/{id}` 查询并 `POST /api/payments/{id}/settle` 结清。
4. **不可恢复**：完成前会物理删除该店全部事件、清除凭据关联，并对 SQLite 文件
   执行 `secure_delete + VACUUM`，再检查数据库原始字节中不再含该店独有标识
   （门店名称、终端号、改价/确认/挂牌/区间/凭据/更正单号）及无 journal/wal/shm
   中间文件。全部验证通过后才写 `COMPLETED`。此后旧查询、`/api/state`、`/api/events`
   都看不到该店资料；总部仍可用 `GET /api/decommissions/{store_id}` 按门店编号
   查清退结果。
5. **中断可续**：冻结与待付快照在同一事务落盘（状态 `FROZEN`）；清理或验证中途
   进程中断，重启后服务看到 `FROZEN` 会从当前阶段继续。只要数据库里仍能恢复该店
   资料、待付快照丢失或已受理的结清未反映在冻结快照中，就**不会**报告完成。
6. **并发顺序**：清退与付款登记/结清共用同一把命令锁，按实际受理顺序落定——
   冻结前受理的登记进入待付快照，冻结后受理的登记被拒，冻结前已结清的付款不保留。
7. **其余门店照常**：其他门店现有价签、当前价、历史、理赔与之后收到的正常确认
   全部照常工作；既有 SQLite 数据库无需人工重录即可直接接续。

> 存储边界为服务管理的文件（SQLite 数据库及其 journal/wal/shm 等中间文件）。
> 外部备份或已经被复制走的数据不在本服务清理范围内。

### HTTP 入口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/payments` | 登记待付款项 `{payment_id?, store_id, claim_id, amount|amount_cents}`；`payment_id` 省略时由总部生成 |
| GET | `/api/payments?store_id=` | 列出付款（含清退保留的付款单） |
| GET | `/api/payments/{payment_id}` | 查询付款（清退后仍可查） |
| POST | `/api/payments/{payment_id}/settle` | 登记结清（幂等，只改状态） |
| POST | `/api/decommissions` | 受理清退 `{store_id}`；别名 `POST /api/stores/{id}/decommission` |
| GET | `/api/decommissions/{store_id}` | 清退结果 + 保留的付款单；别名 `GET /api/stores/{id}/decommission` |

### curl 速览

```bash
B=http://127.0.0.1:8080
# 清退前：凭有效理赔登记待付款项（含付款编号与金额），并可先结清一笔
curl -X POST $B/api/payments -d '{"payment_id":"PAY-1","store_id":"jia","claim_id":"T-1","amount":10}'
curl -X POST $B/api/payments/PAY-1/settle
# 受理清退：冻结 -> 清理 -> 完成
curl -X POST $B/api/decommissions -d '{"store_id":"jia"}'
# 清退后按门店编号查结果；凭付款编号查询/结清尚待付的款项
curl $B/api/decommissions/jia
curl $B/api/payments/PAY-2
curl -X POST $B/api/payments/PAY-2/settle
# 原门店编号不能再注册（409 STORE_DECOMMISSIONED）
curl -X POST $B/api/stores -d '{"store_id":"jia","name":"甲店"}'
```

### 运行说明

```bash
python3 run.py --db esl.db --port 8080            # 原有数据库直接接续
python3 -m unittest discover -s tests             # 全部测试
python3 examples/scenario.py --decommission       # 清退示例
```

- 清退在 HTTP 请求内同步完成；若进程在冻结后被杀掉，重启同一 `--db` 会自动继续。
- 建议不要在服务运行期间用外部工具改写该 SQLite 文件；`/api/admin/reset` 仅用于演示。
- 付款状态只有 `PENDING` / `SETTLED`，不对接真实支付渠道；前端无需改动。

## 检修许可与门店可用数量下限

营业期间维修员需要轮流检修电子价签。本模块在既有事件溯源后台上增加
**检修许可（Maintenance Permit）**：总部按店设置最少可用价签数，
维修终端凭许可离线作业，总部与终端都能在重启后继续未结束的检修。
全部新事实仍写入同一个 SQLite 事件日志（新事件类型，老数据库直接接续）。

### 核心规则

- **可用数量**：某店"在架（有未关闭挂牌）且没有未解除检修许可"的价签数。
  许可状态为 `COMPLETED` / `REVOKED` 即已解除；`ISSUED` /
  `REVOKE_REQUESTED` / `STARTED` 均未解除，对应签不可用。
- **下限**：`POST /api/stores/{id}/min-available` 设置，默认 `0`。
  系统始终维护不变量 `可用数 ≥ 下限`（仅对仍营业、未清退的门店）。
- **签发即扣**：对一块**在架**签签发许可的同一事件立即把它从可用中扣除，
  不需要等终端开工回报。签发前校验 `扣减后可用 ≥ 下限`，否则
  `409 FLOOR_BREACH`，不写任何事件。
- **一签一许可**：同一物理签同时只能有一个未解除许可，重复签发
  `409 PERMIT_ALREADY_OPEN`；同一申请编号（`permit_id`）重送只返回原许可。
- **四类操作的下限守卫**（全部在发出事件前完成校验，拒绝即无部分变更）：
  - 签发许可：目标签原本可用，可用数 −1；
  - 设置下限：新下限不得高于当前可用（`FLOOR_EXCEEDS_AVAILABLE`）；
  - 退回在架签：若该签是普通可用签，可用数 −1 后仍须 ≥ 下限；
    带未解除许可的签本就不计可用，退回不改变可用数；
  - 调拨：先按源店退回规则预检（整笔调拨先校验后发事件，被拒不产生
    "已退回未挂牌"）；目标店挂牌只可能增加/不变可用数，不会破下限。
- **许可随物理签走**：调拨后许可记录不变，`current_store_id` 随挂牌点
  重算，签在新店仍因该许可不可用；完工/作废后在新店恢复可用。
- **门店清退的衔接**：清退仍按原约定冻结、物理删除该店业务事件并释放挂牌；
  但检修许可事件属于**物理签生命周期事实**，清理时显式保留
  （`PERMIT_EVENT_TYPES` 不参与删除、字节残留扫描与"残留事件"判定）。
  清退后未解除的许可继续有效：标签被释放，之后挂牌到任何门店，
  许可仍跟随并扣减该店可用；终端仍可回报完工/作废。

### 许可状态机与离线竞态

```
签发 ──► ISSUED ──总部请求撤销──► REVOKE_REQUESTED ──终端 ACK(未开工先作废)──► REVOKED(恢复可用)
           │                            │
           │                            └──终端 DENIED(本地已先开工)──► STARTED ──完工回报──► COMPLETED(恢复可用)
           └──终端 START 回报──────────► STARTED ──完工回报──────────────────────────────► COMPLETED
```

- 总部只能对**自己已知未开工**（`ISSUED`）的许可请求撤销；已收到开工回报后
  再撤销返回 `409 PERMIT_ALREADY_STARTED`。
- 撤销请求是一条独立消息（带 `revoke_id`），终端通过
  `GET /api/terminal/{tid}/sync` 的 `revoke_requests` 拉取；在收到终端
  `REVOKE_ACK` / `REVOKE_DENIED` 之前，总部一直保留该待裁定请求
  （即使开工回报先到、状态已变 `STARTED`）。
- **撤销与离线开工相遇时，以终端本地动作日志实际先完成的动作为准**：
  - 终端处理撤销时本地已是 `STARTED` → 回 `REVOKE_DENIED`，撤销无效，
    许可等完工；
  - 本地仍是 `RECEIVED` → 置本地 `VOIDED` 并回 `REVOKE_ACK`；此后终端
    对该许可的 `start` 一律本地拒绝，即使 sync 重新下发旧许可也不能开工。
- **恢复可用性只有两条路径**：终端确认作废（`REVOKED`）或收到实际完工回报
  （`COMPLETED`）。撤销请求本身、`DENIED`、开工回报都不恢复可用性。
- **乱序与重送**：
  - `COMPLETE` 可先于 `START` 到达：先置 `COMPLETED` 恢复，迟到的
    `START` 只补记事实、不回退终态；
  - 旧许可的回报可能晚于新许可签发：所有回报按 `permit_id` 路由，
    旧消息绝不触碰新许可；同一物理签的可用扣减始终只来自当前未解除许可；
  - 每条终端回报带稳定 `message_id`，总部按消息编号幂等去重
    （重送返回 `duplicate:true`，不重复落事件）；同一 `message_id`
    用于不同许可/类型返回 `MESSAGE_ID_CONFLICT`；
  - 所有状态在 SQLite 事件日志中，总部重启重放恢复；终端本地另有
    SQLite（许可快照 + 发件箱 + 动作日志），新进程打开同一文件即"终端重启"，
    未发送消息在下次 `sync` 按原 `message_id` 补发。

### HTTP 入口（检修部分）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/stores/{store_id}/min-available` | 设置最少可用数 `{min_available}`（非负整数，默认 0）；返回该店可用性 |
| GET | `/api/stores/{store_id}/availability` | 单店可用数量、下限、在架/检修明细与 `floor_satisfied` |
| GET | `/api/availability` | 全部在营门店的可用性汇总 |
| POST | `/api/permits` | 签发许可 `{label_id, permit_id?, terminal_id?}`；`permit_id` 即申请编号，重送幂等；`terminal_id` 默认 `TERM-MAINT-1` |
| POST | `/api/permits/{permit_id}/revoke` | 总部请求撤销未开工许可 `{revoke_id?}`（重复请求幂等） |
| GET | `/api/permits?label_id=&store_id=&status=&terminal_id=` | 许可列表（`store_id` 按标签当前所在店过滤） |
| GET | `/api/permits/{permit_id}` | 许可详情：状态、撤销、开工/完工/裁定回报与可用性影响 |
| GET | `/api/labels/{label_id}/permits` | 某物理签的全部许可（含已解除） |
| GET | `/api/labels/{id}/current` | 在架价之外新增 `maintenance` 字段（当前未解除许可或 null） |
| GET | `/api/terminal/{terminal_id}/sync` | 终端拉取：`permits`（全量快照）+ `revoke_requests`（待裁定撤销） |
| POST | `/api/terminal/{terminal_id}/reports` | 终端回报：单条回报对象或 `{"reports":[...]}` 批量；`kind` 为 `START/COMPLETE/REVOKE_ACK/REVOKE_DENIED`，每条含 `message_id` |
| GET | `/api/state` | 全量投影新增 `store_floors`、`availability`、`permits` |

业务拒绝统一返回 `409`（`FLOOR_BREACH` / `FLOOR_EXCEEDS_AVAILABLE` /
`PERMIT_ALREADY_OPEN` / `PERMIT_ALREADY_STARTED` / `PERMIT_RESOLVED` /
`PERMIT_ID_CONFLICT` / `MESSAGE_ID_CONFLICT` 等）；许可不存在返回 `404
UNKNOWN_PERMIT`。批量回报中单条失败只在该条 `accepted:false` 中体现，
不影响同批其它消息。

### curl 速览（检修主线）

```bash
B=http://127.0.0.1:8080
# 门店与价签（沿用既有入口）
curl -X POST $B/api/stores -d '{"store_id":"jia","name":"甲店"}'
for L in D1 D2 D3; do
  curl -X POST $B/api/labels -d "{\"label_id\":\"$L\"}"
  curl -X POST $B/api/labels/$L/assign -d '{"store_id":"jia"}'
done
# 下限 2：3 块签时可同时检修至多 1 块（可用不得低于 2）
curl -X POST $B/api/stores/jia/min-available -d '{"min_available":2}'
curl $B/api/stores/jia/availability
# 签发许可：立即扣减（可用 3 -> 2）
curl -X POST $B/api/permits -d '{"permit_id":"MT-1","label_id":"D1"}'
# 再签 D2 会把可用压到 1 < 2 -> 409 FLOOR_BREACH，且无许可落库
curl -X POST $B/api/permits -d '{"permit_id":"MT-2","label_id":"D2"}'
# 总部请求撤销（终端未开工时）
curl -X POST $B/api/permits/MT-1/revoke -d '{}'
# 终端回报作废确认（message_id 为重送幂等键）
curl -X POST $B/api/terminal/TERM-MAINT-1/reports -d '{
  "message_id":"MSG-MT-1-ACK", "permit_id":"MT-1", "kind":"REVOKE_ACK",
  "terminal_id":"TERM-MAINT-1", "terminal_seq":1,
  "local_ltime":{"counter":1,"node":"term:TERM-MAINT-1"}}'
curl $B/api/permits/MT-1
```

### 独立维修终端模拟端

`esl_service/terminal_agent.py` 是可独立运行的终端模拟程序（纯标准库），
自带 SQLite（默认 `terminal.db`）保存许可快照、本地状态机、动作日志与
发件箱。每次命令都是一个新进程，因此天然模拟"终端重启"；`--offline`
表示与总部断开，动作照常落本地库。

```bash
# 1) 联网同步：拉取许可（并补发任何排队消息）
python3 esl_service/terminal_agent.py --db term.db --url $B sync
# 2) 断开总部，对已收到的许可登记开工 / 完工（分别是独立进程 = 重启续做）
python3 esl_service/terminal_agent.py --db term.db --offline start MT-1
python3 esl_service/terminal_agent.py --db term.db --offline complete MT-1
# 3) 恢复连接（新进程）：补发开工/完工；同时拉取并裁定撤销请求
python3 esl_service/terminal_agent.py --db term.db sync
# 4) 查看终端本地状态、发件箱与动作日志
python3 esl_service/terminal_agent.py --db term.db status
```

终端在 `sync` 中自动完成撤销竞态裁定：本地已开工回 `REVOKE_DENIED`，
未开工则本地置 `VOIDED` 并回 `REVOKE_ACK`；对 `VOIDED` 许可执行
`start` 会输出 `ok:false, reason:LOCAL_VOIDED` 并以退出码 2 拒绝。
连不上总部时 `sync` 返回 `connected:false` 且消息保留在发件箱，下次再发。

一键端到端演示（自动拉起/重启总部子进程与终端子进程，覆盖下限拦截、
离线作业、两种撤销竞态、乱序/旧消息、调拨跟签、清退保留许可、
双端重启续办，每步带断言）：

```bash
python3 examples/maintenance_scenario.py                 # 临时目录 + 自动端口
python3 examples/maintenance_scenario.py --dir /tmp/maint-demo --port 18090
```

自动化测试：`tests/test_maintenance.py`（37 个用例，含真实 HTTP 服务与
终端代理对象对打、SQLite 文件重启、清退字节级保留校验、调拨原子性）。

## HTTP API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/stores` | 登记门店 `{store_id, name}` |
| POST | `/api/labels` | 登记标签 `{label_id, note}` |
| POST | `/api/labels/{id}/assign` | 挂牌 `{store_id, assignment_id?, reported_ltime?}` |
| POST | `/api/labels/{id}/return` | 退回 `{reported_ltime?}` |
| POST | `/api/labels/{id}/transfer` | 调拨 `{to_store_id, reported_ltime?}` |
| POST | `/api/price-changes` | 改价单 `{change_id, store_id, label_id, price, change_ltime?}` |
| POST | `/api/confirmations` | 写入确认/补票 `{confirmation_id, terminal_id, store_id, label_id, price, write_ltime, change_id?, change_ltime?}` |
| POST | `/api/corrections` | 纠正展示批 `{correction_id, interval_id, action: VOID\|REPLACE, replacement_price?, reason}` |
| POST | `/api/claims` | 登记消费者凭据 `{ticket_id, store_id, label_id, claimed_price, seen_ltime?}` |
| GET | `/api/labels/{id}/current?store_id=` | 当前在架价（confirmed/pending 分列） |
| GET | `/api/labels/{id}/history?store_id=` | 已核对的历史显示区间 |
| GET | `/api/labels/{id}/changes` | 全部改价单（含被拒绝的） |
| GET | `/api/labels/{id}/claim-basis?store_id=` | 理赔依据 |
| GET | `/api/claims/{ticket_id}` | 查询凭据（重启后仍可查） |
| GET | `/api/events` · `/api/state` | 事件日志 / 全量投影 |
| POST | `/api/admin/reset` | 清空（仅演示用） |
| POST/GET | `/api/payments…` | 门店清退的待付款登记、查询、结清（见上节） |
| POST/GET | `/api/decommissions…` | 门店清退受理与结果查询（见上节） |
| POST | `/api/stores/{id}/min-available` | 设置门店最少可用价签数 `{min_available}`（默认 0，高于当前可用则 409） |
| GET | `/api/stores/{id}/availability` · `/api/availability` | 单店/全部门店可用数量、下限与检修明细 |
| POST | `/api/permits` | 签发检修许可 `{label_id, permit_id?, terminal_id?}`（申请编号幂等，签发即扣可用） |
| POST | `/api/permits/{id}/revoke` | 请求撤销尚未开工的许可 |
| GET | `/api/permits` · `/api/permits/{id}` · `/api/labels/{id}/permits` | 许可列表/详情/按物理签查询 |
| GET | `/api/terminal/{tid}/sync` | 维修终端拉取许可与待裁定撤销请求 |
| POST | `/api/terminal/{tid}/reports` | 终端回报 `START/COMPLETE/REVOKE_ACK/REVOKE_DENIED`（`message_id` 幂等） |

价格以元输入（`price: 10`）、内部以分存储比较。所有命令按客户端单号幂等，
重复提交返回原结果，适合离线重传。

### curl 速览（示例主线）

```bash
B=http://127.0.0.1:8080
curl -X POST $B/api/stores  -d '{"store_id":"jia","name":"甲店"}'
curl -X POST $B/api/stores  -d '{"store_id":"yi","name":"乙店"}'
curl -X POST $B/api/labels  -d '{"label_id":"ESL-1"}'
curl -X POST $B/api/labels/ESL-1/assign -d '{"store_id":"jia"}'
# 甲店开 10 元（离线，带本地逻辑时钟）
curl -X POST $B/api/price-changes -d '{"change_id":"jia-PC-1","store_id":"jia","label_id":"ESL-1","price":10,"change_ltime":{"counter":2,"node":"store:jia"}}'
# 总部先收到退回+调拨（确认还在路上）
curl -X POST $B/api/labels/ESL-1/transfer -d '{"to_store_id":"yi","reported_ltime":{"counter":3,"node":"store:jia"}}'
# 乙店 8 元并确认
curl -X POST $B/api/price-changes -d '{"change_id":"yi-PC-1","store_id":"yi","label_id":"ESL-1","price":8,"change_ltime":{"counter":5,"node":"store:yi"}}'
curl -X POST $B/api/confirmations -d '{"confirmation_id":"W-yi-1","terminal_id":"TERM-YI-1","store_id":"yi","label_id":"ESL-1","price":8,"change_id":"yi-PC-1","write_ltime":{"counter":6,"node":"term:yi"}}'
# 甲店迟到凭据补票
curl -X POST $B/api/confirmations -d '{"confirmation_id":"W-jia-1","terminal_id":"TERM-JIA-1","store_id":"jia","label_id":"ESL-1","price":10,"change_id":"jia-PC-1","write_ltime":{"counter":3,"node":"term:jia"}}'
# 旧票理赔 / 历史 / 当前价
curl -X POST $B/api/claims -d '{"ticket_id":"T-1","store_id":"jia","label_id":"ESL-1","claimed_price":10}'
curl "$B/api/labels/ESL-1/history"
curl "$B/api/labels/ESL-1/current?store_id=yi"
```

## 设计取舍

- **信任门店/终端的逻辑时钟**：离线补录的有效性窗口依赖门店上报的逻辑时间；
  演示环境视为可信。生产环境应加签名/证书防伪造（接口已预留，事件均留痕可审计）。
- **跨节点并发**无法被 Lamport 全序化：区间边界用 `(counter, node)` 字典序做确定性
  排序；退回与离线写入真正并发时，区间端点以退回事件的逻辑时间封闭。
- **纠正不回溯**：已登记凭据按登记时的依据判定，纠正只影响之后的判定，
  查询会标注依据当前是否已被纠正。
- **清退的不可恢复性**：事件日志与内存投影按门店清除；SQLite 使用
  `secure_delete` 覆盖已删页并 `VACUUM` 重写文件，再对文件原始字节做残留检查。
  只有在资料不可恢复、待付快照完整、投影校验通过时才写完成标记；失败保持
  `FROZEN` 供重启续做。
