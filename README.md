# 居民议事会 · 议案拆分与逐条表决后端

零第三方依赖的 Python 标准库 JSON HTTP 服务，支持把一件已收完材料的议案
拆成若干独立表决子案，全程说清每条意见来自谁、在哪个轮次有效。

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
python3 -I scripts/e2e_test.py
```

测试会自行在临时目录启动两个服务实例（含一次重启核对），覆盖 53 项断言，
包括拆分、重述、放弃、补交期限、过半规则、下一轮材料、重组自动恢复、
并发同轮一致性、重启后结果核对。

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

## 目录结构

```
council/
  db.py          SQLite schema 与事务
  domain.py      听证结论计算、轮次与发布条件等纯领域规则
  app.py         HTTP 路由与用例编排
  __main__.py    启动入口
run_server.py    显式路径启动器（支持 python3 -I）
scripts/e2e_test.py  端到端验收测试
API.md           接口文档
```
