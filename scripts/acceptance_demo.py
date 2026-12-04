#!/usr/bin/env python3
"""分项验收 / 整改 / 分项请款可复跑示例（零第三方依赖，自动启停本地服务）。

运行：
    python3 -I scripts/acceptance_demo.py

脚本会用一个"基础工程 → 主体工程 → 收尾工程"的分项合同演示：
  1. 登记工项清单（编号/价款/直接前置），价款合计等于承诺额，前置成环被拒；
  2. 凭检查记录签发验收单；前置未验收时下游不能签发；重复签发被拒；
  3. 一笔请款覆盖两个工项，各带自己的验收单号与金额；财务明细号可反查工项；
  4. 把指令交给财务后，发现基础工程验收有误：按单号撤销并记明原因，
     下游（含间接）验收一并失效，但**已发指令原样保留**；
  5. 财务仍按原明细号回报：成功记在原工项已付账上，失败只解除该明细占用；
  6. 整改后重新签发验收，下游必须重新验收（不会随上游复验自动恢复）；
  7. 重启服务，继续整改并核对原指令。

每一步都带断言；任何规则不满足会以非零码退出。
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import payment_demo as pd  # noqa: E402  复用启动器/打印工具

Api = pd.Api
step = pd.step
show = pd.show
yuan = pd.yuan
check = pd.check
start_server = pd.start_server
free_port = pd.free_port


def issue(api: Api, ct: str, code: str, record: str):
    return api.post(f"/contracts/{ct}/acceptances",
                    {"item_code": code, "inspection_record": record})


def request(api: Api, ct: str, body: dict):
    return api.post(f"/contracts/{ct}/requests", body)


def main():
    tmp = tempfile.mkdtemp(prefix="acceptance_demo_")
    db_path = os.path.join(tmp, "demo.db")
    print(f"演示数据库: {db_path}（删除该目录即重置）")
    procs: list[subprocess.Popen] = []
    proc, base = start_server(db_path, free_port())
    procs.append(proc)
    api = Api(base)
    try:
        run(api, db_path, procs, proc)
    finally:
        for p in procs:
            if p.poll() is None:
                p.terminate()
            try:
                p.wait(timeout=10)
            except subprocess.TimeoutExpired:
                p.kill()
    print(f"\n演示全部通过（{pd.PASS_STEPS} 项断言）。"
          f"可复跑：python3 -I scripts/acceptance_demo.py")


def run(api: Api, db_path: str, procs, first_proc):
    # ---------- 0. 造出已公布通过的子案 ----------
    step("0. 议事流程产出：已公布且通过的子案（与付款流程一致）")
    _, p = api.post("/proposals", {"title": "社区服务中心改造 · 分项验收案"})
    pid = p["proposal_id"]
    _, cl = api.post(f"/proposals/{pid}/clauses",
                     {"code": "C1", "text": "中心改造工程"})
    clause = cl["clause_id"]
    _, sp = api.post(f"/proposals/{pid}/split",
                     {"groups": [{"clause_ids": [clause]}]})
    case_id = sp["created_case_ids"][0]
    api.put(f"/cases/{case_id}/roster",
            {"members": [{"member_id": f"m{i}", "name": f"委员{i}"} for i in range(3)]})
    for mid in ("m0", "m1", "m2"):
        api.post(f"/cases/{case_id}/ballots", {"member_id": mid, "vote": "yes"})
    _, opened = api.post(f"/cases/{case_id}/open", {})
    check(opened["passed"] is True, f"子案 {case_id} 开票通过")
    print(f"  子案 {case_id}，条款 {clause}。")

    # ---------- 1. 账户 ----------
    step("1. 登记共用资金账户（整数分）")
    api.post("/accounts",
             {"account_id": "ACC_MAIN", "name": "街道工程专户", "quota": 1_200_000})
    api.post("/accounts",
             {"account_id": "ACC_SUB", "name": "社区配套账户", "quota": 1_200_000})
    _, acct = api.get("/accounts/ACC_MAIN")
    check(acct["available"] == 1_200_000, "工程专户初始余下额度 = 总额度")

    # ---------- 2. 分项合同 ----------
    step("2. 登记执行合同并附工项清单（价款合计 = 承诺额；前置不能成环）")
    items = [
        {"code": "BASE", "price": 300_000},
        {"code": "MAIN", "price": 500_000, "prereqs": ["BASE"]},
        {"code": "FINISH", "price": 200_000, "prereqs": ["MAIN"]},
    ]
    s, bad = api.post("/contracts", {
        "case_id": case_id, "clause_id": clause, "payee": "示范承包方",
        "commitment": 1_000_000, "account_ids": ["ACC_MAIN"],
        "items": [
            {"code": "X", "price": 500_000, "prereqs": ["Y"]},
            {"code": "Y", "price": 500_000, "prereqs": ["X"]},
        ]})
    check(s == 422 and "成环" in bad.get("error", ""),
          f"前置成环整项拒绝（HTTP {s}: {bad.get('error')}）")
    print(f"  → 成环反例：{bad['error']}")

    _, ct = api.post("/contracts", {
        "case_id": case_id, "clause_id": clause, "payee": "示范承包方",
        "commitment": 1_000_000, "account_ids": ["ACC_MAIN", "ACC_SUB"], "items": items})
    CT = ct["contract_id"]
    check(ct["itemized"] is True and
          sum(i["price"] for i in ct["items"]) == 1_000_000,
          "合同附三个工项，价款合计 1,000,000 分 = 承诺额")
    show("GET /contracts/{id} 的工项清单", ct["items"])
    s, err = api.post("/contracts", {
        "case_id": case_id, "clause_id": clause, "payee": "清单不符方",
        "commitment": 900_000, "account_ids": ["ACC_MAIN", "ACC_SUB"], "items": items})
    check(s == 422, f"价款合计与承诺额不符拒绝（HTTP {s}）")
    print(f"  → {err['error']}")

    # ---------- 3. 验收 ----------
    step("3. 签发验收单：前置须有有效验收；同一工项不得重复签发")
    s, err = issue(api, CT, "MAIN", "IR-MAIN-001")
    check(s == 409, f"BASE 未验收时 MAIN 不能签发（HTTP {s}）")
    print(f"  → 跳过前置签发被拒：{err['error']}")
    _, base_cert = issue(api, CT, "BASE", "IR-BASE-001")
    check(base_cert["bases"] == [], "BASE 无前置，验收单无依据")
    s, dup = issue(api, CT, "BASE", "IR-BASE-DUP")
    check(s == 409, f"BASE 已有有效验收，重复签发拒绝（HTTP {s}）")
    print(f"  → {dup['error']}")
    _, main_cert = issue(api, CT, "MAIN", "IR-MAIN-002")
    check(main_cert["bases"] ==
          [{"item_code": "BASE", "acceptance_id": base_cert["acceptance_id"]}],
          "MAIN 验收单记录依据：BASE 的验收单号")
    print(f"  → MAIN 依据：{main_cert['bases']}")
    _, finish_cert = issue(api, CT, "FINISH", "IR-FINISH-001")
    check(finish_cert["bases"] ==
          [{"item_code": "MAIN", "acceptance_id": main_cert["acceptance_id"]}],
          "FINISH 验收单依据 MAIN 的验收单号")

    # ---------- 4. 分项请款 ----------
    step("4. 一笔请款覆盖 BASE + MAIN，各带验收单号与本次金额")
    s, r1 = request(api, CT, {
        "request_no": "REQ-ITEM-001",
        "items": [
            {"item_code": "BASE", "acceptance_id": base_cert["acceptance_id"],
             "amount": 180_000},
            {"item_code": "MAIN", "acceptance_id": main_cert["acceptance_id"],
             "amount": 200_000},
        ],
        "allocations": [
            {"account_id": "ACC_MAIN", "amount": 180_000},
            {"account_id": "ACC_SUB", "amount": 200_000},
        ],
    })
    check(s == 201 and r1["amount"] == 380_000,
          f"请款合计 380000 分（HTTP {s}）")
    show("交给财务的分项付款指令", r1)
    details = r1["details"]
    detail_base = details[0]        # ACC_MAIN：BASE 180000
    detail_main = details[1]        # ACC_SUB：MAIN 200000
    print(f"  财务明细号：{detail_main['detail_id']}（MAIN 200000，ACC_SUB）")
    print(f"              {detail_base['detail_id']}（BASE 180000，ACC_MAIN）")
    _, pd_base = api.get(f"/payment-details/{detail_base['detail_id']}")
    check({i["item_code"] for i in pd_base["items"]} >= {"BASE"},
          "按财务明细号可反查所含工项与原验收单")

    print("\n  同一请求编号、相同工项/验收单/金额明细重送 → 取回原指令：")
    s, replay = request(api, CT, {
        "request_no": "REQ-ITEM-001",
        "items": [
            {"item_code": "BASE", "acceptance_id": base_cert["acceptance_id"],
             "amount": 180_000},
            {"item_code": "MAIN", "acceptance_id": main_cert["acceptance_id"],
             "amount": 200_000},
        ]})
    check(s == 200 and replay["instruction_id"] == r1["instruction_id"],
          "幂等重送取回同一指令")
    s, conflict = request(api, CT, {
        "request_no": "REQ-ITEM-001",
        "items": [
            {"item_code": "BASE", "acceptance_id": base_cert["acceptance_id"],
             "amount": 170_000},
            {"item_code": "MAIN", "acceptance_id": main_cert["acceptance_id"],
             "amount": 210_000},
        ]})
    check(s == 409, "同总额但改工项金额 → 409")
    print(f"  → 同号改明细 HTTP {s}：{conflict['error']}")

    # ---------- 5. 撤单 ----------
    step("5. 事后发现 BASE 验收有误：按单号撤销并记明原因（已发指令不动）")
    s, rev = api.post(f"/acceptances/{base_cert['acceptance_id']}/revoke",
                      {"reason": "基础工程隐蔽验收记录不实，需整改"})
    check(s == 200, "撤销 BASE 成功")
    check({x["item_code"] for x in rev["invalidated_downstream"]}
          == {"MAIN", "FINISH"},
          "下游 MAIN 与间接下游 FINISH 一并失效，其他工项不受影响")
    print(f"  → 连带失效：{rev['invalidated_downstream']}")
    _, ins = api.get(f"/contracts/{CT}/instructions/REQ-ITEM-001")
    check(ins["instruction_id"] == r1["instruction_id"] and
          any(i["acceptance_id"] == base_cert["acceptance_id"]
              for i in ins["items"]),
          "已发指令原样保留，工项明细仍指向原验收单")
    print("  → 已发指令不变：财务仍按原明细号处理，无需退回重开。")

    # ---------- 6. 财务回执 ----------
    step("6. 财务按原明细号回报：成功记账 / 失败解除占用")
    s, rep_base = api.post(f"/payment-details/{detail_base['detail_id']}/reports",
                           {"result": "success"})
    check(s == 200, f"BASE 明细成功回执（HTTP {s}）")
    check(rep_base["items"][0]["item_code"] == "BASE",
          "成功留在原工项 BASE 的已付账上（撤销验收不回收已付款）")
    s, rep_main = api.post(f"/payment-details/{detail_main['detail_id']}/reports",
                           {"result": "failed"})
    check(s == 200, f"MAIN 明细失败回执（HTTP {s}）")
    check({i["item_code"] for i in rep_main["items"]} == {"MAIN"},
          "失败只解除该明细对 MAIN 的占用")
    _, item_main = api.get(f"/contracts/{CT}/items/MAIN")
    check(item_main["state"]["amounts"]["pending_confirmation"] == 0,
          "MAIN 待确认归零，但当前验收已失效 → 可请款额仍为 0")
    check(item_main["state"]["requestable_now"] == 0,
          "验收失效期间即便有钱也不能请款")
    _, view = api.get(f"/contracts/{CT}/acceptances")
    show("按合同查询工项验收/金额（撤销后）", view["summary"])
    s, err = request(api, CT, {
        "request_no": "REQ-AFTER-REVOKE",
        "items": [{"item_code": "MAIN", "acceptance_id": main_cert["acceptance_id"],
                  "amount": 1}]})
    check(s == 409, f"用已失效验收单发新请款被拒（HTTP {s}）")
    print(f"  → {err['error']}")

    # ---------- 7. 整改复验 ----------
    step("7. 整改后重新验收：上游复验不会自动恢复下游")
    _, base2 = issue(api, CT, "BASE", "IR-BASE-002")
    check(base2["acceptance_id"] != base_cert["acceptance_id"],
          "BASE 重新验收得到新单（旧单保留在历史）")
    _, after = api.get(f"/contracts/{CT}/acceptances")
    check(all(x["current_acceptance_id"] is None
              for x in after["items"] if x["item_code"] in ("MAIN", "FINISH")),
          "仅复验 BASE：MAIN/FINISH 仍失效，必须各自重新验收")
    print("  → 下游不随上游复验自动恢复（需重新验收，避免带病请款）。")
    _, main2 = issue(api, CT, "MAIN", "IR-MAIN-003")
    check(main2["bases"][0]["acceptance_id"] == base2["acceptance_id"],
          "MAIN 新验收单依据的是 BASE 的新单")
    s, r2 = request(api, CT, {
        "request_no": "REQ-ITEM-002",
        "items": [{"item_code": "MAIN", "acceptance_id": main2["acceptance_id"],
                  "amount": 250_000}]})
    check(s == 201, "整改后凭新验收单可继续请款（失败释放的余额 + 未请部分）")
    print(f"  → 新指令 {r2['instruction_id']}，金额 {r2['amount']}")
    s, replay = request(api, CT, {
        "request_no": "REQ-ITEM-001",
        "items": [
            {"item_code": "BASE", "acceptance_id": base_cert["acceptance_id"],
             "amount": 180_000},
            {"item_code": "MAIN", "acceptance_id": main_cert["acceptance_id"],
             "amount": 200_000},
        ]})
    check(s == 200 and replay["instruction_id"] == r1["instruction_id"],
          "旧编号在整改/复验后仍能取回原指令（原验收单号与金额不变）")

    # ---------- 8. 重启 ----------
    step("8. 重启服务（同一 SQLite 文件），继续整改并核对原指令")
    first_proc.terminate()
    first_proc.wait(timeout=10)
    proc2, base_url = start_server(db_path, free_port())
    procs.append(proc2)
    api.base = base_url
    _, health = api.get("/health")
    check(health["status"] == "ok", "重启后健康检查正常")
    _, ins_after = api.get(f"/contracts/{CT}/instructions/REQ-ITEM-001")
    check(ins_after["instruction_id"] == r1["instruction_id"],
          "重启后原指令可按请求编号核对")
    _, hist = api.get(f"/contracts/{CT}/items/BASE")
    check(len(hist["history"]) == 2 and
          {h["status"] for h in hist["history"]} == {"revoked", "valid"},
          "重启后 BASE 验收历史完整（撤销单与新单都在）")
    _, dash = api.get(f"/contracts/{CT}/acceptances")
    check(any(x["item_code"] == "FINISH" and x["current_acceptance_id"] is None
              for x in dash["items"]),
          "重启后 FINISH 仍处于失效，待重新验收")
    _, fin = issue(api, CT, "FINISH", "IR-FINISH-002")
    check(fin["bases"][0]["item_code"] == "MAIN",
          "重启后可继续整改：FINISH 凭 MAIN 新单重新验收")

    # ---------- 9. 对账 ----------
    step("9. 最终对账")
    _, dash2 = api.get(f"/contracts/{CT}/acceptances")
    print("  工项对账（单位：分）")
    print(f"  {'工项':<8}{'价款':>8}{'已付':>8}{'待确认':>8}{'可请款':>10}  当前验收")
    for x in dash2["items"]:
        a = x["amounts"]
        print(f"  {x['item_code']:<8}{a['price']:>8}{a['paid']:>8}"
              f"{a['pending_confirmation']:>8}{x['requestable_now']:>10}"
              f"  {x['current_acceptance_id']}")
    _, acct2 = api.get("/accounts/ACC_MAIN")
    print(f"\n  账户 ACC_MAIN：额度 {yuan(acct2['quota'])}，已付 {yuan(acct2['paid'])}，"
          f"待确认 {yuan(acct2['pending_confirmation'])}，余下 {yuan(acct2['available'])}")
    check(acct2["quota"] == acct2["paid"] + acct2["pending_confirmation"]
          + acct2["available"], "账户恒等式成立：额度 = 已付 + 待确认 + 余下")
    check(sum(x["price"] for x in dash2["items"]) == dash2["commitment"],
          "工项价款合计始终等于合同承诺额")
    print("\n  对账结论：")
    print("  - 已交给财务的 REQ-ITEM-001 不因撤销 BASE 验收而改变；")
    print("    BASE 部分成功付款仍记在原工项，MAIN 部分失败只解除 MAIN 占用。")
    print("  - MAIN/FINISH 的旧验收单随 BASE 撤销而失效且不自动恢复；")
    print("    整改后各自重新签发新单才能继续请款。")
    print("  - 所有历史验收单（撤销原因、原依据）与指令明细完整保留，重启可核对。")


if __name__ == "__main__":
    main()
