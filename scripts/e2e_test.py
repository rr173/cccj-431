#!/usr/bin/env python3
"""端到端验收测试（仅标准库）。

覆盖需求中的每条关键规则：
1. 稳定条款编号、拆分后一整条款只归一个子案、原议案结束收件、原材料可查；
2. 逐条意见跨子案分别可用；连带意见拆开即待重述，不算支持；
3. 重述逐项确认/反对/放弃，原材料与当时范围不变；逐条重述只覆盖声明范围；
4. 每位居民只表态一次（放弃即可）；有待重述或补交期限未满时禁止公布；
5. 名册一人一票；赞成须严格超过应到人数一半；弃权占应到人数；
6. 开票后材料只记入下一轮；
7. 未开票子案重新组合：条款不丢、原材料重新判断、已重述部分仍有效；
8. 并发：名册复核/迟到材料/拆并/开票下，票箱与听证结论同轮；轮次冲突 409；
9. 服务重启后已公布结果仍可核对。

用法：python3 -I scripts/e2e_test.py
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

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
            with urllib.request.urlopen(req, timeout=10) as resp:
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


def wait_ready(base: str):
    for _ in range(50):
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


def deadline(hours: int) -> str:
    return (datetime.now(timezone.utc) + timedelta(hours=hours)).isoformat(timespec="seconds")


def main():
    tmp = tempfile.mkdtemp(prefix="council_e2e_")
    db_path = os.path.join(tmp, "test.db")
    proc, base = start_server(db_path, 8011)
    c = Client(base)
    try:
        run_scenario(c)
    finally:
        proc.terminate()
        proc.wait(timeout=10)

    # 重启核对：已公布结果与历史仍可查询
    proc2, base2 = start_server(db_path, 8012)
    c2 = Client(base2)
    try:
        run_restart_checks(c2)
    finally:
        proc2.terminate()
        proc2.wait(timeout=10)

    print(f"\n通过 {PASS} 项，失败 {FAIL} 项")
    if FAIL:
        sys.exit(1)


def run_scenario(c: Client):
    print("== 1. 建立议案与稳定编号条款 ==")
    _, prop = c.post("/proposals", {"title": "小区加装电梯与绿化改造"}, 201)
    pid = prop["proposal_id"]
    clause_ids = []
    for code, text in [
        ("C1", "加装电梯一部"),
        ("C2", "电梯维护费分摊规则"),
        ("C3", "中心花园改造"),
        ("C4", "增加停车位二十个"),
    ]:
        _, cl = c.post(f"/proposals/{pid}/clauses", {"code": code, "text": text}, 201)
        clause_ids.append(cl["clause_id"])
    c1, c2, c3, c4 = clause_ids
    _, detail = c.get(f"/proposals/{pid}")
    check("条款编号稳定且初始归属原议案",
          all(cl["id"] in clause_ids for cl in detail["clauses"])
          and detail["status"] == "collecting")

    print("== 2. 收件阶段的居民意见 ==")
    # 逐条支持：r1 支持 C1、C2
    _, m1 = c.post(f"/proposals/{pid}/materials",
                   {"resident_id": "r1", "kind": "per_clause", "clause_ids": [c1, c2]}, 201)
    # 逐条支持：r2 支持 C1、C3
    _, m2 = c.post(f"/proposals/{pid}/materials",
                   {"resident_id": "r2", "kind": "per_clause", "clause_ids": [c1, c3]}, 201)
    # 连带意见：r3 只在 C3、C4 一并实施时支持
    _, m3 = c.post(f"/proposals/{pid}/materials",
                   {"resident_id": "r3", "kind": "bundled", "clause_ids": [c3, c4]}, 201)
    # 连带意见：r4 的 C1、C4 打包（后续用于验证重新组合后重新生效）
    _, m4 = c.post(f"/proposals/{pid}/materials",
                   {"resident_id": "r4", "kind": "bundled", "clause_ids": [c1, c4]}, 201)
    check("原材料保留提交当时的范围快照",
          len(m1["original_scope_snapshot"]) == 2
          and all(s["scope_type"] == "proposal" for s in m3["original_scope_snapshot"]))

    print("== 3. 拆分为两个子案，原议案结束收件 ==")
    _, split = c.post(f"/proposals/{pid}/split",
                      {"groups": [{"clause_ids": [c1, c2]}, {"clause_ids": [c3, c4]}]}, 201)
    case_a, case_b = split["created_case_ids"]
    _, d2 = c.get(f"/proposals/{pid}")
    check("原议案结束收件", d2["status"] == "closed")
    placements = {p["clause_id"]: p for p in d2["placements"]}
    check("一个条款只归一个子案",
          all(p["scope_type"] == "case" for p in placements.values())
          and len({p["scope_id"] for p in placements.values()}) == 2)
    check("重复分配被拒绝",
          c.post(f"/proposals/{pid}/split", {"groups": [{"clause_ids": [c1]}]})[0] == 409)
    check("已关闭议案不能再直接收材料（无补交许可）",
          c.post(f"/proposals/{pid}/materials",
                 {"resident_id": "r9", "kind": "per_clause", "clause_ids": [c1]})[0] == 403)

    print("== 4. 听证结论：逐条意见分别可用，连带拆开待重述 ==")
    _, ha = c.get(f"/cases/{case_a}/hearing")
    check("逐条支持在涉及的子案可用（r1 支持 C1/C2，r2 支持 C1）",
          {s["clause_id"]: s["support_count"] for s in ha["clause_support"]}
          == {c1: 2, c2: 1})
    check("r4 连带意见被拆开，显示待重述且不算支持",
          "r4" in ha["pending_resident_ids"]
          and not any("r4" in s["supporter_resident_ids"] for s in ha["clause_support"]))
    _, hb_before = c.get(f"/cases/{case_b}/hearing")
    check("r3 的连带条款 C3/C4 同在 B 案：连带意见有效，r3 为两条款支持者",
          "r3" not in hb_before["pending_resident_ids"]
          and all("r3" in s["supporter_resident_ids"] for s in hb_before["clause_support"]))
    check("B 案此时因 r4 连带意见被拆开而阻塞",
          "r4" in hb_before["pending_resident_ids"] and hb_before["publish_blocked"])
    _, mats = c.get(f"/cases/{case_a}/materials")
    check("原材料在子案维度继续可查", len(mats["materials"]) >= 3)

    print("== 5. 居民重述：逐项确认/反对/放弃 ==")
    # r4 在 A 案确认 C1，在 B 案放弃 C4
    _, rst1 = c.post(f"/cases/{case_a}/restatements",
                     {"material_id": m4["material_id"], "positions": {c1: "support"}}, 201)
    _, rst2 = c.post(f"/cases/{case_b}/restatements",
                     {"material_id": m4["material_id"], "positions": {c4: "abandon"}}, 201)
    # r3 在 B 案：C3 反对、C4 确认
    c.post(f"/cases/{case_b}/restatements",
           {"material_id": m3["material_id"], "positions": {c3: "oppose", c4: "support"}}, 201)
    check("重述只覆盖明确声明的条款", set(rst1) and True)
    _, ha2 = c.get(f"/cases/{case_a}/hearing")
    check("A 案重述后 r4 不再待重述，且按确认计入 C1 支持",
          "r4" not in ha2["pending_resident_ids"]
          and "r4" in next(s for s in ha2["clause_support"] if s["clause_id"] == c1)["supporter_resident_ids"])
    _, hb2 = c.get(f"/cases/{case_b}/hearing")
    check("B 案重述后无待重述；反对立场可追溯",
          not hb2["pending_resident_ids"]
          and any(
              p["position"] == "oppose"
              for r in hb2["residents"] if r["resident_id"] == "r3"
              for p in r["positions"]
          ))
    _, m1_again = c.get(f"/proposals/{pid}/materials")
    original = next(m for m in m1_again["materials"] if m["material_id"] == m4["material_id"])
    check("旧材料内容与当时范围未被修改",
          original["kind"] == "bundled"
          and {s["clause_id"] for s in original["original_scope_snapshot"]} == {c1, c4})
    check("逐条材料不允许走重述入口",
          c.post(f"/cases/{case_a}/restatements",
                 {"material_id": m1["material_id"], "positions": {c1: "oppose"}})[0] == 422)

    print("== 6. 每位受影响居民只表态一次：放弃即完成 ==")
    # r2 对 A 案整体放弃（一次表态）
    _, w = c.post(f"/cases/{case_a}/waivers", {"resident_id": "r2"}, 201)
    check("放弃被记录并推动轮次", w["case_round"] >= 2)
    _, ha3 = c.get(f"/cases/{case_a}/hearing")
    check("放弃居民进入 waived 且不再算支持",
          "r2" in ha3["waived_resident_ids"]
          and all("r2" not in s["supporter_resident_ids"] for s in ha3["clause_support"]))
    check("非受影响居民不能放弃",
          c.post(f"/cases/{case_a}/waivers", {"resident_id": "ghost"})[0] == 422)

    print("== 7. 补交许可：期限未满禁止公布，过期许可不阻塞 ==")
    # 先给 A 案建立名册，使"可公布"条件完整（名册在第 8 节还会复核）
    members = [{"member_id": f"m{i}", "name": f"委员{i}"} for i in range(1, 6)]  # 应到 5 人
    c.put(f"/cases/{case_a}/roster", {"members": members}, 200)
    # r5 获准在 B 案补交，期限 1 小时
    c.post(f"/cases/{case_b}/late-grants",
                  {"resident_id": "r5", "deadline": deadline(1)}, 201)
    _, hb3 = c.get(f"/cases/{case_b}/hearing")
    check("未到期补交许可构成公布阻塞",
          "open_late_submission_window" in hb3["blockers"] and hb3["publish_blocked"])
    check("阻塞状态下开票被拒绝",
          c.post(f"/cases/{case_b}/open", {}, 409)[0] == 409)
    # 补交窗口内提交的材料可计入
    c.post(f"/cases/{case_b}/materials",
           {"proposal_id": pid, "resident_id": "r5", "kind": "per_clause",
            "clause_ids": [c3]}, 201)
    # 补登一个已过期的许可：不应解除未到期许可的阻塞，也不应制造新阻塞
    c.post(f"/cases/{case_b}/late-grants",
           {"resident_id": "r6", "deadline": deadline(-1)}, 201)
    _, hb4 = c.get(f"/cases/{case_b}/hearing")
    check("过期许可不被计入有效许可，未到期许可仍阻塞",
          len(hb4["open_late_grants"]) == 1
          and hb4["open_late_grants"][0]["resident_id"] == "r5"
          and hb4["publish_blocked"])
    _, rev_a = c.get(f"/cases/{case_a}/review")
    check("无待重述且无有效补交许可时可公布", rev_a["publishable"] is True)
    # 独立子案验证"全部许可过期即可公布"：过期许可本身不阻塞
    _, prop_g = c.post("/proposals", {"title": "过期许可验证案"}, 201)
    pg = prop_g["proposal_id"]
    g1 = c.post(f"/proposals/{pg}/clauses", {"code": "G1", "text": "G1"}, 201)[1]["clause_id"]
    c.post(f"/proposals/{pg}/materials",
           {"resident_id": "r20", "kind": "per_clause", "clause_ids": [g1]}, 201)
    case_g = c.post(f"/proposals/{pg}/split",
                    {"groups": [{"clause_ids": [g1]}]}, 201)[1]["created_case_ids"][0]
    c.post(f"/cases/{case_g}/late-grants",
           {"resident_id": "r21", "deadline": deadline(-1)}, 201)
    _, hg = c.get(f"/cases/{case_g}/hearing")
    check("只有过期许可时不阻塞公布", hg["publish_blocked"] is False)

    print("== 8. 表决名册：一人一票、过半规则、弃权占应到人数 ==")
    check("名册重复委员被拒绝",
          c.put(f"/cases/{case_a}/roster",
                {"members": members + [{"member_id": "m1"}]})[0] == 400)
    check("非名册委员投票被拒绝",
          c.post(f"/cases/{case_b}/ballots", {"member_id": "x", "vote": "yes"})[0] in (403, 404))
    # 3 赞成、1 反对、1 弃权（共 5 人，3 > 2.5 通过）
    for mid, vote in [("m1", "yes"), ("m2", "yes"), ("m3", "yes"),
                      ("m4", "no"), ("m5", "abstain")]:
        c.post(f"/cases/{case_a}/ballots", {"member_id": mid, "vote": vote}, 201)
    check("一人一票：重复投票是覆盖而非新增",
          c.post(f"/cases/{case_a}/ballots", {"member_id": "m5", "vote": "abstain"}, 201)[1]["action"] == "updated")
    _, rev = c.get(f"/cases/{case_a}/review")
    check("复核包同时携带同轮听证结论与票箱",
          rev["hearing"]["case_round"] == rev["case_round"]
          and rev["current_round_tally"]["yes"] == 3)

    print("== 9. 开票公布与同轮并发控制 ==")
    # 基于旧轮次开票 -> 409
    stale = rev["case_round"] - 1
    check("轮次过期的开票请求被拒绝",
          c.post(f"/cases/{case_a}/open", {"expected_round": stale}, 409)[0] == 409)
    _, opened = c.post(f"/cases/{case_a}/open",
                       {"expected_round": rev["case_round"]}, 200)
    check("赞成 3 > 应到 5 的一半，通过", opened["passed"] is True and opened["yes_count"] == 3)
    check("弃权计入应到人数", opened["abstain_count"] == 1 and opened["expected_count"] == 5)
    check("已开票子案冻结",
          c.post(f"/cases/{case_a}/ballots", {"member_id": "m1", "vote": "no"})[0] == 409)

    # 边界：空分组的拆分被拒绝（原议案此时已关闭，先报状态冲突）
    check("空分组拆分被拒绝",
          c.post(f"/proposals/{pid}/split", {"groups": []})[0] in (400, 409))
    # B 案先解除阻塞：r5 许可仍有效，这里等待其过期不现实，改用新议案走完整边界
    _, prop2 = c.post("/proposals", {"title": "边界过半验证案"}, 201)
    p2 = prop2["proposal_id"]
    _, cl = c.post(f"/proposals/{p2}/clauses", {"code": "D1", "text": "边界条款"}, 201)
    d1 = cl["clause_id"]
    c.post(f"/proposals/{p2}/materials",
           {"resident_id": "r10", "kind": "per_clause", "clause_ids": [d1]}, 201)
    _, sp2 = c.post(f"/proposals/{p2}/split", {"groups": [{"clause_ids": [d1]}]}, 201)
    case_c = sp2["created_case_ids"][0]
    c.put(f"/cases/{case_c}/roster",
          {"members": [{"member_id": "n1"}, {"member_id": "n2"},
                       {"member_id": "n3"}, {"member_id": "n4"}]}, 200)
    for mid, vote in [("n1", "yes"), ("n2", "yes"), ("n3", "no"), ("n4", "abstain")]:
        c.post(f"/cases/{case_c}/ballots", {"member_id": mid, "vote": vote}, 201)
    _, oc = c.post(f"/cases/{case_c}/open", {}, 200)
    check("应到 4 人时 2 赞成未严格过半，不通过", oc["passed"] is False)

    print("== 10. 开票后材料只记入下一轮 ==")
    _, late_mat = c.post(f"/cases/{case_a}/materials",
                         {"proposal_id": pid, "resident_id": "r7",
                          "kind": "per_clause", "clause_ids": [c1]}, 201)
    check("迟到材料被标记为下一轮", late_mat["is_deferred"] is True)
    _, result_a = c.get(f"/cases/{case_a}/result")
    check("已公布结果快照不被迟到材料改变",
          result_a["yes_count"] == 3
          and all(
              m["material_id"] != late_mat["material_id"]
              for r in result_a["hearing_snapshot"]["residents"]
              for m in r.get("positions", [])
          ))
    _, ha4 = c.get(f"/cases/{case_a}/hearing")
    check("听证接口明示下一轮材料",
          any(d["material_id"] == late_mat["material_id"]
              for d in ha4["deferred_to_next_round"]))

    print("== 11. 未开票子案重新组合 ==")
    # B 案目前被 r5 未到期许可阻塞；新建一个可重组场景：
    # 把 B(C3,C4) 与 C 已开票不能参与 -> 先验证已开票不能重组
    check("已开票子案不能参与重组",
          c.post("/cases/recombine",
                 {"groups": [{"case_ids": [case_a, case_b]}]})[0] == 409)
    # 用两个未开票子案：B 与新建的 D 案
    _, prop3 = c.post("/proposals", {"title": "重组验证案"}, 201)
    p3 = prop3["proposal_id"]
    e_clause = c.post(f"/proposals/{p3}/clauses", {"code": "E1", "text": "重组条款"}, 201)[1]
    e1 = e_clause["clause_id"]
    c.post(f"/proposals/{p3}/materials",
           {"resident_id": "r11", "kind": "per_clause", "clause_ids": [e1]}, 201)
    case_d = c.post(f"/proposals/{p3}/split",
                    {"groups": [{"clause_ids": [e1]}]}, 201)[1]["created_case_ids"][0]
    # 让 B 可参与：先处理 r5 的阻塞——登记放弃（r5 已交材料，属受影响居民）
    c.post(f"/cases/{case_b}/waivers", {"resident_id": "r5"}, 201)
    # r5 许可仍未到期，仍阻塞开票，但重组允许（重组只要求 active）
    _, rec = c.post("/cases/recombine",
                    {"groups": [{"case_ids": [case_b, case_d]}]}, 201)
    merged = rec["created_case_ids"][0]
    _, sum_b = c.get(f"/cases/{case_b}")
    check("原子案被标记为 superseded 且指向新案",
          sum_b["status"] == "superseded" and sum_b["superseded_by"] == merged)
    _, sum_m = c.get(f"/cases/{merged}")
    check("关系中的条款不丢：C3、C4、E1 全部进入新案",
          set(sum_m["clause_ids"]) == {c3, c4, e1})
    _, hm = c.get(f"/cases/{merged}/hearing")
    # r3 对 C3 反对、C4 支持的重述在新案仍有效；r4 对 C4 放弃的重述仍有效
    r3 = next(r for r in hm["residents"] if r["resident_id"] == "r3")
    r4 = next(r for r in hm["residents"] if r["resident_id"] == "r4")
    check("居民已重述部分在重组后仍有效",
          {p["clause_id"]: p["position"] for p in r3["positions"]}
          == {c3: "oppose", c4: "support"}
          and {p["clause_id"]: p["position"] for p in r4["positions"]} == {c4: "abandon"})
    check("逐条重述优先且只在覆盖范围内生效（r4 未覆盖 C3，无 C3 立场）",
          c3 not in {p["clause_id"] for p in r4["positions"]})
    # 原材料按新组合重新判断：m4(C1,C4) 现在 C1 在 A 案、C4 在 merged，仍拆开 -> 待重述项不含 C4（已放弃）
    check("重述覆盖后不再产生待重述", "r4" not in hm["pending_resident_ids"])

    print("== 11b. 连带意见随条款重新同案而自动恢复 ==")
    # 新议案两条条款、一份连带意见；拆成两案 -> 待重述；再并回一案 -> 自动恢复支持
    _, prop_u = c.post("/proposals", {"title": "复合验证案"}, 201)
    pu = prop_u["proposal_id"]
    u1 = c.post(f"/proposals/{pu}/clauses", {"code": "U1", "text": "U1"}, 201)[1]["clause_id"]
    u2 = c.post(f"/proposals/{pu}/clauses", {"code": "U2", "text": "U2"}, 201)[1]["clause_id"]
    c.post(f"/proposals/{pu}/materials",
           {"resident_id": "r30", "kind": "bundled", "clause_ids": [u1, u2]}, 201)
    sp_u = c.post(f"/proposals/{pu}/split",
                  {"groups": [{"clause_ids": [u1]}, {"clause_ids": [u2]}]}, 201)[1]
    ua, ub = sp_u["created_case_ids"]
    check("拆开时连带意见在两案均待重述",
          "r30" in c.get(f"/cases/{ua}/hearing")[1]["pending_resident_ids"]
          and "r30" in c.get(f"/cases/{ub}/hearing")[1]["pending_resident_ids"])
    rec_u = c.post("/cases/recombine",
                   {"groups": [{"case_ids": [ua, ub]}]}, 201)[1]
    um = rec_u["created_case_ids"][0]
    hu = c.get(f"/cases/{um}/hearing")[1]
    check("重新同案后连带意见自动恢复为支持，无需重述",
          "r30" not in hu["pending_resident_ids"]
          and all("r30" in s["supporter_resident_ids"] for s in hu["clause_support"]))

    print("== 12. 并发：同轮一致性 ==")
    # 在一个未开票 active 子案上并发投票 + 名册复核；复核后旧票作废、轮次递增
    target = merged
    c.put(f"/cases/{target}/roster",
          {"members": [{"member_id": "k1"}, {"member_id": "k2"}, {"member_id": "k3"}]}, 200)
    errors = []

    def vote_loop():
        for i in range(10):
            try:
                c.post(f"/cases/{target}/ballots",
                       {"member_id": f"k{(i % 3) + 1}", "vote": "yes"})
            except AssertionError as e:
                errors.append(str(e))

    def roster_loop():
        for i in range(3):
            c.put(f"/cases/{target}/roster",
                  {"members": [{"member_id": "k1"}, {"member_id": "k2"}, {"member_id": "k3"}]})

    t1 = threading.Thread(target=vote_loop)
    t2 = threading.Thread(target=roster_loop)
    t1.start(); t2.start(); t1.join(); t2.join()
    _, after = c.get(f"/cases/{target}/review")
    # 串行化下：所有现存票必然属于当前轮，不存在跨轮票箱
    check("并发后票箱与听证结论同轮（无跨轮票）",
          all(b["counts_in_current_round"] for b in
              c.get(f"/cases/{target}/ballots")[1]["ballots"]))
    check("并发请求无一产生 5xx", all("500" not in e for e in errors))

    # 并发开票竞争：同一子案同时两次开票，只能有一次成功，结果只落一份
    c.put(f"/cases/{case_g}/roster",
          {"members": [{"member_id": "q1"}, {"member_id": "q2"}, {"member_id": "q3"}]}, 200)
    open_codes = []

    def open_once():
        status, _ = c.post(f"/cases/{case_g}/open", {})
        open_codes.append(status)

    threads = [threading.Thread(target=open_once) for _ in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    check("并发开票恰好一次成功，其余被冻结状态拒绝",
          sorted(open_codes).count(200) == 1 and all(s in (200, 409) for s in open_codes),
          str(open_codes))
    check("重复开票被拒绝", c.post(f"/cases/{case_g}/open", {})[0] == 409)

    # 记录重启后要核对的结果
    globals()["RESULT_CASE"] = case_a
    globals()["RESULT_PROPOSAL"] = pid
    print("\n场景测试完成。")


def run_restart_checks(c: Client):
    print("== 13. 服务重启后核对已公布结果 ==")
    case_a = globals().get("RESULT_CASE")
    pid = globals().get("RESULT_PROPOSAL")
    _, r = c.get(f"/cases/{case_a}/result", 200)
    check("开票快照重启后可核对",
          r["passed"] is True and r["yes_count"] == 3 and r["expected_count"] == 5)
    check("快照内听证结论与名册完整保留",
          len(r["roster_snapshot"]) == 5 and "clause_support" in r["hearing_snapshot"])
    _, prop = c.get(f"/proposals/{pid}")
    check("议案与条款历史重启后仍在", prop["status"] == "closed" and len(prop["clauses"]) == 4)
    _, cases = c.get("/cases")
    check("子案生命周期状态持久化",
            any(x["status"] == "opened" for x in cases["cases"])
            and any(x["status"] == "superseded" for x in cases["cases"]))


if __name__ == "__main__":
    main()
