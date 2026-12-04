#!/usr/bin/env python3
"""付款对账可复跑示例（零第三方依赖，自动启停本地服务，无需真实支付机构）。

运行：
    python3 -I scripts/payment_demo.py

脚本会：
  1. 用现有议事后端走完"提案→拆分→名册→投票→开票通过"，造出已公布通过的子案；
  2. 办事员登记两个共用资金账户及总额度（金额一律整数分）；
  3. 为通过子案的条款登记三份执行合同（收款方/承诺额/可用账户）；
  4. 演示覆盖校验、降额被拒、请款指令与多分账户分摊、请求编号幂等与同号异额拒绝；
  5. 模拟财务乱序/重复/冲突回执，演示失败恢复、结项释放与结项后补报；
  6. 中途重启服务，证明台账与指令持久、可继续对账；
  7. 打印最终账户与合同对账表。

每一步都带断言；任何规则不满足会以非零码退出。
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PASS_STEPS = 0


def yuan(cents: int) -> str:
    return f"¥{cents / 100:,.2f}"


def check(cond: bool, msg: str):
    global PASS_STEPS
    if not cond:
        raise AssertionError(f"演示断言失败: {msg}")
    PASS_STEPS += 1
    print(f"    ✔ {msg}")


def free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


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
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, cwd=ROOT,
    )
    base = f"http://127.0.0.1:{port}"
    try:
        wait_ready(base)
    except Exception:
        out = proc.stdout.read().decode() if proc.stdout else ""
        proc.kill()
        raise RuntimeError(f"服务启动失败:\n{out}")
    return proc, base


class Api:
    def __init__(self, base: str):
        self.base = base

    def call(self, method: str, path: str, body=None):
        data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            self.base + path, data=data, method=method,
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8"))

    def post(self, path, body):
        return self.call("POST", path, body)

    def get(self, path):
        return self.call("GET", path)

    def put(self, path, body):
        return self.call("PUT", path, body)


def step(title: str):
    print("\n" + "=" * 78)
    print(f"  {title}")
    print("=" * 78)


def show(title: str, payload) -> None:
    print(f"  ┌─ {title}")
    for line in json.dumps(payload, ensure_ascii=False, indent=2).splitlines():
        print(f"  │ {line}")
    print("  └────────────────────────────────────────────")


def main():
    tmp = tempfile.mkdtemp(prefix="payment_demo_")
    db_path = os.path.join(tmp, "demo.db")
    print(f"演示数据库: {db_path}（删除该目录即重置）")
    procs: list[subprocess.Popen] = []
    proc, base = start_server(db_path, free_port())
    procs.append(proc)
    api = Api(base)
    try:
        run(api, db_path, procs)
    finally:
        for p in procs:
            if p.poll() is None:
                p.terminate()
            try:
                p.wait(timeout=10)
            except subprocess.TimeoutExpired:
                p.kill()
    print(f"\n演示全部通过（{PASS_STEPS} 项断言）。可复跑：python3 -I scripts/payment_demo.py")


def run(api: Api, db_path: str, procs: list[subprocess.Popen]):
    first_proc = procs[0]
    # ---------- 0. 造出已公布通过的子案 ----------
    step("0. 议事流程产出：已公布且通过的子案（付款的前提）")
    _, p = api.post("/proposals", {"title": "社区服务中心改造 · 付款执行案"})
    pid = p["proposal_id"]
    clauses = {}
    for code, text in [("C1", "厨房设备购置"), ("C2", "无障碍坡道建设"), ("C3", "中心花园园艺")]:
        _, cl = api.post(f"/proposals/{pid}/clauses", {"code": code, "text": text})
        clauses[code] = cl["clause_id"]
    _, sp = api.post(f"/proposals/{pid}/split",
                     {"groups": [{"clause_ids": [clauses["C1"], clauses["C2"], clauses["C3"]]}]})
    case_id = sp["created_case_ids"][0]
    api.put(f"/cases/{case_id}/roster",
            {"members": [{"member_id": f"m{i}", "name": f"议事委员{i}"} for i in range(3)]})
    for mid in ("m0", "m1", "m2"):
        api.post(f"/cases/{case_id}/ballots", {"member_id": mid, "vote": "yes"})
    _, opened = api.post(f"/cases/{case_id}/open", {})
    check(opened["passed"] is True, f"子案 {case_id} 开票通过（3 赞成 > 1.5）")
    print(f"  议案 {pid} 拆分出通过子案 {case_id}，条款 C1/C2/C3 就绪。")

    # ---------- 1. 登记共用账户 ----------
    step("1. 办事员登记共用资金账户及总额度（金额单位：整数分）")
    _, a = api.post("/accounts", {
        "account_id": "ACC_A", "name": "街道财政专户", "quota": 1_500_000})
    _, b = api.post("/accounts", {
        "account_id": "ACC_B", "name": "社区共建账户", "quota": 800_000})
    check(a["available"] == 1_500_000 and b["available"] == 800_000, "两账户初始余下额度=总额度")
    show("GET /accounts", api.get("/accounts")[1])

    # ---------- 2. 登记合同 ----------
    step("2. 为通过子案的条款登记执行合同（收款方 + 承诺额 + 可用账户）")
    _, ct1 = api.post("/contracts", {
        "case_id": case_id, "clause_id": clauses["C1"],
        "payee": "华厨厨房设备有限公司", "commitment": 900_000,
        "account_ids": ["ACC_A", "ACC_B"]})
    _, ct2 = api.post("/contracts", {
        "case_id": case_id, "clause_id": clauses["C2"],
        "payee": "安顺无障碍工程队", "commitment": 600_000,
        "account_ids": ["ACC_B"]})
    _, ct3 = api.post("/contracts", {
        "case_id": case_id, "clause_id": clauses["C3"],
        "payee": "绿芽园艺服务队", "commitment": 300_000,
        "account_ids": ["ACC_A", "ACC_B"]})
    CT1, CT2, CT3 = ct1["contract_id"], ct2["contract_id"], ct3["contract_id"]
    check(ct1["amounts"]["remaining_requestable"] == 900_000, "CT1 剩余可请款=承诺 900000 分")
    _, cov = api.get("/funding/coverage")
    check(cov["feasible"] is True, "三份合同登记后全局覆盖可行")
    show("GET /funding/coverage（未请款承诺的调配方案）", cov)

    print("\n  反例：CT4 承诺 2000000 分且只允许 B 账户，B 额度仅 800000，")
    print("        且 CT2 的 600000 也只能用 B -> 覆盖不足，整项拒绝：")
    s, bad = api.post("/contracts", {
        "case_id": case_id, "clause_id": clauses["C1"], "payee": "超额承包商",
        "commitment": 2_000_000, "account_ids": ["ACC_B"]})
    check(s == 409, f"覆盖不足新合同返回 409（实际 {s}：{bad.get('error')}）")
    print(f"  → HTTP {s} {bad['error']}")

    # ---------- 3. 调整额度 ----------
    step("3. 调整账户总额度：下调必须仍能覆盖全部未结项合同")
    s, err = api.put("/accounts/ACC_B/quota", {"quota": 500_000})
    check(s == 409, "B 降到 500000 时无法覆盖 CT2 的 600000，拒绝")
    print(f"  → PUT quota=500000 被拒：{err['error']}")
    _, b2 = api.put("/accounts/ACC_B/quota", {"quota": 700_000})
    check(b2["quota"] == 700_000, "B 下调到 700000（仍覆盖 CT2）成功")
    print("  → B 额度 800000 → 700000 分（¥8,000.00 → ¥7,000.00）")

    # ---------- 4. 发起请款 ----------
    step("4. 为 CT1 发起请款 400000 分，分摊到 A(300000)+B(100000)")
    _, r1 = api.post(f"/contracts/{CT1}/requests", {
        "request_no": "REQ-CT1-001", "amount": 400_000,
        "allocations": [{"account_id": "ACC_A", "amount": 300_000},
                        {"account_id": "ACC_B", "amount": 100_000}]})
    show("财务指令（可直接交给财务；detail_id 即付款明细编号）", r1)
    d1a = r1["details"][0]["detail_id"]
    d1b = r1["details"][1]["detail_id"]
    check(r1["payee"] == "华厨厨房设备有限公司" and len(r1["details"]) == 2, "指令含收款方与两条明细编号")

    print("\n  调用方用同一请求编号重送同额请款 → 取回原指令（HTTP 200，同一指令/明细编号）：")
    s, replay = api.post(f"/contracts/{CT1}/requests", {
        "request_no": "REQ-CT1-001", "amount": 400_000})
    check(s == 200 and replay["instruction_id"] == r1["instruction_id"], "幂等重送取回原指令")
    print(f"  → HTTP {s} instruction_id={replay['instruction_id']}")
    s, conflict = api.post(f"/contracts/{CT1}/requests", {
        "request_no": "REQ-CT1-001", "amount": 399_999})
    check(s == 409, "同号不同金额拒绝")
    print(f"  → 同号异额 HTTP {s}：{conflict['error']}")

    step("5. CT2 全额 600000 走 B；CT3 请款 300000 不指定分摊（服务端自动调配）")
    _, r2 = api.post(f"/contracts/{CT2}/requests", {
        "request_no": "REQ-CT2-001", "amount": 600_000,
        "allocations": [{"account_id": "ACC_B", "amount": 600_000}]})
    d2 = r2["details"][0]["detail_id"]
    _, r3 = api.post(f"/contracts/{CT3}/requests", {
        "request_no": "REQ-CT3-001", "amount": 300_000})
    d3 = r3["details"][0]["detail_id"]
    check(r3["details"][0]["account_id"] == "ACC_A", "自动分摊把 CT3 分到有余量的 A")
    show("CT3 自动分摊指令", r3)
    _, accts = api.get("/accounts")
    for a in accts["accounts"]:
        print(f"  账户 {a['account_id']} {a['name']}: 额度 {yuan(a['quota'])} "
              f"已付 {yuan(a['paid'])} 待确认 {yuan(a['pending_confirmation'])} "
              f"余下 {yuan(a['available'])}")

    # ---------- 6. 财务回执 ----------
    step("6. 财务逐条回报（乱序、重复、冲突）")
    print("  乱序回报：先 d2(CT2/B 600000) 成功、d3(CT3/A 300000) 成功，再 d1b(B 100000) 失败")
    _, rep_d2 = api.post(f"/payment-details/{d2}/reports", {"result": "success"})
    _, rep_d3 = api.post(f"/payment-details/{d3}/reports", {"result": "success"})
    _, rep_d1b = api.post(f"/payment-details/{d1b}/reports", {"result": "failed"})
    check(rep_d2["account_totals"]["paid"] == 600_000, "d2 成功 → B 已付 600000")
    check(rep_d3["account_totals"]["paid"] == 300_000, "d3 成功 → A 已付 300000")
    check(rep_d1b["contract_amounts"]["remaining_requestable"] == 600_000,
          "d1b 失败 → CT1 可请款额恢复为 600000")
    show("d1b 失败回执（含账户台账与合同金额）", rep_d1b)

    print("\n  d2 成功结果重复到达 → 幂等，不再记账：")
    s, dup = api.post(f"/payment-details/{d2}/reports", {"result": "success"})
    check(s == 200 and dup["idempotent_replay"] is True and dup["account_totals"]["paid"] == 600_000,
          "重复成功回执不重复记账")
    print(f"  → idempotent_replay={dup['idempotent_replay']}，B 已付仍为 600000")
    print("  d2 又报失败（冲突结果）→ 409：")
    s, cerr = api.post(f"/payment-details/{d2}/reports", {"result": "failed"})
    check(s == 409, "冲突回执拒绝")
    print(f"  → HTTP {s}：{cerr['error']}")
    print("  d1a(A 300000) 回报成功：")
    _, rep_d1a = api.post(f"/payment-details/{d1a}/reports", {"result": "success"})
    check(rep_d1a["account_totals"]["paid"] == 600_000
          and rep_d1a["account_totals"]["available"] == 900_000,
          "d1a 成功后 A 已付=600000（d1a+d3），余下 900000")

    # ---------- 7. 额度底线 ----------
    step("7. 额度调整的透支/覆盖底线")
    s, e1 = api.put("/accounts/ACC_A/quota", {"quota": 500_000})
    check(s == 409, "A 新额度 500000 < 已付 600000，透支底线拒绝")
    print(f"  → {e1['error']}")
    s, e2 = api.put("/accounts/ACC_A/quota", {"quota": 600_000})
    check(s == 409, "A 额度=已付时覆盖不了 CT1 剩余 600000，拒绝")
    print(f"  → {e2['error']}")

    # ---------- 8. 结项 ----------
    step("8. 结项 CT2/CT3（已全额付清）；CT1 再请 200000 后结项")
    api.post(f"/contracts/{CT2}/close", {})
    api.post(f"/contracts/{CT3}/close", {})
    _, r4 = api.post(f"/contracts/{CT1}/requests", {
        "request_no": "REQ-CT1-002", "amount": 200_000,
        "allocations": [{"account_id": "ACC_A", "amount": 200_000}]})
    d4 = r4["details"][0]["detail_id"]
    _, cl1 = api.post(f"/contracts/{CT1}/close", {})
    check(cl1["status"] == "closed" and cl1["amounts"]["released_unrequested"] == 400_000,
          "CT1 结项释放未请款承诺 400000；在途 d4=200000 不释放")
    show("CT1 结项响应", {"contract_id": CT1, "status": cl1["status"],
                          "amounts": cl1["amounts"], "close_action": cl1["close_action"]})
    s, e3 = api.post(f"/contracts/{CT1}/requests",
                     {"request_no": "REQ-AFTER-CLOSE", "amount": 1})
    check(s == 409, "结项后新请款拒绝")
    print(f"  → 结项后新请款 HTTP {s}：{e3['error']}")
    s, back = api.post(f"/contracts/{CT1}/requests",
                       {"request_no": "REQ-CT1-002", "amount": 200_000})
    check(s == 200 and back["instruction_id"] == r4["instruction_id"], "结项后同编号仍可取回原指令")
    print(f"  → 结项后重送 REQ-CT1-002 仍取回 {back['instruction_id']}")

    # ---------- 9. 重启 ----------
    step("9. 重启服务（同一 SQLite 文件），验证可继续对账")
    first_proc.terminate()
    first_proc.wait(timeout=10)
    proc2, base = start_server(db_path, free_port())
    procs.append(proc2)
    api.base = base
    _, health = api.get("/health")
    check(health["status"] == "ok", "重启后健康检查正常")
    _, qa = api.get("/accounts/ACC_A")
    _, qb = api.get("/accounts/ACC_B")
    check(qa["paid"] == 600_000 and qb["paid"] == 600_000, "重启后已付台账完整")
    _, qct1 = api.get(f"/contracts/{CT1}")
    check(qct1["status"] == "closed" and len(qct1["instructions"]) == 2, "重启后合同与两份指令可查")
    print("  重启后台账已恢复；现在补报结项前发出、结果未明的 d4（失败）：")
    _, rep_d4 = api.post(f"/payment-details/{d4}/reports", {"result": "failed"})
    check(rep_d4["account_totals"]["available"] == 900_000,
          "结项后失败明细 200000 直接释放回 A（A 余下恢复为 900000）")
    show("d4 重启后失败回执", rep_d4)
    s, dup_d4 = api.post(f"/payment-details/{d4}/reports", {"result": "failed"})
    check(s == 200 and dup_d4["idempotent_replay"] is True, "重启后重复回执仍幂等")

    # ---------- 10. 最终对账 ----------
    step("10. 最终对账")
    _, final_accounts = api.get("/accounts")
    print("  账户对账（单位：分 / 元）")
    print(f"  {'账户':<10}{'总额度':>12}{'已付':>12}{'待确认':>10}{'余下额度':>14}")
    for a in final_accounts["accounts"]:
        if a["account_id"] not in ("ACC_A", "ACC_B"):
            continue
        print(f"  {a['account_id']:<10}{a['quota']:>12}{a['paid']:>12}"
              f"{a['pending_confirmation']:>10}{a['available']:>14}"
              f"   ({yuan(a['quota'])} / {yuan(a['paid'])} / {yuan(a['available'])})")
    _, final_ct1 = api.get(f"/contracts/{CT1}")
    _, final_ct2 = api.get(f"/contracts/{CT2}")
    _, final_ct3 = api.get(f"/contracts/{CT3}")
    print("\n  合同对账")
    for c in (final_ct1, final_ct2, final_ct3):
        am = c["amounts"]
        print(f"  {c['contract_id']}  {c['payee']:<16} 状态={c['status']:<6} "
              f"承诺={am['commitment']:>7} 已付={am['paid']:>7} 失败={am['failed']:>7} "
              f"结项释放={am['released_unrequested']:>7} 剩余可请款={am['remaining_requestable']}")
    total_paid = sum(a["paid"] for a in final_accounts["accounts"] if a["account_id"] in ("ACC_A", "ACC_B"))
    check(total_paid == 1_200_000, f"A+B 实际已付合计 1,200,000 分（{yuan(1_200_000)}）")
    check(qa["quota"] - qa["paid"] - qa["pending_confirmation"] == qa["available"]
          and qb["quota"] - qb["paid"] - qb["pending_confirmation"] == qb["available"],
          "每个账户恒等式成立：额度 = 已付 + 待确认 + 余下")
    print("\n  对账结论：")
    print("  - 实际交给财务并成功支付：CT1 的 d1a 300000 + CT3 的 d3 300000 走 A；"
          "CT2 的 d2 600000 走 B，合计 1,200,000 分（¥12,000.00）。")
    print("  - 失败明细 d1b(100000) 在 CT1 未结项时恢复可请款；d4(200000) 在 CT1")
    print("    结项后失败，直接释放回 A 账户。")
    print("  - CT1 结项释放未请款承诺 400000；所有账户从未透支，重启后对账连续。")


if __name__ == "__main__":
    main()
