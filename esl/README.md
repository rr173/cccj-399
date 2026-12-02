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
python3 -m unittest discover -s tests   # 27 个测试
python3 examples/scenario.py            # 示例场景（甲店10元 → 乙店8元 → 甲店凭据迟到）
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
