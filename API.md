# HTTP 接口文档

基础地址默认 `http://127.0.0.1:8000`，全部请求体与响应体均为 JSON（UTF-8）。
时间字段为 ISO-8601（UTC）。ID 由服务端生成，形如 `prop_xxx`、`clause_xxx`、
`case_xxx`、`mat_xxx`、`acct_xxx`、`ct_xxx`、`ins_xxx`、`payd_xxx`；
资金账户也允许在 `POST /accounts` 时自带稳定 `account_id`（如 `ACC_A`）。
**付款金额一律为整数分**（`120000` 表示 ¥1,200.00），不接受小数或浮点。

## 通用错误

| 状态码 | 含义 |
| --- | --- |
| 400 | 请求体/参数不合法 |
| 403 | 状态不允许（如已关闭收件且无补交许可、非名册委员投票） |
| 404 | 资源不存在 / 子案尚未开票 |
| 409 | 状态或轮次冲突（子案已开票/已被取代、轮次过期、发布条件未满足） |
| 422 | 语义校验失败（条款不属于议案、越权重述等） |

错误体：`{"error": "中文说明"}`

---

## 议案与条款

### POST /proposals
```json
// 请求
{"title": "电梯改造案"}
// 201
{"proposal_id": "prop_...", "title": "电梯改造案", "status": "collecting"}
```

### POST /proposals/{proposal_id}/clauses
条款编号 `code` 在同一议案内唯一；系统另分配全局稳定 `clause_id`。
```json
{"code": "C1", "text": "加装电梯一部"}
// 201
{"clause_id": "clause_...", "proposal_id": "prop_...", "code": "C1"}
```

### GET /proposals/{proposal_id}
返回议案、全部条款以及每条条款的当前归属（`proposal` 或某个 `case`）。

### POST /proposals/{proposal_id}/close
手动结束收件（拆分时也会自动结束）。幂等。

### POST /proposals/{proposal_id}/split
把议案**全部**条款一次性划给若干新子案。校验：议案仍在收件、每组非空、
条款均属本议案且尚未分配、全覆盖且不重复。成功后议案变为 `closed`。
```json
// 请求
{"groups": [{"clause_ids": ["clause_a", "clause_b"]},
            {"clause_ids": ["clause_c"]}]}
// 201
{"proposal_id": "prop_...", "status": "closed",
 "created_case_ids": ["case_...", "case_..."],
 "cases": [ /* 子案摘要 */ ]}
```

---

## 居民意见（材料）

### POST /proposals/{proposal_id}/materials
收件中可直接提交；议案关闭后须该居民持有有效的议案级补交许可，否则 403。
```json
{
  "resident_id": "r1",
  "kind": "per_clause",
  "clause_ids": ["clause_a", "clause_b"]
}
```
- `kind=per_clause`：逐条支持，条款落在哪个子案就在哪个子案生效。
- `kind=bundled`：连带意见，语义为"只有这些条款一并实施才支持"。
- 响应包含 `original_scope_snapshot`：提交当时每条条款的归属，永久不变。

### POST /cases/{case_id}/materials
向子案补交：须持有**未到期的子案级补交许可**。
若子案已开票，材料自动标记 `is_deferred=true`（记入下一轮），不改变已公布结果。
请求体额外需要 `"proposal_id": "prop_..."`。

### GET /proposals/{proposal_id}/materials
### GET /cases/{case_id}/materials
按议案或按子案（条款交集）列出全部材料，含下一轮材料与范围快照。

---

## 补交许可

### POST /proposals/{proposal_id}/late-grants
### POST /cases/{case_id}/late-grants
```json
{"resident_id": "r5", "deadline": "2026-12-05T12:00:00+00:00"}
```
子案级许可会推动该子案轮次 +1。听证时：
- 存在 `deadline` 晚于当前时间的许可 → 阻塞公布；
- 已过期许可不阻塞，也不计入有效许可。

---

## 听证与居民表态

### GET /cases/{case_id}/hearing
返回针对**当前轮次材料**的听证结论：

| 字段 | 说明 |
| --- | --- |
| `case_round` | 结论所属轮次 |
| `residents[].status` | `stated` / `pending_restatement` / `waived` |
| `residents[].positions` | 每条款立场及来源（`material`/`bundled_material`/`restatement`），可追溯到具体材料 |
| `clause_support` | 逐条款支持者居民 ID 与人数 |
| `pending_resident_ids` | 连带意见被拆开、尚待重述的居民 |
| `waived_resident_ids` | 已整体放弃表态的居民 |
| `open_late_grants` | 尚未到期的补交许可 |
| `deferred_to_next_round` | 开票后到达、只记入下一轮的材料 |
| `publish_blocked` / `blockers` | `pending_restatement`、`open_late_submission_window` |

### POST /cases/{case_id}/restatements
仅允许对 `bundled` 材料重述；立场只能是 `support` / `oppose` / `abandon`；
只对请求中显式列出且属于本于案、属于该材料的条款生效。记录为追加式，
同一 `(材料, 条款)` 以最新一条为准，原材料不修改。
```json
{"material_id": "mat_...", "positions": {"clause_a": "support", "clause_b": "oppose"}}
```

### POST /cases/{case_id}/waivers
受影响居民一次整体放弃表态（可放弃）。非受影响居民调用返回 422。
```json
{"resident_id": "r2"}
```

---

## 重组

### POST /cases/recombine
把若干**未开票（active）**子案重新分组为新案。已开票/已被取代的子案
参与时返回 409；同一子案不能重复出现。
```json
{"groups": [{"case_ids": ["case_1", "case_2"]}, {"case_ids": ["case_3"]}]}
// 201
{"source_case_ids": ["case_1", "case_2", "case_3"],
 "created_case_ids": ["case_...", "case_..."],
 "cases": [ /* 新案摘要，含来源提案与来源子案 */ ]}
```
- 条款全部迁入新案，编号不变，来源链保存在 `case_origins`；
- 已存在的重述随 `(材料, 条款)` 自动延续；
- 连带材料若在新案中重新全条款同案，自动恢复为支持，无需再重述。

### GET /cases
列出全部子案摘要（含 `active` / `opened` / `superseded` 状态与轮次）。

### GET /cases/{case_id}
单个子案详情：条款、来源提案、轮次、取代关系。

---

## 名册、投票与开票

### PUT /cases/{case_id}/roster
整体复核名册（全量替换），重复委员返回 400。复核会产生新票箱：
旧票全部作废并推动轮次 +1。
```json
{"members": [{"member_id": "m1", "name": "张委员"}, {"member_id": "m2"}]}
```

### GET /cases/{case_id}/roster
返回当前名册、应到人数与当前轮次。

### POST /cases/{case_id}/ballots
名册委员投票：`yes` / `no` / `abstain`。非名册委员 403；
重复投票覆盖原票（一人一票），并记录投票时的轮次。
```json
{"member_id": "m1", "vote": "yes"}
```

### GET /cases/{case_id}/ballots
列出票箱，标注每张票是否计入当前轮次（`counts_in_current_round`）。

### GET /cases/{case_id}/review
公布前的同轮复核包：当前轮次、听证结论、名册、当前轮实时票数落点
与 `publishable` 标志。

### POST /cases/{case_id}/open
开票公布。请求体可选 `{"expected_round": N}` 做乐观并发校验；
轮次已前进时返回 409。存在待重述居民或未到期补交许可时返回 409。
开票后子案置 `opened` 并冻结，同步保存不可变快照。
```json
// 200
{
  "case_id": "case_...",
  "case_round": 7,
  "expected_count": 5,
  "yes_count": 3, "no_count": 1, "abstain_count": 1,
  "passed": true,
  "rule": "赞成票须严格超过应到委员人数的一半；弃权计入应到人数",
  "hearing_snapshot": { /* 开票当时完整听证结论 */ },
  "roster_snapshot":  [ /* 开票当时名册 */ ]
}
```

### GET /cases/{case_id}/result
已开票子案的永久核对接口，服务重启后仍返回相同快照；未开票返回 404。

---

## 合同付款与对账

议案通过（子案开票且 `passed=true`）后，办事员登记共用资金账户与执行合同，
再向财务发出付款指令并回收回执。整套能力零外部依赖，数据落在同一个 SQLite
文件，重启后可继续对账。可一键复跑的完整例子：

```bash
python3 -I scripts/payment_demo.py        # 带中文讲解、自动启停服务、含重启对账
python3 -I scripts/payment_e2e_test.py    # 97 项断言的验收测试（含并发/重启）
```

### 资金模型与不变量

- 账户 `a` 有总额度 `Q_a`；付款明细状态为 `pending`（已发待确认）/
  `success`（已付）/ `failed`（失败释放）。账户汇总实时按明细状态计算：
  `已付 = Σ success.amount`，`待确认 = Σ pending.amount`，
  `余下额度 H_a = Q_a - 已付 - 待确认`。
- **不透支**：任何时刻 `已付 + 待确认 ≤ Q_a`（发指令分摊、降额度时强制）。
- **全局覆盖**：所有 `open`（未结项）合同的未请款金额
  `U_c = 承诺额 - 已付 - 待确认`（失败明细自动恢复），必须能在各合同
  登记的 `account_ids` 集合内、用各账户的 `H_a` 同时覆盖。服务端用整数
  最大流判定该二分调配可行性；未请款承诺不落固定账户，每次判定重新求解，
  因此不会因为早先指令的分摊而拒绝"本可覆盖"的新合同/新额度。
- 登记新合同、下调额度、发出请款（含调用方指定分摊）都在**单个事务**内
  完成"校验 + 落库"：不满足不变量则整项拒绝（409），不留半成品。
- 指令发出后**分摊固定**；若调用方不提供 `allocations`，服务端按当前可行
  覆盖方案自动分摊。发出后剩余承诺仍须全部有资金覆盖，否则整笔请款拒绝。

### POST /accounts —— 登记共用资金账户
```json
// 请求（account_id 可省略，省略则服务端生成 acct_xxx）
{"account_id": "ACC_A", "name": "街道财政专户", "quota": 1500000}
// 201
{"account_id": "ACC_A", "name": "街道财政专户", "amount_unit": "cent",
 "quota": 1500000, "paid": 0, "pending_confirmation": 0,
 "available": 1500000, "created_at": "2026-12-04T16:00:00+00:00"}
```
`quota` 为非负整数分；重复 `account_id` 返回 409；小数/负数/非整数 400。

### GET /accounts
列出全部账户的总额、已付、待确认与余下额度。`GET /accounts/{account_id}` 查单个。

### PUT /accounts/{account_id}/quota —— 调整总额度
```json
{"quota": 700000}
// 200 返回更新后的账户汇总
```
- 新额度低于 `已付 + 待确认`（会透支）→ 409；
- 调整后全局覆盖不可行（例如降额导致某只能用该账户的合同无法覆盖）→ 409，
  额度不变；上调总是可行。

### GET /funding/coverage —— 覆盖诊断与调配方案
返回 `feasible`、各账户 `quota/paid/pending_confirmation/available`、
每份未结项合同的 `remaining_requestable` 与 `allowed_account_ids`，以及一组
可行的 `planned_allocations`（`{contract_id, account_id, amount}`），
直观展示未请款承诺如何在允许账户间调配。

### POST /contracts —— 登记执行合同
只能为**已开票公布且 `passed=true`** 的子案中的条款登记；条款必须属于该子案。
```json
{
  "case_id": "case_...",
  "clause_id": "clause_...",
  "payee": "华厨厨房设备有限公司",
  "commitment": 900000,
  "account_ids": ["ACC_A", "ACC_B"]
}
// 201 合同详情（含 amounts 与空 instructions）
```
- `commitment` 为正整数分；`account_ids` 非空、不重复，账户须已登记（404）；
- 子案未开票/已被取代 → 409；开票未通过 → 409；条款不属于该子案 → 422；
- 加上本合同全额后全局覆盖不可行 → 409（整项拒绝）。
- 同一条款可登记多份合同；合同不锁定具体账户分摊，只登记可用集合。

### GET /contracts —— 合同摘要列表
### GET /contracts/{contract_id} —— 合同完整对账视图
```json
{
  "contract_id": "ct_...", "case_id": "case_...", "clause_id": "clause_...",
  "payee": "华厨厨房设备有限公司", "status": "open",
  "allowed_accounts": [ {"account_id": "ACC_A", "quota": 1500000, "...": "..."} ],
  "amounts": {
    "commitment": 900000, "paid": 300000, "pending_confirmation": 0,
    "failed": 100000, "remaining_requestable": 600000,
    "released_unrequested": 0
  },
  "instructions": [ /* 指令对象，见下 */ ]
}
```
`remaining_requestable`：open 合同为 `承诺 - 已付 - 待确认`（失败已恢复）；
closed 合同恒为 `0`，结项释放额在 `released_unrequested`。

### POST /contracts/{contract_id}/requests —— 发起请款（生成财务指令）
```json
// 请求：request_no 是合同内的调用方幂等编号（字母数字 _ . -，≤64）
{
  "request_no": "REQ-CT1-001",
  "amount": 400000,
  "allocations": [
    {"account_id": "ACC_A", "amount": 300000},
    {"account_id": "ACC_B", "amount": 100000}
  ]
}
```
- `amount` 必须为正整数且 ≤ 合同 `remaining_requestable`（超出 → 422）；
- `allocations` 可省略（服务端自动分摊）；提供时每项为正整数、账户必须在
  合同 `account_ids` 内（否则 422）、同指令账户不重复、合计必须等于 `amount`
  （否则 400）；
- 每个明细金额不得超过该账户当前 `available`（透支 → 409）；
- 分摊落账后，所有未结项合同的剩余承诺仍须可覆盖，否则 409 整笔拒绝；
- 新建返回 **201**；同 `request_no` 同额重送返回 **200** 与**原指令**
  （原明细编号与分摊不变，明细状态为最新）；同号不同金额 → **409**；
- 合同已结项后，新编号请款 → 409；但原编号重送仍取回原指令。

指令对象（一份可直接交给财务的付款指令）：
```json
{
  "instruction_id": "ins_...", "instruction_no": "ins_...",
  "contract_id": "ct_...", "request_no": "REQ-CT1-001",
  "payee": "华厨厨房设备有限公司",
  "amount": 400000, "amount_unit": "cent",
  "status": "issued",
  "created_at": "...",
  "details": [
    {"detail_id": "payd_...", "detail_no": "payd_...", "line_no": 1,
     "account_id": "ACC_A", "account_name": "街道财政专户",
     "amount": 300000, "amount_unit": "cent",
     "status": "pending", "reported_at": null},
    {"detail_id": "payd_...", "detail_no": "payd_...", "line_no": 2,
     "account_id": "ACC_B", "account_name": "社区共建账户",
     "amount": 100000, "status": "pending", "reported_at": null}
  ],
  "totals": {"pending_confirmation": 400000, "paid": 0, "failed": 0}
}
```
`details[].detail_id`（等同 `detail_no`）就是交给财务的**付款明细编号**。
指令 `status` 派生为 `issued` / `partially_reported` /
`completed_success` / `completed_with_failures`。

### GET /contracts/{contract_id}/instructions
列出合同全部指令；`GET /contracts/{contract_id}/instructions/{request_no}`
按请求编号取回单份指令（不存在 404）。

### POST /payment-details/{detail_id}/reports —— 财务回执
财务对每条明细逐条回报，可乱序、可重复：
```json
{"result": "success"}      // 或 {"result": "failed"}；也兼容 {"status": "..."}
// 200
{
  "detail_id": "payd_...", "status": "success", "idempotent_replay": false,
  "account_totals": {"account_id": "ACC_A", "quota": 1500000,
                     "paid": 600000, "pending_confirmation": 0, "available": 900000},
  "contract_amounts": {"commitment": 900000, "paid": 300000,
                       "pending_confirmation": 0, "failed": 100000,
                       "remaining_requestable": 600000, "contract_status": "open"},
  "note": "成功明细计入账户已付；已付款不随结项退回"
}
```
- 同一明细终态只能确认一次：首次回报原子更新并记账；
- 相同结果重复到达 → 200 且 `idempotent_replay=true`，**不再记账**；
- 冲突结果（如已 `success` 再报 `failed`）→ **409**，台账不变；
- `failed`：若合同仍 `open`，金额恢复为合同可请款额（可用新请求编号再请）；
  若合同已 `closed`，金额直接释放回该账户 `available`；
- 成功明细计入已付，结项也不会退回；`pending` 款在结果明确前不释放。
- `GET /payment-details/{detail_id}` 查单条明细及其账户/收款方上下文。

### POST /contracts/{contract_id}/close —— 结项
```json
// 请求体可空；200 返回合同完整视图，额外带 "close_action": "closed" | "already_closed"
```
- 合同置 `closed`，停止新请款（原编号重送/查询不受影响）；
- 释放**未请款承诺** `released_unrequested = 承诺 - 已付 - 待确认`，
  此后不再纳入全局覆盖需求；
- 已发出明细保持不变：已付款不退回，待确认款继续占用额度，财务仍可补报；
- 重复结项幂等，释放额只记一次。

所有付款写操作都写入 `events` 审计流（`fund_account_registered`、
`account_quota_adjusted`、`contract_registered`、`payment_request_created`、
`payment_detail_reported`、`contract_closed`），可经 `GET /events` 排查。

### 可复跑的 curl 对账例子

先按上文议事流程拿到一个已通过子案与条款（或直接运行
`python3 -I scripts/payment_demo.py` 自动完成）。下面假定服务在
`http://127.0.0.1:8000`，并用 shell 变量保存服务端生成的 ID：

```bash
BASE=http://127.0.0.1:8000
# 1) 登记两个共用账户（自带稳定编号）
curl -s -X POST $BASE/accounts -H 'Content-Type: application/json' \
  -d '{"account_id":"ACC_A","name":"街道财政专户","quota":1500000}'
curl -s -X POST $BASE/accounts -H 'Content-Type: application/json' \
  -d '{"account_id":"ACC_B","name":"社区共建账户","quota":800000}'

# 2) 用已通过子案的条款登记合同（CASE_ID/CLAUSE_C1 来自开票流程）
curl -s -X POST $BASE/contracts -H 'Content-Type: application/json' \
  -d "{\"case_id\":\"$CASE_ID\",\"clause_id\":\"$CLAUSE_C1\",\"payee\":\"华厨厨房设备有限公司\",
       \"commitment\":900000,\"account_ids\":[\"ACC_A\",\"ACC_B\"]}"
# -> 记录 contract_id 为 CT1
CT1=ct_xxxx

# 3) 请款 400000 分，分摊 A 300000 + B 100000，指令中的 payd_xxx 即明细编号
curl -s -X POST $BASE/contracts/$CT1/requests -H 'Content-Type: application/json' \
  -d '{"request_no":"REQ-CT1-001","amount":400000,
       "allocations":[{"account_id":"ACC_A","amount":300000},
                      {"account_id":"ACC_B","amount":100000}]}'
# 同号同额重送 -> 200 原指令；同号异额 -> 409
curl -s -i -X POST $BASE/contracts/$CT1/requests -H 'Content-Type: application/json' \
  -d '{"request_no":"REQ-CT1-001","amount":400000}'

# 4) 财务按明细编号回报（乱序/重复均可）
D1A=payd_aaaa; D1B=payd_bbbb
curl -s -X POST $BASE/payment-details/$D1A/reports -H 'Content-Type: application/json' \
  -d '{"result":"success"}'
curl -s -X POST $BASE/payment-details/$D1B/reports -H 'Content-Type: application/json' \
  -d '{"result":"failed"}'   # 未结项合同：恢复 CT1 可请款额
curl -s -X POST $BASE/payment-details/$D1A/reports -H 'Content-Type: application/json' \
  -d '{"result":"success"}'   # 重复成功：idempotent_replay=true，不记账
curl -s -X POST $BASE/payment-details/$D1A/reports -H 'Content-Type: application/json' \
  -d '{"result":"failed"}'    # 冲突：409

# 5) 结项与对账查询
curl -s -X POST $BASE/contracts/$CT1/close
curl -s $BASE/contracts/$CT1          # 剩余可请款、指令与明细状态
curl -s $BASE/accounts                # 各账户总额/已付/待确认/余下
curl -s $BASE/funding/coverage        # 全局覆盖可行性与调配方案
```

预期终态（与 `payment_demo.py` 同一组数字）：A 额度 1,500,000、已付 600,000、
待确认 0、余下 900,000；B 额度 700,000（演示中下调过）、已付 600,000、
待确认 0、余下 100,000；A+B 成功付款合计 1,200,000 分（¥12,000.00），
所有账户无透支，重启后上述结果不变。

---

## 分项验收与整改

合同可以选择附一份**工项清单**。附清单的合同（下称“分项合同”）在原有
`POST /contracts/{id}/requests` 入口上按工项请款，并且每笔付款都绑定签发
付款指令时仍有效的验收单。未附清单的合同（含升级前的旧库合同）行为完全
不变：没有验收环节，仍按整份合同 `amount` 请款。

### 资金与金额口径

- 金额一律整数分。工项价款之和必须**恰好等于**合同 `commitment`。
- 工项层面的“已付 / 待确认”按工项累计，**换验收单不重置**：
  `已付(item) = Σ 成功明细中该工项份额`，
  `待确认(item) = Σ pending 明细中该工项份额`，
  `工项余额 = 工项价款 - 已付(item) - 待确认(item)`。
- 合同层面仍按原来的 `承诺 - 已付 - 待确认` 限制总额；账户额度、不透支、
  全局资金覆盖（`/funding/coverage`）规则与上文完全一致。**尚未验收**的工项
  没有可请款额，但其价款仍作为合同承诺占用资金覆盖。
- 一条财务明细可以按需要拆给多个工项（见 `payment_detail_items`）；对账时
  每个工项按自己的份额各自累计。

### POST /contracts —— 可附工项清单 `items`
```json
{
  "case_id": "case_...", "clause_id": "clause_...",
  "payee": "示范承包方", "commitment": 1000000,
  "account_ids": ["ACC_MAIN"],
  "items": [
    {"code": "BASE",   "price": 300000},
    {"code": "MAIN",   "price": 500000, "prereqs": ["BASE"]},
    {"code": "FINISH", "price": 200000, "prereqs": ["MAIN"]}
  ]
}
```
- `code` 为合同内唯一编号（字母数字 `_ . -`，≤40）；
- `price` 为正整数分；`prereqs` 为该工项的**直接前置**工项编号数组（可省略）；
- 校验：编号唯一、价款合计 = `commitment`（否则 422）、直接前置都在清单内
  （否则 422）、前置关系不能成环（成环 422 且错误信息给出环路径，如
  `工项前置关系成环: X -> Y -> X`）；
- 清单随合同登记**一次性写入并固定**，之后没有增删改接口；
- 省略 `items` 即为原流程合同：`GET /contracts/{id}` 返回 `itemized=false`。

### POST /contracts/{contract_id}/acceptances —— 签发验收单
办事员凭检查记录给某工项签发验收单。
```json
{"item_code": "MAIN", "inspection_record": "IR-MAIN-002"}
// 201
{
  "acceptance_id": "acc_...", "acceptance_no": "acc_...",
  "contract_id": "ct_...", "item_code": "MAIN",
  "inspection_record": "IR-MAIN-002",
  "status": "valid", "issued_at": "...",
  "revoked_at": null, "revoked_reason": null,
  "invalidated_at": null, "invalidated_by": null,
  "bases": [{"item_code": "BASE", "acceptance_id": "acc_..."}],
  "funded": {"paid": 0, "pending_confirmation": 0, "failed": 0}
}
```
- 所有**直接前置**工项必须各自已有 `valid` 验收单，否则 409；签发时把每张
  依据单号写入 `acceptance_bases`，永久可查（响应 `bases`）；
- 该工项已有 `valid` 验收单时**不得重复签发**（409），需先按单撤销；
- 合同非 `open`（已结项）→ 409；合同无 `items` → 409；
- `inspection_record` 必填（检查记录编号或说明，≤2000 字符）。

### POST /acceptances/{acceptance_id}/revoke —— 撤销验收并整改
```json
{"reason": "基础工程隐蔽验收记录不实，需整改"}
// 200
{
  "acceptance_id": "acc_...", "status": "revoked", "item_code": "BASE",
  "revoked_at": "...", "reason": "基础工程隐蔽验收记录不实，需整改",
  "invalidated_downstream": [
    {"acceptance_id": "acc_...", "item_code": "MAIN"},
    {"acceptance_id": "acc_...", "item_code": "FINISH"}
  ]
}
```
- `reason` 必填；只有当前 `valid` 的单可撤销（否则 409）；合同已结项 → 409；
- 依赖这张单的**直接与间接**下游验收全部置为 `invalidated`，其他工项不受影响；
- 所有单（含被撤销、被连带失效）与原依据永久保留；
- **撤销不改已发指令**：`payment_instructions` / `payment_details` 连同工项
  份额保持原样，财务仍按原 `payd_...` 明细号回报。
- 整改后可为各工项**逐张**签发新验收单；失效的下游**不会**因为上游重新验收
  通过而自动恢复，必须重新签发。

### GET /contracts/{contract_id}/acceptances —— 按合同查验收视图
返回每个工项的 `price / prereqs / current_acceptance_id /
eligible_for_new_request / blocked_by_prereqs / amounts{paid, pending_confirmation,
failed, remaining_requestable} / requestable_now / acceptances[历史]`，以及
`summary`：`price_total`、`paid_total`、`pending_total`、
`eligible_requestable_total`（目前具备验收资格且尚有余额的工项合计）、
`items_without_valid_acceptance`、`items_not_eligible`。
`requestable_now` 在合同结项或验收失效时为 0。合同无清单 → 409。

### GET /contracts/{contract_id}/items/{item_code}
单个工项的验收历史与当前状态（结构 = `history` + `current_acceptance_id`
+ `state`，与上面的工项条目一致）。`GET /acceptances/{acceptance_id}` 查单张。

### POST /contracts/{contract_id}/requests —— 分项请款
**仍是原来的请款入口**，但新请求必须用 `items` 逐项指定验收单号与本次金额：
```json
{
  "request_no": "REQ-ITEM-001",
  "items": [
    {"item_code": "BASE", "acceptance_id": "acc_base", "amount": 180000},
    {"item_code": "MAIN", "acceptance_id": "acc_main", "amount": 200000}
  ],
  "allocations": [
    {"account_id": "ACC_MAIN", "amount": 180000},
    {"account_id": "ACC_SUB",  "amount": 200000}
  ]
}
```
- 一笔可含多个工项；同一工项在一条请求中最多出现一次（否则 422）；
- 每张验收单必须在**签发付款指令时**有效，且必须确为该工项当前的有效单
  （否则 409）；未附清单的合同不接受 `items`，仍用 `amount`；
- 每项 `amount` ≤ 该工项余额（价款 - 已付 - 待确认，按工项累计、换单不重置），
  否则 422；`amount` 合计 ≤ 合同 `remaining_requestable`；
- `allocations` 规则不变（可省略由服务端自动分摊、账户须在合同可用集合内、
  不重复、合计等于总金额、逐账户不透支、发出后仍须全局覆盖）；
- 指令中新增：
  - `items`: `[{item_code, acceptance_id, amount}]` —— 本指令覆盖的工项、
    原验收单与各自金额；
  - 每条 `details[]` 内新增 `items`: 该财务明细对工项的份额；
  - 顶层 `detail_items`: `[{detail_id, item_code, acceptance_id, amount}]`，
    即“按财务明细号查所含工项、原验收单与金额”的索引。
- **幂等键** =（合同，`request_no`，排序后的 `(item_code, acceptance_id,
  amount)` 明细）。完全相同 → 200 取回原指令，**即使当前验收已失效或合同
  已结项**；总金额相同但任一工项、验收单或金额不同 → 409；新增编号且合同已
  结项 → 409。

指令对象示例（分项合同）：
```json
{
  "instruction_id": "ins_...", "request_no": "REQ-ITEM-001",
  "contract_id": "ct_...", "payee": "示范承包方",
  "amount": 380000, "amount_unit": "cent", "status": "issued",
  "itemized": true,
  "items": [
    {"item_code": "BASE", "acceptance_id": "acc_base", "amount": 180000},
    {"item_code": "MAIN", "acceptance_id": "acc_main", "amount": 200000}
  ],
  "details": [
    {"detail_id": "payd_...", "line_no": 1, "account_id": "ACC_MAIN",
     "amount": 180000, "status": "pending",
     "items": [{"item_code": "BASE", "acceptance_id": "acc_base", "amount": 180000}]}
  ],
  "detail_items": [
    {"detail_id": "payd_...", "item_code": "BASE",
     "acceptance_id": "acc_base", "amount": 180000}
  ],
  "totals": {"pending_confirmation": 380000, "paid": 0, "failed": 0}
}
```

### 财务回执（分项合同）
`POST /payment-details/{detail_id}/reports` 规则不变（终态唯一、重复幂等、
冲突 409）；响应与 `GET /payment-details/{id}` 额外返回 `items`：该明细对工项的
份额。**成功**份额留在原工项的已付账上；**失败**份额只解除该明细对各工项的
占用，工项余额随之恢复，能否重新请款取决于当时该工项的有效验收与合同状态。
撤销或重新验收都不会改写既有指令与明细。

### 可复跑的分项验收/整改例子
```bash
python3 -I scripts/acceptance_demo.py   # 中文讲解 + 自动启停/重启，含撤销后处理在途请款
python3 -I scripts/acceptance_e2e_test.py  # 81 项断言的验收测试（含并发/重启）
```

curl 版最小走查（在已通过子案 `$CASE_ID` / `$CLAUSE_C1` 之上，假设
`ACC_MAIN` 已登记）：

```bash
BASE=http://127.0.0.1:8000
# 1) 登记分项合同（价款合计必须等于承诺额）
curl -s -X POST $BASE/contracts -H 'Content-Type: application/json' -d "{
  \"case_id\":\"$CASE_ID\",\"clause_id\":\"$CLAUSE_C1\",\"payee\":\"示范承包方\",
  \"commitment\":1000000,\"account_ids\":[\"ACC_MAIN\"],
  \"items\":[{\"code\":\"BASE\",\"price\":300000},
            {\"code\":\"MAIN\",\"price\":500000,\"prereqs\":[\"BASE\"]},
            {\"code\":\"FINISH\",\"price\":200000,\"prereqs\":[\"MAIN\"]}]}"
CT=ct_xxxx

# 2) 签发验收：BASE 先签，MAIN 才能签（响应 bases 记下依据单号）
curl -s -X POST $BASE/contracts/$CT/acceptances -H 'Content-Type: application/json' \
  -d '{"item_code":"BASE","inspection_record":"IR-BASE-001"}'
ACC_BASE=acc_xxxx
curl -s -X POST $BASE/contracts/$CT/acceptances -H 'Content-Type: application/json' \
  -d '{"item_code":"MAIN","inspection_record":"IR-MAIN-002"}'
ACC_MAIN_CERT=acc_yyyy

# 3) 一笔请款覆盖两个工项，各带验收单号与本次金额
curl -s -X POST $BASE/contracts/$CT/requests -H 'Content-Type: application/json' -d "{
  \"request_no\":\"REQ-ITEM-001\",
  \"items\":[{\"item_code\":\"BASE\",\"acceptance_id\":\"$ACC_BASE\",\"amount\":180000},
            {\"item_code\":\"MAIN\",\"acceptance_id\":\"$ACC_MAIN_CERT\",\"amount\":200000}]}"
D_MAIN=payd_xxxx   # 从响应 details[].detail_id 取

# 4) 已交财务后才发现 BASE 验收有误：按单撤销并记原因（指令不变）
curl -s -X POST $BASE/acceptances/$ACC_BASE/revoke -H 'Content-Type: application/json' \
  -d '{"reason":"基础工程隐蔽验收记录不实，需整改"}'
curl -s $BASE/contracts/$CT/instructions/REQ-ITEM-001   # 仍指向 $ACC_BASE

# 5) 财务按原明细号回报；成功记该工项已付，失败解除该工项占用
curl -s -X POST $BASE/payment-details/$D_MAIN/reports -H 'Content-Type: application/json' \
  -d '{"result":"failed"}'

# 6) 整改后逐张重新验收（下游不会自动恢复），再凭新单请款
curl -s -X POST $BASE/contracts/$CT/acceptances -H 'Content-Type: application/json' \
  -d '{"item_code":"BASE","inspection_record":"IR-BASE-002"}'
curl -s -X POST $BASE/contracts/$CT/acceptances -H 'Content-Type: application/json' \
  -d '{"item_code":"MAIN","inspection_record":"IR-MAIN-003"}'
curl -s $BASE/contracts/$CT/acceptances    # 按合同查历史/当前可用/已付/待确认/可请款
```

---

## 施工占道许可

为某个工作日登记固定路网后，交通管理人员可登记/整份更换/撤销预定封路通告；
办事员一次性签发同日的一组施工占道许可，签发与通告变更都在同一事务内核对
占道冲突与全天通行条件。时间一律是**当天整数分钟**，时段左闭右开
`[start, end)`，`1440` 为日终。

术语：
- **道路**是无向边，有独立 `road_id` 与两个端点；出入口是节点，
  `external_point` 是外部接入点。
- **有效占道** = 所有 `status=active` 封路通告覆盖的（道路 × 时段）∪
  所有 `status=active` 许可的（道路 × 时段）。同一道路上的施工不得与其中
  任何一项在时间上重叠。
- **通告按并集生效**：撤销一份通告只移除它自己的覆盖，重叠的其他通告
  仍然封闭。
- **通行条件**：全天每个出入口都要能沿未封闭/未占用的道路到达
  `external_point`；可通行路径允许随时间变化。

### POST /workdays —— 登记工作日固定路网
```json
{
  "workday_id": "2026-12-07",          // 可省略，服务端生成 day_xxx
  "external_point": "EXT",
  "roads": [
    {"road_id": "R1", "endpoints": ["E1", "A"]},
    {"road_id": "R2", "endpoints": ["A", "EXT"]},
    {"road_id": "R3", "endpoints": ["E2", "B"]},
    {"road_id": "R4", "endpoints": ["B", "EXT"]},
    {"road_id": "R5", "endpoints": ["A", "B"]}
  ],
  "entrances": ["E1", "E2"]
}
```
- 道路编号、端点、出入口、外部接入点在登记时固定；同 `workday_id` 不可重复登记（409）。
- 登记时校验：每段道路两端点不同；`external_point` 在路网节点内；每个出入口在
  **初始路网**中都能到达外部接入点，否则 422 且 `details` 给出缺口。
```json
// 201（节选）
{"workday_id": "2026-12-07", "external_point": "EXT",
 "roads": [{"road_id": "R1", "endpoints": ["E1", "A"], ...}, ...],
 "entrances": ["E1", "E2"],
 "entry_check": {"all_entrances_reach_external": true}}
```

### GET /workdays 、GET /workdays/{id}
列表 / 单日总览（路网、工程条款、全部通告与许可，含已撤销）。

### POST /workdays/{id}/terms —— 登记工程条款
每项占道申请关联一个**已公布通过**的子案条款，并列出要占用的道路与按偏好排列
的备选时段（`seq=0` 最优先）。
```json
{"case_id": "case_xxx", "clause_id": "clause_xxx", "title": "滨河路管网",
 "roads": ["R1"],
 "windows": [{"start": 480, "end": 600}, {"start": 1200, "end": 1320}]}
```
- 子案必须 `status=opened` 且 `passed=true`，条款属于该子案，否则 409/422。
- 道路必须在该日路网内（422）；时段须满足 `0 ≤ start < end ≤ 1440`（400）。

### POST /workdays/{id}/closure-notices —— 登记封路通告
```json
{"notice_id": "N1",            // 可省略，服务端生成 closure_xxx
 "roads": ["R3", "R5"],
 "intervals": [{"start": 0, "end": 300}, {"start": 600, "end": 700}]}
```
一份通告可覆盖多段道路与多个时段。登记时在同一事务内核对：
1. 与**已签发许可**在任一道路、任一时段重叠 → 409（`details` 逐条列出道路与重叠区间）；
2. 与**全部有效通告 + 已签发许可**合并后，会使某出入口断连 → 409（`details` 给出
   出入口与断连分钟段）。

两项任一不满足则整次登记拒绝，不落库。

### PUT /closure-notices/{id}/replace —— 整份更换
请求体可只给 `roads` 或只给 `intervals`（缺省沿用原值），也可带
`expected_revision` 做乐观校验（冲突 409）。旧版本写入
`closure_notice_revisions`，`revision` +1。核对规则与登记相同（用**拟生效的新内容**
替换原通告后，再与已签发许可一起判定）；失败时原通告与全部许可保持有效。

### POST /closure-notices/{id}/revoke —— 撤销通告
```json
{"reason": "提前完工"}
```
只把该通告置为 `revoked`；它在道路上的覆盖立即解除，但重叠的其他有效通告
继续生效。重复撤销幂等回显。

### POST /workdays/{id}/permits —— 一次签发一组占道许可
```json
{"applications": [
  {"term_id": "term_xxx"},                                  // 沿用条款上的道路/备选时段
  {"term_id": "term_yyy", "roads": ["R5"],                  // 也可为申请单独指定
   "windows": [{"start": 480, "end": 600}, {"start": 1200, "end": 1320}]}
]}
```
- 每项申请关联一个条款，选定**一个完整时段**，从开始到结束占用所列道路。
- 整批共同判定：按申请顺序逐项比较各备选时段的位置，取**排在最前的可行组合**
  （即按 `(申请序号, 时段序号)` 字典序最小、且满足全部约束的组合）。
- 约束：与所有有效通告、已签发许可及其他已选申请在同一道路上不重叠；合并后
  全天每个出入口可达外部接入点。
- 找不到组合时不签发**任何**许可（409），`details` 逐申请逐时段说明冲突或断连。
- 成功时每项写入一条 `permits` 记录（条款、道路、签发时选定的时段、`application_id`、
  受理顺序固定）。
```json
// 201（节选）
{"issued_count": 1, "batch_accepted": true,
 "permits": [{"permit_id": "permit_xxx", "term_id": "term_xxx",
              "clause_id": "clause_xxx", "roads": ["R1"],
              "start": 480, "end": 600, "interval": {"start": 480, "end": 600},
              "status": "active"}],
 "selection": [{"application_index": 0, "chosen_window_index": 0,
                "window": {"start": 480, "end": 600}, "alternative_count": 2}]}
```

### POST /permits/{id}/revoke —— 按许可号撤销
```json
{"reason": "施工计划调整"}
```
被撤销许可的道路占用即解除；**其他已签发许可保持原时段不变**。重复撤销幂等。

### GET /permits/{id}、GET /closure-notices/{id}
单条许可 / 通告，含撤销状态与历史（通告含被替换版本）。

### GET /workdays/{id}/occupancy?minute=550
给定分钟：
- `closed_by_notices`：当时被有效通告封闭的道路；
- `occupied_by_permits`：当时被有效许可占用的道路；
- `blocked_roads`：两者并集；
- `entrances[]`：每个出入口一条实际可通行路径，以 `path_roads` 道路编号序列
  与 `path_nodes` 节点序列列出；不可达时 `reachable=false`。
```json
{"minute": 550, "closed_by_notices": ["R5"], "occupied_by_permits": ["R1"],
 "blocked_roads": ["R1", "R5"],
 "entrances": [{"entrance": "E1", "reachable": true,
                "path_roads": ["R8", "R9"], "path_nodes": ["E1", "D", "EXT"]},
               {"entrance": "E2", "reachable": true,
                "path_roads": ["R3", "R4"], "path_nodes": ["E2", "B", "EXT"]}]}
```
`minute` 取 `0..1440`；`1440` 仅表示日终瞬间，不属于任何 `[start, end)` 时段。

### GET /workdays/{id}/check
按道路集合发生变化的时段逐段核对当前状态（有效通告 ∪ 已签发许可），返回
`all_entrances_reachable_all_day`、`first_failure`（若有）与各分钟段的
`blocked_roads` / `all_reachable`。

### 并发与重启
- 所有变更走全局写锁 + `BEGIN IMMEDIATE` 事务，入口处串行；每次签发或通告变更
  都在同一事务内读取当时的有效通告与许可，因此并发结果总能按某个**完整受理顺序**
  解释：先受理的动作生效，后受理的要么整项成功、要么整次被拒。
- 通告、许可、撤销状态与版本全部落 SQLite；重启后 `GET /workdays/{id}`、
  `GET /workdays/{id}/occupancy?minute=` 仍可查询。

### 可复跑的签发与封路通告冲突示例
```bash
python3 -I scripts/works_demo.py       # 中文讲解：路网→条款→通告→批量签发→冲突→重启
python3 -I scripts/works_e2e_test.py   # 62 项断言的验收测试（含并发与重启）
```

---

## 运维

### GET /health
`{"status": "ok", "time": "..."}`

### GET /events
按时间顺序返回全部领域事件（建案、拆分、重述、名册复核、开票、材料延期等），
便于审计与排查。
