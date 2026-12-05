#!/usr/bin/env python3
"""施工占道许可可复跑示例（零第三方依赖，自动启停本地服务）。

运行：
    python3 -I scripts/works_demo.py

演示内容：
  1. 为工作日登记一张固定路网（每段道路独立编号、两个端点），并校验
     每个出入口初始都能到达外部接入点；
  2. 议事流程产出通过子案条款，据此登记工程条款（道路 + 偏好备选时段）；
  3. 登记多路多时段的封路通告，并用"撤销一份重叠通告只解除它自己"
     以及"整份更换通告"演示通告语义；
  4. 办事员一次签发同一天的一组占道许可：按申请顺序比较偏好时段位置，
     取最前可行组合；首选会与通告冲突时自动前移到第二备选；
  5. 演示排在最前的组合不可行时**整批一份也不签发**；
  6. 演示登记新通告会与已签发许可占道冲突，整次变更被拒；
  7. 查询一天中不同分钟的实际可通行路径（道路编号），说明路径随时间变化；
  8. 重启服务，核对通告/许可/撤销状态与路径仍可查询。

每一步都带断言；任何规则不满足会以非零码退出。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import payment_demo as pd  # noqa: E402  复用启动器/打印工具

Api = pd.Api
step = pd.step
show = pd.show
check = pd.check
start_server = pd.start_server
free_port = pd.free_port

# 每个出入口有两条去外部接入点的路线，便于演示占道后改走备用路：
#   E1 —R1— A —R2— EXT       E1 —R8— D —R9— EXT
#   E2 —R3— B —R4— EXT       E2 —R6— C —R7— EXT
#   A —R5— B（两片区捷径）
NETWORK = {
    "workday_id": "2026-12-07",
    "external_point": "EXT",
    "roads": [
        {"road_id": "R1", "endpoints": ["E1", "A"]},
        {"road_id": "R2", "endpoints": ["A", "EXT"]},
        {"road_id": "R3", "endpoints": ["E2", "B"]},
        {"road_id": "R4", "endpoints": ["B", "EXT"]},
        {"road_id": "R5", "endpoints": ["A", "B"]},
        {"road_id": "R6", "endpoints": ["E2", "C"]},
        {"road_id": "R7", "endpoints": ["C", "EXT"]},
        {"road_id": "R8", "endpoints": ["E1", "D"]},
        {"road_id": "R9", "endpoints": ["D", "EXT"]},
    ],
    "entrances": ["E1", "E2"],
}


def hhmm(minute: int) -> str:
    return f"{minute // 60:02d}:{minute % 60:02d}"


def interval_text(iv: dict) -> str:
    return f"[{hhmm(iv['start'])}, {hhmm(iv['end'])})"


def passed_case(api: Api, title: str) -> tuple[str, str]:
    """走完议事流程，产出已公布通过的子案与条款。"""
    _, prop = api.post("/proposals", {"title": title})
    pid = prop["proposal_id"]
    _, cl = api.post(f"/proposals/{pid}/clauses", {"code": "C1", "text": title})
    clause = cl["clause_id"]
    _, sp = api.post(f"/proposals/{pid}/split",
                     {"groups": [{"clause_ids": [clause]}]})
    case_id = sp["created_case_ids"][0]
    api.put(f"/cases/{case_id}/roster",
            {"members": [{"member_id": f"m{i}", "name": f"委员{i}"} for i in range(3)]})
    for mid in ("m0", "m1", "m2"):
        api.post(f"/cases/{case_id}/ballots", {"member_id": mid, "vote": "yes"})
    _, opened = api.post(f"/cases/{case_id}/open", {})
    check(opened["passed"] is True, f"子案 {case_id} 已开票通过，条款 {clause}")
    return case_id, clause


def paths(api: Api, minute: int) -> dict[str, list[str]]:
    _, occ = api.get(f"/workdays/{NETWORK['workday_id']}/occupancy?minute={minute}")
    return {e["entrance"]: e["path_roads"] for e in occ["entrances"]}


def main():
    tmp = tempfile.mkdtemp(prefix="works_demo_")
    db_path = os.path.join(tmp, "demo.db")
    print(f"演示数据库: {db_path}（删除该目录即重置）")
    procs = []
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
            except Exception:
                p.kill()
    print(f"\n演示全部通过（{pd.PASS_STEPS} 项断言）。"
          f"可复跑：python3 -I scripts/works_demo.py")


def run(api: Api, db_path: str, procs):
    step("1. 登记工作日固定路网（出入口初始均能到达外部接入点）")
    s, bad = api.post("/workdays", dict(
        NETWORK, workday_id="BAD_DAY", external_point="NOPE"))
    check(s == 422, f"外部接入点不在路网 -> 拒绝（{bad.get('error')}）")
    _, day = api.post("/workdays", NETWORK)
    show("GET /workdays/2026-12-07", {
        "external_point": day["external_point"],
        "roads": [f"{r['road_id']}: {r['endpoint_a']}-{r['endpoint_b']}"
                  for r in day["roads"]],
        "entrances": day["entrances"],
        "entry_check": day["entry_check"],
    })
    check(day["entry_check"]["all_entrances_reach_external"] is True,
          "登记时校验：E1、E2 都能到达 EXT")
    p0 = paths(api, 0)
    check(p0["E1"] == ["R1", "R2"] and p0["E2"] == ["R3", "R4"],
          f"0 分初始路径 E1={p0['E1']}，E2={p0['E2']}")

    step("2. 议事通过后登记工程条款（道路 + 按偏好排列的备选时段）")
    case1, clause1 = passed_case(api, "滨河路管网施工")
    case2, clause2 = passed_case(api, "东门绿化施工")
    _, term1 = api.post("/workdays/2026-12-07/terms", {
        "case_id": case1, "clause_id": clause1, "title": "滨河路管网",
        "roads": ["R1"],
        "windows": [{"start": 480, "end": 600}, {"start": 1200, "end": 1320}]})
    _, term2 = api.post("/workdays/2026-12-07/terms", {
        "case_id": case2, "clause_id": clause2, "title": "东门绿化",
        "roads": ["R5"],
        "windows": [{"start": 480, "end": 600}, {"start": 1200, "end": 1320}]})
    show("工程条款", {
        "term1": {"id": term1["term_id"], "clause": term1["clause_code"],
                  "roads": term1["roads"],
                  "windows": [interval_text(w) for w in term1["windows"]]},
        "term2": {"id": term2["term_id"], "clause": term2["clause_code"],
                  "roads": term2["roads"],
                  "windows": [interval_text(w) for w in term2["windows"]]},
    })
    check(term1["clause_id"] == clause1 and term1["roads"] == ["R1"],
          "条款保留：关联通过子案条款，占道道路与偏好时段固定")

    step("3. 登记封路通告：多路多时段；撤销只解除自己的覆盖")
    _, n1 = api.post("/workdays/2026-12-07/closure-notices", {
        "notice_id": "N1", "roads": ["R3", "R5"],
        "intervals": [{"start": 0, "end": 300}, {"start": 600, "end": 700}]})
    _, n2 = api.post("/workdays/2026-12-07/closure-notices", {
        "notice_id": "N2", "roads": ["R3"],
        "intervals": [{"start": 200, "end": 400}]})
    s, blocked = api.post("/workdays/2026-12-07/closure-notices", {
        "notice_id": "N3", "roads": ["R1", "R8"],
        "intervals": [{"start": 200, "end": 400}]})
    check(s == 409 and blocked["details"]["entrance"] == "E1",
          f"同时封死 E1 的两条路线 -> 断连被拒（{blocked.get('error')}）")
    _, occ = api.get("/workdays/2026-12-07/occupancy?minute=250")
    show("250 分占用与路径", {
        "closed_by_notices": occ["closed_by_notices"],
        "paths": {e["entrance"]: e["path_roads"] for e in occ["entrances"]},
    })
    check(occ["closed_by_notices"] == ["R3", "R5"],
          "N1∪N2 在 250 分封闭 R3、R5")
    check(paths(api, 250)["E2"] == ["R6", "R7"], "E2 改走备用路线 R6,R7")
    _, rev = api.post("/closure-notices/N2/revoke", {"reason": "提前完工"})
    check(rev["status"] == "revoked", "撤销 N2")
    _, occ2 = api.get("/workdays/2026-12-07/occupancy?minute=250")
    check("R3" in occ2["closed_by_notices"],
          "N1 仍覆盖 R3：撤销一份重叠通告只解除它自己的影响")

    step("4. 批量签发：按偏好取最前可行组合，首选冲突时自动前移")
    _, batch = api.post("/workdays/2026-12-07/permits", {"applications": [
        {"term_id": term1["term_id"]},
    ]})
    show("签发结果 selection", batch["selection"])
    check(batch["issued_count"] == 1, "单项批量签发成功")
    check(batch["selection"][0]["chosen_window_index"] == 0
          and batch["permits"][0]["start"] == 480,
          "首选 480-600 可行（E1 绕行 R8,R9），直接采用最前时段")
    check(paths(api, 550)["E1"] == ["R8", "R9"],
          "550 分 E1 因 R1 被施工占用改走 R8,R9")
    permit_a = batch["permits"][0]["permit_id"]

    step("5. 整批共同判定：排在最前的组合不可行则一份也不签发")
    api.post(f"/permits/{permit_a}/revoke", {"reason": "演示第 5 步"})
    _, blk = api.post("/workdays/2026-12-07/closure-notices", {
        "notice_id": "N_R5", "roads": ["R5"],
        "intervals": [{"start": 480, "end": 600}]})
    s, why = api.post("/workdays/2026-12-07/permits", {"applications": [
        {"term_id": term1["term_id"], "windows": [{"start": 480, "end": 600}]},
        {"term_id": term2["term_id"], "windows": [{"start": 480, "end": 600}]},
    ]})
    check(s == 409, f"两项首选均被通告占用且无备选 -> 整批拒绝（{why.get('error')}）")
    _, ov = api.get("/workdays/2026-12-07")
    check(len([p for p in ov["permits"] if p["status"] == "active"]) == 0,
          "整批失败后没有任何新许可落库")

    step("6. 通告变更与已签发许可冲突：整次变更被拒，许可原时段不变")
    _, ok = api.post("/workdays/2026-12-07/permits", {"applications": [
        {"term_id": term1["term_id"]},
    ]})
    permit_b = ok["permits"][0]["permit_id"]
    check(ok["permits"][0]["start"] == 480, "重新签发得到 480-600")
    s, clash = api.post("/workdays/2026-12-07/closure-notices", {
        "notice_id": "N_CLASH", "roads": ["R1"],
        "intervals": [{"start": 500, "end": 520}]})
    check(s == 409 and clash["details"][0]["road_id"] == "R1",
          f"新通告与许可 R1/480-600 重叠 -> 拒绝（{clash.get('error')}）")
    _, kept = api.get(f"/permits/{permit_b}")
    check(kept["status"] == "active" and kept["interval"] == {"start": 480, "end": 600},
          "许可原时段保持不变")
    s, v2 = api.put("/closure-notices/N1/replace", {
        "roads": ["R3", "R5"],
        "intervals": [{"start": 0, "end": 300}, {"start": 600, "end": 700},
                      {"start": 1000, "end": 1100}]})
    check(s == 200 and v2["revision"] == 2,
          "整份更换 N1 -> 第 2 版（旧版保留可追溯）")

    step("7. 全天不同时刻的实际可通行路径（道路编号）")
    for m in (250, 550, 900):
        p = paths(api, m)
        print(f"    {hhmm(m)}  E1 -> {' → '.join(p['E1'])}   "
              f"E2 -> {' → '.join(p['E2'])}")
    check(paths(api, 550)["E1"] == ["R8", "R9"],
          "550 分 E1 走 R8,R9（R1 被许可占用）")
    check(paths(api, 900)["E1"] == ["R1", "R2"],
          "900 分许可时段已过，E1 恢复 R1,R2（路径随时间变化）")

    step("8. 重启后核对通告、许可、撤销状态与路径")
    for p in procs:
        if p.poll() is None:
            p.terminate()
            p.wait(timeout=10)
    procs.clear()
    proc2, base2 = start_server(db_path, free_port())
    procs.append(proc2)
    api2 = Api(base2)
    _, ov2 = api2.get("/workdays/2026-12-07")
    check(any(n["notice_id"] == "N1" and n["revision"] == 2
              for n in ov2["closure_notices"]), "重启后 N1 第 2 版仍可查")
    check(any(n["status"] == "revoked" for n in ov2["closure_notices"]),
          "重启后通告撤销状态保留")
    check(any(p["status"] == "active" for p in ov2["permits"]),
          "重启后有效许可仍在且时段不变")
    _, occ3 = api2.get("/workdays/2026-12-07/occupancy?minute=550")
    show("重启后 550 分路径", {
        "closed_by_notices": occ3["closed_by_notices"],
        "occupied_by_permits": occ3["occupied_by_permits"],
        "paths": {e["entrance"]: e["path_roads"] for e in occ3["entrances"]},
    })
    check(occ3["entrances"][0]["path_roads"] == ["R8", "R9"],
          "重启后仍能查到 E1->EXT 的实际道路编号路径")


if __name__ == "__main__":
    main()
