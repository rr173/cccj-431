# HTTP 接口文档

基础地址默认 `http://127.0.0.1:8000`，全部请求体与响应体均为 JSON（UTF-8）。
时间字段为 ISO-8601（UTC）。ID 由服务端生成，形如 `prop_xxx`、`clause_xxx`、
`case_xxx`、`mat_xxx`。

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

## 运维

### GET /health
`{"status": "ok", "time": "..."}`

### GET /events
按时间顺序返回全部领域事件（建案、拆分、重述、名册复核、开票、材料延期等），
便于审计与排查。
