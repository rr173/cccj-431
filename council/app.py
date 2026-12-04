"""JSON HTTP 接口（仅标准库，可本地复跑）。

并发策略：单进程 ThreadingHTTPServer + 全局写锁，所有请求串行进入
SQLite 事务；开票等关键动作在同一事务内读取轮次、听证结论与票箱，
保证"查到的票箱及听证结论来自同一轮"。已公布结果落库为不可变快照，
服务重启后仍可核对。
"""
from __future__ import annotations

import json
import threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlparse

from . import db as dbmod
from .domain import (
    DomainError,
    case_clause_ids,
    case_clauses,
    case_proposal_ids,
    clause_placement,
    compute_hearing,
    get_case,
    get_proposal,
    has_active_grant,
    is_affected_resident,
    new_id,
    now_iso,
    record_event,
    require_active_case,
)

WRITE_LOCK = threading.RLock()
VALID_VOTES = {"yes", "no", "abstain"}
VALID_POSITIONS = {"support", "oppose", "abandon"}


def create_app(db_path: str):
    conn = dbmod.connect(db_path)
    dbmod.init_db(conn)

    def bump_round(conn, case_id: str) -> int:
        conn.execute(
            "UPDATE vote_cases SET round_no = round_no + 1 WHERE id=?",
            (case_id,),
        )
        row = conn.execute(
            "SELECT round_no FROM vote_cases WHERE id=?", (case_id,)
        ).fetchone()
        return row["round_no"]

    def bump_cases_for_clauses(conn, clause_ids: set[str]) -> list[str]:
        bumped = []
        for cid in clause_ids:
            pl = clause_placement(conn, cid)
            if pl["scope_type"] == "case":
                case = get_case(conn, pl["scope_id"])
                if case["status"] == "active":
                    bump_round(conn, case["id"])
                    bumped.append(case["id"])
        return sorted(set(bumped))

        # ---------- 写操作 ----------

    def create_material(conn, body: dict, proposal_id: str, case_id: str | None):
        kind = body.get("kind")
        if kind not in ("per_clause", "bundled"):
            raise DomainError("kind 必须是 per_clause 或 bundled")
        resident_id = body.get("resident_id")
        if not resident_id:
            raise DomainError("resident_id 必填")
        clause_ids = body.get("clause_ids")
        if not isinstance(clause_ids, list) or not clause_ids:
            raise DomainError("clause_ids 必须是非空数组")

        proposal = get_proposal(conn, proposal_id)
        valid_ids = {
            r["id"]
            for r in conn.execute(
                "SELECT id FROM clauses WHERE proposal_id=?", (proposal_id,)
            ).fetchall()
        }
        unknown = [c for c in clause_ids if c not in valid_ids]
        if unknown:
            raise DomainError(f"条款不属于该议案: {unknown}", 422)
        if len(set(clause_ids)) != len(clause_ids):
            raise DomainError("clause_ids 不能重复")

        deferred = False
        defer_reason = None
        if case_id is not None:
            case = require_active_case(conn, case_id)
            touched_cases = {clause_placement(conn, c)["scope_id"] for c in clause_ids}
            if case_id not in touched_cases:
                raise DomainError("材料涉及的条款当前不在该子案内", 422)
            grant = has_active_grant(conn, "case", case_id, resident_id)
            if grant is None:
                raise DomainError(
                    "原议案已结束收件：需先为该居民登记有效的子案补交许可", 403
                )
        else:
            if proposal["status"] == "closed":
                grant = has_active_grant(conn, "proposal", proposal_id, resident_id)
                if grant is None:
                    raise DomainError(
                        "议案已结束收件且该居民无有效补交许可；"
                        "开票后到达的材料请提交到对应子案并记入下一轮",
                        403,
                    )

        # 快照：提交当时的条款归属范围（原材料与当时范围永不修改）
        snapshot = []
        for cid in clause_ids:
            pl = clause_placement(conn, cid)
            snapshot.append(
                {
                    "clause_id": cid,
                    "scope_type": pl["scope_type"],
                    "scope_id": pl["scope_id"],
                }
            )

        mat_id = new_id("mat")
        conn.execute(
            """
            INSERT INTO materials(id, proposal_id, case_id, resident_id, kind,
                                  submitted_at, is_deferred, deferred_reason,
                                  original_scope_snapshot)
            VALUES (?,?,?,?,?,?,?,?,?)
            """,
            (
                mat_id,
                proposal_id,
                case_id,
                resident_id,
                kind,
                now_iso(),
                1 if deferred else 0,
                defer_reason,
                json.dumps(snapshot, ensure_ascii=False),
            ),
        )
        conn.executemany(
            "INSERT INTO material_clauses(material_id, clause_id) VALUES (?,?)",
            [(mat_id, c) for c in clause_ids],
        )
        record_event(
            conn,
            "material_submitted",
            {
                "material_id": mat_id,
                "proposal_id": proposal_id,
                "case_id": case_id,
                "resident_id": resident_id,
                "kind": kind,
                "deferred": deferred,
            },
        )
        if not deferred:
            bump_cases_for_clauses(conn, set(clause_ids))
        return conn.execute("SELECT * FROM materials WHERE id=?", (mat_id,)).fetchone()

    def split_proposal(conn, proposal_id: str, body: dict) -> dict:
        proposal = get_proposal(conn, proposal_id)
        if proposal["status"] != "collecting":
            raise DomainError("只有收件中的议案可以拆分", 409)
        groups = body.get("groups")
        if not isinstance(groups, list) or not groups:
            raise DomainError("groups 必须是非空数组")

        own_clauses = {
            r["id"]: r
            for r in conn.execute(
                "SELECT * FROM clauses WHERE proposal_id=?", (proposal_id,)
            ).fetchall()
        }
        if not own_clauses:
            raise DomainError("议案还没有条款，无法拆分")

        assigned: list[str] = []
        parsed_groups = []
        for g in groups:
            ids = g.get("clause_ids") if isinstance(g, dict) else g
            if not isinstance(ids, list) or not ids:
                raise DomainError("每组必须包含至少一个条款")
            for cid in ids:
                if cid not in own_clauses:
                    raise DomainError(f"条款 {cid} 不属于该议案", 422)
                pl = clause_placement(conn, cid)
                if pl["scope_type"] != "proposal" or pl["scope_id"] != proposal_id:
                    raise DomainError(f"条款 {cid} 已归子案，不能再次分配", 409)
            assigned.extend(ids)
            parsed_groups.append(ids)
        if len(assigned) != len(set(assigned)):
            raise DomainError("一个条款只能归一个子案", 422)
        if set(assigned) != set(own_clauses):
            missing = sorted(set(own_clauses) - set(assigned))
            raise DomainError(f"拆分必须覆盖议案全部条款，缺少: {missing}", 422)

        conn.execute(
            "UPDATE proposals SET status='closed' WHERE id=?", (proposal_id,)
        )
        created = []
        for ids in parsed_groups:
            case_id = new_id("case")
            conn.execute(
                "INSERT INTO vote_cases(id, status, round_no, created_at) "
                "VALUES (?, 'active', 1, ?)",
                (case_id, now_iso()),
            )
            conn.execute(
                "INSERT INTO case_origins(case_id, proposal_id, source_case_id) "
                "VALUES (?, ?, NULL)",
                (case_id, proposal_id),
            )
            conn.executemany(
                "INSERT INTO case_clauses(case_id, clause_id) VALUES (?,?)",
                [(case_id, c) for c in ids],
            )
            conn.executemany(
                "UPDATE clause_placements SET scope_type='case', scope_id=? "
                "WHERE clause_id=?",
                [(case_id, c) for c in ids],
            )
            created.append(case_id)
        record_event(
            conn,
            "proposal_split",
            {"proposal_id": proposal_id, "new_cases": created},
        )
        return {
            "proposal_id": proposal_id,
            "status": "closed",
            "created_case_ids": created,
            "cases": [case_summary(conn, c) for c in created],
        }

    def recombine_cases(conn, body: dict) -> dict:
        groups = body.get("groups")
        if not isinstance(groups, list) or not groups:
            raise DomainError("groups 必须是非空数组")
        source_flat: list[str] = []
        parsed_groups = []
        for g in groups:
            ids = g.get("case_ids") if isinstance(g, dict) else g
            if not isinstance(ids, list) or not ids:
                raise DomainError("每组至少包含一个子案")
            for cid in ids:
                case = get_case(conn, cid)
                if case["status"] != "active":
                    raise DomainError(
                        f"子案 {cid} 已开票或已被取代，不能参与重新组合", 409
                    )
            source_flat.extend(ids)
            parsed_groups.append(ids)
        if len(source_flat) != len(set(source_flat)):
            raise DomainError("同一子案不能重复参与组合", 422)

        created = []
        for ids in parsed_groups:
            all_clauses: set[str] = set()
            proposal_ids: set[str] = set()
            for sid in ids:
                all_clauses |= case_clause_ids(conn, sid)
                proposal_ids |= case_proposal_ids(conn, sid)
            new_case = new_id("case")
            conn.execute(
                "INSERT INTO vote_cases(id, status, round_no, created_at) "
                "VALUES (?, 'active', 1, ?)",
                (new_case, now_iso()),
            )
            for pid in proposal_ids:
                conn.execute(
                    "INSERT INTO case_origins(case_id, proposal_id, source_case_id) "
                    "VALUES (?, ?, NULL)",
                    (new_case, pid),
                )
            for sid in ids:
                conn.execute(
                    "INSERT INTO case_origins(case_id, proposal_id, source_case_id) "
                    "VALUES (?, NULL, ?)",
                    (new_case, sid),
                )
                conn.execute(
                    "UPDATE vote_cases SET status='superseded', superseded_by=? "
                    "WHERE id=?",
                    (new_case, sid),
                )
            conn.executemany(
                "INSERT INTO case_clauses(case_id, clause_id) VALUES (?,?)",
                [(new_case, c) for c in sorted(all_clauses)],
            )
            conn.executemany(
                "UPDATE clause_placements SET scope_type='case', scope_id=? "
                "WHERE clause_id=?",
                [(new_case, c) for c in sorted(all_clauses)],
            )
            created.append(new_case)
        record_event(
            conn,
            "cases_recombined",
            {"source_cases": source_flat, "new_cases": created},
        )
        return {
            "source_case_ids": source_flat,
            "created_case_ids": created,
            "cases": [case_summary(conn, c) for c in created],
        }

    def add_restatement(conn, case_id: str, body: dict) -> dict:
        case = require_active_case(conn, case_id)
        material_id = body.get("material_id")
        positions = body.get("positions")
        if not material_id or not isinstance(positions, dict) or not positions:
            raise DomainError("material_id 与非空 positions 映射必填")
        mat = conn.execute(
            "SELECT * FROM materials WHERE id=?", (material_id,)
        ).fetchone()
        if mat is None:
            raise DomainError("原材料不存在", 404)
        if mat["kind"] != "bundled":
            raise DomainError("重述仅针对被拆开的连带意见材料", 422)
        mat_clauses = {
            r["clause_id"]
            for r in conn.execute(
                "SELECT clause_id FROM material_clauses WHERE material_id=?",
                (material_id,),
            ).fetchall()
        }
        case_clauses_set = case_clause_ids(conn, case_id)
        touched: set[str] = set()
        created = []
        for cid, position in positions.items():
            if cid not in mat_clauses:
                raise DomainError(f"条款 {cid} 不在该材料范围内", 422)
            if position not in VALID_POSITIONS:
                raise DomainError(f"立场必须是 {sorted(VALID_POSITIONS)}")
            if cid not in case_clauses_set:
                raise DomainError(f"条款 {cid} 当前不在子案 {case_id} 内", 422)
            rid = new_id("rst")
            conn.execute(
                "INSERT INTO restatements(id, material_id, clause_id, position, "
                "resident_id, case_round_no, created_at) VALUES (?,?,?,?,?,?,?)",
                (
                    rid,
                    material_id,
                    cid,
                    position,
                    mat["resident_id"],
                    case["round_no"],
                    now_iso(),
                ),
            )
            created.append(rid)
            touched.add(cid)
        record_event(
            conn,
            "restatement_added",
            {
                "material_id": material_id,
                "case_id": case_id,
                "positions": positions,
            },
        )
        bumped = bump_cases_for_clauses(conn, mat_clauses)
        return {
            "restatement_ids": created,
            "material_id": material_id,
            "note": "重述只对明确覆盖的条款生效；原材料与当时范围保持不变",
            "bumped_case_ids": bumped,
        }

    def add_waiver(conn, case_id: str, body: dict) -> dict:
        case = require_active_case(conn, case_id)
        resident_id = body.get("resident_id")
        if not resident_id:
            raise DomainError("resident_id 必填")
        if not is_affected_resident(conn, case_id, resident_id):
            raise DomainError("该居民不是本案受影响居民", 422)
        # 先进入新一轮，放弃记录绑定到当前（新）轮次
        new_round = bump_round(conn, case_id)
        wid = new_id("wvr")
        conn.execute(
            "INSERT OR IGNORE INTO waivers(id, case_id, round_no, resident_id, created_at) "
            "VALUES (?,?,?,?,?)",
            (wid, case_id, new_round, resident_id, now_iso()),
        )
        record_event(
            conn,
            "waiver_added",
            {"case_id": case_id, "resident_id": resident_id},
        )
        return {"case_id": case_id, "resident_id": resident_id, "case_round": new_round}

    def replace_roster(conn, case_id: str, body: dict) -> dict:
        case = require_active_case(conn, case_id)
        members = body.get("members")
        if not isinstance(members, list) or not members:
            raise DomainError("members 必须是非空数组")
        seen = set()
        clean = []
        for m in members:
            mid = m.get("member_id") if isinstance(m, dict) else m
            if not mid:
                raise DomainError("member_id 必填")
            if mid in seen:
                raise DomainError(f"委员 {mid} 在名册中重复")
            seen.add(mid)
            clean.append((mid, m.get("name") if isinstance(m, dict) else None))
        conn.execute("DELETE FROM roster_members WHERE case_id=?", (case_id,))
        # 名册复核产生新票箱：旧票全部作废
        conn.execute("DELETE FROM ballots WHERE case_id=?", (case_id,))
        conn.executemany(
            "INSERT INTO roster_members(case_id, member_id, name) VALUES (?,?,?)",
            [(case_id, mid, name) for mid, name in clean],
        )
        new_round = bump_round(conn, case_id)
        record_event(
            conn,
            "roster_reviewed",
            {"case_id": case_id, "expected_count": len(clean)},
        )
        return {
            "case_id": case_id,
            "case_round": new_round,
            "expected_count": len(clean),
            "members": [{"member_id": mid, "name": name} for mid, name in clean],
        }

    def cast_ballot(conn, case_id: str, body: dict) -> dict:
        case = require_active_case(conn, case_id)
        member_id = body.get("member_id")
        vote = body.get("vote")
        if vote not in VALID_VOTES:
            raise DomainError(f"vote 必须是 {sorted(VALID_VOTES)}")
        on_roster = conn.execute(
            "SELECT 1 FROM roster_members WHERE case_id=? AND member_id=?",
            (case_id, member_id),
        ).fetchone()
        if on_roster is None:
            raise DomainError("该委员不在当前表决名册上", 403)
        existing = conn.execute(
            "SELECT id FROM ballots WHERE case_id=? AND member_id=?",
            (case_id, member_id),
        ).fetchone()
        if existing is None:
            conn.execute(
                "INSERT INTO ballots(id, case_id, member_id, vote, case_round_at_cast, created_at) "
                "VALUES (?,?,?,?,?,?)",
                (new_id("blt"), case_id, member_id, vote, case["round_no"], now_iso()),
            )
            action = "cast"
        else:
            conn.execute(
                "UPDATE ballots SET vote=?, case_round_at_cast=?, created_at=? "
                "WHERE case_id=? AND member_id=?",
                (vote, case["round_no"], now_iso(), case_id, member_id),
            )
            action = "updated"
        record_event(
            conn,
            "ballot_cast",
            {"case_id": case_id, "member_id": member_id, "vote": vote},
        )
        return {"case_id": case_id, "member_id": member_id, "vote": vote, "action": action}

    def grant_late(conn, scope_type: str, scope_id: str, body: dict) -> dict:
        resident_id = body.get("resident_id")
        deadline = body.get("deadline")
        if not resident_id or not deadline:
            raise DomainError("resident_id 与 deadline（ISO 时间）必填")
        if scope_type == "proposal":
            get_proposal(conn, scope_id)
        else:
            get_case(conn, scope_id)
        try:
            # 仅做格式校验
            datetime.fromisoformat(deadline.replace("Z", "+00:00"))
        except ValueError:
            raise DomainError("deadline 不是合法 ISO 时间")
        gid = new_id("grt")
        conn.execute(
            "INSERT INTO late_grants(id, scope_type, scope_id, resident_id, deadline, created_at) "
            "VALUES (?,?,?,?,?,?)",
            (gid, scope_type, scope_id, resident_id, deadline, now_iso()),
        )
        if scope_type == "case":
            bump_round(conn, scope_id)
        record_event(
            conn,
            "late_grant_created",
            {
                "grant_id": gid,
                "scope_type": scope_type,
                "scope_id": scope_id,
                "resident_id": resident_id,
                "deadline": deadline,
            },
        )
        return {
            "grant_id": gid,
            "scope_type": scope_type,
            "scope_id": scope_id,
            "resident_id": resident_id,
            "deadline": deadline,
        }

    def open_ballot_box(conn, case_id: str, body: dict) -> dict:
        case = require_active_case(conn, case_id)
        expected_round = body.get("expected_round")
        if expected_round is not None and expected_round != case["round_no"]:
            raise DomainError(
                f"轮次冲突：请求基于第 {expected_round} 轮，当前为第 {case['round_no']} 轮",
                409,
            )
        hearing = compute_hearing(conn, case_id)
        if hearing["publish_blocked"]:
            raise DomainError(
                f"暂不能公布：{hearing['blockers']}；待重述居民 "
                f"{hearing['pending_resident_ids']}；未到期补交许可 "
                f"{len(hearing['open_late_grants'])} 个",
                409,
            )
        roster = conn.execute(
            "SELECT member_id, name FROM roster_members WHERE case_id=? ORDER BY member_id",
            (case_id,),
        ).fetchall()
        expected = len(roster)
        if expected == 0:
            raise DomainError("尚未建立表决名册，不能开票", 409)
        ballots = conn.execute(
            "SELECT * FROM ballots WHERE case_id=? AND case_round_at_cast=?",
            (case_id, case["round_no"]),
        ).fetchall()
        yes = sum(1 for b in ballots if b["vote"] == "yes")
        no = sum(1 for b in ballots if b["vote"] == "no")
        abstain = sum(1 for b in ballots if b["vote"] == "abstain")
        # 赞成须超过应到人数一半；弃权也占应到人数（分母恒为应到人数）
        passed = yes > expected / 2

        roster_json = json.dumps([dict(r) for r in roster], ensure_ascii=False)
        hearing_json = json.dumps(hearing, ensure_ascii=False)
        conn.execute(
            """
            INSERT INTO openings(case_id, case_round_no, hearing_json, roster_json,
                                 expected_count, yes_count, no_count, abstain_count,
                                 passed, opened_at)
            VALUES (?,?,?,?,?,?,?,?,?,?)
            """,
            (
                case_id,
                case["round_no"],
                hearing_json,
                roster_json,
                expected,
                yes,
                no,
                abstain,
                1 if passed else 0,
                now_iso(),
            ),
        )
        conn.execute(
            "UPDATE vote_cases SET status='opened' WHERE id=?", (case_id,)
        )
        record_event(
            conn,
            "ballot_box_opened",
            {"case_id": case_id, "round": case["round_no"], "passed": passed},
        )
        return {
            "case_id": case_id,
            "case_round": case["round_no"],
            "expected_count": expected,
            "yes_count": yes,
            "no_count": no,
            "abstain_count": abstain,
            "passed": passed,
            "rule": "赞成票须严格超过应到委员人数的一半；弃权计入应到人数",
            "hearing_snapshot": hearing,
            "roster_snapshot": [dict(r) for r in roster],
        }

        # ---------- 读操作 ----------

    def case_summary(conn, case_id: str) -> dict:
        case = get_case(conn, case_id)
        clauses = case_clauses(conn, case_id)
        return {
            "case_id": case_id,
            "status": case["status"],
            "round_no": case["round_no"],
            "superseded_by": case["superseded_by"],
            "proposal_ids": sorted(case_proposal_ids(conn, case_id)),
            "clause_ids": [c["id"] for c in clauses],
            "clause_codes": [c["code"] for c in clauses],
            "created_at": case["created_at"],
        }

    def material_row(conn, row) -> dict:
        cids = [
            r["clause_id"]
            for r in conn.execute(
                "SELECT clause_id FROM material_clauses WHERE material_id=? ORDER BY clause_id",
                (row["id"],),
            ).fetchall()
        ]
        return {
            "material_id": row["id"],
            "proposal_id": row["proposal_id"],
            "case_id": row["case_id"],
            "resident_id": row["resident_id"],
            "kind": row["kind"],
            "clause_ids": cids,
            "submitted_at": row["submitted_at"],
            "is_deferred": bool(row["is_deferred"]),
            "deferred_reason": row["deferred_reason"],
            "original_scope_snapshot": json.loads(row["original_scope_snapshot"]),
        }

    class Handler(BaseHTTPRequestHandler):
        server_version = "CouncilHTTP/1.0"

        def log_message(self, fmt, *args):  # 安静日志
            pass

        def _send(self, status: int, payload: Any):
            body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _body(self) -> dict:
            length = int(self.headers.get("Content-Length", 0))
            if length <= 0:
                return {}
            if length > 1_000_000:
                raise DomainError("请求体过大", 413)
            raw = self.rfile.read(length)
            try:
                data = json.loads(raw.decode("utf-8"))
            except json.JSONDecodeError:
                raise DomainError("请求体不是合法 JSON", 400)
            if not isinstance(data, dict):
                raise DomainError("请求体必须是 JSON 对象", 400)
            return data

        def do_GET(self):
            self._dispatch("GET")

        def do_POST(self):
            self._dispatch("POST")

        def do_PUT(self):
            self._dispatch("PUT")

        def _dispatch(self, method: str):
            path = urlparse(self.path).path.rstrip("/") or "/"
            try:
                with WRITE_LOCK:
                    self._route(method, path)
            except DomainError as e:
                self._send(e.status, {"error": str(e)})
            except Exception as e:  # noqa: BLE001
                self._send(500, {"error": f"内部错误: {e}"})

        def _route(self, method: str, path: str):
            parts = [p for p in path.split("/") if p]

            if method == "GET" and path == "/health":
                return self._send(200, {"status": "ok", "time": now_iso()})

            if method == "POST" and path == "/proposals":
                with dbmod.transaction(conn):
                    body = self._body()
                    title = body.get("title")
                    if not title:
                        raise DomainError("title 必填")
                    pid = new_id("prop")
                    conn.execute(
                        "INSERT INTO proposals(id, title, status, created_at) "
                        "VALUES (?,?,'collecting',?)",
                        (pid, title, now_iso()),
                    )
                    record_event(conn, "proposal_created", {"proposal_id": pid})
                    return self._send(201, {"proposal_id": pid, "title": title, "status": "collecting"})

            if len(parts) == 2 and parts[0] == "proposals":
                pid = parts[1]
                if method == "GET":
                    proposal = get_proposal(conn, pid)
                    clauses = conn.execute(
                        "SELECT * FROM clauses WHERE proposal_id=? ORDER BY code", (pid,)
                    ).fetchall()
                    placements = [
                        dict(
                            conn.execute(
                                "SELECT * FROM clause_placements WHERE clause_id=?",
                                (c["id"],),
                            ).fetchone()
                        )
                        for c in clauses
                    ]
                    return self._send(200, {
                        "proposal_id": pid,
                        "title": proposal["title"],
                        "status": proposal["status"],
                        "created_at": proposal["created_at"],
                        "clauses": [dict(c) for c in clauses],
                        "placements": placements,
                    })

            if len(parts) == 3 and parts[0] == "proposals":
                pid, action = parts[1], parts[2]
                if method == "POST" and action == "clauses":
                    with dbmod.transaction(conn):
                        body = self._body()
                        get_proposal(conn, pid)
                        code = body.get("code")
                        text = body.get("text")
                        if not code or not text:
                            raise DomainError("code 与 text 必填")
                        cid = new_id("clause")
                        conn.execute(
                            "INSERT INTO clauses(id, proposal_id, code, text, created_at) "
                            "VALUES (?,?,?,?,?)",
                            (cid, pid, str(code), text, now_iso()),
                        )
                        conn.execute(
                            "INSERT INTO clause_placements(clause_id, scope_type, scope_id) "
                            "VALUES (?, 'proposal', ?)",
                            (cid, pid),
                        )
                        record_event(conn, "clause_added", {"proposal_id": pid, "clause_id": cid, "code": code})
                        return self._send(201, {"clause_id": cid, "proposal_id": pid, "code": str(code)})

                if method == "POST" and action == "close":
                    with dbmod.transaction(conn):
                        get_proposal(conn, pid)
                        conn.execute("UPDATE proposals SET status='closed' WHERE id=?", (pid,))
                        record_event(conn, "proposal_closed", {"proposal_id": pid})
                        return self._send(200, {"proposal_id": pid, "status": "closed"})

                if method == "POST" and action == "materials":
                    with dbmod.transaction(conn):
                        row = create_material(conn, self._body(), pid, None)
                        return self._send(201, material_row(conn, row))

                if method == "GET" and action == "materials":
                    get_proposal(conn, pid)
                    rows = conn.execute(
                        "SELECT * FROM materials WHERE proposal_id=? ORDER BY submitted_at",
                        (pid,),
                    ).fetchall()
                    return self._send(200, {"materials": [material_row(conn, r) for r in rows]})

                if method == "POST" and action == "split":
                    with dbmod.transaction(conn):
                        return self._send(201, split_proposal(conn, pid, self._body()))

                if method == "POST" and action == "late-grants":
                    with dbmod.transaction(conn):
                        return self._send(201, grant_late(conn, "proposal", pid, self._body()))

            if method == "GET" and path == "/cases":
                rows = conn.execute(
                    "SELECT * FROM vote_cases ORDER BY created_at"
                ).fetchall()
                return self._send(200, {"cases": [case_summary(conn, r["id"]) for r in rows]})

            if len(parts) == 2 and parts[0] == "cases":
                cid = parts[1]
                if method == "GET":
                    return self._send(200, case_summary(conn, cid))

            if method == "POST" and path == "/cases/recombine":
                with dbmod.transaction(conn):
                    return self._send(201, recombine_cases(conn, self._body()))

            if len(parts) == 3 and parts[0] == "cases":
                cid, action = parts[1], parts[2]

                if method == "POST" and action == "materials":
                    with dbmod.transaction(conn):
                        body = self._body()
                        proposal_id = body.get("proposal_id")
                        if not proposal_id:
                            raise DomainError("proposal_id 必填")
                        # 开票后到达：自动记入下一轮，不阻塞也不计入当前听证
                        case = get_case(conn, cid)
                        if case["status"] == "opened":
                            row = create_deferred_material(conn, body, proposal_id, cid)
                            return self._send(201, material_row(conn, row))
                        return self._send(201, material_row(conn, create_material(conn, body, proposal_id, cid)))

                if method == "GET" and action == "materials":
                    get_case(conn, cid)
                    ids = case_clause_ids(conn, cid)
                    if not ids:
                        return self._send(200, {"materials": []})
                    ph = ",".join("?" for _ in ids)
                    rows = conn.execute(
                        f"SELECT DISTINCT m.* FROM materials m "
                        f"JOIN material_clauses mc ON mc.material_id=m.id "
                        f"WHERE mc.clause_id IN ({ph}) ORDER BY m.submitted_at",
                        list(ids),
                    ).fetchall()
                    return self._send(200, {"materials": [material_row(conn, r) for r in rows]})

                if method == "GET" and action == "hearing":
                    return self._send(200, compute_hearing(conn, cid))

                if method == "POST" and action == "late-grants":
                    with dbmod.transaction(conn):
                        return self._send(201, grant_late(conn, "case", cid, self._body()))

                if method == "POST" and action == "restatements":
                    with dbmod.transaction(conn):
                        return self._send(201, add_restatement(conn, cid, self._body()))

                if method == "POST" and action == "waivers":
                    with dbmod.transaction(conn):
                        return self._send(201, add_waiver(conn, cid, self._body()))

                if action == "roster":
                    if method == "GET":
                        get_case(conn, cid)
                        members = conn.execute(
                            "SELECT member_id, name FROM roster_members WHERE case_id=? ORDER BY member_id",
                            (cid,),
                        ).fetchall()
                        case = get_case(conn, cid)
                        return self._send(200, {
                            "case_id": cid,
                            "case_round": case["round_no"],
                            "expected_count": len(members),
                            "members": [dict(m) for m in members],
                        })
                    if method == "PUT":
                        with dbmod.transaction(conn):
                            return self._send(200, replace_roster(conn, cid, self._body()))

                if method == "POST" and action == "ballots":
                    with dbmod.transaction(conn):
                        return self._send(201, cast_ballot(conn, cid, self._body()))

                if method == "GET" and action == "ballots":
                    case = get_case(conn, cid)
                    rows = conn.execute(
                        "SELECT * FROM ballots WHERE case_id=? ORDER BY member_id", (cid,)
                    ).fetchall()
                    return self._send(200, {
                        "case_round": case["round_no"],
                        "ballots": [
                            {
                                "member_id": r["member_id"],
                                "vote": r["vote"],
                                "round_at_cast": r["case_round_at_cast"],
                                "counts_in_current_round": r["case_round_at_cast"] == case["round_no"],
                            }
                            for r in rows
                        ],
                    })

                if method == "GET" and action == "review":
                    case = get_case(conn, cid)
                    hearing = compute_hearing(conn, cid)
                    members = conn.execute(
                        "SELECT member_id, name FROM roster_members WHERE case_id=? ORDER BY member_id",
                        (cid,),
                    ).fetchall()
                    ballots = conn.execute(
                        "SELECT vote, COUNT(*) AS n FROM ballots "
                        "WHERE case_id=? AND case_round_at_cast=? GROUP BY vote",
                        (cid, case["round_no"]),
                    ).fetchall()
                    tallies = {r["vote"]: r["n"] for r in ballots}
                    return self._send(200, {
                        "case_id": cid,
                        "case_round": case["round_no"],
                        "case_status": case["status"],
                        "hearing": hearing,
                        "roster": [dict(m) for m in members],
                        "expected_count": len(members),
                        "current_round_tally": {
                            "yes": tallies.get("yes", 0),
                            "no": tallies.get("no", 0),
                            "abstain": tallies.get("abstain", 0),
                        },
                        "publishable": (
                            not hearing["publish_blocked"]
                            and len(members) > 0
                            and case["status"] == "active"
                        ),
                    })

                if method == "POST" and action == "open":
                    with dbmod.transaction(conn):
                        return self._send(200, open_ballot_box(conn, cid, self._body()))

                if method == "GET" and action == "result":
                    row = conn.execute(
                        "SELECT * FROM openings WHERE case_id=?", (cid,)
                    ).fetchone()
                    if row is None:
                        raise DomainError("该子案尚未开票公布", 404)
                    return self._send(200, {
                        "case_id": cid,
                        "case_round": row["case_round_no"],
                        "expected_count": row["expected_count"],
                        "yes_count": row["yes_count"],
                        "no_count": row["no_count"],
                        "abstain_count": row["abstain_count"],
                        "passed": bool(row["passed"]),
                        "opened_at": row["opened_at"],
                        "hearing_snapshot": json.loads(row["hearing_json"]),
                        "roster_snapshot": json.loads(row["roster_json"]),
                    })

            if method == "GET" and path == "/events":
                rows = conn.execute("SELECT * FROM events ORDER BY id").fetchall()
                return self._send(200, {
                    "events": [
                        {"id": r["id"], "at": r["at"], "kind": r["kind"], "payload": json.loads(r["payload"])}
                        for r in rows
                    ]
                })

            self._send(404, {"error": f"没有匹配的路由: {method} {path}"})

    def create_deferred_material(conn, body: dict, proposal_id: str, case_id: str):
        kind = body.get("kind")
        if kind not in ("per_clause", "bundled"):
            raise DomainError("kind 必须是 per_clause 或 bundled")
        resident_id = body.get("resident_id")
        clause_ids = body.get("clause_ids")
        if not resident_id or not isinstance(clause_ids, list) or not clause_ids:
            raise DomainError("resident_id 与非空 clause_ids 必填")
        get_proposal(conn, proposal_id)
        get_case(conn, case_id)
        valid = {
            r["id"]
            for r in conn.execute(
                "SELECT id FROM clauses WHERE proposal_id=?", (proposal_id,)
            ).fetchall()
        }
        if any(c not in valid for c in clause_ids):
            raise DomainError("存在不属于该议案的条款", 422)
        snapshot = []
        for cid in clause_ids:
            pl = clause_placement(conn, cid)
            snapshot.append({"clause_id": cid, "scope_type": pl["scope_type"], "scope_id": pl["scope_id"]})
        mat_id = new_id("mat")
        conn.execute(
            "INSERT INTO materials(id, proposal_id, case_id, resident_id, kind, "
            "submitted_at, is_deferred, deferred_reason, original_scope_snapshot) "
            "VALUES (?,?,?,?,?,?,1,?,?)",
            (
                mat_id, proposal_id, case_id, resident_id, kind, now_iso(),
                "子案已开票，材料记入下一轮",
                json.dumps(snapshot, ensure_ascii=False),
            ),
        )
        conn.executemany(
            "INSERT INTO material_clauses(material_id, clause_id) VALUES (?,?)",
            [(mat_id, c) for c in clause_ids],
        )
        record_event(conn, "material_deferred", {
            "material_id": mat_id, "case_id": case_id, "resident_id": resident_id
        })
        return conn.execute("SELECT * FROM materials WHERE id=?", (mat_id,)).fetchone()

    return ThreadingHTTPServer, Handler, conn
