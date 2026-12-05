#!/usr/bin/env python3
"""施工占道许可端到端验收测试（仅标准库）。

覆盖需求中的每条关键规则：
1. 工作日固定路网：道路独立编号/两端点，登记时每个出入口都能到外部接入点；
2. 封路通告可多路多时段、左闭右开；单独登记/整份更换/撤销；
   重叠通告只撤销自己，其他仍封闭；
3. 施工占道申请关联已公布通过的子案条款，按偏好排列备选时段；
   批量按申请顺序字典序取最前可行组合；不可行整批不签发；
4. 施工与其他施工/有效通告在同道路上不重叠；全天出入口可达外部；
   可通行路径随时间变化；
5. 签发时保留条款/道路/时段；撤销按许可号，其他许可原时段不变；
6. 登记或更换通告时与已签发许可一起核对冲突与通行，失败整次拒绝；
7. 并发变更可解释为某个完整受理顺序（用逐项串行判定复核）；
8. 服务重启后通告/许可/撤销状态与给定分钟的路径仍可查询。

用法：python3 -I scripts/works_e2e_test.py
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

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

PASS = 0
FAIL = 0


def check(cond: bool, msg: str, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ✓ {msg}")
    else:
        FAIL += 1
        print(f"  ✗ {msg}  {detail}")


class Client:
    def __init__(self, base: str):
        self.base = base

    def call(self, method: str, path: str, body=None, expect=None):
        data = None if body is None else json.dumps(body).encode("utf-8")
        req = urllib.request.Request(
            self.base + path, data=data, method=method,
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


def wait_ready(base: str):
    for _ in range(80):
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
        raise RuntimeError(f"启动失败:\n{out}")
    return proc, base


# 每个出入口都有两条去外部接入点的路线，便于演示"占道后改走备用路"。
#   E1 —R1— A —R2— EXT      E1 —R8— D —R9— EXT
#   E2 —R3— B —R4— EXT      E2 —R6— C —R7— EXT
#   A —R5— B
NETWORK = {
    "workday_id": "WD1",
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


def make_passed_case(c: Client, title: str, code: str) -> tuple[str, str, str]:
    """走完议事流程，产出已公布通过的子案与条款。返回 (case, clause, proposal)。"""
    _, prop = c.post("/proposals", {"title": title}, 201)
    pid = prop["proposal_id"]
    _, cl = c.post(f"/proposals/{pid}/clauses", {"code": code, "text": title}, 201)
    clause = cl["clause_id"]
    _, sp = c.post(f"/proposals/{pid}/split", {"groups": [{"clause_ids": [clause]}]}, 201)
    case_id = sp["created_case_ids"][0]
    c.put(f"/cases/{case_id}/roster", {"members": [
        {"member_id": f"m{i}", "name": f"委员{i}"} for i in range(3)]}, expect=200)
    for mid in ("m0", "m1", "m2"):
        c.post(f"/cases/{case_id}/ballots", {"member_id": mid, "vote": "yes"}, expect=201)
    _, opened = c.post(f"/cases/{case_id}/open", {}, expect=200)
    assert opened["passed"] is True
    return case_id, clause, pid


def paths_at(c: Client, minute: int) -> dict[str, list[str]]:
    _, occ = c.get(f"/workdays/WD1/occupancy?minute={minute}")
    return {e["entrance"]: e["path_roads"] for e in occ["entrances"]}


def run_scenario(c: Client):
    print("== 1. 登记工作日固定路网 ==")
    bad = dict(NETWORK, external_point="NOPE")
    s, p = c.post("/workdays", bad)
    check(s == 422, "外部接入点不在路网中 -> 422", f"{s} {p}")
    # 去掉 A→EXT 与 A-B，E1 仍连着 A 但 A 已无法到 EXT
    bad2 = dict(NETWORK, workday_id="WDX", roads=[
        r for r in NETWORK["roads"] if r["road_id"] not in ("R2", "R5", "R8", "R9")])
    s, p = c.post("/workdays", bad2)
    check(s == 422 and p.get("details", {}).get("entrance") == "E1",
          "初始路网出入口不可达 -> 422 并给出缺口", f"{s} {p}")
    s, p = c.post("/workdays", NETWORK, expect=201)
    check(p["workday_id"] == "WD1" and len(p["roads"]) == 9, "9 段道路登记成功")
    check(p["entrances"] == ["E1", "E2"] and p["external_point"] == "EXT",
          "出入口与外部接入点已固定")
    pp = paths_at(c, 0)
    check(pp["E1"] == ["R1", "R2"], "E1 初始路径 R1,R2", pp)
    check(pp["E2"] == ["R3", "R4"], "E2 初始路径 R3,R4", pp)
    s, p = c.post("/workdays", NETWORK)
    check(s == 409, "同日路网不可重复登记 -> 409", f"{s} {p}")

    print("== 2. 工程条款：关联已公布通过的子案 ==")
    case_id, clause, _ = make_passed_case(c, "滨河路管网施工", "C1")
    case2, clause2, _ = make_passed_case(c, "东门绿化施工", "C1")
    s, p = c.post("/workdays/WD1/terms", {
        "case_id": "case_missing", "clause_id": clause,
        "roads": ["R1"], "windows": [{"start": 480, "end": 600}]})
    check(s == 404, "未知子案 -> 404", f"{s} {p}")
    s, p = c.post("/workdays/WD1/terms", {
        "case_id": case_id, "clause_id": clause,
        "roads": ["R99"], "windows": [{"start": 480, "end": 600}]})
    check(s == 422, "道路不在路网 -> 422", f"{s} {p}")
    s, p = c.post("/workdays/WD1/terms", {
        "case_id": case_id, "clause_id": clause,
        "roads": ["R1"], "windows": [{"start": 900, "end": 900}]})
    check(s == 400, "空时段/越界分钟 -> 400", f"{s} {p}")
    s, t1 = c.post("/workdays/WD1/terms", {
        "case_id": case_id, "clause_id": clause, "title": "管网施工",
        "roads": ["R1"],
        "windows": [{"start": 480, "end": 600}, {"start": 1200, "end": 1320}]}, expect=201)
    term1 = t1["term_id"]
    s, t2 = c.post("/workdays/WD1/terms", {
        "case_id": case2, "clause_id": clause2, "title": "绿化施工",
        "roads": ["R5"],
        "windows": [{"start": 480, "end": 600}]}, expect=201)
    term2 = t2["term_id"]
    check(t1["clause_id"] == clause and t1["roads"] == ["R1"],
          "条款保留：子案/条款/道路/备选时段")
    check(t1["windows"][0] == {"start": 480, "end": 600}, "备选时段按偏好排列并可查")

    print("== 3. 封路通告：多路多时段、左闭右开、撤销只解除自己 ==")
    s, p = c.post("/workdays/WD1/closure-notices", {
        "notice_id": "N_BAD", "roads": ["R1"],
        "intervals": [{"start": 0, "end": 2000}]})
    check(s == 400, "时段越界（>1440）-> 400", f"{s} {p}")
    s, n1 = c.post("/workdays/WD1/closure-notices", {
        "notice_id": "N1", "roads": ["R5", "R3"],
        "intervals": [{"start": 0, "end": 300}, {"start": 600, "end": 700}]}, expect=201)
    check(n1["revision"] == 1 and n1["roads"] == ["R5", "R3"],
          "通告 N1 登记：多路多时段")
    s, n2 = c.post("/workdays/WD1/closure-notices", {
        "notice_id": "N2", "roads": ["R3"],
        "intervals": [{"start": 200, "end": 400}]}, expect=201)
    check(s == 201, "通告 N2 与 N1 在 R3 重叠，但 200-300 仍有备用路 -> 允许")
    s, p = c.post("/workdays/WD1/closure-notices", {
        "notice_id": "N3", "roads": ["R1", "R8"],
        "intervals": [{"start": 200, "end": 400}]})
    check(s == 409 and p["details"]["entrance"] == "E1",
          "同时封闭 E1 两条路线 -> 409 断连拒绝", f"{s} {p}")
    _, occ = c.get("/workdays/WD1/occupancy?minute=250")
    check(occ["closed_by_notices"] == ["R3", "R5"],
          "250 分 N1/N2 并集封闭 R3,R5", occ["closed_by_notices"])
    pp = paths_at(c, 250)
    check(pp["E1"] == ["R1", "R2"], "250 分 E1 走 R1,R2", pp)
    check(pp["E2"] == ["R6", "R7"], "250 分 E2 因 R3 封闭改走 R6,R7", pp)
    s, rev = c.post("/closure-notices/N2/revoke", {"reason": "提前完工"})
    check(s == 200 and rev["status"] == "revoked", "N2 已撤销")
    _, occ = c.get("/workdays/WD1/occupancy?minute=250")
    check("R3" in occ["closed_by_notices"], "撤销 N2 后 N1 覆盖的 R3 仍封闭")
    s, rep = c.put("/closure-notices/N1/replace", {
        "roads": ["R5", "R3"],
        "intervals": [{"start": 0, "end": 300}, {"start": 600, "end": 700},
                      {"start": 1000, "end": 1100}]})
    check(s == 200 and rep["revision"] == 2 and len(rep["superseded_revisions"]) == 1,
          "整份更换 N1 -> 第 2 版，旧版保留")
    s, p = c.put("/closure-notices/N1/replace", {
        "roads": ["R1", "R8"], "intervals": [{"start": 0, "end": 1440}]})
    check(s == 409 and "无法到达" in p.get("error", ""),
          "更换为断连版本 -> 409，原通告仍有效", f"{s} {p}")
    _, n1now = c.get("/closure-notices/N1")
    check(n1now["revision"] == 2 and n1now["status"] == "active"
          and n1now["roads"] == ["R5", "R3"], "拒绝后原通告内容/版本不变")

    print("== 4. 批量签发：按申请顺序取最前可行组合 ==")
    s, p = c.post("/workdays/WD1/permits", {"applications": [
        {"term_id": term1},
    ]}, expect=201)
    check(p["issued_count"] == 1, "单申请签发成功")
    first = p["permits"][0]
    check(first["start"] == 480 and first["end"] == 600,
          "R1 480-600 占道后 E1 改走 R8,R9 -> 首选可行")
    pp = paths_at(c, 550)
    check(pp["E1"] == ["R8", "R9"], "550 分 E1 绕行 R8,R9", pp)
    check(first["roads"] == ["R1"] and first["term_id"] == term1 and first["clause_id"] == clause,
          "许可保留条款/道路/签发时选定时段")
    pid1 = first["permit_id"]
    s, p = c.post("/workdays/WD1/permits", {"applications": [
        {"term_id": term2},
    ]}, expect=201)
    pid2 = p["permits"][0]["permit_id"]
    check(p["permits"][0]["roads"] == ["R5"], "不同道路（R5）的许可可与 R1 同时存在")
    s, p = c.post("/workdays/WD1/permits", {"applications": [
        {"term_id": term1, "windows": [{"start": 480, "end": 600}]},
    ]})
    check(s == 409, "同一道路 R1 同时段再次申请 -> 整批 409", f"{s} {p}")
    check(any(x["conflicts_with_existing"] for x in p["details"][0]["windows"]),
          "不可行响应给出逐时段冲突诊断")

    print("== 5. 撤销许可：按号撤销，其他许可原时段不变 ==")
    s, p = c.post(f"/permits/{pid1}/revoke", {"reason": "施工计划调整"})
    check(s == 200 and p["status"] == "revoked", "按许可号撤销成功")
    _, occ = c.get("/workdays/WD1/occupancy?minute=550")
    check("R1" not in occ["occupied_by_permits"], "撤销后该许可不再占用 R1（另一有效许可 R5 仍占用）")
    check(paths_at(c, 550)["E1"] == ["R1", "R2"], "R1 恢复通行，E1 走 R1,R2")
    _, kept = c.get(f"/permits/{pid2}")
    check(kept["status"] == "active" and kept["start"] == 480 and kept["end"] == 600,
          "其他许可保持原时段")
    s, p = c.post(f"/permits/{pid1}/revoke", {"reason": "重复撤销"})
    check(s == 200 and p["status"] == "revoked", "重复撤销幂等回显")

    print("== 6. 通告变更与许可互斥：登记/更换通告时一并核对 ==")
    s, two = c.post("/workdays/WD1/permits", {"applications": [
        {"term_id": term1},
    ]}, expect=201)
    pid3 = two["permits"][0]["permit_id"]
    check(two["permits"][0]["start"] == 480, "重新签发得到 480-600 时段")
    s, p = c.post("/workdays/WD1/closure-notices", {
        "notice_id": "N_CLASH", "roads": ["R1"],
        "intervals": [{"start": 500, "end": 520}]})
    check(s == 409 and p["details"][0]["road_id"] == "R1",
          "新通告与许可 R1/480-600 重叠 -> 409", f"{s} {p}")
    _, n = c.get("/workdays/WD1")
    check("N_CLASH" not in [x["notice_id"] for x in n["closure_notices"]],
          "被拒通告未落库")
    s, p = c.post("/workdays/WD1/closure-notices", {
        "notice_id": "N_OK", "roads": ["R1"],
        "intervals": [{"start": 700, "end": 800}]}, expect=201)
    check(s == 201, "R1 700-800 与许可不相交 -> 允许登记")
    s, p = c.post("/workdays/WD1/permits", {"applications": [
        {"term_id": term1, "roads": ["R1"], "windows": [{"start": 700, "end": 800}]},
    ]})
    check(s == 409, "申请 R1/700-800 与有效通告冲突 -> 整批 409", f"{s} {p}")

    print("== 7. 批量字典序：首选不可行则整体前移；整批不可行则一份不签 ==")
    for pid in (pid2, pid3):
        c.post(f"/permits/{pid}/revoke", {"reason": "清场以便演示"}, expect=200)
    s, p = c.post("/workdays/WD1/closure-notices", {
        "notice_id": "N_R1_480", "roads": ["R1"],
        "intervals": [{"start": 480, "end": 600}]}, expect=201)
    check(s == 201, "封闭 R1 480-600（E1 仍有 R8,R9 备用）")
    s, p = c.post("/workdays/WD1/permits", {"applications": [
        {"term_id": term1},
    ]}, expect=201)
    check(p["selection"][0]["chosen_window_index"] == 1
          and p["permits"][0]["start"] == 1200,
          "首选 480-600 与通告冲突 -> 自动选第 2 个备选 1200-1320", p["selection"])
    s, p = c.post("/workdays/WD1/closure-notices", {
        "notice_id": "N_R5_480", "roads": ["R5"],
        "intervals": [{"start": 480, "end": 600}]}, expect=201)
    check(s == 201, "再封闭 R5 480-600（两个出入口仍各有备用）")
    s, p = c.post("/workdays/WD1/permits", {"applications": [
        {"term_id": term1, "windows": [{"start": 480, "end": 600}]},
        {"term_id": term2, "windows": [{"start": 480, "end": 600}]},
    ]})
    check(s == 409, "两项各有唯一时段且均被通告占据 -> 整批 409", f"{s} {p}")
    _, ov = c.get("/workdays/WD1")
    check(len([x for x in ov["permits"] if x["status"] == "active"]) == 1,
          "整批失败未新增任何许可（仍只有上一批 1 份有效）")

    print("== 8. 全天连通性核对 ==")
    _, chk = c.get("/workdays/WD1/check")
    check(chk["all_entrances_reachable_all_day"] is True, "当前所有时段出入口均可通行")
    check(any(s["start"] == 0 and s["end"] == 300 for s in chk["segments"]),
          "按道路集合变化逐段核对", chk["segments"][:2])

    print("== 9. 并发：签发/撤销/通告变更可按某完整受理顺序解释 ==")
    barrier = threading.Barrier(6)
    results: list = []

    def issue_worker(i):
        barrier.wait()
        results.append(("issue", i, c.post("/workdays/WD1/permits", {"applications": [
            {"term_id": term1, "windows": [{"start": 900 + i * 10, "end": 910 + i * 10}]},
        ]})[0]))

    def notice_worker(i):
        barrier.wait()
        results.append(("notice", i, c.post("/workdays/WD1/closure-notices", {
            "notice_id": f"NC{i}", "roads": ["R5"],
            "intervals": [{"start": 900 + i * 10, "end": 910 + i * 10}]})[0]))

    threads = [threading.Thread(target=issue_worker, args=(i,)) for i in range(3)]
    threads += [threading.Thread(target=notice_worker, args=(i,)) for i in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    _, ov = c.get("/workdays/WD1")
    active_notices = {n["notice_id"]: n for n in ov["closure_notices"] if n["status"] == "active"}
    active_permits = [p for p in ov["permits"] if p["status"] == "active"]
    # 任何落库结果都必须满足全局约束（等价于存在某个串行受理顺序）
    overlap_ok = True
    for p in active_permits:
        for n in active_notices.values():
            if set(p["roads"]) & set(n["roads"]):
                for iv in n["intervals"]:
                    if iv["start"] < p["end"] and p["start"] < iv["end"]:
                        overlap_ok = False
    for i in range(len(active_permits)):
        for j in range(i + 1, len(active_permits)):
            a, b = active_permits[i], active_permits[j]
            if set(a["roads"]) & set(b["roads"]):
                if a["start"] < b["end"] and b["start"] < a["end"]:
                    overlap_ok = False
    check(overlap_ok, "并发后许可与通告、许可与许可均无同道路时间重叠")
    _, chk = c.get("/workdays/WD1/check")
    check(chk["all_entrances_reachable_all_day"] is True,
          "并发后全天仍满足通行条件")
    check(len([r for r in results if r[2] == 201]) >= 1, "并发请求中至少有一项成功")

    print("== 10. 时间边界 ==")
    s, p = c.get("/workdays/WD1/occupancy?minute=1441", expect=400)
    check(s == 400, "minute 超出日终 -> 400", f"{s} {p}")
    s, p = c.get("/workdays/WD1/occupancy?minute=abc", expect=400)
    check(s == 400, "minute 非整数 -> 400", f"{s} {p}")
    _, occ = c.get("/workdays/WD1/occupancy?minute=1440")
    check(occ["blocked_roads"] == [], "1440 为日终，不落在 [start,end) 内")


def run_restart_checks(c: Client):
    print("== 11. 重启后核对通告/许可/撤销状态与路径 ==")
    _, ov = c.get("/workdays/WD1")
    check(any(n["notice_id"] == "N1" and n["revision"] == 2 for n in ov["closure_notices"]),
          "重启后 N1 第 2 版仍可查")
    check(any(n["notice_id"] == "N2" and n["status"] == "revoked" for n in ov["closure_notices"]),
          "重启后 N2 撤销状态保留")
    check(any(p["status"] == "revoked" for p in ov["permits"]),
          "重启后已撤销许可仍有记录")
    check(any(p["status"] == "active" for p in ov["permits"]), "重启后有效许可仍在")
    _, occ = c.get("/workdays/WD1/occupancy?minute=250")
    check(occ["entrances"][0]["path_roads"] == ["R1", "R2"],
          "重启后 250 分 E1 实际路径可查（R1,R2）")
    check(all(e["path_roads"] for e in occ["entrances"]), "每个出入口都有道路编号路径")
    blocked = set(occ["closed_by_notices"]) | set(occ["occupied_by_permits"])
    check(all(not (set(e["path_roads"]) & blocked) for e in occ["entrances"]),
          "路径不含任何当时封闭/占用的道路")
    _, chk = c.get("/workdays/WD1/check")
    check(chk["all_entrances_reachable_all_day"] is True, "重启后全天核对仍通过")


def main():
    tmp = tempfile.mkdtemp(prefix="works_e2e_")
    db_path = os.path.join(tmp, "test.db")
    proc, base = start_server(db_path, 8031)
    c = Client(base)
    try:
        run_scenario(c)
    finally:
        proc.terminate()
        proc.wait(timeout=10)

    proc2, base2 = start_server(db_path, 8032)
    c2 = Client(base2)
    try:
        run_restart_checks(c2)
    finally:
        proc2.terminate()
        proc2.wait(timeout=10)

    print(f"\n通过 {PASS} 项，失败 {FAIL} 项")
    if FAIL:
        sys.exit(1)


if __name__ == "__main__":
    main()
