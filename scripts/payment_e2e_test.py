#!/usr/bin/env python3
"""合同付款与对账端到端验收测试（仅标准库）。

覆盖需求中的每条关键规则：
1. 共用资金账户登记与整数分额度；账户可被多合同共用；
2. 只能为"已公布且通过"的子案条款登记合同，合同指定收款方/承诺额/可用账户；
3. 账户扣除已付+待确认不得透支；剩余额度经账户间调配必须同时覆盖所有
   未结项合同的未请款金额（最大流判定），新合同/降额整项校验；
4. 未请款承诺可在允许账户间重新调配，不被早先固定分摊错误拒绝；
5. 请款正额、不超剩余、可多分账户；请求编号合同内幂等，同号同额取回
   原指令（含结项后），同号异额 409；发出后分摊固定，剩余承诺仍全覆盖；
6. 财务回执可乱序/重复：同一明细终态只确认一次，同结果重送不记账，
   冲突结果 409；失败恢复合同可请款额，合同已结项则直接释放回账户；
7. 结项停新请款、释放未请款承诺；已发明细仍可补报；已付不退回、
   结果未明款不提前释放；
8. 查询合同剩余可请款/指令/明细状态与账户总额/已付/待确认；
9. 并发同号请款、回执竞争、并发结项/改额/登记均原子生效或拒绝，无 5xx；
10. 重启后台账与指令可核对，并能继续补报对账。

用法：python3 -I scripts/payment_e2e_test.py
"""
from __future__ import annotations

import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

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


class Client:
    def __init__(self, base: str):
        self.base = base

    def call(self, method: str, path: str, body=None, expect=None):
        data = None if body is None else json.dumps(body).encode("utf-8")
        req = urllib.request.Request(
            self.base + path,
            data=data,
            method=method,
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
                status = resp.status
        except urllib.error.HTTPError as e:
            payload = json.loads(e.read().decode("utf-8"))
            status = e.code
        if expect is not None and status != expect:
            raise AssertionError(f"{method} {path} 期望 {expect} 实际 {status}: {payload}")
        return status, payload

    def get(self, path, expect=200):
        return self.call("GET", path, expect=expect)

    def post(self, path, body, expect=None):
        return self.call("POST", path, body, expect)

    def put(self, path, body, expect=None):
        return self.call("PUT", path, body, expect)


def free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def wait_ready(base: str):
    for _ in range(60):
        try:
            urllib.request.urlopen(base + "/health", timeout=1)
            return
        except OSError:
            time.sleep(0.1)
    raise RuntimeError("服务未就绪")


def start_server(db_path: str, port: int):
    proc = subprocess.Popen(
        [sys.executable, "-I", os.path.join(ROOT, "run_server.py"),
         "--port", str(port), "--db", db_path, "--host", "127.0.0.1"],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        cwd=ROOT,
    )
    base = f"http://127.0.0.1:{port}"
    try:
        wait_ready(base)
    except Exception:
        out = proc.stdout.read().decode() if proc.stdout else ""
        proc.kill()
        raise RuntimeError(f"启动失败:\n{out}")
    return proc, base


def setup_passed_case(c: Client, title: str, codes=("C1",), members=3, all_yes=True):
    """走完整议事流程造出一个已公布且通过的子案，返回 (pid, case_id, clause_ids, passed)。"""
    _, p = c.post("/proposals", {"title": title}, 201)
    pid = p["proposal_id"]
    cids = []
    for code in codes:
        _, cl = c.post(f"/proposals/{pid}/clauses",
                       {"code": code, "text": f"条款 {code}"}, 201)
        cids.append(cl["clause_id"])
    _, sp = c.post(f"/proposals/{pid}/split",
                   {"groups": [{"clause_ids": cids}]}, 201)
    case_id = sp["created_case_ids"][0]
    roster = [{"member_id": f"m{i}", "name": f"委员{i}"} for i in range(members)]
    c.put(f"/cases/{case_id}/roster", {"members": roster}, 200)
    if all_yes:
        votes = ["yes"] * members
    else:
        # 4 人：2 赞成、1 反对、1 弃权 -> 2 不严格超过 2 -> 不通过
        votes = ["yes", "yes", "no", "abstain"][:members]
    for i, v in enumerate(votes):
        c.post(f"/cases/{case_id}/ballots", {"member_id": f"m{i}", "vote": v}, 201)
    _, opened = c.post(f"/cases/{case_id}/open", {}, 200)
    return pid, case_id, cids, opened["passed"]


def main():
    tmp = tempfile.mkdtemp(prefix="payment_e2e_")
    db_path = os.path.join(tmp, "payment.db")
    port = free_port()
    proc, base = start_server(db_path, port)
    c = Client(base)
    try:
        run_scenario(c)
    finally:
        proc.terminate()
        proc.wait(timeout=10)

    # 重启：同一 db 文件、新端口，继续对账
    port2 = free_port()
    proc2, base2 = start_server(db_path, port2)
    c2 = Client(base2)
    try:
        run_restart_checks(c2, db_path)
    finally:
        proc2.terminate()
        proc2.wait(timeout=10)

    print(f"\n通过 {PASS} 项，失败 {FAIL} 项")
    if FAIL:
        sys.exit(1)


def run_scenario(c: Client):
    print("== 1. 合同只能挂在已公布通过的子案条款上 ==")
    # 未开票子案
    _, p0 = c.post("/proposals", {"title": "未开票案"}, 201)
    cl0 = c.post(f"/proposals/{p0['proposal_id']}/clauses",
                 {"code": "X0", "text": "x"}, 201)[1]["clause_id"]
    case_active = c.post(f"/proposals/{p0['proposal_id']}/split",
                         {"groups": [{"clause_ids": [cl0]}]}, 201)[1]["created_case_ids"][0]
    check("未开票子案不能登记合同",
          c.post("/contracts", {"case_id": case_active, "clause_id": cl0,
                                "payee": "P", "commitment": 100,
                                "account_ids": ["ACC_A"]})[0] == 409)
    # 已开票但未通过
    _, case_fail, cf_ids, passed = setup_passed_case(
        c, "未通过案", ["F1"], members=4, all_yes=False)
    check("造数：4 人 2 赞成未过半，passed=false", passed is False)
    check("未通过子案不能登记合同",
          c.post("/contracts", {"case_id": case_fail, "clause_id": cf_ids[0],
                                "payee": "P", "commitment": 100,
                                "account_ids": ["ACC_A"]})[0] == 409)
    # 主场景：已通过子案，三条条款
    _, case_main, main_clauses, main_passed = setup_passed_case(
        c, "社区服务中心改造（付款验收）", ["C1", "C2", "C3"], members=3)
    c1, c2, c3 = main_clauses
    check("主场景子案已公布且通过", main_passed is True and len(main_clauses) == 3)
    # 另一个已通过案，用于条款归属校验
    _, case_other, other_clauses, _ = setup_passed_case(c, "另案", ["O1"], members=3)

    print("== 2. 登记共用资金账户与总额度（整数分） ==")
    check("非法额度（小数）被拒",
          c.post("/accounts", {"account_id": "BAD1", "name": "b", "quota": 100.5})[0] == 400)
    check("负额度被拒",
          c.post("/accounts", {"account_id": "BAD2", "name": "b", "quota": -1})[0] == 400)
    check("缺少 name 被拒",
          c.post("/accounts", {"quota": 100})[0] == 400)
    _, acct_a = c.post("/accounts",
                       {"account_id": "ACC_A", "name": "街道财政专户", "quota": 1_500_000}, 201)
    _, acct_b = c.post("/accounts",
                       {"account_id": "ACC_B", "name": "社区共建账户", "quota": 800_000}, 201)
    check("账户返回总额度与零余额",
          acct_a["quota"] == 1_500_000 and acct_a["paid"] == 0
          and acct_a["pending_confirmation"] == 0 and acct_a["available"] == 1_500_000)
    check("重复账户编号拒绝",
          c.post("/accounts", {"account_id": "ACC_A", "name": "重复", "quota": 1})[0] == 409)
    _, alist = c.get("/accounts")
    check("账户列表含两个共用账户",
          {a["account_id"] for a in alist["accounts"]} == {"ACC_A", "ACC_B"})
    _, auto_acct = c.post("/accounts", {"name": "服务端编号账户", "quota": 5000}, 201)
    check("省略 account_id 时服务端生成 acct_ 稳定编号",
          auto_acct["account_id"].startswith("acct_"))
    _, auto_one = c.get(f"/accounts/{auto_acct['account_id']}")
    check("GET /accounts/{id} 可查单个账户汇总",
          auto_one["account_id"] == auto_acct["account_id"] and auto_one["quota"] == 5000)

    print("== 3. 登记执行合同与全局覆盖校验 ==")
    check("承诺金额非正拒绝",
          c.post("/contracts", {"case_id": case_main, "clause_id": c1, "payee": "甲",
                                 "commitment": 0, "account_ids": ["ACC_A"]})[0] == 400)
    check("未知账户拒绝（404）",
          c.post("/contracts", {"case_id": case_main, "clause_id": c1, "payee": "甲",
                                "commitment": 1000, "account_ids": ["NOPE"]})[0] == 404)
    check("条款不属于该子案拒绝（422）",
          c.post("/contracts", {"case_id": case_main, "clause_id": other_clauses[0],
                                "payee": "甲", "commitment": 1000,
                                "account_ids": ["ACC_A"]})[0] == 422)
    check("本案条款挂到别的子案拒绝（422）",
          c.post("/contracts", {"case_id": case_other, "clause_id": c1,
                                "payee": "甲", "commitment": 1000,
                                "account_ids": ["ACC_A"]})[0] == 422)
    _, ct1 = c.post("/contracts", {
        "case_id": case_main, "clause_id": c1, "payee": "华厨厨房设备有限公司",
        "commitment": 900_000, "account_ids": ["ACC_A", "ACC_B"]}, 201)
    _, ct2 = c.post("/contracts", {
        "case_id": case_main, "clause_id": c2, "payee": "安顺无障碍工程队",
        "commitment": 600_000, "account_ids": ["ACC_B"]}, 201)
    _, ct3 = c.post("/contracts", {
        "case_id": case_main, "clause_id": c3, "payee": "绿芽园艺服务队",
        "commitment": 300_000, "account_ids": ["ACC_A", "ACC_B"]}, 201)
    CT1, CT2, CT3 = ct1["contract_id"], ct2["contract_id"], ct3["contract_id"]
    check("合同初始剩余可请款=承诺额",
          ct1["amounts"]["remaining_requestable"] == 900_000
          and ct2["amounts"]["remaining_requestable"] == 600_000
          and ct3["amounts"]["remaining_requestable"] == 300_000)
    # CT4：B 专户已被 CT2 的 600 独占式需求压到 800 额度，再加 200 万 B-only 必失败
    check("覆盖不足的新合同被整项拒绝（不落库）",
          c.post("/contracts", {
              "case_id": case_main, "clause_id": c1, "payee": "超额承包商",
              "commitment": 2_000_000, "account_ids": ["ACC_B"]})[0] == 409)
    _, clist = c.get("/contracts")
    check("被拒合同未创建（仍只有 3 份主合同+后续并发合同另计）",
          all(x["payee"] != "超额承包商" for x in clist["contracts"]))
    _, cov = c.get("/funding/coverage")
    check("覆盖诊断可行且给出调配方案（CT2->B 600，CT1/CT3->A 共1200）",
          cov["feasible"] is True and cov["shortfall"] == 0
          and {(a["contract_id"], a["account_id"]): a["amount"]
               for a in cov["planned_allocations"]}.get((CT2, "ACC_B")) == 600_000
          and sum(a["amount"] for a in cov["planned_allocations"] if a["account_id"] == "ACC_A") == 1_200_000,
          str(cov.get("planned_allocations")))

    print("== 4. 下调额度受覆盖约束 ==")
    check("降到 500000 使 B-only 的 CT2 600000 无法覆盖，拒绝",
          c.put("/accounts/ACC_B/quota", {"quota": 500_000})[0] == 409)
    _, b700 = c.put("/accounts/ACC_B/quota", {"quota": 700_000}, 200)
    check("降到 700000（仍覆盖 CT2）成功且额度生效",
          b700["quota"] == 700_000 and b700["available"] == 700_000)
    _, cov2 = c.get("/funding/coverage")
    check("改额后全局覆盖仍可行", cov2["feasible"] is True)

    print("== 5. 请款指令：明细编号、分摊、幂等、超额 ==")
    _, r1 = c.post(f"/contracts/{CT1}/requests", {
        "request_no": "REQ-CT1-001", "amount": 400_000,
        "allocations": [{"account_id": "ACC_A", "amount": 300_000},
                        {"account_id": "ACC_B", "amount": 100_000}]}, 201)
    check("指令带收款方与金额", r1["payee"] == "华厨厨房设备有限公司" and r1["amount"] == 400_000)
    check("指令列出两条明细的账户/金额/编号",
          len(r1["details"]) == 2
          and [d["line_no"] for d in r1["details"]] == [1, 2]
          and {d["account_id"]: d["amount"] for d in r1["details"]}
          == {"ACC_A": 300_000, "ACC_B": 100_000}
          and all(d["detail_id"].startswith("payd_") and d["status"] == "pending"
                  for d in r1["details"]))
    d1a, d1b = r1["details"][0]["detail_id"], r1["details"][1]["detail_id"]
    _, aa = c.get("/accounts/ACC_A")
    _, ab = c.get("/accounts/ACC_B")
    check("发指令后账户待确认增加、余下额度相应减少（不透支）",
          aa["pending_confirmation"] == 300_000 and aa["available"] == 1_200_000
          and ab["pending_confirmation"] == 100_000 and ab["available"] == 600_000)
    s, r1_replay = c.post(f"/contracts/{CT1}/requests", {
        "request_no": "REQ-CT1-001", "amount": 400_000,
        "allocations": [{"account_id": "ACC_B", "amount": 400_000}]}, 200)
    check("同号同额重送取回原指令（含原明细编号与固定分摊）",
          s == 200 and r1_replay["instruction_id"] == r1["instruction_id"]
          and [d["detail_id"] for d in r1_replay["details"]] == [d1a, d1b]
          and {d["account_id"]: d["amount"] for d in r1_replay["details"]}
          == {"ACC_A": 300_000, "ACC_B": 100_000})
    check("同号不同金额拒绝（409）",
          c.post(f"/contracts/{CT1}/requests",
                 {"request_no": "REQ-CT1-001", "amount": 399_999})[0] == 409)
    check("请款超过剩余可请款（500000）拒绝（422）",
          c.post(f"/contracts/{CT1}/requests",
                 {"request_no": "REQ-CT1-OVER", "amount": 500_001})[0] == 422)
    check("零/负/小数请款拒绝",
          c.post(f"/contracts/{CT1}/requests", {"request_no": "X1", "amount": 0})[0] == 400
          and c.post(f"/contracts/{CT1}/requests", {"request_no": "X2", "amount": -5})[0] == 400
          and c.post(f"/contracts/{CT1}/requests", {"request_no": "X3", "amount": 1.5})[0] == 400)
    check("分摊合计与请款额不一致拒绝",
          c.post(f"/contracts/{CT1}/requests", {
              "request_no": "REQ-BAD-SUM", "amount": 100_000,
              "allocations": [{"account_id": "ACC_A", "amount": 99_999}]})[0] == 400)
    check("分摊到合同未登记账户拒绝（422）",
          c.post(f"/contracts/{CT2}/requests", {
              "request_no": "REQ-CT2-BADACC", "amount": 100_000,
              "allocations": [{"account_id": "ACC_A", "amount": 100_000}]})[0] == 422)
    check("同一指令重复账户拒绝",
          c.post(f"/contracts/{CT1}/requests", {
              "request_no": "REQ-DUP-ACCT", "amount": 100_000,
              "allocations": [{"account_id": "ACC_A", "amount": 50_000},
                              {"account_id": "ACC_A", "amount": 50_000}]})[0] == 400)
    # R2：CT2 全额 B（B 此时余下 600000，恰好）
    _, r2 = c.post(f"/contracts/{CT2}/requests", {
        "request_no": "REQ-CT2-001", "amount": 600_000,
        "allocations": [{"account_id": "ACC_B", "amount": 600_000}]}, 201)
    d2 = r2["details"][0]["detail_id"]
    _, ab2 = c.get("/accounts/ACC_B")
    check("R2 后 B 待确认=700000=额度，余下 0 但未透支",
          ab2["pending_confirmation"] == 700_000 and ab2["available"] == 0
          and ab2["paid"] == 0)
    # R3：CT3 不指定分摊 -> 服务端按覆盖流自动分到 A
    _, r3 = c.post(f"/contracts/{CT3}/requests",
                   {"request_no": "REQ-CT3-001", "amount": 300_000}, 201)
    d3 = r3["details"][0]["detail_id"]
    check("省略分摊时服务端自动选择可覆盖账户（CT3->A 300000）",
          len(r3["details"]) == 1 and r3["details"][0]["account_id"] == "ACC_A"
          and r3["details"][0]["amount"] == 300_000, str(r3["details"]))
    _, aa3 = c.get("/accounts/ACC_A")
    check("R3 后 A 待确认 600000、余下 900000",
          aa3["pending_confirmation"] == 600_000 and aa3["available"] == 900_000)
    check("分摊超出账户余下额度被拒（不透支）",
          c.post(f"/contracts/{CT1}/requests", {
              "request_no": "REQ-CT1-BADSPLIT", "amount": 500_000,
              "allocations": [{"account_id": "ACC_B", "amount": 500_000}]})[0] == 409)

    print("== 6. 灵活调配：早先固定分摊不得拒绝本可覆盖的合同/剩余承诺 ==")
    # 专用迷你场景：K1 只能用 P（800），K2 可用 P/Q（1000）
    c.post("/accounts", {"account_id": "ACC_P", "name": "P", "quota": 1000}, 201)
    c.post("/accounts", {"account_id": "ACC_Q", "name": "Q", "quota": 1000}, 201)
    _, case_k, kc, _ = setup_passed_case(c, "调配验证案", ["K1"])
    _, k1 = c.post("/contracts", {"case_id": case_k, "clause_id": kc[0],
                                  "payee": "K1-only-P", "commitment": 800,
                                  "account_ids": ["ACC_P"]}, 201)
    _, k2 = c.post("/contracts", {"case_id": case_k, "clause_id": kc[0],
                                  "payee": "K2-flex", "commitment": 1000,
                                  "account_ids": ["ACC_P", "ACC_Q"]}, 201)
    K1, K2 = k1["contract_id"], k2["contract_id"]
    _, rk1 = c.post(f"/contracts/{K1}/requests", {
        "request_no": "K1-1", "amount": 800,
        "allocations": [{"account_id": "ACC_P", "amount": 800}]}, 201)
    check("K1 固定占用 P 全部 800 后，K2 的 1000 仍可由 Q 覆盖（登记早已通过）",
          rk1["details"][0]["account_id"] == "ACC_P")
    # K2 若把 500 强行分到 P：P 余下 200... 等等 P 额度 1000-800=200，500 直接透支
    check("K2 向已被 K1 占满的 P 分摊 500 被透支校验拒绝",
          c.post(f"/contracts/{K2}/requests", {
              "request_no": "K2-BAD", "amount": 500,
              "allocations": [{"account_id": "ACC_P", "amount": 500}]})[0] == 409)
    # 构造"账户放得下但破坏剩余覆盖"：用新账户 R/S 与合同 M1(P-only 800)、M2(P/S 1000)
    c.post("/accounts", {"account_id": "ACC_R", "name": "R", "quota": 1000}, 201)
    c.post("/accounts", {"account_id": "ACC_S", "name": "S", "quota": 1000}, 201)
    _, case_m, mc, _ = setup_passed_case(c, "剩余覆盖案", ["M1"])
    _, m1 = c.post("/contracts", {"case_id": case_m, "clause_id": mc[0],
                                  "payee": "M1", "commitment": 800,
                                  "account_ids": ["ACC_R"]}, 201)
    _, m2 = c.post("/contracts", {"case_id": case_m, "clause_id": mc[0],
                                  "payee": "M2", "commitment": 1000,
                                  "account_ids": ["ACC_R", "ACC_S"]}, 201)
    M1, M2 = m1["contract_id"], m2["contract_id"]
    # M2 请求 500 全放 R：R 余下 1000 放得下，但 M1 的 800 只能用 R，
    # 发出后 R 剩 500 < M1 需求 800 -> 覆盖校验拒绝
    check("明细分摊后剩余承诺无法全覆盖时拒绝整笔请款",
          c.post(f"/contracts/{M2}/requests", {
              "request_no": "M2-BAD-SPLIT", "amount": 500,
              "allocations": [{"account_id": "ACC_R", "amount": 500}]})[0] == 409)
    _, rm2 = c.post(f"/contracts/{M2}/requests", {
        "request_no": "M2-OK-SPLIT", "amount": 500,
        "allocations": [{"account_id": "ACC_S", "amount": 500}]}, 201)
    check("同一笔请款改走 S 后通过：未请款承诺可调配",
          rm2["details"][0]["account_id"] == "ACC_S")
    # 服务端自动分摊跨多账户：新合同 U=1000，两个专属账户余下分别 300/700
    c.post("/accounts", {"account_id": "ACC_RA", "name": "RA", "quota": 300}, 201)
    c.post("/accounts", {"account_id": "ACC_RB", "name": "RB", "quota": 700}, 201)
    _, case_ra, ra_clauses, _ = setup_passed_case(c, "自动跨账户案", ["R1"])
    _, ra = c.post("/contracts", {
        "case_id": case_ra, "clause_id": ra_clauses[0], "payee": "自动分摊方",
        "commitment": 1000, "account_ids": ["ACC_RA", "ACC_RB"]}, 201)
    _, rra = c.post(f"/contracts/{ra['contract_id']}/requests",
                    {"request_no": "AUTO-MULTI", "amount": 1000}, 201)
    check("省略分摊时服务端自动跨两账户凑足（RA 300 + RB 700）",
          {d["account_id"]: d["amount"] for d in rra["details"]}
          == {"ACC_RA": 300, "ACC_RB": 700}, str(rra["details"]))
    _, cov_m = c.get("/funding/coverage")
    check("全部场景叠加后覆盖诊断仍可行", cov_m["feasible"] is True, str(cov_m.get("shortfall")))

    print("== 7. 财务回执：乱序、重复、冲突、失败恢复 ==")
    # 乱序：先回报 CT2 的 d2 成功、CT3 的 d3 成功，再回报 CT1 的 d1b 失败
    s, rep2 = c.post(f"/payment-details/{d2}/reports", {"result": "success"}, 200)
    check("d2 成功回执计入 B 已付",
          s == 200 and rep2["status"] == "success"
          and rep2["account_totals"]["paid"] == 600_000
          and rep2["account_totals"]["pending_confirmation"] == 100_000)
    _, pd_one = c.get(f"/payment-details/{d2}")
    check("GET /payment-details/{id} 返回明细状态与收款方/账户上下文",
          pd_one["detail_id"] == d2 and pd_one["status"] == "success"
          and pd_one["payee"] == "安顺无障碍工程队" and pd_one["account_id"] == "ACC_B")
    _, rep3 = c.post(f"/payment-details/{d3}/reports", {"status": "success"}, 200)
    check("d3 成功（兼容 status 字段）计入 A 已付",
          rep3["account_totals"]["paid"] == 300_000
          and rep3["account_totals"]["pending_confirmation"] == 300_000)
    _, rep1b = c.post(f"/payment-details/{d1b}/reports", {"result": "failed"}, 200)
    check("d1b 失败：B 待确认清零、余额释放；CT1 可请款额恢复",
          rep1b["status"] == "failed"
          and rep1b["account_totals"]["paid"] == 600_000
          and rep1b["account_totals"]["pending_confirmation"] == 0
          and rep1b["account_totals"]["available"] == 100_000
          and rep1b["contract_amounts"]["failed"] == 100_000
          and rep1b["contract_amounts"]["remaining_requestable"] == 600_000
          and rep1b["contract_amounts"]["contract_status"] == "open"
          and rep1b["idempotent_replay"] is False)
    _, dup2 = c.post(f"/payment-details/{d2}/reports", {"result": "success"}, 200)
    check("相同结果重复回执幂等且不再记账",
          dup2["idempotent_replay"] is True
          and dup2["account_totals"]["paid"] == 600_000)
    check("冲突结果回执拒绝（d2 已成功报失败）",
          c.post(f"/payment-details/{d2}/reports", {"result": "failed"})[0] == 409)
    _, dup1b = c.post(f"/payment-details/{d1b}/reports", {"result": "failed"}, 200)
    check("失败明细重复失败回执幂等", dup1b["idempotent_replay"] is True)
    _, rep1a = c.post(f"/payment-details/{d1a}/reports", {"result": "success"}, 200)
    check("d1a 成功后 A 已付=600000（d1a+d3）、待确认=0、余下=900000",
          rep1a["account_totals"]["paid"] == 600_000
          and rep1a["account_totals"]["pending_confirmation"] == 0
          and rep1a["account_totals"]["available"] == 900_000)
    check("成功明细收到冲突失败回执拒绝",
          c.post(f"/payment-details/{d1a}/reports", {"result": "failed"})[0] == 409)
    check("未知明细回执 404",
          c.post("/payment-details/payd_nope/reports", {"result": "success"})[0] == 404)
    check("非法结果值 400",
          c.post(f"/payment-details/{d1a}/reports", {"result": "maybe"})[0] == 400)
    _, ct1q = c.get(f"/contracts/{CT1}")
    check("合同查询含剩余可请款与全部指令/明细状态",
          ct1q["amounts"]["remaining_requestable"] == 600_000
          and ct1q["amounts"]["paid"] == 300_000
          and ct1q["amounts"]["failed"] == 100_000
          and len(ct1q["instructions"]) == 1
          and {d["detail_id"]: d["status"]
               for ins in ct1q["instructions"] for d in ins["details"]}
          == {d1a: "success", d1b: "failed"})
    _, ins_list = c.get(f"/contracts/{CT2}/instructions")
    check("指令列表接口可查", len(ins_list["instructions"]) == 1
          and ins_list["instructions"][0]["request_no"] == "REQ-CT2-001")
    _, ins_one = c.get(f"/contracts/{CT2}/instructions/REQ-CT2-001")
    check("按请求编号直接取回指令", ins_one["instruction_id"] == r2["instruction_id"])
    check("不存在的请求编号 404",
          c.get(f"/contracts/{CT2}/instructions/NO-SUCH", expect=404)[0] == 404)
    check("已付金额不低于已成功明细（A/B 合计已付 1200000）",
          c.get("/accounts")[1] and
          sum(a["paid"] for a in c.get("/accounts")[1]["accounts"]
              if a["account_id"] in ("ACC_A", "ACC_B")) == 1_200_000)

    print("== 8. 额度调整的透支底线 ==")
    check("新额度低于已付+待确认拒绝（A 已付 600000）",
          c.put("/accounts/ACC_A/quota", {"quota": 500_000})[0] == 409)
    check("额度恰等于已付但覆盖不了 CT1 剩余 600000（B 仅余 100000）拒绝",
          c.put("/accounts/ACC_A/quota", {"quota": 600_000})[0] == 409)
    _, a_restore = c.put("/accounts/ACC_A/quota", {"quota": 1_500_000}, 200)
    check("恢复额度成功", a_restore["quota"] == 1_500_000 and a_restore["available"] == 900_000)

    print("== 9. 结项：停新请款、释放未请款；在途款不提前释放 ==")
    s_close2, cl2 = c.post(f"/contracts/{CT2}/close", {})
    check("CT2 结项成功（全额已付，释放 0）",
          s_close2 == 200 and cl2["status"] == "closed"
          and cl2["close_action"] == "closed"
          and cl2["amounts"]["released_unrequested"] == 0)
    _, cl3 = c.post(f"/contracts/{CT3}/close", {})
    check("CT3 结项成功", cl3["status"] == "closed")
    # CT1 尚余 600000 可请款：先请 200000（A），再结项 -> 释放 400000，200000 在途
    _, r4 = c.post(f"/contracts/{CT1}/requests", {
        "request_no": "REQ-CT1-002", "amount": 200_000,
        "allocations": [{"account_id": "ACC_A", "amount": 200_000}]}, 201)
    d4 = r4["details"][0]["detail_id"]
    _, aa_pending = c.get("/accounts/ACC_A")
    check("结项前 A 待确认含 d4=200000、余下 700000",
          aa_pending["pending_confirmation"] == 200_000
          and aa_pending["available"] == 700_000)
    _, cl1 = c.post(f"/contracts/{CT1}/close", {})
    check("CT1 结项并释放未请款 400000（在途 200000 不释放）",
          cl1["status"] == "closed"
          and cl1["amounts"]["released_unrequested"] == 400_000
          and cl1["amounts"]["remaining_requestable"] == 0)
    check("结项后新请求被拒（409）",
          c.post(f"/contracts/{CT1}/requests",
                 {"request_no": "REQ-AFTER-CLOSE", "amount": 1})[0] == 409)
    s_replay_closed, r4_back = c.post(f"/contracts/{CT1}/requests", {
        "request_no": "REQ-CT1-002", "amount": 200_000}, expect=200)
    check("结项后同编号重送仍取回原指令",
          s_replay_closed == 200 and r4_back["instruction_id"] == r4["instruction_id"]
          and r4_back["details"][0]["detail_id"] == d4)
    _, ins_after_close = c.get(f"/contracts/{CT1}/instructions/REQ-CT1-002")
    check("结项后 GET 指令仍可查", ins_after_close["instruction_id"] == r4["instruction_id"])
    _, cl1_again = c.post(f"/contracts/{CT1}/close", {})
    check("重复结项幂等且不重复释放",
          cl1_again["close_action"] == "already_closed"
          and cl1_again["amounts"]["released_unrequested"] == 400_000)
    # 结项后补报在途明细失败 -> 直接释放回账户
    _, rep_d4 = c.post(f"/payment-details/{d4}/reports", {"result": "failed"}, 200)
    check("已结项合同的在途明细失败：金额直接释放回 A 账户",
          rep_d4["status"] == "failed"
          and rep_d4["contract_amounts"]["contract_status"] == "closed"
          and rep_d4["account_totals"]["pending_confirmation"] == 0
          and rep_d4["account_totals"]["paid"] == 600_000
          and rep_d4["account_totals"]["available"] == 900_000
          and "直接释放回资金账户" in rep_d4["note"], str(rep_d4))
    _, dup_d4 = c.post(f"/payment-details/{d4}/reports", {"result": "failed"}, 200)
    check("d4 重复失败回执幂等", dup_d4["idempotent_replay"] is True
          and dup_d4["account_totals"]["available"] == 900_000)
    check("d4 冲突成功回执拒绝",
          c.post(f"/payment-details/{d4}/reports", {"result": "success"})[0] == 409)
    _, af = c.get("/accounts/ACC_A")
    _, bf = c.get("/accounts/ACC_B")
    check("最终对账：A 总额1500000=已付600000+余下900000；B 总额700000=已付600000+余下100000",
          af["quota"] == 1_500_000 and af["paid"] == 600_000 and af["available"] == 900_000
          and bf["quota"] == 700_000 and bf["paid"] == 600_000 and bf["available"] == 100_000)
    _, cov_final = c.get("/funding/coverage")
    main_open = [x for x in cov_final["contracts"] if x["contract_id"] in {CT1, CT2, CT3}]
    check("三份主合同全部结项后不再出现在覆盖需求中，全局覆盖仍可行",
          cov_final["feasible"] is True and main_open == [],
          str(cov_final["contracts"]))

    print("== 10. 并发：同号请款 / 回执竞争 / 结项竞争 / 混合写 ==")
    c.post("/accounts", {"account_id": "ACC_CONC", "name": "并发专户", "quota": 10_000_000}, 201)
    _, case_conc, conc_clauses, _ = setup_passed_case(c, "并发验证案", ["K1"])
    _, cc = c.post("/contracts", {
        "case_id": case_conc, "clause_id": conc_clauses[0], "payee": "并发收款方",
        "commitment": 2_000_000, "account_ids": ["ACC_CONC"]}, 201)
    CCID = cc["contract_id"]

    same_results, same_errors = [], []

    def same_request():
        try:
            s, p = c.post(f"/contracts/{CCID}/requests",
                          {"request_no": "CONC-SAME-1", "amount": 100_000})
            same_results.append((s, p.get("instruction_id")))
        except Exception as e:  # noqa: BLE001
            same_errors.append(repr(e))

    threads = [threading.Thread(target=same_request) for _ in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    check("并发同号请款无异常/无 5xx",
          not same_errors and all(s in (200, 201) for s, _ in same_results),
          f"errors={same_errors} results={same_results}")
    check("并发同号请款恰好一次新建、其余幂等取回同一指令",
          sorted(s for s, _ in same_results).count(201) == 1
          and len({iid for _, iid in same_results}) == 1,
          str(same_results))
    _, conc_ins = c.get(f"/contracts/{CCID}/instructions")
    check("数据库中该请求编号只有一条指令",
          len([i for i in conc_ins["instructions"] if i["request_no"] == "CONC-SAME-1"]) == 1)

    # 回执竞争：同一 pending 明细被 8 个线程同时报 success/failed
    _, rr = c.post(f"/contracts/{CCID}/requests", {
        "request_no": "CONC-REPORT-1", "amount": 100_000,
        "allocations": [{"account_id": "ACC_CONC", "amount": 100_000}]}, 201)
    rdid = rr["details"][0]["detail_id"]
    race_results = []
    race_lock = threading.Lock()

    def race_report(result: str):
        s, p = c.post(f"/payment-details/{rdid}/reports", {"result": result})
        with race_lock:
            race_results.append((result, s, p.get("idempotent_replay")))

    threads = [threading.Thread(target=race_report, args=(v,))
               for v in ["success", "failed"] * 4]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    transitions = [r for r in race_results if r[1] == 200 and r[2] is False]
    replays = [r for r in race_results if r[1] == 200 and r[2] is True]
    conflicts = [r for r in race_results if r[1] == 409]
    check("回执竞争：无 5xx，结果仅 200/409",
          all(r[1] in (200, 409) for r in race_results), str(race_results))
    check("回执竞争：终态转换恰好记账一次，同结果重放幂等，冲突 409",
          len(transitions) == 1 and len(replays) + len(conflicts) == 7
          and len(replays) >= 1 and len(conflicts) >= 1, str(race_results))
    _, rd_final = c.get(f"/payment-details/{rdid}")
    winner = rd_final["status"]
    _, conc_acct = c.get("/accounts/ACC_CONC")
    expect_paid = 100_000 if winner == "success" else 0
    check("回执竞争后账户台账与终态一致（CONC-SAME 100000 仍在途）",
          rd_final["status"] in ("success", "failed")
          and conc_acct["paid"] == expect_paid
          and conc_acct["pending_confirmation"] == 100_000,
          f"winner={winner} acct={conc_acct}")

    # 并发结项：同一合同 6 次结项
    _, cc2 = c.post("/contracts", {
        "case_id": case_conc, "clause_id": conc_clauses[0], "payee": "结项竞争方",
        "commitment": 500_000, "account_ids": ["ACC_CONC"]}, 201)
    CC2 = cc2["contract_id"]
    _, cr = c.post(f"/contracts/{CC2}/requests", {
        "request_no": "CLOSE-RACE-1", "amount": 200_000,
        "allocations": [{"account_id": "ACC_CONC", "amount": 200_000}]}, 201)
    cdid = cr["details"][0]["detail_id"]
    close_actions = []

    def close_once():
        s, p = c.post(f"/contracts/{CC2}/close", {})
        close_actions.append((s, p.get("close_action")))

    threads = [threading.Thread(target=close_once) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    check("并发结项恰好一次 closed，其余 already_closed，全部 200",
          all(s == 200 for s, _ in close_actions)
          and sorted(a for _, a in close_actions).count("closed") == 1
          and sorted(a for _, a in close_actions).count("already_closed") == 5,
          str(close_actions))
    _, cc2q = c.get(f"/contracts/{CC2}")
    check("并发结项释放额只记一次（300000），在途明细 cdid 保留 pending",
          cc2q["status"] == "closed"
          and cc2q["amounts"]["released_unrequested"] == 300_000
          and next(d for i in cc2q["instructions"] for d in i["details"])["status"] == "pending")

    # 混合并发：改额 + 登记合同 + 查询，互不破坏不变量
    c.post("/accounts", {"account_id": "ACC_BURST", "name": "突发专户", "quota": 5_000_000}, 201)
    _, case_burst, burst_clauses, _ = setup_passed_case(c, "突发并发案", ["B1"])
    burst_statuses = []
    burst_lock = threading.Lock()

    def burst_quota(i):
        val = [6_000_000, 5_500_000, 5_200_000][i % 3]
        s, _ = c.put("/accounts/ACC_BURST/quota", {"quota": val})
        with burst_lock:
            burst_statuses.append(("quota", s))

    def burst_contract(i):
        s, _ = c.post("/contracts", {
            "case_id": case_burst, "clause_id": burst_clauses[0],
            "payee": f"突发收款方{i}", "commitment": 100_000,
            "account_ids": ["ACC_BURST"]})
        with burst_lock:
            burst_statuses.append(("contract", s))

    jobs = [threading.Thread(target=burst_quota, args=(i,)) for i in range(6)]
    jobs += [threading.Thread(target=burst_contract, args=(i,)) for i in range(6)]
    for t in jobs:
        t.start()
    for t in jobs:
        t.join()
    check("混合并发写无 5xx，改额/登记均被接受或语义拒绝",
          all(s in (200, 201, 409) for _, s in burst_statuses)
          and not any(s == 500 for _, s in burst_statuses), str(burst_statuses))
    _, cov_burst = c.get("/funding/coverage")
    check("并发后全局覆盖不变量仍成立", cov_burst["feasible"] is True,
          str(cov_burst.get("shortfall")))

    globals()["RESTART_CT1"] = CT1
    globals()["RESTART_DID"] = cdid
    globals()["RESTART_RACE_DID"] = rdid
    print("\n第一阶段场景完成。")


def run_restart_checks(c: Client, db_path: str):
    print("== 11. 重启后台账、指令与继续对账 ==")
    ct1 = globals().get("RESTART_CT1")
    cdid = globals().get("RESTART_DID")
    rdid = globals().get("RESTART_RACE_DID")
    _, af = c.get("/accounts/ACC_A")
    _, bf = c.get("/accounts/ACC_B")
    check("重启后 A/B 账户总额、已付、待确认、余下完整保留",
          af["quota"] == 1_500_000 and af["paid"] == 600_000
          and af["pending_confirmation"] == 0 and af["available"] == 900_000
          and bf["quota"] == 700_000 and bf["paid"] == 600_000
          and bf["available"] == 100_000)
    _, q1 = c.get(f"/contracts/{ct1}")
    check("重启后合同状态与释放额完整保留",
          q1["status"] == "closed" and q1["amounts"]["released_unrequested"] == 400_000
          and q1["amounts"]["paid"] == 300_000 and q1["amounts"]["failed"] == 300_000)
    statuses = {d["detail_id"]: d["status"]
                for ins in q1["instructions"] for d in ins["details"]}
    check("重启后 CT1 三条明细终态持久（d1a success；d1b、d4 failed）",
          len(statuses) == 3
          and sum(1 for s in statuses.values() if s == "success") == 1
          and sum(1 for s in statuses.values() if s == "failed") == 2,
          str(statuses))
    s, replay = c.post(f"/contracts/{ct1}/requests", {
        "request_no": "REQ-CT1-001", "amount": 400_000}, expect=200)
    check("重启后同号重送仍取回原指令",
          s == 200 and replay["request_no"] == "REQ-CT1-001" and len(replay["details"]) == 2)
    _, rd = c.get(f"/payment-details/{rdid}")
    check("重启后回执竞争的终态明细可查", rd["status"] in ("success", "failed"))
    # 重启后继续补报：并发结项场景遗留的在途明细 cdid
    s, rep = c.post(f"/payment-details/{cdid}/reports", {"result": "success"}, 200)
    check("重启后仍可补报已发明细结果并正确记账",
          rep["idempotent_replay"] is False and rep["status"] == "success"
          and rep["account_totals"]["paid"] >= 200_000)
    _, rd2 = c.get(f"/payment-details/{cdid}")
    check("补报结果重启可见", rd2["status"] == "success")
    _, events = c.get("/events")
    kinds = {e["kind"] for e in events["events"]}
    check("付款领域事件已落审计流",
          {"fund_account_registered", "contract_registered", "payment_request_created",
           "payment_detail_reported", "contract_closed", "account_quota_adjusted"} <= kinds,
          str(sorted(kinds)))

    print("== 12. 直接核对 SQLite 不变量 ==")
    conn = sqlite3.connect(db_path)
    try:
        bad = conn.execute(
            "SELECT a.id FROM fund_accounts a "
            "LEFT JOIN payment_details d ON d.account_id=a.id "
            "GROUP BY a.id HAVING a.quota - "
            "COALESCE(SUM(CASE WHEN d.status='success' THEN d.amount END),0) - "
            "COALESCE(SUM(CASE WHEN d.status='pending' THEN d.amount END),0) < 0"
        ).fetchall()
        check("数据库层面无账户透支", not bad, str(bad))
        mismatch = conn.execute(
            "SELECT i.id FROM payment_instructions i WHERE i.amount != "
            "(SELECT COALESCE(SUM(amount),0) FROM payment_details d WHERE d.instruction_id=i.id)"
        ).fetchall()
        check("每条指令明细金额合计等于请款额", not mismatch, str(mismatch))
        dup_terminal = conn.execute(
            "SELECT detail_id FROM ("
            "SELECT id AS detail_id, COUNT(*) c FROM payment_details "
            "WHERE status IN ('success','failed') GROUP BY id HAVING c>1)"
        ).fetchall()
        check("明细终态每行唯一（状态机单行更新）", not dup_terminal)
        req_uniq = conn.execute(
            "SELECT contract_id, request_no, COUNT(*) c FROM payment_instructions "
            "GROUP BY contract_id, request_no HAVING c>1"
        ).fetchall()
        check("(合同,请求编号) 唯一", not req_uniq, str(req_uniq))
    finally:
        conn.close()


if __name__ == "__main__":
    main()
