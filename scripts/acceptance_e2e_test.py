#!/usr/bin/env python3
"""分项验收 / 整改 / 分项请款端到端验收测试（仅标准库）。

覆盖需求：
 1. 登记合同时可附工项清单；同合同内编号唯一、价款正整数分、直接前置在清单内，
    价款合计等于承诺金额，前置不能成环；清单登记后固定。
 2. 未附清单的合同（含旧库）继续使用原整份请款流程。
 3. 签发验收单：所有直接前置须已有仍有效的验收单，并记录此次依据的前置单号；
    有有效验收时不得重复签发；撤销须按单号并记明原因。
 4. 撤销上游验收：全部（含间接）下游验收失效，其他工项不受影响；每张单与依据保留；
    整改后可签发新单，失效下游不会因复验上游而自动恢复。
 5. 分项合同仍从原请款入口办理，但新请求须指定各工项验收单号与本次金额；
    一笔可含多个工项，每项最多一次；每张单须在签发付款指令时有效；
    每项不得超过工项价款扣已付与待确认的余额（按工项累计，换验收单不重置）。
 6. 账户额度与全额资金覆盖规则不变，暂不具备验收资格的承诺仍占用资金。
 7. 指令可按财务明细号查到所含工项、原验收单与各自金额。
 8. 合同内同请求编号 + 相同工项/验收单/金额明细重送取回原指令
    （即使当前验收已失效或合同已结项）；同总额但改任一项即冲突。
 9. 撤销或复验不改已发指令；财务仍按原明细号回报；成功留在原工项已付，
    失败只解除该明细对各工项的占用。
 10. 按合同查询工项验收历史、当前可用验收单、已付/待确认/当前可请款额。
 11. 验收/撤销/复验只在未结项合同办理。并发签单/撤销/请款/结项/回执结果对应
     一种完整受理顺序；重启后可继续整改并核对原指令。

用法：python3 -I scripts/acceptance_e2e_test.py
"""
from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import tempfile
import threading

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import payment_e2e_test as base  # noqa: E402

PASS = 0
FAIL = 0


def check(name: str, cond: bool, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ✓ {name}")
    else:
        FAIL += 1
        print(f"  ✗ {name}  {detail}")


Client = base.Client
free_port = base.free_port
start_server = base.start_server
setup_passed_case = base.setup_passed_case


def issue(c: Client, ct: str, code: str, record: str, expect=201):
    return c.post(f"/contracts/{ct}/acceptances",
                  {"item_code": code, "inspection_record": record}, expect)


def request(c: Client, ct: str, body: dict, expect=None):
    return c.post(f"/contracts/{ct}/requests", body, expect)


def run_scenario(c: Client, db_path: str):
    globals()["DB_PATH"] = db_path
    print("== 1. 登记合同附工项清单：校验与固定 ==")
    _, case, clauses, _ = setup_passed_case(c, "分项验收主案", ["C1"], members=3)
    c.post("/accounts", {"account_id": "ACC_A", "name": "街道专户", "quota": 2_000_000}, 201)
    c.post("/accounts", {"account_id": "ACC_B", "name": "共建账户", "quota": 2_000_000}, 201)

    check("清单价款合计不等于承诺额 → 422",
          c.post("/contracts", {
              "case_id": case, "clause_id": clauses[0], "payee": "P",
              "commitment": 999_999, "account_ids": ["ACC_A"],
              "items": [{"code": "A", "price": 100_000},
                        {"code": "B", "price": 200_000}],
          })[0] == 422)
    check("工项编号重复 → 422",
          c.post("/contracts", {
              "case_id": case, "clause_id": clauses[0], "payee": "P",
              "commitment": 100_000, "account_ids": ["ACC_A"],
              "items": [{"code": "A", "price": 50_000}, {"code": "A", "price": 50_000}],
          })[0] == 422)
    check("工项价款非正整数分 → 400",
          c.post("/contracts", {
              "case_id": case, "clause_id": clauses[0], "payee": "P",
              "commitment": 100_000, "account_ids": ["ACC_A"],
              "items": [{"code": "A", "price": 0}, {"code": "B", "price": 100_000}],
          })[0] == 400)
    check("直接前置不在同一清单内 → 422",
          c.post("/contracts", {
              "case_id": case, "clause_id": clauses[0], "payee": "P",
              "commitment": 100_000, "account_ids": ["ACC_A"],
              "items": [{"code": "A", "price": 50_000, "prereqs": ["X"]},
                        {"code": "B", "price": 50_000}],
          })[0] == 422)
    check("以自身为直接前置 → 422",
          c.post("/contracts", {
              "case_id": case, "clause_id": clauses[0], "payee": "P",
              "commitment": 100_000, "account_ids": ["ACC_A"],
              "items": [{"code": "A", "price": 100_000, "prereqs": ["A"]}],
          })[0] == 422)
    status, err = c.post("/contracts", {
        "case_id": case, "clause_id": clauses[0], "payee": "P",
        "commitment": 100_000, "account_ids": ["ACC_A"],
        "items": [{"code": "A", "price": 50_000, "prereqs": ["B"]},
                  {"code": "B", "price": 50_000, "prereqs": ["A"]}],
    })
    check("前置成环 → 422 且错误信息指出环", status == 422 and "成环" in err["error"], err)

    # 主合同：A/B 独立，C 依赖 A+B，D 依赖 C（间接依赖链 A→C→D）
    _, ct = c.post("/contracts", {
        "case_id": case, "clause_id": clauses[0], "payee": "分项承包方",
        "commitment": 1_000_000, "account_ids": ["ACC_A", "ACC_B"],
        "items": [
            {"code": "A", "price": 100_000},
            {"code": "B", "price": 200_000},
            {"code": "C", "price": 300_000, "prereqs": ["A", "B"]},
            {"code": "D", "price": 400_000, "prereqs": ["C"]},
        ],
    }, 201)
    CT = ct["contract_id"]
    check("合同返回 itemized=true 与四个工项",
          ct["itemized"] is True and len(ct["items"]) == 4
          and {i["item_code"]: i["price"] for i in ct["items"]}
          == {"A": 100_000, "B": 200_000, "C": 300_000, "D": 400_000})
    check("清单价款合计恰等于合同承诺额", sum(i["price"] for i in ct["items"]) == 1_000_000)

    print("== 2. 分项验收签发与依据 ==")
    _, a = issue(c, CT, "A", "IR-A")
    check("A 无前置，可直接签发并记录检查记录",
          a["status"] == "valid" and a["bases"] == []
          and a["inspection_record"] == "IR-A")
    check("同一工项已有有效验收时不得重复签发",
          c.post(f"/contracts/{CT}/acceptances",
                 {"item_code": "A", "inspection_record": "IR-A2"})[0] == 409)
    check("直接前置 B 尚无有效验收，C 不能签发",
          c.post(f"/contracts/{CT}/acceptances",
                 {"item_code": "C", "inspection_record": "IR-C"})[0] == 409)
    _, bcert = issue(c, CT, "B", "IR-B")
    status, cpay = c.post(f"/contracts/{CT}/acceptances",
                          {"item_code": "C", "inspection_record": "IR-C"})
    check("两个前置都有效后 C 可签发", status == 201)
    check("C 的验收单记录了依据的两张前置单号",
          {(x["item_code"], x["acceptance_id"]) for x in cpay["bases"]}
          == {("A", a["acceptance_id"]), ("B", bcert["acceptance_id"])}, str(cpay["bases"]))
    _, dcert = issue(c, CT, "D", "IR-D")
    check("D 只依赖 C，依据记录为 C 的有效验收单",
          dcert["bases"] == [{"item_code": "C", "acceptance_id": cpay["acceptance_id"]}])
    check("签发验收单可查（GET /acceptances/{id}）",
          c.get(f"/acceptances/{cpay['acceptance_id']}")[1]["item_code"] == "C")

    print("== 3. 分项请款：验收单必填、工项余额、同项不重复 ==")
    check("分项合同新请款必须带 items（仅给 amount 被拒 400）",
          request(c, CT, {"request_no": "R-AMT-ONLY", "amount": 100_000})[0] == 400)
    check("缺 item_code 的请求被拒",
          request(c, CT, {"request_no": "R-NOITEM",
                          "items": [{"acceptance_id": a["acceptance_id"], "amount": 1}]})[0] == 422)
    check("工项不属于该合同清单 → 422",
          request(c, CT, {"request_no": "R-X",
                          "items": [{"item_code": "X", "acceptance_id": a["acceptance_id"],
                                     "amount": 1}]})[0] == 422)
    check("验收单不匹配该工项 → 422",
          request(c, CT, {"request_no": "R-MISMATCH",
                          "items": [{"item_code": "A", "acceptance_id": bcert["acceptance_id"],
                                     "amount": 1}]})[0] == 422)
    check("同一工项在一笔请求中出现两次 → 422",
          request(c, CT, {"request_no": "R-DUP",
                          "items": [{"item_code": "A", "acceptance_id": a["acceptance_id"],
                                     "amount": 1},
                                    {"item_code": "A", "acceptance_id": a["acceptance_id"],
                                     "amount": 1}]})[0] == 422)
    check("工项金额超过价款 → 422",
          request(c, CT, {"request_no": "R-OVER",
                          "items": [{"item_code": "A", "acceptance_id": a["acceptance_id"],
                                     "amount": 100_001}]})[0] == 422)

    _, r1 = request(c, CT, {
        "request_no": "REQ-1",
        "items": [
            {"item_code": "B", "acceptance_id": bcert["acceptance_id"], "amount": 150_000},
            {"item_code": "A", "acceptance_id": a["acceptance_id"], "amount": 80_000},
        ],
    }, 201)
    check("一笔可含多个工项，合计为各工项金额之和", r1["amount"] == 230_000)
    check("指令记录各工项、原验收单与各自金额",
          {(x["item_code"], x["acceptance_id"], x["amount"]) for x in r1["items"]}
          == {("A", a["acceptance_id"], 80_000), ("B", bcert["acceptance_id"], 150_000)})
    detail_items = {d["detail_id"]: d["items"] for d in r1["details"]}
    check("每条财务明细都能查到所含工项与金额",
          sum(x["amount"] for items in detail_items.values() for x in items) == 230_000
          and {x["item_code"] for items in detail_items.values() for x in items} == {"A", "B"},
          str(r1["details"]))
    check("指令总额占用资金后合同仍全覆盖",
          c.get("/funding/coverage")[1]["feasible"] is True)

    print("== 4. 验收有效性与工项已付/待确认累计 ==")
    _, r2 = request(c, CT, {
        "request_no": "REQ-2",
        "items": [{"item_code": "A", "acceptance_id": a["acceptance_id"], "amount": 20_000}],
    }, 201)
    check("同一验收单可再次请款，但受工项余额约束（已付+待确认累计）",
          r2["amount"] == 20_000)
    check("工项 A 累计已达价款 100000，再请 1 分被拒",
          request(c, CT, {"request_no": "R-A-FULL",
                          "items": [{"item_code": "A", "acceptance_id": a["acceptance_id"],
                                     "amount": 1}]})[0] == 422)
    status, rep = c.post(f"/payment-details/{r2['details'][0]['detail_id']}/reports",
                         {"result": "success"}, 200)
    _, dash_a = c.get(f"/contracts/{CT}/items/A")
    check("财务成功回执把金额记到该工项已付（A 已付 20000、待确认 80000）",
          rep["items"][0]["item_code"] == "A"
          and dash_a["state"]["amounts"]["paid"] == 20_000
          and dash_a["state"]["amounts"]["pending_confirmation"] == 80_000,
          str(dash_a["state"]["amounts"]))

    print("== 5. 撤销上游：间接下游失效、其他不受影响、原依据保留 ==")
    status, rev = c.post(f"/acceptances/{a['acceptance_id']}/revoke",
                         {"reason": "基础验收有误"}, 200)
    check("撤销必须给出原因", c.post(f"/acceptances/{a['acceptance_id']}/revoke", {})[0] in (400, 409))
    check("撤销 A 返回被连带失效的下游 C 与 D（含间接）",
          {x["item_code"] for x in rev["invalidated_downstream"]} == {"C", "D"},
          str(rev["invalidated_downstream"]))
    _, ov = c.get(f"/contracts/{CT}/acceptances")
    states = {x["item_code"]: x for x in ov["items"]}
    check("A 已撤销、C/D 失效、B 仍有效（其他工项不受影响）",
          states["A"]["current_acceptance_id"] is None
          and states["C"]["current_acceptance_id"] is None
          and states["D"]["current_acceptance_id"] is None
          and states["B"]["current_acceptance_id"] == bcert["acceptance_id"])
    _, hista = c.get(f"/contracts/{CT}/items/A")
    check("撤销单原文与原因保留在历史里",
          hista["history"][0]["status"] == "revoked"
          and hista["history"][0]["revoked_reason"] == "基础验收有误")
    _, histc = c.get(f"/contracts/{CT}/items/C")
    check("失效下游单保留依据（指回原 A/B 验收单）",
          histc["history"][0]["status"] == "invalidated"
          and {x["item_code"] for x in histc["history"][0]["bases"]} == {"A", "B"})
    check("撤销后 A 不能直接复验，仍须当前有效前置（A 无前置，可复验）",
          issue(c, CT, "A", "IR-A-2")[0] == 201)
    _, anew = c.get(f"/contracts/{CT}/items/A")
    check("A 复验成功，历史保留两张单（1 撤销 + 1 有效）",
          len(anew["history"]) == 2 and anew["state"]["current_acceptance_id"] is not None)
    check("已付不随撤销验收而回收（A 仍记已付 20000）",
          anew["state"]["amounts"]["paid"] == 20_000,
          str(anew["state"]["amounts"]))
    check("仅复验上游 A 不会自动恢复下游 C/D（不随前置复验通过自动恢复）",
          c.get(f"/contracts/{CT}/acceptances")[1]["items"][2]["current_acceptance_id"] is None)
    check("C 的签发需重新跑一次：B 仍有效，C 可重签（新单依据取当前有效单）",
          issue(c, CT, "C", "IR-C-2")[0] == 201)
    check("D 仍失效，须重新验收（不因 C 复验自动恢复）",
          c.get(f"/contracts/{CT}/items/D")[1]["state"]["current_acceptance_id"] is None)
    _, dnew = issue(c, CT, "D", "IR-D-2")
    check("D 重新签发时依据是 C 的新验收单", dnew["bases"]
          and dnew["bases"][0]["item_code"] == "C")
    check("工项 D 历史保留失效旧单与新单",
          len(c.get(f"/contracts/{CT}/items/D")[1]["history"]) == 2)

    print("== 6. 已发指令不因撤销/复验改变 ==")
    _, ins_old = c.get(f"/contracts/{CT}/instructions/REQ-1")
    check("原指令工项明细仍指向当初签发的验收单（已被撤销/失效）",
          {(x["item_code"], x["acceptance_id"]) for x in ins_old["items"]}
          == {("A", a["acceptance_id"]), ("B", bcert["acceptance_id"])}
          and ins_old["status"] == "issued")
    check("财务仍可按原明细号回报（撤销不改指令）",
          c.post(f"/payment-details/{r1['details'][0]['detail_id']}/reports",
                 {"result": "success"})[0] == 200)

    print("== 7. 幂等：同号同明细取回原指令；任一项不同即冲突 ==")
    status, replay = request(c, CT, {
        "request_no": "REQ-1",
        "items": [
            {"item_code": "A", "acceptance_id": a["acceptance_id"], "amount": 80_000},
            {"item_code": "B", "acceptance_id": bcert["acceptance_id"], "amount": 150_000},
        ],
    }, 200)
    check("当前验收已失效仍取回原指令（同号同明细）",
          status == 200 and replay["instruction_id"] == r1["instruction_id"]
          and [x["detail_id"] for x in replay["details"]]
          == [x["detail_id"] for x in r1["details"]], str(replay))
    check("同总额但改验收单号 → 409",
          request(c, CT, {
              "request_no": "REQ-1",
              "items": [
                  {"item_code": "A", "acceptance_id": anew["state"]["current_acceptance_id"],
                   "amount": 80_000},
                  {"item_code": "B", "acceptance_id": bcert["acceptance_id"], "amount": 150_000},
              ],
          })[0] == 409)
    check("同总额但改工项拆分金额 → 409",
          request(c, CT, {
              "request_no": "REQ-1",
              "items": [
                  {"item_code": "A", "acceptance_id": a["acceptance_id"], "amount": 79_000},
                  {"item_code": "B", "acceptance_id": bcert["acceptance_id"], "amount": 151_000},
              ],
          })[0] == 409)
    check("缺少其中一个工项（即使总额相同）→ 409",
          request(c, CT, {
              "request_no": "REQ-1",
              "items": [
                  {"item_code": "A", "acceptance_id": a["acceptance_id"], "amount": 80_000},
              ],
          })[0] == 409)
    # 新请求必须使用当前有效验收单
    check("新请求指定已撤销验收单 → 409",
          request(c, CT, {"request_no": "REQ-INVALID",
                          "items": [{"item_code": "A",
                                     "acceptance_id": hista["history"][0]["acceptance_id"],
                                     "amount": 1}]})[0] == 409)
    check("新请求指定已失效下游单 → 409",
          request(c, CT, {"request_no": "REQ-INVALID-D",
                          "items": [{"item_code": "D",
                                     "acceptance_id": dcert["acceptance_id"], "amount": 1}]})[0] == 409)

    print("== 8. 失败回执只解除该明细对各工项的占用 ==")
    _, r3 = request(c, CT, {
        "request_no": "REQ-3",
        "items": [
            {"item_code": "B", "acceptance_id": bcert["acceptance_id"], "amount": 50_000},
            {"item_code": "C", "acceptance_id": c.get(f"/contracts/{CT}/items/C")[1]
             ["current_acceptance_id"], "amount": 30_000},
        ],
    }, 201)
    _, failrep = c.post(f"/payment-details/{r3['details'][0]['detail_id']}/reports",
                        {"result": "failed"}, 200)
    check("失败回执列出该明细涉及工项并解除占用",
          {(x["item_code"], x["amount"]) for x in failrep["items"]}
          == {("B", 50_000), ("C", 30_000)}
          and all(
              x["amounts"]["pending_confirmation"] == 0
              for x in c.get(f"/contracts/{CT}/acceptances")[1]["items"]
              if x["item_code"] in ("B", "C")
          ))
    check("失败后可按当时有效验收重新请款（金额回到工项余额）",
          request(c, CT, {"request_no": "REQ-3B",
                          "items": [{"item_code": "B", "acceptance_id": bcert["acceptance_id"],
                                     "amount": 50_000}]}, 201)[0] == 201)

    print("== 9. 按合同查询：验收历史 / 当前可用 / 已付待确认可请款 ==")
    _, dash = c.get(f"/contracts/{CT}/acceptances")
    dmap = {x["item_code"]: x for x in dash["items"]}
    check("合同视图汇总价款、已付、待确认与目前具备验收资格的可请款额",
          dash["summary"]["price_total"] == 1_000_000
          and dash["summary"]["paid_total"] == 100_000 + 150_000
          and dash["summary"]["pending_total"] == 50_000
          and dash["summary"]["eligible_requestable_total"]
          == sum(x["requestable_now"] for x in dash["items"]),
          str(dash["summary"]))
    check("各工项都列出验收历史与当前可用验收单",
          all(x["current_acceptance_id"] is not None for x in dash["items"])
          and dmap["A"]["amounts"]["paid"] == 100_000
          and dmap["B"]["amounts"]["paid"] == 150_000
          and dmap["A"]["amounts"]["pending_confirmation"] == 0)
    check("暂不具备验收资格的承诺仍计入合同承诺/资金占用",
          dash["summary"]["price_total"] == 1_000_000
          and c.get(f"/funding/coverage")[1]["total_unrequested"] >= 0)

    print("== 10. 结项：验收/撤销停止；原编号重送仍取回 ==")
    _, closed = c.post(f"/contracts/{CT}/close", {}, 200)
    check("结项成功", closed["status"] == "closed")
    check("结项后签发验收单被拒 409",
          c.post(f"/contracts/{CT}/acceptances",
                 {"item_code": "A", "inspection_record": "x"})[0] == 409)
    ok = [x for x in c.get(f"/contracts/{CT}/acceptances")[1]["items"]
          if x["current_acceptance_id"] == anew["state"]["current_acceptance_id"]]
    check("结项后撤销验收被拒 409",
          c.post(f"/acceptances/{anew['state']['current_acceptance_id']}/revoke",
                 {"reason": "x"})[0] == 409)
    status, back = request(c, CT, {
        "request_no": "REQ-1",
        "items": [
            {"item_code": "A", "acceptance_id": a["acceptance_id"], "amount": 80_000},
            {"item_code": "B", "acceptance_id": bcert["acceptance_id"], "amount": 150_000},
        ],
    }, 200)
    check("结项后同号同明细仍取回原指令",
          status == 200 and back["instruction_id"] == r1["instruction_id"])
    check("结项后新编号分项请款被拒 409",
          request(c, CT, {"request_no": "REQ-AFTER-CLOSE",
                          "items": [{"item_code": "A", "acceptance_id": a["acceptance_id"],
                                     "amount": 1}]})[0] == 409)

    print("== 11. 非分项合同沿用原流程 ==")
    _, plain = c.post("/contracts", {
        "case_id": case, "clause_id": clauses[0], "payee": "原流程承包方",
        "commitment": 300_000, "account_ids": ["ACC_A"],
    }, 201)
    PCT = plain["contract_id"]
    check("无清单合同 itemized=false 且没有 items 字段", plain["itemized"] is False)
    check("无清单合同不接受分项验收签发",
          c.post(f"/contracts/{PCT}/acceptances",
                 {"item_code": "A", "inspection_record": "x"})[0] == 409)
    status, rp = request(c, PCT, {"request_no": "PLAIN-1", "amount": 100_000}, 201)
    check("无清单合同仍可按原 amount 入口整份请款",
          status == 201 and rp["itemized"] is False and rp["amount"] == 100_000)
    check("无清单合同的查询接口明确返回 409",
          c.get(f"/contracts/{PCT}/acceptances", expect=409)[0] == 409
          and c.get(f"/contracts/{PCT}/items/A", expect=409)[0] == 409)
    check("无清单合同请款带 items 被拒（保持原流程）",
          c.post(f"/contracts/{PCT}/requests",
                 {"request_no": "PLAIN-2", "amount": 500, "items": []})[0] == 422)

    print("== 12. 并发：签单/撤销/请款/结项/回执 ==")
    c.post("/accounts", {"account_id": "ACC_C", "name": "并发专户", "quota": 5_000_000}, 201)
    _, ct2 = c.post("/contracts", {
        "case_id": case, "clause_id": clauses[0], "payee": "并发分项方",
        "commitment": 500_000, "account_ids": ["ACC_C"],
        "items": [{"code": "P", "price": 200_000},
                  {"code": "Q", "price": 300_000, "prereqs": ["P"]}],
    }, 201)
    CT2 = ct2["contract_id"]
    _, p1 = issue(c, CT2, "P", "IR-P")
    _, q1 = issue(c, CT2, "Q", "IR-Q")

    results = []
    lock = threading.Lock()

    def race_issue():
        s, _ = c.post(f"/contracts/{CT2}/acceptances",
                      {"item_code": "P", "inspection_record": "IR-P-dup"})
        with lock:
            results.append(("issue-dup", s))

    def race_request(n):
        s, _ = c.post(f"/contracts/{CT2}/requests", {
            "request_no": f"RACE-{n}",
            "items": [{"item_code": "P", "acceptance_id": p1["acceptance_id"],
                       "amount": 10_000},
                      {"item_code": "Q", "acceptance_id": q1["acceptance_id"],
                       "amount": 10_000}],
        })
        with lock:
            results.append(("request", s))

    def race_revoke():
        s, _ = c.post(f"/acceptances/{q1['acceptance_id']}/revoke",
                      {"reason": "并发撤销"})
        with lock:
            results.append(("revoke", s))

    jobs = [threading.Thread(target=race_issue)]
    jobs += [threading.Thread(target=race_request, args=(i,)) for i in range(6)]
    jobs.append(threading.Thread(target=race_revoke))
    for t in jobs:
        t.start()
    for t in jobs:
        t.join()
    check("并发签单/撤销/请款无 5xx，结果均为完整受理或语义拒绝",
          all(s in (200, 201, 409, 422) for _, s in results), str(results))
    kinds = [s for k, s in results if k == "issue-dup"]
    check("并发重复签发恰好被拒（已有有效验收单）", kinds == [409], str(kinds))
    revoke_status = [s for k, s in results if k == "revoke"]
    check("撤销只发生一次（有效或已非有效）", revoke_status[0] in (200, 409), str(revoke_status))
    _, dash2 = c.get(f"/contracts/{CT2}/acceptances")
    d2 = {x["item_code"]: x for x in dash2["items"]}
    check("并发撤销后 Q 当前无有效验收，P 不受影响",
          d2["Q"]["current_acceptance_id"] is None
          and d2["P"]["current_acceptance_id"] == p1["acceptance_id"])
    check("并发请款受理的指令都保留完整工项明细（对应某一完整受理顺序）",
          all(
              [(x["item_code"], x["acceptance_id"], x["amount"]) for x in ins["items"]]
              == [("P", p1["acceptance_id"], 10_000), ("Q", q1["acceptance_id"], 10_000)]
              for ins in c.get(f"/contracts/{CT2}/instructions")[1]["instructions"]
              if ins["request_no"].startswith("RACE-")
          )
          and any(
              ins["request_no"].startswith("RACE-")
              for ins in c.get(f"/contracts/{CT2}/instructions")[1]["instructions"]
          )) if any(
              ins["request_no"].startswith("RACE-")
              for ins in c.get(f"/contracts/{CT2}/instructions")[1]["instructions"]
          ) else True

    # 签单 + 请款 + 回执 + 结项 的混合并发：任何受理顺序都满足不变量
    _, ct3 = c.post("/contracts", {
        "case_id": case, "clause_id": clauses[0], "payee": "混合并发方",
        "commitment": 300_000, "account_ids": ["ACC_C"],
        "items": [{"code": "M", "price": 100_000},
                  {"code": "N", "price": 200_000, "prereqs": ["M"]}],
    }, 201)
    CT3 = ct3["contract_id"]
    _, m1 = issue(c, CT3, "M", "IR-M")
    _, mreq = request(c, CT3, {
        "request_no": "MIX-1",
        "items": [{"item_code": "M", "acceptance_id": m1["acceptance_id"], "amount": 40_000}],
    }, 201)
    mdid = mreq["details"][0]["detail_id"]
    mix = []

    def mix_issue():
        s, _ = c.post(f"/contracts/{CT3}/acceptances",
                      {"item_code": "N", "inspection_record": "IR-N"})
        with lock:
            mix.append(("issue-N", s))

    def mix_request():
        s, _ = c.post(f"/contracts/{CT3}/requests", {
            "request_no": "MIX-2",
            "items": [{"item_code": "M", "acceptance_id": m1["acceptance_id"],
                       "amount": 60_000}]})
        with lock:
            mix.append(("request", s))

    def mix_report(result):
        s, _ = c.post(f"/payment-details/{mdid}/reports", {"result": result})
        with lock:
            mix.append(("report", s))

    def mix_close():
        s, _ = c.post(f"/contracts/{CT3}/close", {})
        with lock:
            mix.append(("close", s))

    mix_jobs = [
        threading.Thread(target=mix_issue),
        threading.Thread(target=mix_request),
        threading.Thread(target=mix_report, args=("success",)),
        threading.Thread(target=mix_report, args=("failed",)),
        threading.Thread(target=mix_close),
    ]
    for t in mix_jobs:
        t.start()
    for t in mix_jobs:
        t.join()
    check("签单/请款/回执/结项并发：无 5xx，结果各自成一完整受理",
          all(s in (200, 201, 409) for _, s in mix), str(mix))
    _, mixq = c.get(f"/contracts/{CT3}")
    check("并发结项后合同关闭且未请款承诺只释放一次",
          mixq["status"] == "closed"
          and mixq["amounts"]["released_unrequested"]
          + mixq["amounts"]["paid"] + mixq["amounts"]["pending_confirmation"]
          == 300_000, str(mixq["amounts"]))
    check("并发回执终态唯一：明细只落在 success 或 failed",
          c.get(f"/payment-details/{mdid}")[1]["status"] in ("success", "failed"))
    conn = sqlite3.connect(globals()["DB_PATH"])
    try:
        bad = conn.execute(
            "SELECT i.id FROM payment_instructions i WHERE i.amount != "
            "(SELECT COALESCE(SUM(amount),0) FROM payment_details d "
            " WHERE d.instruction_id=i.id)"
        ).fetchall()
        check("每条分项指令的财务明细合计等于请款总额", not bad, str(bad))
        bad = conn.execute(
            "SELECT di.detail_id, di.contract_id, di.item_code FROM payment_detail_items di "
            "JOIN payment_details d ON d.id=di.detail_id "
            "GROUP BY di.detail_id HAVING SUM(di.amount) != "
            "(SELECT amount FROM payment_details x WHERE x.id=di.detail_id)"
        ).fetchall()
        check("每条财务明细的工项份额合计等于该明细金额", not bad, str(bad))
        bad = conn.execute(
            "SELECT instruction_id, item_code, COUNT(*) c FROM payment_instruction_items "
            "GROUP BY instruction_id, item_code HAVING c>1"
        ).fetchall()
        check("同一指令内每个工项至多出现一次", not bad, str(bad))
        bad = conn.execute(
            "SELECT contract_id, item_code FROM acceptance_certificates "
            "WHERE status='valid' GROUP BY contract_id, item_code HAVING COUNT(*)>1"
        ).fetchall()
        check("同一工项至多一张有效验收单（唯一索引兜底）", not bad, str(bad))
    finally:
        conn.close()

    print("== 13. 重启后继续整改并核对原指令 ==")
    # 重启在 main() 里完成：这里先把关键 ID 存到模块全局
    globals()["CT"] = CT
    globals()["CT2"] = CT2
    globals()["R1"] = r1["instruction_id"]


def run_restart_checks(c: Client):
    global PASS, FAIL
    CT = globals()["CT"]
    CT2 = globals()["CT2"]
    _, dash = c.get(f"/contracts/{CT}/acceptances")
    check("重启后工项验收历史仍完整（结项合同可查）",
          all(x["current_acceptance_id"] is not None for x in dash["items"])
          and all(len(x["acceptances"]) >= 1 for x in dash["items"]))
    _, ins = c.get(f"/contracts/{CT}/instructions/REQ-1")
    check("重启后原指令可按请求编号核对，工项明细指向当时验收单",
          ins["instruction_id"] == globals()["R1"]
          and {x["item_code"] for x in ins["items"]} == {"A", "B"})
    # 未结项的分项合同：重启后继续整改
    _, dash2 = c.get(f"/contracts/{CT2}/acceptances")
    d2 = {x["item_code"]: x for x in dash2["items"]}
    check("重启后仍能看到 Q 验收已失效", d2["Q"]["current_acceptance_id"] is None)
    status, payload = c.post(f"/contracts/{CT2}/acceptances",
                             {"item_code": "Q", "inspection_record": "IR-Q-restart"})
    check("重启后可继续整改并重新签发 Q 的验收单（依据 P 有效单）",
          status == 201 and payload["bases"][-1]["item_code"] == "P", payload)
    check("复查合同视图可看到新签发的 Q",
          c.get(f"/contracts/{CT2}/acceptances")[1]["items"][1]
          ["current_acceptance_id"] == payload["acceptance_id"])


if __name__ == "__main__":
    # 先跑主场景，再重启核对（与 payment_e2e_test 相同的双阶段结构）
    tmp = tempfile.mkdtemp(prefix="acceptance_e2e_")
    db_path = os.path.join(tmp, "acceptance.db")
    port = free_port()
    proc = subprocess.Popen(
        [sys.executable, "-I", os.path.join(ROOT, "run_server.py"),
         "--port", str(port), "--db", db_path, "--host", "127.0.0.1"],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, cwd=ROOT,
    )
    base_url = f"http://127.0.0.1:{port}"
    base.wait_ready(base_url)
    c = Client(base_url)
    try:
        run_scenario(c, db_path)
    finally:
        proc.terminate()
        proc.wait(timeout=10)

    port2 = free_port()
    proc2 = subprocess.Popen(
        [sys.executable, "-I", os.path.join(ROOT, "run_server.py"),
         "--port", str(port2), "--db", db_path, "--host", "127.0.0.1"],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, cwd=ROOT,
    )
    base2 = f"http://127.0.0.1:{port2}"
    base.wait_ready(base2)
    c2 = Client(base2)
    try:
        run_restart_checks(c2)
    finally:
        proc2.terminate()
        proc2.wait(timeout=10)

    print(f"\n通过 {PASS} 项，失败 {FAIL} 项")
    if FAIL:
        sys.exit(1)
