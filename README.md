# 居民议事会 · 议案拆分、逐条表决与合同付款对账后端

零第三方依赖的 Python 标准库 JSON HTTP 服务，支持把一件已收完材料的议案
拆成若干独立表决子案，全程说清每条意见来自谁、在哪个轮次有效；议案通过后
还支持登记共用资金账户与执行合同、向财务发出付款指令、回收逐条回执并完成
付款对账（整数分、资金覆盖校验、幂等、并发与重启续账）。

## 快速开始

```bash
# 普通方式
python3 -m council --port 8000 --db data/council.db

# 隔离模式（推荐，避免当前目录中同名模块干扰）
python3 -I run_server.py --port 8000 --db data/council.db
```

- 数据落 SQLite 单文件（默认 `data/council.db`，自动创建目录），删除该文件即重置。
- 健康检查：`GET /health`
- 所有请求/响应均为 JSON，错误响应形如 `{"error": "..."}`，状态码语义化（400/403/404/409/422）。

## 运行验收测试

```bash
python3 -I scripts/e2e_test.py            # 议事表决主流程：53 项断言（含重启核对）
python3 -I scripts/payment_e2e_test.py    # 合同付款对账：97 项断言（含并发竞争与重启续账）
python3 -I scripts/acceptance_e2e_test.py # 分项验收/整改/分项请款：81 项断言（含并发与重启）
```

## 可复跑的付款对账例子

```bash
python3 -I scripts/payment_demo.py
python3 -I scripts/acceptance_demo.py     # 分项验收 + 撤销上游后在途请款处理
```

`payment_demo.py` 自动在临时目录启动服务、走通"议案→开票通过→登记账户/合同→请款
指令→财务乱序/重复/冲突回执→失败恢复→结项释放→**重启后续报对账**"全流程；
`acceptance_demo.py` 走通"分项合同→逐项验收→一笔多工项请款→**撤销基础验收**→
已发指令原样交财务→成功/失败分别入账→整改复验→重启续办"。
两个脚本每步打印 JSON 与中文对账表并自带断言；不接入任何真实支付机构。
接口与 curl walkthrough 见 [API.md](API.md) 的「合同付款与对账」与
「分项验收与整改」章节。

## 领域模型与规则映射

| 需求 | 实现方式 |
| --- | --- |
| 条款有稳定编号 | `clauses.id` 全局唯一，`clause_placements` 记录当前唯一归属；拆分/重组只改归属，不改编号 |
| 一个条款只能归一个子案 | `clause_placements.clause_id` 主键；拆分接口校验全覆盖且不重复 |
| 原议案结束收件、原材料可查 | 拆分原子地把议案置为 `closed`；材料与"提交当时范围快照"永不修改，可按议案/子案查询 |
| 逐条意见跨子案分别使用 | `per_clause` 材料在每个涉及子案的听证结论中独立计为支持 |
| 连带意见拆开即待重述、不得算支持 | `bundled` 材料仅在**全部条款同属一子案**时有效；拆开后未重述条款进入 `pending_restatement`，不计支持 |
| 重述逐项确认/反对/放弃 | `POST /cases/{id}/restatements`，只接受被拆开的连带材料，立场仅对显式声明的条款生效；追加保留历史 |
| 旧材料和当时范围不改 | 重述写入独立 `restatements` 表；`materials.original_scope_snapshot` 原样保留 |
| 居民只表态一次，可放弃 | `POST /cases/{id}/waivers`；放弃后该居民在本轮不再出现在待重述/支持者中 |
| 有待重述或补交期限未满不能公布 | 听证结论给出 `publish_blocked` 与 `blockers`；开票接口据此返回 409 |
| 名册一人一票 | `roster_members` 主键去重；重复投票是覆盖而非新增 |
| 赞成须超过应到人数一半，弃权占应到人数 | 通过条件恒为 `yes > expected / 2`，分母是应到名册人数（含未投、弃权） |
| 开票后材料只记在下一轮 | 对已开票子案提交的材料 `is_deferred=1`，不进入已公布快照，听证接口单列 `deferred_to_next_round` |
| 未开票子案重新组合 | `POST /cases/recombine`；原子案置 `superseded` 并指向新案；条款全部迁入，来源链写入 `case_origins` |
| 原材料按新组合重新判断 | 听证按新子案的条款成员实时重算；连带条款重新同案时自动恢复支持 |
| 已重述部分仍有效、逐条优先 | 重述按 `(材料, 条款)` 保存，不随搬迁失效；同一条款有重述时重述覆盖原意见，且只覆盖该条款 |
| 同轮一致性 | 每个子案有 `round_no`；任何内容变更递增轮次；开票在一个事务内读取同轮听证与票箱，支持 `expected_round` 乐观校验，冲突返回 409 |
| 已公布结果重启可核对 | 开票时把听证结论、名册、票数以不可变 JSON 快照写入 `openings`，`GET /cases/{id}/result` 随时核对 |
| 通过子案条款才能签执行合同 | `POST /contracts` 校验子案 `status=opened` 且 `openings.passed=1`、条款属于该案，否则 409/422 |
| 金额用整数分、账户不透支 | `fund_accounts.quota` 与所有金额均为整数分；账户已付/待确认由 `payment_details` 状态实时汇总，发指令与降额时强制 `已付+待确认 ≤ 额度` |
| 余下额度同时覆盖全部未结项合同 | `council/payments.py` 用整数最大流判定 `H[a]` 对各合同 `allowed_accounts` 的二分覆盖；新合同/降额/发分摊前在同一事务校验，不可行整项 409 |
| 未请款承诺可跨账户调配 | 未请款额不落固定账户；`GET /funding/coverage` 每次重算可行调配方案，省略 `allocations` 时服务端按该方案自动分摊 |
| 请款幂等、分摊固定 | `payment_instructions` 对 `(contract_id, request_no)` 唯一；同号同额重送取回原指令（结项后亦可），同号异额 409；明细一旦发出账户/金额不变 |
| 回执终态唯一、乱序重复安全 | `payment_details.status` 单行状态机；相同结果重放只回显不记账，冲突结果 409；成功计已付，失败恢复合同可请款额，结项后失败直接释放回账户 |
| 结项释放未请款承诺 | `POST /contracts/{id}/close` 置 closed 并记录 `released_unrequested`，停止新请款；在途/已付明细保留，财务仍可补报，结果未明款不提前释放 |
| 付款动作并发原子、重启续账 | 全局写锁 + `BEGIN IMMEDIATE` 事务串行化；全部台账落 SQLite，`payment_e2e_test.py` 覆盖同号并发、回执竞争、并发结项与重启补报 |
| 合同可附工项清单、金额精确对上 | `contract_items` 存编号/价款/顺序，`contract_item_deps` 存直接前置；登记时校验编号唯一、价款合计=承诺额、前置在清单内且无环（DFS 找环），写入后不可改 |
| 未附清单合同沿用原流程 | `is_itemized()` 判定；无清单合同无验收环节、仍按 `amount` 整份请款，旧库自然兼容 |
| 凭检查记录签发验收、记录前置依据 | `acceptance_certificates` + `acceptance_bases`；签发时要求全部直接前置有 `valid` 单并可查到依据单号；同工项已有有效单时 409 |
| 按单撤销、下游连带失效（含间接） | `POST /acceptances/{id}/revoke` 记原因；沿 `acceptance_bases` 反向做 BFS，把依赖链上的 `valid` 单置 `invalidated`，其他工项不动；所有单与依据永久保留 |
| 复验不自动恢复下游 | 失效单只可由人工逐张重新签发；新单依据取签发当时的前置 `valid` 单，旧单仅留历史 |
| 分项请款、逐项绑验收单 | 同一请款入口按 `items` 指定 `item_code/acceptance_id/amount`；签发时校验每张单有效且匹配该工项、每项不超工项余额（按工项累计已付+待确认，换单不重置） |
| 财务明细可反查工项与原单 | `payment_instruction_items` 记指令覆盖的工项/验收单/金额；`payment_detail_items` 把每条账户明细按顺序拆成工项份额，`instruction_dict` 同时输出 `items`/`detail_items` |
| 同号同明细幂等、任一项不同即冲突 | 分项合同的幂等键是 `(合同, request_no, 排序后的工项+验收单+金额)`；完全一致时不论验收失效或合同结项都取回原指令，否则 409 |
| 撤销不改已发指令、回执按原明细 | 撤销/复验只改 `acceptance_certificates`；`payment_details`/明细份额不变，财务按原 `payd_` 号回报；成功计入原工项已付，失败只解除该明细的工项占用 |
| 分项并发与重启 | 所有验收/撤销/请款/结项/回执都在同一全局写锁 + `BEGIN IMMEDIATE` 事务内；`acceptance_e2e_test.py` 覆盖签单/撤销/请款/回执/结项并发与重启续办 |

### 轮次（round）说明

- 子案从第 1 轮开始；重述、放弃、补交许可、名册复核等都会让轮次 +1。
- 名册复核会清空旧票箱（旧票属于旧轮次，`GET /cases/{id}/ballots` 会标出
  `counts_in_current_round=false`），保证"票箱与听证结论来自同一轮"。
- 开票请求可带 `expected_round`；若服务端轮次已前进，请求以 409 失败，
  调用方应重新 `GET /cases/{id}/review` 后再决定。

## 接口一览

详见 [API.md](API.md)。常用流程：

1. `POST /proposals` → `POST /proposals/{id}/clauses` 建议案与条款；
2. `POST /proposals/{id}/materials` 收居民意见（`per_clause` / `bundled`）；
3. `POST /proposals/{id}/split` 拆分子案，原议案自动关闭；
4. `GET /cases/{id}/hearing` 看听证结论与待重述居民；
5. `POST /cases/{id}/restatements` / `waivers` 完成居民表态；
6. `PUT /cases/{id}/roster` 建表决名册，`POST /cases/{id}/ballots` 投票；
7. `GET /cases/{id}/review` 取得同轮复核包，`POST /cases/{id}/open` 开票；
8. `GET /cases/{id}/result` 永久核对公布快照。

付款对账（议案通过后）：

9. `POST /accounts` 登记共用资金账户与总额度，`PUT /accounts/{id}/quota` 调额；
10. `POST /contracts` 为通过子案的条款登记合同（收款方、承诺整数分、可用账户；可选 `items` 工项清单）；
11. `POST /contracts/{id}/requests` 用合同内 `request_no` 发请款，取回含
    `payd_xxx` 明细编号的财务指令（可多分账户、可服务端自动分摊、可幂等重送）；
    附工项清单的合同必须用 `items` 指定各工项验收单号与金额；
12. `POST /payment-details/{detail_id}/reports` 逐条回报 success/failed；
13. `POST /contracts/{id}/close` 结项释放未请款承诺；
14. `GET /contracts/{id}`、`GET /accounts`、`GET /funding/coverage` 对账。

分项验收与整改（仅附工项清单的合同）：

15. `POST /contracts/{id}/acceptances` 凭检查记录签发工项验收单（前置须已验收）；
16. `POST /acceptances/{id}/revoke` 撤销验收并记原因（下游连带失效，已发指令不动）；
17. `GET /contracts/{id}/acceptances`、`GET /contracts/{id}/items/{item_code}`
    查验收历史、当前可用验收单、各工项已付/待确认/可请款额。

## 目录结构

```
council/
  db.py          SQLite schema 与事务（含付款/对账/分项验收表）
  domain.py      听证结论计算、轮次与发布条件等纯领域规则
  payments.py    整数分校验、资金覆盖最大流、工项前置成环检测
  app.py         HTTP 路由与用例编排（议事 + 付款对账 + 分项验收/整改）
  __main__.py    启动入口
run_server.py    显式路径启动器（支持 python3 -I）
scripts/e2e_test.py          议事表决端到端验收测试（53 项）
scripts/payment_e2e_test.py  付款对账端到端验收测试（97 项，含并发/重启）
scripts/payment_demo.py      可复跑的付款对账讲解示例（自动启停+重启）
scripts/acceptance_e2e_test.py 分项验收/整改/分项请款验收测试（81 项，含并发/重启）
scripts/acceptance_demo.py   分项验收讲解示例（撤销上游后在途请款如何处理）
API.md           接口文档（含付款对账与分项验收章节与 curl 例子）
```
